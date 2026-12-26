import asyncio
import io
import ipaddress
import json
import posixpath
import re
import socket
import time
import tomllib
import zipfile
from urllib.parse import urlsplit

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse

MAX_ZIP = 30 * 1024 * 1024
MARKETS = ("anthropics/claude-plugins-official", "anthropics/knowledge-work-plugins", "anthropics/skills")
MANIFESTS = (".claude-plugin", ".codex-plugin", ".cursor-plugin", ".kimi-plugin", ".plugin")
REPO = re.compile(r"^(?:https://github\.com/|git@github\.com:)?([\w-][\w.-]*)/([\w.-]+?)(?:\.git)?/?$")
CACHE = {}
MAX_FILE = 100 * 1024
MAX_TOTAL = 600 * 1024
HOOK_EVENTS = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse")
GITHUB = re.compile(r"^https://github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?(?:/tree/([\w.-]+)(?:/(.*?))?)?/?$")


def frontmatter(text):
    meta, key = {}, None
    match = re.match(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", text, re.S)
    if not match:
        return meta, text
    for line in match[1].splitlines():
        if key and line[:1] in (" ", "\t"):
            meta[key] = (meta[key] + " " + line.strip()).strip()
        elif ":" in line:
            key, value = line.split(":", 1)
            meta[key] = value.strip().strip("\"'").lstrip(">|-")
    return meta, match[2]


def parse(data, fallback, sub="", only=None):
    archive = zipfile.ZipFile(io.BytesIO(data))
    infos = {i.filename: i for i in archive.infolist() if not i.is_dir()}
    tops = {n.split("/", 1)[0] for n in infos}
    if len(tops) == 1 and all("/" in n for n in infos):  # архив GitHub: общая верхняя папка
        infos = {n.split("/", 1)[1]: i for n, i in infos.items()}
    sub = sub.removeprefix("./").strip("/")
    if sub and sub != ".":
        infos = {n[len(sub) + 1:]: i for n, i in infos.items() if n.startswith(sub + "/")}
    if only:
        wanted = tuple(p.removeprefix("./").strip("/") + "/" for p in only)
        infos = {n: i for n, i in infos.items() if n.startswith(wanted)}
    result = {"name": fallback, "description": "", "skills": [], "commands": [], "mcp": [], "hooks": [], "hookFiles": {}, "skipped": []}
    total = 0

    def read(name):
        nonlocal total
        info = infos[name]
        if info.file_size > MAX_FILE or total + info.file_size > MAX_TOTAL:
            result["skipped"].append(f"{name}: слишком большой")
            return None
        try:
            text = archive.read(info).decode("utf-8")
        except (UnicodeDecodeError, zipfile.BadZipFile):
            return None
        total += info.file_size
        return text

    def add_mcp(servers):
        for key, server in servers.items() if isinstance(servers, dict) else []:
            if not isinstance(server, dict) or any(m["name"] == key for m in result["mcp"]):
                continue
            url = str(server.get("httpUrl") or server.get("url") or "")
            if url.startswith("https://") and "${" not in url and server.get("type") != "sse":
                result["mcp"].append({"name": key, "url": url})
            else:
                result["skipped"].append(f"MCP {key}: нужен локальный запуск, SSE или переменные окружения")

    def add_hooks(config):
        events = config.get("hooks", config) if isinstance(config, dict) else {}
        for event, groups in events.items() if isinstance(events, dict) else []:
            for group in groups if isinstance(groups, list) else []:
                for hook in (group.get("hooks") or []) if isinstance(group, dict) else []:
                    if event not in HOOK_EVENTS or not isinstance(hook, dict) or hook.get("type") != "command":
                        result["skipped"].append(f"хук {event}: такой вид не поддерживается")
                        continue
                    item = {"event": event, "matcher": str(group.get("matcher") or ""),
                            "command": str(hook.get("command") or "")}
                    if item["command"] and item not in result["hooks"] and len(result["hooks"]) < 20:
                        result["hooks"].append(item)

    skill_dirs = []
    for name in sorted(infos):
        parts = name.split("/")
        base, folder = parts[-1], parts[-2] if len(parts) > 1 else ""
        try:
            if base == "SKILL.md":
                text = read(name)
                if text is None:
                    continue
                meta, body = frontmatter(text)
                skill = {"name": meta.get("name") or folder or fallback,
                         "description": meta.get("description", ""), "body": body, "files": {}}
                result["skills"].append(skill)
                if folder:
                    skill_dirs.append((name[:-len(base)], skill))
            elif "commands" in parts[:-1] and base.endswith((".md", ".toml")):
                text = read(name)
                if text is None:
                    continue
                if base.endswith(".toml"):  # команды расширений Gemini CLI
                    meta = tomllib.loads(text)
                    body = str(meta.get("prompt", "")).replace("{{args}}", "$ARGUMENTS")
                else:
                    meta, body = frontmatter(text)
                result["commands"].append({"name": base.rsplit(".", 1)[0],
                                           "description": str(meta.get("description", "")), "body": body})
            elif folder == "agents" and base.endswith(".md"):  # субагент становится навыком-ролью
                text = read(name)
                if text is not None:
                    meta, body = frontmatter(text)
                    result["skills"].append({"name": meta.get("name") or base[:-3], "body": body, "files": {},
                                             "description": meta.get("description", "")})
            elif base in (".mcp.json", "mcp.json", "gemini-extension.json") or (
                    base == "plugin.json" and (folder in MANIFESTS or len(parts) == 1)):
                config = json.loads(read(name) or "{}")
                if base in ("plugin.json", "gemini-extension.json"):
                    result["name"] = config.get("name") or result["name"]
                    result["description"] = str(config.get("description", ""))[:500]
                    add_mcp(config.get("mcpServers"))
                    if isinstance(config.get("hooks"), dict):
                        add_hooks(config["hooks"])
                else:
                    add_mcp(config.get("mcpServers", config))
            elif name == "hooks/hooks.json":
                add_hooks(json.loads(read(name) or "{}"))
            elif base == "package.json" and '"dsh"' in (read(name) or ""):
                result["skipped"].append("код плагина dsh не запускается в веб-чате, взят только текст")
        except (ValueError, AttributeError, TypeError):
            result["skipped"].append(f"{name}: неверный формат")
    # файлы навыков читаем после всех SKILL.md, чтобы они не съели лимит
    for root, skill in skill_dirs:
        for n in sorted(infos):
            if n.startswith(root) and n != root + "SKILL.md" and n.endswith((".md", ".txt", ".json", ".py", ".sh", ".js", ".cs")):
                text = read(n)
                if text is not None:
                    skill["files"][n[len(root):]] = text
    if result["hooks"]:  # скрипты, которые вызывают хуки
        for n in sorted(infos):
            if n.startswith(("hooks/", "scripts/")) and n != "hooks/hooks.json":
                text = read(n)
                if text is not None:
                    result["hookFiles"][n] = text
    result["skipped"] = list(dict.fromkeys(result["skipped"]))[:8]
    return result


async def download(url, headers):
    body = bytearray()
    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
        async with client.stream("GET", url, headers=headers) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > MAX_ZIP:
                    raise ValueError("Архив больше 30 МБ")
    return bytes(body)


async def check_public(url):
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError("Нужен https-адрес")
    infos = await asyncio.get_running_loop().getaddrinfo(parts.hostname, parts.port or 443, type=socket.SOCK_STREAM)
    if not all(ipaddress.ip_address(i[4][0]).is_global for i in infos):
        raise ValueError("Внутренние адреса запрещены")


async def rpc(client, url, headers, message):
    async with client.stream("POST", url, headers=headers, json={"jsonrpc": "2.0", **message}) as response:
        response.raise_for_status()
        session = response.headers.get("mcp-session-id")
        if "id" not in message:
            return None, session
        sse = "text/event-stream" in response.headers.get("content-type", "")
        buffer = ""
        async for chunk in response.aiter_text():
            buffer += chunk
            if len(buffer) > MAX_TOTAL:
                raise ValueError("Слишком большой ответ MCP")
            if not sse:
                continue
            for line in buffer.split("\n")[:-1]:
                if line.startswith("data:"):
                    data = json.loads(line[5:])
                    if data.get("id") == message["id"]:
                        return data, session
        return json.loads(buffer), session


async def call_mcp(url, token, method, params):
    await check_public(url)
    headers = {"Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    async with httpx.AsyncClient(timeout=30) as client:
        _, session = await rpc(client, url, headers, {"id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "gemini-chat", "version": "1.0"}}})
        if session:
            headers["Mcp-Session-Id"] = session
        await rpc(client, url, headers, {"method": "notifications/initialized"})
        data, _ = await rpc(client, url, headers, {"id": 2, "method": method, "params": params})
    if "error" in data:
        raise ValueError(str(data["error"].get("message", "Ошибка MCP"))[:300])
    return data["result"]


def failure(exc):
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(exc, socket.gaierror):
        exc = ValueError("Адрес не найден")
    text = f"Сервер ответил {status}" if status else str(exc) if isinstance(exc, ValueError) else exc.__class__.__name__
    return JSONResponse({"error": text}, 400)


def entry(item, market):
    """Запись marketplace.json -> откуда качать. None, если источник не на GitHub."""
    source = item.get("source")
    if isinstance(source, str):
        url, path, ref = market, source, ""
    elif isinstance(source, dict):
        url = source.get("repo") or source.get("url") or ""
        path, ref = source.get("path") or "", source.get("sha") or source.get("ref") or ""
    else:
        return None
    if not REPO.match(str(url)):
        return None
    author, home = item.get("author"), str(item.get("homepage", ""))
    return {"name": str(item.get("name", "")), "description": str(item.get("description", ""))[:2000],
            "author": str(author.get("name", "")) if isinstance(author, dict) else "",
            "homepage": home if home.startswith("https://") else "",
            "category": str(item.get("category", "")), "market": market, "url": url, "path": path, "ref": ref,
            "skills": item.get("skills") if isinstance(item.get("skills"), list) else []}


async def market_entries(repo):
    cached = CACHE.get(repo)
    if cached and time.time() - cached[0] < 3600:
        return cached[1]
    url = f"https://raw.githubusercontent.com/{repo}/HEAD/.claude-plugin/marketplace.json"
    data = json.loads(await download(url, {"User-Agent": "gemini-chat"}))
    root = str((data.get("metadata") or {}).get("pluginRoot") or "")
    items = []
    for item in data["plugins"]:
        if root and isinstance(item.get("source"), str) and not item["source"].startswith("."):
            item["source"] = posixpath.join(root, item["source"])
        found = entry(item, repo)
        if found:
            items.append(found)
    if len(CACHE) >= 20:
        CACHE.clear()
    CACHE[repo] = (time.time(), items)
    return items


async def catalog_handler(request: Request):
    if not request.scope.get("app_session"):
        return JSONResponse({"error": "Нужен вход по паролю"}, 403)
    try:
        match = REPO.match(str((await request.json()).get("market") or ""))
        markets = (f"{match[1]}/{match[2]}",) if match else MARKETS
        results = await asyncio.gather(*map(market_entries, markets), return_exceptions=True)
        if all(isinstance(r, Exception) for r in results):
            raise results[0]
        unique = {}
        for items in results:
            for item in items if isinstance(items, list) else []:
                unique.setdefault(item["name"], item)
        return JSONResponse({"plugins": list(unique.values())})
    except Exception as exc:
        return failure(exc)


async def fetch_repo(url, path="", ref="", only=None, name=""):
    match = REPO.match(url)
    if not match or (ref and (not re.fullmatch(r"[\w./-]+", ref) or ".." in ref)):
        raise ValueError("Нужна ссылка на репозиторий GitHub")
    owner, repo = match.groups()
    data = await download(f"https://codeload.github.com/{owner}/{repo}/zip/{ref or 'HEAD'}",
                          {"User-Agent": "gemini-chat"})
    short = posixpath.basename(path.rstrip("/"))
    result = parse(data, name or (short if short not in ("", ".") else repo), path, only)
    if name:
        result["name"] = name  # имя из каталога: по нему видно, что плагин уже стоит
    result["source"] = f"{owner}/{repo}"
    return result


async def fetch_handler(request: Request):
    if not request.scope.get("app_session"):
        return JSONResponse({"error": "Нужен вход по паролю"}, 403)
    try:
        if request.headers.get("content-type") == "application/zip":
            data = bytearray()
            async for chunk in request.stream():
                data += chunk
                if len(data) > MAX_ZIP:
                    raise ValueError("Архив больше 30 МБ")
            return JSONResponse(parse(bytes(data), request.query_params.get("name", "plugin")))
        body = await request.json()
        url = str(body.get("url", ""))
        tree = GITHUB.match(url)
        if tree and tree[3]:  # ссылка вида /tree/ветка/папка
            url, body["ref"], body["path"] = f"{tree[1]}/{tree[2]}", tree[3], tree[4] or ""
        return JSONResponse(await fetch_repo(url, str(body.get("path") or ""), str(body.get("ref") or ""),
                                             body.get("skills") or None, str(body.get("name") or "")))
    except Exception as exc:
        return failure(exc)


async def mcp_handler(request: Request):
    if not request.scope.get("app_session"):
        return JSONResponse({"error": "Нужен вход по паролю"}, 403)
    try:
        body = await request.json()
        if body.get("method") not in ("tools/list", "tools/call"):
            raise ValueError("Метод не поддерживается")
        return JSONResponse(await call_mcp(body["url"], body.get("token"), body["method"], body.get("params") or {}))
    except Exception as exc:
        return failure(exc)

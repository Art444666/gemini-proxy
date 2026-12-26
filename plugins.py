import asyncio
import io
import ipaddress
import json
import posixpath
import re
import socket
import zipfile
from urllib.parse import urlsplit

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse

MAX_ZIP = 10 * 1024 * 1024
MAX_FILE = 100 * 1024
MAX_TOTAL = 600 * 1024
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


def parse(data, fallback, sub=""):
    archive = zipfile.ZipFile(io.BytesIO(data))
    infos = {i.filename: i for i in archive.infolist() if not i.is_dir()}
    if sub:
        infos = {n: i for n, i in infos.items() if f"/{sub.strip('/')}/" in "/" + n}
    result = {"name": fallback, "skills": [], "commands": [], "mcp": [], "skipped": []}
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

    for name in sorted(infos):
        base, path = posixpath.basename(name), "/" + name
        if base == "SKILL.md":
            text = read(name)
            if text is None:
                continue
            meta, body = frontmatter(text)
            root = name[:-len(base)]
            files = {n[len(root):]: read(n) for n in sorted(infos)
                     if n != name and n.startswith(root) and n.endswith((".md", ".txt", ".json", ".py", ".sh", ".js", ".cs"))} if root else {}
            result["skills"].append({"name": meta.get("name") or posixpath.basename(root.rstrip("/")) or fallback,
                                     "description": meta.get("description", ""), "body": body,
                                     "files": {k: v for k, v in files.items() if v is not None}})
        elif "/commands/" in path and base.endswith(".md"):
            text = read(name)
            if text is not None:
                meta, body = frontmatter(text)
                result["commands"].append({"name": base[:-3], "description": meta.get("description", ""), "body": body})
        elif base == ".mcp.json" or path.endswith("/.claude-plugin/plugin.json"):
            try:
                config = json.loads(read(name) or "{}")
                if base == "plugin.json":
                    result["name"] = config.get("name") or fallback
                servers = config.get("mcpServers", config if base == ".mcp.json" else {})
                for key, server in servers.items() if isinstance(servers, dict) else []:
                    url = server.get("url", "")
                    if url.startswith("https://") and "${" not in url and server.get("type") != "sse":
                        result["mcp"].append({"name": key, "url": url})
                    else:
                        result["skipped"].append(f"MCP {key}: нужен локальный запуск, SSE или переменные окружения")
            except (ValueError, AttributeError):
                result["skipped"].append(f"{name}: неверный JSON")
        elif "/hooks/" in path or "/agents/" in path:
            result["skipped"].append(f"{name}: хуки и агенты не поддерживаются")
    result["skipped"] = result["skipped"][:20]
    return result


async def download(url, headers):
    body = bytearray()
    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
        async with client.stream("GET", url, headers=headers) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > MAX_ZIP:
                    raise ValueError("Архив больше 10 МБ")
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


async def fetch_handler(request: Request):
    if not request.scope.get("app_session"):
        return JSONResponse({"error": "Нужен вход по паролю"}, 403)
    try:
        if request.headers.get("content-type") == "application/zip":
            data = bytearray()
            async for chunk in request.stream():
                data += chunk
                if len(data) > MAX_ZIP:
                    raise ValueError("Архив больше 10 МБ")
            return JSONResponse(parse(bytes(data), request.query_params.get("name", "plugin")))
        match = GITHUB.match((await request.json()).get("url", ""))
        if not match:
            raise ValueError("Нужна ссылка на репозиторий GitHub")
        owner, repo, ref, sub = match.groups()
        url = f"https://codeload.github.com/{owner}/{repo}/zip/{ref or 'HEAD'}"
        data = await download(url, {"User-Agent": "gemini-chat"})
        return JSONResponse(parse(data, posixpath.basename(sub.rstrip("/")) if sub else repo, sub or ""))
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

"""MCP-сервер GitHub (Streamable HTTP, без сессий). Отдельный сервис:
uvicorn mcp_github:app

Не подключать к main.py: там /sandbox/run выполняет произвольные команды и
мог бы прочитать GITHUB_TOKEN.

Env: GITHUB_TOKEN, MCP_AUTH_TOKEN (от 24 символов),
GITHUB_ALLOWED_REPOS (необязательно: owner/a,owner/b).
"""
import base64
import hmac
import json
import os
import re
from urllib.parse import quote

import httpx
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response

API = "https://api.github.com"
BRANCH_PREFIX = "deepseek/"
MAX_CHARS = 60_000
TRANSPORT = None  # подменяется в тестах

app = FastAPI(title="github-mcp")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"],
                   allow_headers=["*"])


class ToolError(Exception):
    pass


def allowed_repos():
    raw = os.getenv("GITHUB_ALLOWED_REPOS", "")
    return {r.strip().lower() for r in raw.split(",") if r.strip()}


def check_repo(repo):
    if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repo or "") or repo.endswith(("/.", "/..")):
        raise ToolError("repo должен быть в виде owner/name")
    if allowed_repos() and repo.lower() not in allowed_repos():
        raise ToolError("Этот репозиторий не разрешён")
    return repo


def check_path(path):
    parts = (path or "").split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ToolError("Неверный путь к файлу")
    return quote(path)


def check_branch(branch):
    if (not re.fullmatch(r"[A-Za-z0-9_./-]+", branch or "") or ".." in branch
            or not branch.startswith(BRANCH_PREFIX) or branch == BRANCH_PREFIX):
        raise ToolError(f"Писать можно только в ветки {BRANCH_PREFIX}<название>")
    return branch


async def gh(method, url, ok404=False, raw=False, **kwargs):
    headers = {
        "Authorization": f"Bearer {os.getenv('GITHUB_TOKEN', '').strip()}",
        "Accept": "application/vnd.github.raw+json" if raw else "application/vnd.github+json",
        "User-Agent": "github-mcp",
    }
    async with httpx.AsyncClient(base_url=API, timeout=30, transport=TRANSPORT) as client:
        r = await client.request(method, url, headers=headers, **kwargs)
    if ok404 and r.status_code == 404:
        return None
    if r.status_code >= 400:
        raise ToolError(f"GitHub {r.status_code}: {r.text[:300]}")
    return r.content if raw else r.json()


async def default_branch(repo):
    return (await gh("GET", f"/repos/{repo}"))["default_branch"]


async def list_repos(page=1):
    data = await gh("GET", "/user/repos", params={"per_page": 100, "page": page, "sort": "pushed"})
    allow = allowed_repos()
    return "\n".join(
        f"{r['full_name']} (основная ветка: {r['default_branch']})"
        for r in data if not allow or r["full_name"].lower() in allow
    ) or "Репозиториев нет"


async def list_files(repo, ref=None):
    check_repo(repo)
    ref = ref or await default_branch(repo)
    data = await gh("GET", f"/repos/{repo}/git/trees/{quote(ref, safe='')}", params={"recursive": 1})
    text = "\n".join(f"{i['path']} ({i.get('size', 0)} B)" for i in data["tree"] if i["type"] == "blob")
    if len(text) > MAX_CHARS or data.get("truncated"):
        text = text[:MAX_CHARS] + "\n[список обрезан]"
    return text or "Файлов нет"


async def fetch_text(repo, path, ref):
    raw = await gh("GET", f"/repos/{repo}/contents/{check_path(path)}", raw=True,
                   params={"ref": ref} if ref else None)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ToolError("Это не текстовый файл")


async def read_file(repo, path, ref=None, start_line=1, max_lines=400):
    check_repo(repo)
    lines = (await fetch_text(repo, path, ref)).split("\n")
    start = max(1, int(start_line))
    out, size, last = [], 0, start - 1
    for line in lines[start - 1:start - 1 + max(1, int(max_lines))]:
        if out and size + len(line) > MAX_CHARS:
            break
        out.append(line[:MAX_CHARS])
        size += len(line) + 1
        last += 1
    return f"[строки {start}-{last} из {len(lines)}]\n" + "\n".join(out)


async def ensure_branch(repo, branch):
    if await gh("GET", f"/repos/{repo}/git/ref/heads/{quote(branch)}", ok404=True):
        return
    base = await default_branch(repo)
    ref = await gh("GET", f"/repos/{repo}/git/ref/heads/{quote(base)}")
    await gh("POST", f"/repos/{repo}/git/refs",
             json={"ref": f"refs/heads/{branch}", "sha": ref["object"]["sha"]})


async def commit(repo, path, branch, content, message, sha):
    body = {"message": message, "branch": branch,
            "content": base64.b64encode(content.encode()).decode()}
    if sha:
        body["sha"] = sha
    await gh("PUT", f"/repos/{repo}/contents/{check_path(path)}", json=body)
    base = await default_branch(repo)
    return (f"Записано: {path} в ветку {branch}.\n"
            f"Слить: https://github.com/{repo}/compare/{base}...{branch}?expand=1")


def check_write(repo, path, branch):
    check_repo(repo)
    check_branch(branch)
    check_path(path)
    if path.lower().startswith(".github/"):
        raise ToolError("Изменять .github/ запрещено")


async def current_sha(repo, path, branch):
    info = await gh("GET", f"/repos/{repo}/contents/{check_path(path)}", ok404=True,
                    params={"ref": branch})
    return info["sha"] if info else None


async def write_file(repo, path, branch, content, message):
    check_write(repo, path, branch)
    await ensure_branch(repo, branch)
    return await commit(repo, path, branch, content, message, await current_sha(repo, path, branch))


async def edit_file(repo, path, branch, old_text, new_text, message):
    check_write(repo, path, branch)
    await ensure_branch(repo, branch)
    sha = await current_sha(repo, path, branch)
    text = await fetch_text(repo, path, branch)
    if "\r\n" in text:
        old_text = old_text.replace("\r\n", "\n").replace("\n", "\r\n")
        new_text = new_text.replace("\r\n", "\n").replace("\n", "\r\n")
    count = text.count(old_text) if old_text else 0
    if count != 1:
        raise ToolError(f"old_text должен встречаться ровно один раз, найдено: {count}")
    return await commit(repo, path, branch, text.replace(old_text, new_text), message, sha)


def tool(fn, description, required, **props):
    schema = {"type": "object", "required": required,
              "properties": {k: {"type": v} for k, v in props.items()}}
    return fn.__name__, (fn, {"name": fn.__name__, "description": description, "inputSchema": schema})


S, I = "string", "integer"
TOOLS = dict([
    tool(list_repos, "Список репозиториев пользователя", [], page=I),
    tool(list_files, "Все файлы репозитория (repo = owner/name)", ["repo"], repo=S, ref=S),
    tool(read_file, "Прочитать текстовый файл по частям", ["repo", "path"],
         repo=S, path=S, ref=S, start_line=I, max_lines=I),
    tool(edit_file, "Заменить фрагмент файла. Предпочтительно для существующих файлов. "
         "branch начинается с deepseek/", ["repo", "path", "branch", "old_text", "new_text", "message"],
         repo=S, path=S, branch=S, old_text=S, new_text=S, message=S),
    tool(write_file, "Создать или полностью перезаписать файл. branch начинается с deepseek/",
         ["repo", "path", "branch", "content", "message"],
         repo=S, path=S, branch=S, content=S, message=S),
])


@app.get("/")
@app.get("/healthz")
async def health():
    return {"status": "ok"}


@app.post("/mcp")
@app.post("/mcp/")
async def mcp(request: Request):
    secret = os.getenv("MCP_AUTH_TOKEN", "").strip()
    if len(secret) < 24 or not os.getenv("GITHUB_TOKEN", "").strip():
        return JSONResponse({"error": "Задайте GITHUB_TOKEN и MCP_AUTH_TOKEN (от 24 символов)"}, 503)
    given = request.headers.get("authorization", "")
    if not hmac.compare_digest(given.encode(), f"Bearer {secret}".encode()):
        return JSONResponse({"error": "unauthorized"}, 401)
    try:
        msg = await request.json()
        method, params = msg["method"], msg.get("params") or {}
    except Exception:
        return JSONResponse({"jsonrpc": "2.0", "id": None,
                             "error": {"code": -32600, "message": "Invalid Request"}}, 400)
    if "id" not in msg:
        return Response(status_code=202)

    def reply(**body):
        return JSONResponse({"jsonrpc": "2.0", "id": msg["id"], **body})

    if method == "initialize":
        return reply(result={"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                             "capabilities": {"tools": {}},
                             "serverInfo": {"name": "github-mcp", "version": "1.0"}})
    if method == "ping":
        return reply(result={})
    if method == "tools/list":
        return reply(result={"tools": [spec for _, spec in TOOLS.values()]})
    if method == "tools/call":
        entry = TOOLS.get(params.get("name"))
        if not entry:
            return reply(error={"code": -32602, "message": "Unknown tool"})
        try:
            text, failed = await entry[0](**(params.get("arguments") or {})), False
        except ToolError as exc:
            text, failed = str(exc), True
        except Exception as exc:
            text, failed = f"Ошибка: {exc.__class__.__name__}: {exc}"[:300], True
        return reply(result={"content": [{"type": "text", "text": text}], "isError": failed})
    return reply(error={"code": -32601, "message": "Method not found"})

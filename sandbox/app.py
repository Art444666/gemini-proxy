import asyncio
import hmac
import os
import signal
import tempfile

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

TOKEN = os.environ.pop("SANDBOX_TOKEN", "").strip()
WORKDIR = "/tmp/sandbox"
TIMEOUT = 120
LIMIT = 20000

if any(name.startswith(("GEMINI_", "PROXY_")) for name in os.environ):
    raise SystemExit("Sandbox must run as a separate service without proxy keys.")

os.makedirs(WORKDIR, exist_ok=True)
app = FastAPI()


def fail(message: str, status: int):
    return JSONResponse({"error": {"message": message}}, status)


@app.get("/")
@app.get("/healthz")
async def health():
    return {"status": "ok"}


@app.post("/run")
async def run(request: Request):
    given = request.headers.get("authorization", "").removeprefix("Bearer ")
    if not TOKEN or not hmac.compare_digest(given.encode(), TOKEN.encode()):
        return fail("Wrong sandbox token.", 401)
    try:
        command = str((await request.json())["command"])
    except Exception:
        return fail("command is required", 400)
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": WORKDIR, "LANG": "C.UTF-8"}
    with tempfile.TemporaryFile() as log:
        process = await asyncio.create_subprocess_exec(
            "bash", "-c", command, cwd=WORKDIR, env=env, stdout=log, stderr=log,
            stdin=asyncio.subprocess.DEVNULL, start_new_session=True,
        )
        try:
            code = await asyncio.wait_for(process.wait(), TIMEOUT)
        except asyncio.TimeoutError:
            code = "timeout"
        try:  # вместе с фоновыми дочерними процессами
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await process.wait()
        log.seek(max(0, log.seek(0, 2) - LIMIT))
        output = log.read().decode("utf-8", "replace")
    return {"code": code, "output": output}

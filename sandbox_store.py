"""Файлы песочницы переживают перезапуск: архив sandbox.zip в репозитории-базе."""
import asyncio
import base64
import hashlib
import io
import os
import stat
import tempfile
import zipfile

import httpx

import sync_store

MAX_FILE = 5 * 1024 * 1024
MAX_TOTAL = 20 * 1024 * 1024
MAX_ZIP = 8 * 1024 * 1024
MAX_FILES = 500
SKIP = {"node_modules", "__pycache__", ".cache", ".git", ".venv", "venv", ".local", ".npm"}


def read_file(path: str, root: str, limit: int = MAX_FILE):
    """Только обычный файл внутри root: по ссылке из песочницы сервер прочитал бы чужое."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(fd)
        real = os.path.realpath(f"/proc/self/fd/{fd}")
        inside = real.startswith(os.path.realpath(root) + os.sep)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit or not inside:
            return None
        return handle.read(limit)


def pack(root: str):
    """(архив, отпечаток содержимого)."""
    buffer, digest, total, count = io.BytesIO(), hashlib.sha256(), 0, 0
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for folder, dirs, files in os.walk(root):
            dirs[:] = sorted(d for d in dirs if d not in SKIP)
            for name in sorted(files):
                path = os.path.join(folder, name)
                data = read_file(path, root)
                if data is None or total + len(data) > MAX_TOTAL or count >= MAX_FILES:
                    continue
                total, count = total + len(data), count + 1
                relative = os.path.relpath(path, root)
                digest.update(f"{relative}\0{len(data)}\0".encode("utf-8", "surrogateescape") + data)
                try:
                    archive.writestr(zipfile.ZipInfo(relative), data, zipfile.ZIP_DEFLATED)
                except UnicodeEncodeError:
                    continue
    return buffer.getvalue(), digest.hexdigest()


def unpack(data: bytes, root: str):
    """Существующие файлы не перезаписывает, за пределы root не выходит."""
    base = os.path.realpath(root) + os.sep
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for info in archive.infolist():
            target = os.path.join(root, info.filename)
            if info.is_dir() or info.file_size > MAX_FILE or not os.path.realpath(target).startswith(base):
                continue
            try:
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with open(target, "xb") as handle:
                    handle.write(archive.read(info))
            except (FileExistsError, NotADirectoryError):
                continue


def archive_digest(data: bytes):
    with tempfile.TemporaryDirectory() as folder:
        unpack(data, folder)
        return pack(folder)[1]


EMPTY = hashlib.sha256().hexdigest()


class Store:
    def __init__(self, path: str = "sandbox.zip"):
        self.path = path
        self.ready = False  # пока архив не прочитан, не сохраняем: иначе затрём его пустой папкой
        self.digest = EMPTY
        self.lock = asyncio.Lock()

    def client(self):
        headers = {"Authorization": f"Bearer {sync_store.TOKEN}", "Accept": "application/vnd.github+json"}
        return httpx.AsyncClient(headers=headers, timeout=30)

    def url(self):
        return f"{sync_store.API}/repos/{sync_store.REPO}/contents/{self.path}"

    async def restore(self, root: str):
        if self.ready or not sync_store.TOKEN:
            return
        async with self.lock:
            if self.ready:
                return
            try:
                os.makedirs(root, exist_ok=True)
                async with self.client() as client:
                    response = await client.get(self.url())
                    if response.status_code != 404:
                        response.raise_for_status()
                        info = response.json()
                        if info.get("encoding") != "base64":  # больше 1 МБ
                            blob = await client.get(
                                f"{sync_store.API}/repos/{sync_store.REPO}/git/blobs/{info['sha']}")
                            blob.raise_for_status()
                            info = blob.json()
                        archive = base64.b64decode(info["content"])
                        await asyncio.to_thread(unpack, archive, root)
                        self.digest = await asyncio.to_thread(archive_digest, archive)
                self.ready = True
            except (httpx.HTTPError, OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
                print(f"[sandbox] файлы не восстановлены: {exc.__class__.__name__}", flush=True)

    async def save(self, root: str):
        if not self.ready or not sync_store.TOKEN:
            return
        async with self.lock:
            try:
                data, digest = await asyncio.to_thread(pack, root)
                if digest == self.digest:
                    return
                if len(data) > MAX_ZIP:
                    print("[sandbox] архив больше 8 МБ, не сохранён", flush=True)
                    return
                async with self.client() as client:
                    for _ in range(2):
                        old = await client.get(self.url())
                        body = {"message": "sandbox", "content": base64.b64encode(data).decode()}
                        if old.status_code != 404:
                            old.raise_for_status()
                            body["sha"] = old.json()["sha"]
                        response = await client.put(self.url(), json=body)
                        if response.status_code not in (409, 422):
                            break
                    response.raise_for_status()
                self.digest = digest
            except (httpx.HTTPError, OSError, ValueError, KeyError) as exc:
                print(f"[sandbox] файлы не сохранены: {exc.__class__.__name__}", flush=True)


store = Store()
USER_STORES = {}


def for_user(uid: str) -> Store:
    return USER_STORES.setdefault(uid, Store(f"users/{uid}/sandbox.zip"))

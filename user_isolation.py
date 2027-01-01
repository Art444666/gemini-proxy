"""Изоляция песочницы обычных пользователей: видны только системные программы и своя папка."""
import contextlib
import ctypes
import os
import resource
import struct
import sys

# Landlock: права на файлы (ABI 3, включая truncate)
EXECUTE, WRITE_FILE, READ_FILE, READ_DIR, TRUNCATE = 1, 2, 4, 8, 1 << 14
ALL = (1 << 15) - 1
READ_ONLY = EXECUTE | READ_FILE | READ_DIR
FILE_ONLY = EXECUTE | WRITE_FILE | READ_FILE | TRUNCATE
MAX_FILE = 100 * 1024 * 1024
libc = ctypes.CDLL(None, use_errno=True)


def abi() -> int:
    try:
        # syscall 444 = landlock_create_ruleset
        # passing NULL, 0, 1 gets the ABI version
        return libc.syscall(444, None, ctypes.c_size_t(0), 1)
    except (OSError, AttributeError):
        return -1


ABI = abi()


def available() -> bool:
    return ABI >= 3  # без запрета truncate чужие файлы можно было бы обнулить


def _allow(ruleset: int, path: str, rights: int):
    try:
        fd = os.open(path, os.O_PATH)
    except OSError:
        return
    try:
        if not os.path.isdir(path):
            rights &= FILE_ONLY
        # struct landlock_path_beneath_attr { __u64 allowed_access; __s32 parent_fd; }
        rule = ctypes.create_string_buffer(struct.pack("=Qi", rights, fd))
        if libc.syscall(445, ruleset, 1, rule, 0):  # landlock_add_rule
            raise OSError(ctypes.get_errno(), "landlock_add_rule")
    finally:
        os.close(fd)


def _ruleset(root: str) -> int:
    # с ABI 6 песочница ещё и не может слать сигналы процессу сервера
    attr = struct.pack("=QQQ", ALL, 0, 3) if ABI >= 6 else struct.pack("=Q", ALL)
    buffer = ctypes.create_string_buffer(attr, len(attr))
    ruleset = libc.syscall(444, buffer, ctypes.c_size_t(len(attr)), 0)
    if ruleset < 0:
        raise OSError(ctypes.get_errno(), "landlock_create_ruleset")
    etc = [f"/etc/{n}" for n in os.listdir("/etc") if n != "secrets"]  # там секретные файлы Render
    for path in ("/usr", "/bin", "/sbin", "/lib", "/lib64", sys.prefix, sys.base_prefix, *etc):
        if not os.path.islink(path) or not path.startswith("/etc/"):  # ссылка из /etc увела бы наружу
            _allow(ruleset, path, READ_ONLY)
    for path in ("/dev/null", "/dev/zero", "/dev/urandom"):
        _allow(ruleset, path, READ_FILE | WRITE_FILE | TRUNCATE)
    _allow(ruleset, root, ALL)
    return ruleset


@contextlib.contextmanager
def isolate(root: str, guest: bool, default, timeout: int):
    """preexec_fn для subprocess. Если изолировать пользователя нельзя — исключение, команда не запустится."""
    if not guest:
        yield default
        return
    if not available():
        raise OSError("landlock unavailable")
    ruleset = _ruleset(root)

    def apply():
        resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_FILE, MAX_FILE))
        resource.setrlimit(resource.RLIMIT_CPU, (timeout, timeout))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        if libc.prctl(38, 1, 0, 0, 0) or libc.syscall(446, ruleset, 0):  # NO_NEW_PRIVS, restrict_self
            raise OSError("landlock")

    try:
        yield apply
    finally:
        os.close(ruleset)
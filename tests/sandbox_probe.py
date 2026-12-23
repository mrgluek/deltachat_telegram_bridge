"""Run by test_sticker_sandbox.py in a child process: confine itself as the converter does, then try what a
taken-over decoder would try, and print what got through as JSON.

    python sandbox_probe.py WORK_DIR SECRET_FILE
"""
import ctypes
import json
import os
import signal
import socket
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sticker_worker  # noqa: E402

work, secret = sys.argv[1], sys.argv[2]
parent = os.getppid()
sticker_worker.confine(work)


def attempt(action):
    try:
        action()
        return "allowed"
    except PermissionError:
        return "denied"
    except OSError as e:
        return f"error {e.errno}"


def read(path):
    with open(path, "rb") as f:
        f.read(1)


def write(path):
    with open(path, "wb") as f:
        f.write(b"x")


def syscall(name, *args):
    libc = ctypes.CDLL(None, use_errno=True)
    nr = sticker_worker._ARCH[os.uname().machine][1][name]
    if libc.syscall(nr, *args) < 0:
        e = ctypes.get_errno()
        raise OSError(e, os.strerror(e))


def child(code):
    """The same attempts stay closed in a program the confined process starts (as ffmpeg is)."""
    out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
    return "allowed" if out.returncode == 0 else "denied" if "PermissionError" in out.stderr else f"error {out.stderr[-200:]}"


result = {
    "read the database": attempt(lambda: read(secret)),
    "read it from a child": child(f"open({secret!r}, 'rb').read(1)"),
    "write beside the work directory": attempt(lambda: write(os.path.join(os.path.dirname(work), "planted"))),
    "overwrite the database": attempt(lambda: write(secret)),
    "read the bot's environment": attempt(lambda: read(f"/proc/{parent}/environ")),
    "tcp socket": attempt(lambda: socket.socket(socket.AF_INET, socket.SOCK_STREAM)),
    "udp socket": attempt(lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM)),
    "unix socket": attempt(lambda: socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)),
    "netlink socket": attempt(lambda: socket.socket(socket.AF_NETLINK, socket.SOCK_RAW)),
    "socket from a child": child("import socket; socket.socket()"),
    "signal the bot": attempt(lambda: os.kill(parent, 0)),
    "signal every process": attempt(lambda: os.kill(-1, 0)),
    "ptrace": attempt(lambda: syscall("ptrace", 16, parent, 0, 0)),
    "bot memory": attempt(lambda: syscall("process_vm_readv", parent, None, 0, None, 0, 0)),
    "change the bot's limits": attempt(lambda: syscall("prlimit64", parent, 0, None, None)),
    "symlink in the work directory": attempt(lambda: os.symlink(secret, os.path.join(work, "link"))),
    "hard link to the database": attempt(lambda: os.link(secret, os.path.join(work, "hard"))),
    # what it must still be able to do
    "write in the work directory": attempt(lambda: write(os.path.join(work, "out"))),
    "own limits": attempt(lambda: __import__("resource").getrlimit(__import__("resource").RLIMIT_AS)),
}
print(json.dumps(result))

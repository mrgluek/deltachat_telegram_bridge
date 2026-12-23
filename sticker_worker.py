"""Turns ONE Telegram sticker into an animated WebP. Runs as its own process, never inside the bot:

    python -I sticker_worker.py KIND INPUT OUTPUT MAX_BYTES

KIND is `tgs` (gzipped Lottie, rendered with rlottie), `webm` (VP9 video sticker with alpha, decoded with the
ffmpeg binary of imageio-ffmpeg) or `webp` (re-encode an animated WebP of our own to at most MAX_BYTES,
for a pack that is over its size limit). sticker_anim.py starts it, with a wall-clock timeout and an almost
empty environment.

The input is untrusted and the decoders are large C and C++ libraries, so a flaw in one of them is assumed:
before anything is read or a decoder is loaded, this process
  - limits its memory, CPU time and output size;
  - (Linux) confines itself with Landlock: it may read and execute the Python installation and the system
    libraries, read and write the directory of OUTPUT, and nothing else (no database, no session file, no
    /proc of the bot), with no TCP and, on kernels that can, no signals out of the sandbox;
  - (Linux) installs a seccomp filter: no sockets of any kind, no io_uring, no ptrace or process memory,
    no signals to other processes, no changing their limits, priority or scheduling, no truncate or chmod,
    no leaving its process group.
On Linux it refuses to convert if it cannot (EXIT_NO_SANDBOX); other systems are for development only and
run unconfined. It also inflates a .tgs only up to MAX_JSON_BYTES, hands rlottie the JSON it has checked
(re-serialised) and refuses a Lottie that points at image files.

Exit status: 0 written; EXIT_UNFIT no rung of the ladder gets under MAX_BYTES and EXIT_BAD a bad file (both
are remembered for a day); EXIT_IO a problem of the machine (disk full ...); EXIT_NO_SANDBOX.

Only the standard library, Pillow, rlottie-python and imageio-ffmpeg are imported (`-I` keeps the bot's
own directory off sys.path).
"""
import ctypes
import gzip
import io
import json
import math
import os
import platform
import struct
import subprocess
import sys

EXIT_UNFIT = 3
EXIT_BAD = 4
EXIT_IO = 5
EXIT_NO_SANDBOX = 6

MAX_INPUT_BYTES = 1024 * 1024        # a sticker file (Telegram allows 64 KB .tgs, 256 KB .webm)
MAX_JSON_BYTES = 4 * 1024 * 1024     # a .tgs inflated (the largest of 322 real Telegram animations is 0.8 MB)
MAX_SECONDS = 6.0                    # Telegram stickers are at most 3 s; a longer one is cut (video) or refused (Lottie, 10 s)
MAX_LOTTIE_SECONDS = 10.0
MEMORY_LIMIT = 512 * 1024 * 1024     # address space of this process and of its ffmpeg: two of them must fit a small server
CPU_LIMIT = 18                       # seconds of CPU time
NICE = 10                            # the bot and the core go first

# The quality ladder: (longest side px, frames per second, quality, alpha quality). The first rung that fits wins.
# The alpha plane is what weighs: lossless alpha (the default) is ~40 % of a sticker and halves the speed.
RUNGS = (
    (384, 24, 75, 60),
    (384, 20, 70, 50),
    (320, 20, 70, 50),
    (320, 15, 65, 40),
    (256, 15, 65, 40),
    (256, 12, 50, 30),
    (192, 10, 40, 30),
)
_QUALITY_WEIGHT = {75: 1.1, 70: 1.0, 65: 0.92, 50: 0.82, 40: 0.75}
# the same, for an animation that is already a WebP of ours and must get smaller (a pack over its limit)
SHRINK_RUNGS = (
    (384, 20, 70, 50),
    (320, 20, 65, 40),
    (320, 15, 60, 40),
    (256, 15, 60, 40),
    (256, 12, 50, 30),
    (224, 10, 45, 30),
    (192, 10, 40, 30),
    (160, 8, 40, 20),
)


class Unfit(Exception):
    pass


def limit_resources() -> None:
    try:
        import resource
    except ImportError:
        return
    for what, value in (("RLIMIT_AS", MEMORY_LIMIT), ("RLIMIT_CPU", CPU_LIMIT), ("RLIMIT_FSIZE", 64 * 1024 * 1024), ("RLIMIT_CORE", 0)):
        try:
            resource.setrlimit(getattr(resource, what), (value, value))
        except (AttributeError, ValueError, OSError):
            pass       # macOS refuses RLIMIT_AS; the timeout of the parent still applies
    try:
        os.nice(NICE)
    except (AttributeError, OSError):
        pass


# ---- confinement (Linux) ------------------------------------------------------------------------------
class SandboxError(Exception):
    pass


_PR_SET_NO_NEW_PRIVS, _PR_SET_SECCOMP, _SECCOMP_MODE_FILTER = 38, 22, 2
# Landlock: the same syscall numbers on every architecture
_SYS_CREATE_RULESET, _SYS_ADD_RULE, _SYS_RESTRICT_SELF = 444, 445, 446
_FS_EXECUTE, _FS_WRITE_FILE, _FS_READ_FILE, _FS_READ_DIR = 1 << 0, 1 << 1, 1 << 2, 1 << 3
_FS_REMOVE_FILE, _FS_MAKE_REG, _FS_TRUNCATE, _FS_IOCTL_DEV = 1 << 5, 1 << 8, 1 << 14, 1 << 15
_FS_OF_A_FILE = _FS_EXECUTE | _FS_WRITE_FILE | _FS_READ_FILE | _FS_TRUNCATE | _FS_IOCTL_DEV   # valid on a non-directory
_NET_TCP = 0b11                      # bind and connect (ABI 4)
_SCOPE_ALL = 0b11                    # abstract unix sockets and signals (ABI 6)

# seccomp: (audit architecture, syscall numbers)
_ARCH = {
    "x86_64": (0xC000003E, {"socket": 41, "connect": 42, "socketpair": 53, "kill": 62, "ptrace": 101, "rt_sigqueueinfo": 129,
                            "tkill": 200, "tgkill": 234, "rt_tgsigqueueinfo": 297, "prlimit64": 302, "process_vm_readv": 310,
                            "process_vm_writev": 311, "pidfd_send_signal": 424, "io_uring_setup": 425, "pidfd_open": 434,
                            "pidfd_getfd": 438, "truncate": 76, "chmod": 90, "fchmod": 91, "fchmodat": 268, "fchmodat2": 452,
                            "setpriority": 141, "sched_setscheduler": 144, "sched_setparam": 142, "sched_setattr": 314,
                            "sched_setaffinity": 203, "ioprio_set": 251, "setsid": 112, "setpgid": 109}),
    "aarch64": (0xC00000B7, {"ptrace": 117, "kill": 129, "tkill": 130, "tgkill": 131, "rt_sigqueueinfo": 138, "socket": 198,
                             "socketpair": 199, "connect": 203, "rt_tgsigqueueinfo": 240, "prlimit64": 261, "process_vm_readv": 270,
                             "process_vm_writev": 271, "pidfd_send_signal": 424, "io_uring_setup": 425, "pidfd_open": 434,
                             "pidfd_getfd": 438, "truncate": 45, "fchmod": 52, "fchmodat": 53, "fchmodat2": 452,
                             "setpriority": 140, "sched_setscheduler": 119, "sched_setparam": 118, "sched_setattr": 274,
                             "sched_setaffinity": 122, "ioprio_set": 30, "setsid": 157, "setpgid": 154}),
}
_DENIED = ("socket", "socketpair", "connect", "io_uring_setup", "ptrace", "process_vm_readv", "process_vm_writev", "kill",
           "tkill", "rt_sigqueueinfo", "rt_tgsigqueueinfo", "pidfd_open", "pidfd_getfd", "pidfd_send_signal",
           # Landlock does not cover these: truncate() by path before kernel 6.2, changing modes on any
           "truncate", "chmod", "fchmod", "fchmodat", "fchmodat2",
           # it shares the bot's user: it must not slow the bot down (priority, scheduler, CPU set, I/O class), nor
           # leave its process group, which the parent kills when the conversion is over
           "setpriority", "sched_setscheduler", "sched_setparam", "sched_setattr", "sched_setaffinity", "ioprio_set",
           "setsid", "setpgid")


def _libc():
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    return libc


def _check(result: int, what: str) -> int:
    if result < 0:
        raise SandboxError(f"{what}: errno {ctypes.get_errno()}")
    return result


def readable_paths() -> list:
    """What the converter may read and execute: the Python installation and the system libraries."""
    paths = {sys.prefix, sys.base_prefix, sys.exec_prefix, "/usr", "/lib", "/lib64", "/etc/ld.so.cache"}
    paths.update(p for p in sys.path if p and os.path.isdir(p))
    return sorted(os.path.realpath(p) for p in paths if os.path.exists(p))


def _landlock(libc, work_dir: str) -> None:
    abi = _check(libc.syscall(_SYS_CREATE_RULESET, None, ctypes.c_size_t(0), ctypes.c_uint32(1)), "Landlock is not available")
    handled_fs = (1 << (13 if abi < 2 else 14 if abi < 3 else 15 if abi < 5 else 16)) - 1
    attr = struct.pack("QQQ", handled_fs, _NET_TCP if abi >= 4 else 0, _SCOPE_ALL if abi >= 6 else 0)
    attr = attr[:8 if abi < 4 else 16 if abi < 6 else 24]
    ruleset = _check(libc.syscall(_SYS_CREATE_RULESET, attr, ctypes.c_size_t(len(attr)), ctypes.c_uint32(0)), "landlock_create_ruleset")

    def allow(path: str, access: int) -> None:
        fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
        try:
            access &= handled_fs if os.path.isdir(path) else handled_fs & _FS_OF_A_FILE
            rule = struct.pack("=Qi", access, fd)           # struct landlock_path_beneath_attr is packed
            _check(libc.syscall(_SYS_ADD_RULE, ctypes.c_int(ruleset), ctypes.c_int(1), rule, ctypes.c_uint32(0)), "landlock_add_rule")
        finally:
            os.close(fd)

    try:
        for path in readable_paths():
            allow(path, _FS_EXECUTE | _FS_READ_FILE | _FS_READ_DIR)
        allow("/dev/null", _FS_READ_FILE | _FS_WRITE_FILE | _FS_TRUNCATE)
        allow("/dev/urandom", _FS_READ_FILE)
        # no symlinks, sockets, fifos or devices: nothing the bot could be made to follow out of the work directory
        allow(work_dir, _FS_READ_FILE | _FS_WRITE_FILE | _FS_READ_DIR | _FS_REMOVE_FILE | _FS_MAKE_REG | _FS_TRUNCATE)
        _check(libc.syscall(_SYS_RESTRICT_SELF, ctypes.c_int(ruleset), ctypes.c_uint32(0)), "landlock_restrict_self")
    finally:
        os.close(ruleset)


def seccomp_program(machine: str, own_pid: int) -> list:
    """The BPF instructions (code, jt, jf, k) of the filter."""
    if machine not in _ARCH:
        raise SandboxError(f"no syscall table for {machine}")
    arch, nr = _ARCH[machine]
    load, jeq, jge, ret = 0x20, 0x15, 0x35, 0x06
    allow, deny, kill = 0x7FFF0000, 0x00050000 | 1, 0x80000000      # ALLOW, ERRNO(EPERM), KILL_PROCESS
    prog = [(load, 0, 0, 4), (jeq, 1, 0, arch), (ret, 0, 0, kill),   # another ABI has other numbers
            (load, 0, 0, 0)]
    if machine == "x86_64":
        prog += [(jge, 0, 1, 0x40000000), (ret, 0, 0, kill)]        # x32
    for name in _DENIED:
        if name in nr:          # aarch64 has no chmod, only fchmodat
            prog += [(jeq, 0, 1, nr[name]), (ret, 0, 0, deny)]
    # tgkill only at itself (abort), prlimit64 only on itself (pid 0); args[0] is at offset 16
    for name, ok in (("tgkill", own_pid), ("prlimit64", 0)):
        prog += [(jeq, 0, 4, nr[name]), (load, 0, 0, 16), (jeq, 1, 0, ok), (ret, 0, 0, deny), (ret, 0, 0, allow)]
    prog.append((ret, 0, 0, allow))
    return prog


def _seccomp(libc) -> None:
    prog = seccomp_program(platform.machine(), os.getpid())
    filters = ctypes.create_string_buffer(b"".join(struct.pack("HBBI", *i) for i in prog))

    class Program(ctypes.Structure):
        _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]

    fprog = Program(len(prog), ctypes.cast(filters, ctypes.c_void_p))
    _check(libc.prctl(_PR_SET_SECCOMP, _SECCOMP_MODE_FILTER, ctypes.byref(fprog), 0, 0), "seccomp")


def confine(work_dir: str) -> None:
    """Lock this process (and what it starts) in, or SandboxError. Call while there is only one thread."""
    if not sys.platform.startswith("linux"):
        return                      # development machines only; the bot runs on Linux
    try:
        libc = _libc()
        _check(libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0), "no_new_privs")
        _landlock(libc, os.path.realpath(work_dir))
        _seccomp(libc)
    except (OSError, AttributeError) as e:
        raise SandboxError(f"{type(e).__name__}: {e}") from e


def cost(rung) -> float:
    """Predicted file size of a rung relative to another: it grows about linearly with side and frame rate."""
    side, fps, q, _aq = rung
    return side * fps * _QUALITY_WEIGHT.get(q, 1.0)


def fit_ladder(encode, max_bytes: int, rungs=RUNGS) -> bytes:
    """encode(rung) -> bytes. Returns the first result within max_bytes, skipping the rungs that the size of the
    last attempt says are still too big, so a heavy sticker costs two or three encodes, not seven."""
    i = 0
    while True:
        blob = encode(rungs[i])
        if len(blob) <= max_bytes:
            return blob
        if i == len(rungs) - 1:
            raise Unfit()
        target = cost(rungs[i]) * (max_bytes / len(blob)) * 0.97
        i = next((j for j in range(i + 1, len(rungs)) if cost(rungs[j]) <= target), len(rungs) - 1)


def encode_webp(frames, duration_ms, quality: int, alpha_quality: int) -> bytes:
    out = io.BytesIO()
    if len(frames) == 1:
        frames[0].save(out, "WEBP", quality=quality, alpha_quality=alpha_quality, method=2)
    else:
        # kmin/kmax: Pillow's lossy default makes every 3rd-5th frame a key frame, which wastes most of the file
        frames[0].save(out, "WEBP", save_all=True, append_images=frames[1:], duration=duration_ms, loop=0,
                       quality=quality, alpha_quality=alpha_quality, method=2, kmin=50, kmax=99, background=(0, 0, 0, 0))
    return out.getvalue()


def _durations(count: int, seconds: float) -> list:
    """Whole milliseconds per frame that add up to the length of the animation."""
    total = max(count * 10, int(round(seconds * 1000)))
    return [(i + 1) * total // count - i * total // count for i in range(count)]


def load_lottie(data: bytes) -> tuple:
    """(JSON text, seconds) of a .tgs, or ValueError. Only a self-contained vector animation passes."""
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as f:
        raw = f.read(MAX_JSON_BYTES + 1)
    if len(raw) > MAX_JSON_BYTES:
        raise ValueError("inflates to too much")
    text = raw.decode("utf-8")
    anim = json.loads(text)
    if not isinstance(anim, dict):
        raise ValueError("not a Lottie animation")
    nums = [anim.get(k) for k in ("w", "h", "fr", "ip", "op")]
    if not all(isinstance(n, (int, float)) and not isinstance(n, bool) and math.isfinite(n) for n in nums):
        raise ValueError("no size or timing")
    w, h, fr, ip, op = nums
    if not (0 < w <= 4096 and 0 < h <= 4096 and 0 < fr <= 120 and 0 < op - ip <= fr * MAX_LOTTIE_SECONDS):
        raise ValueError("size or timing out of range")
    assets = anim.get("assets") or []
    # an image asset makes rlottie open a file named by the sticker ("u" + "p"): refuse, Telegram stickers have none
    if not isinstance(assets, list) or any(not isinstance(a, dict) or "p" in a or "u" in a for a in assets):
        raise ValueError("assets with image files")
    # rlottie gets what was checked, not the file: with a repeated key Python keeps the last value and rlottie reads both
    return json.dumps(anim), (op - ip) / fr


def convert_tgs(data: bytes, max_bytes: int) -> bytes:
    from PIL import Image
    from rlottie_python import LottieAnimation
    text, seconds = load_lottie(data)
    with LottieAnimation.from_data(text) as anim:
        total = anim.lottie_animation_get_totalframe()
        width, height = anim.lottie_animation_get_size()
        if total < 1 or width < 1 or height < 1:
            raise ValueError("rlottie cannot read it")

        def encode(rung):
            side, fps, q, aq = rung
            scale = side / max(width, height)
            w, h = max(1, round(width * scale)), max(1, round(height * scale))
            count = max(1, min(total, int(round(seconds * fps))))
            frames = []
            for i in range(count):
                buf = anim.lottie_animation_render(frame_num=i * total // count, width=w, height=h)
                # rlottie paints premultiplied ARGB: "BGRa" gives straight alpha (else soft edges turn dark)
                frames.append(Image.frombytes("RGBA", (w, h), buf, "raw", "BGRa"))
            return encode_webp(frames, _durations(count, seconds), q, aq)

        return fit_ladder(encode, max_bytes)


# ---- video stickers ---------------------------------------------------------------------------------
def ffmpeg_command(exe: str, src: str, side: int, fps: int) -> list:
    """Decode a VP9 video sticker to a stream of RGBA PAM images. Only the Matroska reader and the libvpx VP9
    decoder may run (libvpx is what keeps the alpha plane; ffmpeg's own vp9 decoder drops it)."""
    return [exe, "-nostdin", "-hide_banner", "-loglevel", "error",
            "-protocol_whitelist", "file,pipe", "-format_whitelist", "matroska,webm", "-codec_whitelist", "libvpx-vp9",
            "-max_pixels", str(2048 * 2048), "-threads", "1", "-f", "matroska", "-c:v", "libvpx-vp9", "-i", src,
            "-an", "-sn", "-dn", "-t", str(MAX_SECONDS), "-filter_threads", "1",
            "-vf", f"fps={fps},scale={side}:{side}:force_original_aspect_ratio=decrease:flags=lanczos,format=rgba",
            "-frames:v", str(int(MAX_SECONDS * fps)), "-c:v", "pam", "-threads", "1", "-f", "image2pipe", "pipe:1"]


def read_pam(stream, max_frames: int) -> list:
    """The frames of a PAM stream as RGBA images."""
    from PIL import Image
    frames = []
    while len(frames) < max_frames:
        head = {}
        line = stream.readline(32)
        if not line:
            break
        if line != b"P7\n":
            raise ValueError("not a PAM stream")
        for _ in range(16):
            line = stream.readline(64)
            if line == b"ENDHDR\n":
                break
            key, _, value = line.strip().partition(b" ")
            head[key] = value
        w, h, depth = int(head[b"WIDTH"]), int(head[b"HEIGHT"]), int(head[b"DEPTH"])
        if depth != 4 or not (0 < w <= 512 and 0 < h <= 512):
            raise ValueError("unexpected frame")
        raw = stream.read(w * h * 4)
        if len(raw) != w * h * 4:
            raise ValueError("short frame")
        frames.append(Image.frombytes("RGBA", (w, h), raw))
    return frames


def _resample(frames: list, fps: int, side: int, out_fps: int) -> tuple:
    """(frames, seconds) at a lower rate and size, from the frames decoded once at the top rung."""
    from PIL import Image
    seconds = len(frames) / fps
    count = max(1, min(len(frames), int(round(seconds * out_fps))))
    picked = [frames[i * len(frames) // count] for i in range(count)]
    if max(picked[0].size) > side:
        scale = side / max(picked[0].size)
        size = tuple(max(1, round(v * scale)) for v in picked[0].size)
        picked = [f.resize(size, Image.Resampling.LANCZOS) for f in picked]
    return picked, seconds


def convert_webm(src: str, max_bytes: int) -> bytes:
    import imageio_ffmpeg
    top_side, top_fps = RUNGS[0][0], RUNGS[0][1]
    # no kill: the sandbox does not allow signals. -frames:v bounds ffmpeg, a closed pipe ends it, and the
    # parent's timeout kills the whole process group
    with subprocess.Popen(ffmpeg_command(imageio_ffmpeg.get_ffmpeg_exe(), src, top_side, top_fps),
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL) as proc:
        frames = read_pam(proc.stdout, int(MAX_SECONDS * top_fps))
        proc.stdout.close()
    if not frames:
        raise ValueError("no frames")

    def encode(rung):
        side, fps, q, aq = rung
        picked, seconds = _resample(frames, top_fps, side, fps)
        return encode_webp(picked, _durations(len(picked), seconds), q, aq)

    return fit_ladder(encode, max_bytes)


def shrink_webp(src: str, max_bytes: int) -> bytes:
    """One of our own animated WebPs again, lower in size, frame rate and quality until it has max_bytes. If
    even the last rung is larger, that smallest result (the pack then drops fewer stickers), else Unfit."""
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = 2048 * 2048
    frames, ends, ms = [], [], 0
    with Image.open(src) as im:
        for i in range(min(getattr(im, "n_frames", 1), 256)):
            im.seek(i)
            im.load()
            ms += im.info.get("duration", 0) or 100
            frames.append(im.convert("RGBA"))
            ends.append(ms)
    seconds, side = ms / 1000, max(frames[0].size)
    best = [None]

    def encode(rung):
        rung_side, fps, q, aq = rung
        count = max(1, min(len(frames), int(round(seconds * fps))))
        picked, i = [], 0
        for n in range(count):             # by time, not by frame number: a WebP holds a pause as one long frame
            while i < len(frames) - 1 and ends[i] <= n * ms / count:
                i += 1
            picked.append(frames[i])
        if side > rung_side:
            size = tuple(max(1, round(v * rung_side / side)) for v in frames[0].size)
            picked = [f.resize(size, Image.Resampling.LANCZOS) for f in picked]
        blob = encode_webp(picked, _durations(count, seconds), q, aq)
        if best[0] is None or len(blob) < len(best[0]):
            best[0] = blob
        return blob

    try:
        return fit_ladder(encode, max_bytes, SHRINK_RUNGS)
    except Unfit:
        if len(best[0]) < os.path.getsize(src):
            return best[0]
        raise


def convert(kind: str, src: str, max_bytes: int) -> bytes:
    if os.path.getsize(src) > MAX_INPUT_BYTES:
        raise ValueError("input too large")
    if kind == "tgs":
        with open(src, "rb") as f:
            return convert_tgs(f.read(MAX_INPUT_BYTES), max_bytes)
    if kind == "webm":
        return convert_webm(src, max_bytes)
    if kind == "webp":
        return shrink_webp(src, max_bytes)
    raise ValueError("unknown kind")


def main(argv: list) -> int:
    limit_resources()
    try:
        kind, src, dst, max_bytes = argv[0], argv[1], argv[2], int(argv[3])
        confine(os.path.dirname(os.path.abspath(dst)))
        blob = convert(kind, src, max_bytes)
        with open(dst, "wb") as f:
            f.write(blob)
    except Unfit:
        return EXIT_UNFIT
    except SandboxError as e:
        print(f"cannot confine the converter: {e}", file=sys.stderr)
        return EXIT_NO_SANDBOX
    except OSError as e:
        print(f"{type(e).__name__}: {str(e)[:200]}", file=sys.stderr)
        # a picture Pillow cannot read is an OSError without errno: that is the file's fault, not the machine's
        return EXIT_IO if e.errno else EXIT_BAD
    except BaseException as e:      # MemoryError, RecursionError, a broken file: all the same to the caller
        print(f"{type(e).__name__}: {str(e)[:200]}", file=sys.stderr)
        return EXIT_BAD
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

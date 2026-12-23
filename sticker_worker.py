"""Turns ONE Telegram sticker into an animated WebP. Runs as its own process, never inside the bot:

    python -I sticker_worker.py KIND INPUT OUTPUT MAX_BYTES

KIND is `tgs` (gzipped Lottie, rendered with rlottie), `webm` (VP9 video sticker with alpha, decoded with the
ffmpeg binary of imageio-ffmpeg) or `webp` (re-encode an animated WebP of our own to at most MAX_BYTES,
for a pack that is over its size limit). The input is untrusted: the process limits its own memory, CPU time and
output size before it reads anything, inflates a .tgs only up to MAX_JSON_BYTES and refuses a Lottie that
points at image files. sticker_anim.py starts it, with a wall-clock timeout and an almost empty environment.

Exit status: 0 written, EXIT_UNFIT no rung of the ladder gets under MAX_BYTES, EXIT_BAD anything else.

Only the standard library, Pillow, rlottie-python and imageio-ffmpeg are imported (`-I` keeps the bot's
own directory off sys.path).
"""
import gzip
import io
import json
import math
import os
import subprocess
import sys

EXIT_UNFIT = 3
EXIT_BAD = 4

MAX_INPUT_BYTES = 1024 * 1024        # a sticker file (Telegram allows 64 KB .tgs, 256 KB .webm)
MAX_JSON_BYTES = 4 * 1024 * 1024     # a .tgs inflated (the largest of 322 real Telegram animations is 0.8 MB)
MAX_SECONDS = 6.0                    # Telegram stickers are at most 3 s; a longer one is cut (video) or refused (Lottie, 10 s)
MAX_LOTTIE_SECONDS = 10.0
MEMORY_LIMIT = 1536 * 1024 * 1024    # address space of this process and of its ffmpeg
CPU_LIMIT = 40                       # seconds of CPU time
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
    return text, (op - ip) / fr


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
    with subprocess.Popen(ffmpeg_command(imageio_ffmpeg.get_ffmpeg_exe(), src, top_side, top_fps),
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL) as proc:
        try:
            frames = read_pam(proc.stdout, int(MAX_SECONDS * top_fps))
        finally:
            proc.kill()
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
        blob = convert(kind, src, max_bytes)
        with open(dst, "wb") as f:
            f.write(blob)
    except Unfit:
        return EXIT_UNFIT
    except BaseException as e:      # MemoryError, RecursionError, a broken file: all the same to the caller
        print(f"{type(e).__name__}: {str(e)[:200]}", file=sys.stderr)
        return EXIT_BAD
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

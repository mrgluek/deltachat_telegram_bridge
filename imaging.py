"""Pillow work on untrusted images: one pixel limit for the whole process, a size check before any
decoding or conversion, and plain synchronous helpers that callers run with asyncio.to_thread
(decoding, resizing and encoding must not run on the asyncio event loop).

Pure leaf module (Pillow only).
"""
import os
import tempfile

from PIL import Image

# Set once at import, not inside whichever function happens to run first. Pillow's default allows
# about 178 megapixels, which is far too much to decode and convert in a 2 GB container.
MAX_IMAGE_PIXELS = 25_000_000
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS


class ImageTooLarge(ValueError):
    """The image has more pixels than MAX_IMAGE_PIXELS (checked from the header, before decoding)."""


def check_pixels(img) -> None:
    w, h = img.size
    if w * h > MAX_IMAGE_PIXELS:
        raise ImageTooLarge(f"image is {w}x{h} ({w * h / 1e6:.0f} MP), limit is {MAX_IMAGE_PIXELS / 1e6:.0f} MP")


def convert_image_sync(source, output_path: str, max_dim: int, fmt: str, quality: int) -> None:
    """Open `source` (a path or a file object), shrink it to max_dim and save it as fmt."""
    try:
        img_cm = Image.open(source)
    except Image.DecompressionBombError as e:
        # Pillow itself refuses above twice MAX_IMAGE_PIXELS, inside Image.open
        raise ImageTooLarge(str(e)) from e
    with img_cm as img:
        check_pixels(img)   # before convert(): RGBA of a huge image needs gigabytes
        if img.mode in ("RGBA", "P"):
            img = img.convert("RGB")
        w, h = img.size
        if max(w, h) > max_dim:
            scale = max_dim / max(w, h)
            img = img.resize((int(w * scale), int(h * scale)), Image.Resampling.LANCZOS)
        if fmt.upper() == "WEBP":
            img.save(output_path, format="WEBP", quality=quality, method=3)
        elif fmt.upper() == "PNG":
            img.save(output_path, format="PNG", optimize=True)
        else:
            img.save(output_path, format="JPEG", quality=quality, optimize=True)


def sticker_to_webp_sync(file_path: str):
    """Convert a sticker picture to a WEBP whose longer side is exactly 512 px (what Telegram asks of a static
    sticker), the other in proportion; returns the temp file path.
    Raises ImageTooLarge for an oversized image, other errors as Pillow raises them."""
    tmp_fd, out_path = tempfile.mkstemp(suffix=".webp")
    os.close(tmp_fd)
    try:
        try:
            img_cm = Image.open(file_path)
        except Image.DecompressionBombError as e:
            raise ImageTooLarge(str(e)) from e
        with img_cm as img:
            check_pixels(img)
            img = img.convert("RGBA")  # keep transparency
            scale = 512 / max(img.size)
            if scale != 1:
                img = img.resize(tuple(max(1, round(v * scale)) for v in img.size), Image.Resampling.LANCZOS)
            img.save(out_path, format="WEBP")
        return out_path
    except Exception:
        try:
            os.unlink(out_path)
        except OSError:
            pass
        raise

"""Image preparation for the vision model (Pillow): decode safely, fix orientation, flatten
transparency, downscale to at most ``MAX_IMAGE_SIDE`` px and re-encode as JPEG small enough
that three images fit one request. CPU-bound: call through ``asyncio.to_thread``."""

import io
import warnings

from PIL import Image, ImageOps

from app.documents.errors import DocumentError

MAX_IMAGE_SIDE = 2000
# Groq caps a base64 request at 4 MB; three images plus the prompt must fit.
MAX_IMAGE_BASE64_BYTES = 1_250_000
# Refuse decompression bombs well below Pillow's default warning threshold.
MAX_IMAGE_PIXELS = 40_000_000
_QUALITIES = (85, 75, 65, 50)
_SIDES = (MAX_IMAGE_SIDE, 1600, 1280, 1024)


def base64_size(raw_size: int) -> int:
    return 4 * ((raw_size + 2) // 3)


def prepare_image(data: bytes) -> bytes:
    """JPEG bytes ready for the vision model, or ``DocumentError("unreadable_image")``."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as probe:
                width, height = probe.size
                if width * height > MAX_IMAGE_PIXELS or min(width, height) < 1:
                    raise DocumentError("image_too_large", "That image is too large to read.")
            with Image.open(io.BytesIO(data)) as opened:
                opened.load()
                image = ImageOps.exif_transpose(opened) or opened
                image = _to_rgb(image)
    except DocumentError:
        raise
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError, Warning):
        raise DocumentError("unreadable_image", "I couldn't read that image.") from None
    for side in _SIDES:
        scaled = image.copy()
        scaled.thumbnail((side, side), Image.Resampling.LANCZOS)
        for quality in _QUALITIES:
            out = io.BytesIO()
            scaled.save(out, format="JPEG", quality=quality, optimize=True)
            encoded = out.getvalue()
            if base64_size(len(encoded)) <= MAX_IMAGE_BASE64_BYTES:
                return encoded
    raise DocumentError("image_too_large", "That image is too large to read.")


def _to_rgb(image: Image.Image) -> Image.Image:
    if image.mode == "RGB":
        return image
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return image.convert("RGB")

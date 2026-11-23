"""Real image decode/validation with hard limits and canonical re-encoding.

Signature checks alone accept truncated images and decompression bombs. Every
payload is fully decoded with Pillow, constrained BEFORE pixel allocation,
EXIF-oriented, normalized to a supported colour mode and content-hashed.
"""
from __future__ import annotations

import base64
import hashlib
import io
import re
from dataclasses import dataclass

from PIL import Image, ImageOps, UnidentifiedImageError

from .errors import InvalidRequest

_DATA_URL = re.compile(r"^data:(image/(?:png|jpeg|webp));base64,([A-Za-z0-9+/=]+)$")
_EXT = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}
_PIL_FORMAT = {"image/png": "PNG", "image/jpeg": "JPEG", "image/webp": "WEBP"}


@dataclass(frozen=True)
class DecodedImage:
    raw: bytes
    mime: str
    ext: str
    width: int
    height: int
    sha256: str
    source_format: str

    @property
    def pixel_count(self) -> int:
        return self.width * self.height


def parse_data_url(data_url: object) -> tuple[str, bytes]:
    if not isinstance(data_url, str):
        raise InvalidRequest("image data_url must be a string")
    match = _DATA_URL.fullmatch(data_url)
    if not match:
        raise InvalidRequest("unsupported image data URL (png/jpeg/webp only)")
    if len(match.group(2)) % 4:
        raise InvalidRequest("invalid base64 padding")
    try:
        raw = base64.b64decode(match.group(2), validate=True)
    except (ValueError, base64.binascii.Error) as exc:
        raise InvalidRequest("invalid image base64") from exc
    return match.group(1), raw


def decode_image(data_url: object, cfg, *, purpose: str = "image") -> DecodedImage:
    """Fully validate and canonicalize an image data URL. Never trusts MIME alone."""
    declared_mime, raw = parse_data_url(data_url)
    if not raw:
        raise InvalidRequest("empty image payload")
    if len(raw) > cfg.max_image_bytes:
        raise InvalidRequest(f"{purpose} exceeds {cfg.max_image_bytes} byte limit",
                             status=413, details={"bytes": len(raw)})

    previous_limit = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = None  # enforce our own bound before any pixel allocation
    try:
        with Image.open(io.BytesIO(raw)) as opened:
            source_format = opened.format or ""
            expected = _PIL_FORMAT[declared_mime]
            if source_format != expected:
                raise InvalidRequest(
                    f"declared {declared_mime} but image is {source_format or 'unknown'}",
                    details={"declared": declared_mime, "actual": source_format})
            width, height = opened.size
            _check_geometry(width, height, cfg, purpose)
            oriented = ImageOps.exif_transpose(opened)
            oriented.load()  # force full decode: truncated data raises here
            width, height = oriented.size
            _check_geometry(width, height, cfg, purpose)
            normalized = _normalize(oriented, declared_mime)
            out = io.BytesIO()
            save_kwargs: dict = {"format": expected, "optimize": True}
            if declared_mime == "image/jpeg":
                save_kwargs["quality"] = 90
            normalized.save(out, **save_kwargs)
            canonical = out.getvalue()
    except UnidentifiedImageError as exc:
        raise InvalidRequest(f"{purpose} is not a decodable image") from exc
    except (OSError, ValueError, SyntaxError) as exc:
        if isinstance(exc, InvalidRequest):
            raise
        raise InvalidRequest(f"malformed {purpose}: {type(exc).__name__}") from exc
    finally:
        Image.MAX_IMAGE_PIXELS = previous_limit

    if not canonical or len(canonical) > cfg.max_image_bytes:
        raise InvalidRequest(f"normalized {purpose} exceeds byte limit", status=413)
    return DecodedImage(
        raw=canonical, mime=declared_mime, ext=_EXT[declared_mime],
        width=width, height=height,
        sha256=hashlib.sha256(canonical).hexdigest(), source_format=source_format)


def decode_mask(data_url: object, cfg, expected_size: tuple[int, int]) -> DecodedImage:
    """Masks are canonical grayscale PNGs; white = edits permitted."""
    decoded = decode_image(data_url, cfg, purpose="selection mask")
    if (decoded.width, decoded.height) != expected_size:
        raise InvalidRequest(
            "selection mask dimensions do not match the source revision",
            details={"mask": [decoded.width, decoded.height], "source": list(expected_size)})
    with Image.open(io.BytesIO(decoded.raw)) as image:
        luminance = image.convert("L")
        out = io.BytesIO()
        luminance.save(out, format="PNG", optimize=True)
        canonical = out.getvalue()
    return DecodedImage(
        raw=canonical, mime="image/png", ext=".png",
        width=decoded.width, height=decoded.height,
        sha256=hashlib.sha256(canonical).hexdigest(), source_format="MASK")


def _check_geometry(width: int, height: int, cfg, purpose: str) -> None:
    if width < 1 or height < 1:
        raise InvalidRequest(f"{purpose} has invalid dimensions")
    if width > cfg.max_image_dimension or height > cfg.max_image_dimension:
        raise InvalidRequest(f"{purpose} dimension exceeds {cfg.max_image_dimension}px", status=413)
    if width * height > cfg.max_image_pixels:
        raise InvalidRequest(
            f"{purpose} pixel count {width * height} exceeds {cfg.max_image_pixels}", status=413,
            details={"pixels": width * height})


def _normalize(image: Image.Image, mime: str) -> Image.Image:
    mode = image.mode
    if mime == "image/jpeg":
        if mode in ("RGB", "L"):
            return image
        if mode in ("RGBA", "LA", "PA"):
            background = Image.new("RGB", image.size, "white")
            background.paste(image, mask=image.convert("RGBA").getchannel("A"))
            return background
        return image.convert("RGB")
    if mode in ("RGB", "RGBA", "L"):
        return image
    if mode == "P":
        return image.convert("RGBA") if "transparency" in image.info else image.convert("RGB")
    return image.convert("RGBA")


def to_data_url(decoded: DecodedImage) -> str:
    return f"data:{decoded.mime};base64,{base64.b64encode(decoded.raw).decode()}"


def from_bytes(raw: bytes, mime: str, cfg, *, purpose: str = "image") -> DecodedImage:
    return decode_image(f"data:{mime};base64,{base64.b64encode(raw).decode()}", cfg, purpose=purpose)

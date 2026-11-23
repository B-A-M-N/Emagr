"""Cloudflare Workers AI provider with mask-bounded crop-based editing."""
from __future__ import annotations

import base64
import io
import json
import os
import re
import urllib.error
import urllib.request
import uuid

from PIL import Image

from ..core.errors import ProviderTimeout, ProviderUnavailable, RateLimited, InvalidRequest
from ..core.validation import parse_data_url
from .base import Capabilities, validate_operation

MODEL = "@cf/black-forest-labs/flux-2-klein-4b"


class CloudflareProvider:
    capabilities = Capabilities(
        provider_id="cloudflare", model_id=MODEL,
        supports_editing=True, supports_reference_images=True, max_reference_images=4,
        supported_dimensions=(256, 1920),
        supported_formats=("png", "jpeg", "webp"))

    def __init__(self, *, timeout: int = 180, context_ratio: float = 0.35,
                 urlopen=None, account: str | None = None, token: str | None = None):
        self.timeout = timeout
        self.context_ratio = max(0.0, min(1.0, context_ratio))
        self._urlopen = urlopen or urllib.request.urlopen
        self.account = account if account is not None else os.environ.get("CLOUDFLARE_ACCOUNT_ID", "")
        self.token = token if token is not None else os.environ.get("CLOUDFLARE_API_TOKEN", "")
        credential_file = os.environ.get("EMAGR_CF_CREDENTIALS_FILE", "")
        if credential_file and (not self.account or not self.token):
            from .credentials import load_credentials
            file_account, file_token = load_credentials(credential_file)
            self.account = self.account or file_account
            self.token = self.token or file_token

    @property
    def configured(self) -> bool:
        return bool(self.account and self.token)

    def _endpoint(self) -> str:
        if not self.configured:
            raise ProviderUnavailable("CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN are not configured")
        if not re.fullmatch(r"[a-fA-F0-9]{32}", self.account):
            raise ProviderUnavailable("invalid Cloudflare account ID")
        return (f"https://api.cloudflare.com/client/v4/accounts/{self.account}"
                f"/ai/run/{MODEL}")

    def generate(self, prompt: str, size: str) -> str:
        validate_operation(self.capabilities, "generate", size)
        fields = {"prompt": prompt, "width": size.split("x")[0], "height": size.split("x")[1]}
        return self._call(fields, [])

    def edit(self, prompt: str, size: str, *, image_data_url: str,
             mask_data_url: str | None = None, geometry: dict | None = None) -> str:
        validate_operation(self.capabilities, "edit", size,
                           reference_count=1 if image_data_url else 0)
        if not image_data_url:
            raise InvalidRequest("edit requires a reference image")
        if not mask_data_url:
            raise InvalidRequest("Cloudflare edit requires a selection mask")
        original = Image.open(io.BytesIO(_bytes(image_data_url))).convert("RGBA")
        mask = Image.open(io.BytesIO(_bytes(mask_data_url))).convert("L")
        if mask.size != original.size:
            raise InvalidRequest("mask dimensions do not match reference image")
        crop_box = _expanded_bbox(mask, self.context_ratio)
        crop = original.crop(crop_box).convert("RGB")
        crop.thumbnail((511, 511), Image.Resampling.LANCZOS)
        buffer = io.BytesIO()
        crop.save(buffer, format="PNG")
        files = [("input_image_0", "reference.png", "image/png", buffer.getvalue())]
        instruction = ("Edit image 0 strictly according to this instruction, preserving layout, "
                       "composition and all unmentioned details: " + prompt)
        fields = {"prompt": instruction,
                  "width": size.split("x")[0], "height": size.split("x")[1]}
        result = _bytes(self._call(fields, files))
        return _compose_crop(original, mask, crop_box, result)

    def _scrub(self, text: str) -> str:
        """Never let credential values reach logs, API responses or job errors."""
        text = str(text)
        for secret in (self.token, self.account):
            if secret and len(secret) >= 8:
                text = text.replace(secret, "[redacted]")
        return text[:300]

    def _call(self, fields: dict, files: list) -> str:
        endpoint = self._endpoint()
        body, content_type = _multipart(fields, files)
        request = urllib.request.Request(
            endpoint, body,
            {"Authorization": "Bearer " + self.token, "Content-Type": content_type}, method="POST")
        try:
            with self._urlopen(request, timeout=self.timeout) as response:
                result = json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                raise RateLimited("Cloudflare rate limit reached") from exc
            try:
                detail = exc.read(2048).decode(errors="replace")
            except Exception:
                detail = ""
            raise ProviderUnavailable(f"Cloudflare HTTP {exc.code}: {self._scrub(detail)}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            if isinstance(exc, TimeoutError):
                raise ProviderTimeout("Cloudflare request timed out") from exc
            raise ProviderUnavailable("Cloudflare connection failed") from exc
        if result.get("success") is False:
            raise ProviderUnavailable("Cloudflare inference error: " +
                                      self._scrub(result.get("errors")))
        image = result.get("result", {}).get("image")
        if not isinstance(image, str):
            raise InvalidRequest("Cloudflare response missing result.image")
        return "data:image/png;base64," + image


def _bytes(data_url: str) -> bytes:
    _, raw = parse_data_url(data_url)
    return raw


def _multipart(fields: dict, files: list) -> tuple[bytes, str]:
    boundary = "emagr-" + uuid.uuid4().hex
    parts = []
    for key, value in fields.items():
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{value}\r\n".encode())
    for name, filename, mime, data in files:
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"; filename=\"{filename}\"\r\n"
            f"Content-Type: {mime}\r\n\r\n".encode() + data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _expanded_bbox(mask: Image.Image, ratio: float) -> tuple[int, int, int, int]:
    bbox = mask.getbbox()
    if bbox is None:
        raise InvalidRequest("selection mask is empty")
    x0, y0, x1, y1 = bbox
    pad_x = max(8, int((x1 - x0) * ratio))
    pad_y = max(8, int((y1 - y0) * ratio))
    return (max(0, x0 - pad_x), max(0, y0 - pad_y),
            min(mask.width, x1 + pad_x), min(mask.height, y1 + pad_y))


def _compose_crop(original: Image.Image, mask: Image.Image,
                  crop_box: tuple[int, int, int, int], generated: bytes) -> str:
    """Transform the crop back to source coordinates and composite only through the mask."""
    edited = Image.open(io.BytesIO(generated)).convert("RGBA")
    target_size = (crop_box[2] - crop_box[0], crop_box[3] - crop_box[1])
    if edited.size != target_size:
        edited = edited.resize(target_size, Image.Resampling.LANCZOS)
    canvas = original.copy()
    canvas.paste(edited, crop_box[:2])
    composed = Image.composite(canvas, original, mask)  # outside mask: bitwise original pixels
    buffer = io.BytesIO()
    composed.save(buffer, format="PNG", optimize=True)
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()

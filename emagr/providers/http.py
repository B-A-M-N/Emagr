"""Generic HTTP image adapter — any provider speaking the documented JSON contract."""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from urllib.parse import urlparse

from ..core.errors import ProviderUnavailable, ProviderTimeout, InvalidRequest
from .base import Capabilities


class HttpProvider:
    capabilities = Capabilities(
        provider_id="http", model_id="external-adapter",
        supports_editing=True, supports_reference_images=True, max_reference_images=4)

    def __init__(self, url: str, token: str = "", timeout: int = 180):
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("invalid adapter URL")
        self.url = url
        self.token = token
        self.timeout = timeout

    @property
    def configured(self) -> bool:
        return True

    def _call(self, payload: dict) -> str:
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        request = urllib.request.Request(
            self.url, json.dumps(payload).encode(), headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                result = json.load(response)
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            if isinstance(exc, TimeoutError):
                raise ProviderTimeout("image adapter timed out") from exc
            raise ProviderUnavailable("image adapter failed: " + type(exc).__name__) from exc
        if not isinstance(result, dict) or not isinstance(result.get("data_url"), str):
            raise InvalidRequest("adapter returned no data_url")
        return result["data_url"]

    def generate(self, prompt: str, size: str) -> str:
        return self._call({"operation": "generate", "prompt": prompt, "size": size})

    def edit(self, prompt: str, size: str, *, image_data_url: str,
             mask_data_url: str | None = None, geometry: dict | None = None) -> str:
        return self._call({"operation": "edit", "prompt": prompt, "size": size,
                           "image_data_url": image_data_url, "mask_data_url": mask_data_url,
                           "geometry": geometry or {}})


class MockProvider:
    """Explicitly simulated provider for offline verification — never claims a live model."""
    capabilities = Capabilities(
        provider_id="mock", model_id="simulated", supports_editing=True,
        supports_reference_images=True, max_reference_images=4)

    def __init__(self):
        self.calls: list[dict] = []

    @property
    def configured(self) -> bool:
        return True

    def generate(self, prompt: str, size: str) -> str:
        from PIL import Image
        width, height = (int(v) for v in size.split("x"))
        image = Image.new("RGB", (width, height), (40, 90, 160))
        return _encode(image)

    def edit(self, prompt: str, size: str, *, image_data_url: str,
             mask_data_url: str | None = None, geometry: dict | None = None) -> str:
        import base64
        import io
        from PIL import Image
        self.calls.append({"prompt": prompt, "geometry": geometry})
        original = Image.open(io.BytesIO(base64.b64decode(_strip(image_data_url)))).convert("RGBA")
        # Deterministic simulated change only inside the mask; preserves the rest.
        result = original.copy()
        if mask_data_url:
            mask = Image.open(io.BytesIO(base64.b64decode(_strip(mask_data_url)))).convert("L")
            overlay = Image.new("RGBA", original.size, (0, 0, 255, 255))
            result = Image.composite(overlay, original, mask)
        return _encode(result)


def _strip(data_url: str) -> str:
    return data_url.split(",", 1)[1]


def _encode(image: Image.Image) -> str:
    import base64
    import io
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()

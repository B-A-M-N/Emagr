"""Provider contract: capabilities are declared, unsupported operations are rejected."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True)
class Capabilities:
    provider_id: str
    model_id: str
    supports_generation: bool = True
    supports_editing: bool = True
    supports_native_masks: bool = False
    supports_reference_images: bool = False
    max_reference_images: int = 0
    supports_intermediate_previews: bool = False
    supported_dimensions: tuple[int, int] = (256, 1920)
    supported_formats: tuple[str, ...] = ("png", "jpeg", "webp")

    def as_dict(self) -> dict:
        result = {k: (list(v) if isinstance(v, tuple) else v) for k, v in
                  self.__dataclass_fields__.items() if hasattr(self, k)}
        return result


class Provider(Protocol):
    capabilities: Capabilities

    def generate(self, prompt: str, size: str) -> str:
        """Return an image data URL."""

    def edit(self, prompt: str, size: str, *, image_data_url: str,
             mask_data_url: str | None = None, geometry: dict | None = None) -> str:
        """Return an image data URL; mask-preservation is the provider's duty."""


def validate_operation(caps: Capabilities, operation: str, size: str,
                       reference_count: int = 0) -> None:
    if operation == "generate" and not caps.supports_generation:
        raise ValueError(f"{caps.provider_id} does not support generation")
    if operation == "edit" and not caps.supports_editing:
        raise ValueError(f"{caps.provider_id} does not support editing")
    if reference_count > caps.max_reference_images:
        raise ValueError(
            f"{caps.provider_id} accepts at most {caps.max_reference_images} reference images")
    try:
        width, height = (int(v) for v in size.split("x"))
    except (ValueError, AttributeError) as exc:
        raise ValueError("invalid size") from exc
    low, high = caps.supported_dimensions
    if not (low <= width <= high and low <= height <= high):
        raise ValueError(f"{caps.provider_id} dimensions must be {low}-{high}px")

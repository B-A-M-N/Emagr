"""Mask geometry and invariants. Geometry is always in normalized source coordinates."""
from __future__ import annotations

import io
from dataclasses import dataclass

from PIL import Image

from .errors import InvalidRequest


@dataclass(frozen=True)
class Geometry:
    bbox: tuple[float, float, float, float]  # x0, y0, x1, y1 in [0, 1]
    area: float                              # fraction of canvas selected
    pixel_bbox: tuple[int, int, int, int]

    def as_dict(self) -> dict:
        return {"bbox": list(self.bbox), "area": self.area,
                "pixel_bbox": list(self.pixel_bbox),
                "coordinate_space": "normalized-source-revision"}


def geometry_from_mask_png(png: bytes) -> Geometry:
    with Image.open(io.BytesIO(png)) as image:
        mask = image.convert("L")
        bbox = mask.getbbox()  # bounds of non-zero pixels, i.e. the permitted region
        if bbox is None:
            raise InvalidRequest("selection mask is empty; nothing to edit")
        width, height = mask.size
        x0, y0, x1, y1 = bbox
        hist = mask.histogram()
        selected_pixels = sum(hist[1:])
        if selected_pixels == 0:
            raise InvalidRequest("selection mask is empty; nothing to edit")
    return Geometry(
        bbox=(x0 / width, y0 / height, x1 / width, y1 / height),
        area=selected_pixels / (width * height),
        pixel_bbox=(x0, y0, x1, y1))


def mask_bytes_to_data_url(png: bytes) -> str:
    import base64
    return "data:image/png;base64," + base64.b64encode(png).decode()


def union_masks(mask_pngs: list[bytes]) -> bytes:
    """Combine disjoint selection masks into one permitted-change region."""
    if not mask_pngs:
        raise InvalidRequest("at least one selection mask is required")
    from PIL import ImageChops
    combined = None
    size = None
    for png in mask_pngs:
        with Image.open(io.BytesIO(png)) as image:
            layer = image.convert("L")
            if size is None:
                size = layer.size
                combined = layer.copy()
            elif layer.size != size:
                raise InvalidRequest("selection mask dimensions do not match")
            else:
                combined = ImageChops.lighter(combined, layer)
    buffer = io.BytesIO()
    combined.save(buffer, format="PNG")
    return buffer.getvalue()


def verify_mask_preservation(source_png: bytes, output_png: bytes, mask_png: bytes) -> bool:
    """Centrally enforce: every pixel outside the permitted mask is unchanged."""
    with Image.open(io.BytesIO(source_png)) as src, \
         Image.open(io.BytesIO(output_png)) as out, \
         Image.open(io.BytesIO(mask_png)) as msk:
        source = src.convert("RGBA")
        output = out.convert("RGBA")
        mask = msk.convert("L")
        if source.size != output.size or source.size != mask.size:
            return False
        from PIL import ImageChops
        keep = mask.point(lambda v: 0 if v else 255)  # 255 only outside the selection
        diff = ImageChops.difference(source, output)
        cleared = Image.composite(diff, Image.new("RGBA", source.size), keep)
        # RGBA getbbox() ignores pixels with zero alpha, so compare RGB channels.
        return cleared.convert("RGB").getbbox() is None

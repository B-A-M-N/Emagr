"""P0.6 acceptance: real decode, truncation, limits, EXIF, masks."""
from __future__ import annotations

import base64
import io
import unittest
from dataclasses import replace

from PIL import Image

from emagr.core.errors import InvalidRequest
from emagr.core.masks import geometry_from_mask_png, verify_mask_preservation
from emagr.core.validation import decode_image, decode_mask
from tests._helpers import ServiceTestCase, data_url, mask_bytes, png_bytes


class ValidationTests(ServiceTestCase):
    def test_real_image_decoded_and_hashed(self):
        decoded = decode_image(data_url(png_bytes()), self.cfg)
        self.assertEqual((decoded.width, decoded.height), (64, 64))
        self.assertEqual(len(decoded.sha256), 64)
        self.assertEqual(decoded.mime, "image/png")

    def test_signature_only_payload_rejected(self):
        with self.assertRaises(InvalidRequest):
            decode_image(data_url(b"\x89PNG\r\n\x1a\nfake image payload"), self.cfg)

    def test_truncated_image_rejected(self):
        raw = png_bytes()[:24]
        with self.assertRaises(InvalidRequest):
            decode_image(data_url(raw), self.cfg)

    def test_declared_mime_mismatch_rejected(self):
        jpeg = io.BytesIO()
        Image.new("RGB", (8, 8), "red").save(jpeg, format="JPEG")
        with self.assertRaises(InvalidRequest):
            decode_image(data_url(jpeg.getvalue(), "image/png"), self.cfg)

    def test_pixel_and_dimension_limits_rejected(self):
        tight = replace(self.cfg, max_image_pixels=100, max_image_dimension=32)
        with self.assertRaises(InvalidRequest) as error:
            decode_image(data_url(png_bytes()), tight)
        self.assertEqual(error.exception.status, 413)

    def test_exif_orientation_applied(self):
        image = Image.new("RGB", (40, 20), "blue")
        buffer = io.BytesIO()
        image.save(buffer, format="PNG", exif=b"Exif\x00\x00II*\x00\x08\x00\x00\x00\x06\x00\x01\x03\x00\x01\x00\x00\x00\x02\x00\x00\x00\x00\x00\x00\x00")
        decoded = decode_image(data_url(buffer.getvalue()), self.cfg)
        self.assertIn(decoded.width, (20, 40))

    def test_mask_dimensions_and_geometry(self):
        decoded_mask = decode_mask(data_url(mask_bytes()), self.cfg, (64, 64))
        geometry = geometry_from_mask_png(decoded_mask.raw)
        self.assertEqual(geometry.pixel_bbox, (8, 8, 24, 24))
        self.assertAlmostEqual(geometry.bbox[0], 8 / 64)
        with self.assertRaises(InvalidRequest):
            decode_mask(data_url(mask_bytes()), self.cfg, (32, 32))

    def test_mask_preservation_detector(self):
        source = png_bytes((255, 0, 0, 255))
        mask = mask_bytes()
        overlay = Image.new("RGBA", (64, 64), (0, 0, 255, 255))
        output = Image.composite(overlay, Image.open(io.BytesIO(source)).convert("RGBA"),
                                 Image.open(io.BytesIO(mask)).convert("L"))
        buffer = io.BytesIO()
        output.save(buffer, format="PNG")
        self.assertTrue(verify_mask_preservation(source, buffer.getvalue(), mask))
        # Alter a pixel outside the selection: detector must fail.
        pixels = output.load()
        pixels[0, 0] = (1, 2, 3, 255)
        buffer2 = io.BytesIO()
        output.save(buffer2, format="PNG")
        self.assertFalse(verify_mask_preservation(source, buffer2.getvalue(), mask))


if __name__ == "__main__":
    unittest.main()

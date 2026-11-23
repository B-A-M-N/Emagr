import base64
import io
import json
import os
import unittest
from unittest.mock import patch

import cloudflare_adapter as cf
from PIL import Image


class CloudflareAdapterTests(unittest.TestCase):
    def test_edit_preserves_unselected_pixels(self):
        def data_url(image):
            buffer = io.BytesIO()
            image.save(buffer, 'PNG')
            return 'data:image/png;base64,' + base64.b64encode(buffer.getvalue()).decode()

        original = Image.new('RGBA', (16, 16), 'red')
        selected = Image.new('RGBA', (16, 16), 'black')
        for x in range(4, 8):
            for y in range(4, 8):
                selected.putpixel((x, y), (255, 255, 255, 255))
        changed = Image.new('RGB', (16, 16), 'blue')
        output = io.BytesIO()
        changed.save(output, 'PNG')
        response = io.BytesIO(json.dumps({'success': True, 'result': {'image': base64.b64encode(output.getvalue()).decode()}}).encode())
        with patch.dict(os.environ, {'CLOUDFLARE_ACCOUNT_ID': 'a' * 32, 'CLOUDFLARE_API_TOKEN': 'fake'}), \
             patch('urllib.request.urlopen', return_value=response) as mocked:
            result = cf.run({'operation': 'edit', 'prompt': 'make blue', 'size': '1024x1024',
                             'image_data_url': data_url(original), 'mask_data_url': data_url(selected)})
        pixels = Image.open(io.BytesIO(cf.image_bytes(result))).convert('RGBA')
        self.assertEqual(pixels.getpixel((0, 0)), (255, 0, 0, 255))
        self.assertEqual(pixels.getpixel((5, 5)), (0, 0, 255, 255))
        self.assertIn(b'name="input_image_0"', mocked.call_args.args[0].data)

    def test_multipart_fields_and_boundary(self):
        body, mime = cf.multipart({'prompt': 'owl', 'width': 1024}, [('input_image_0', 'ref.png', 'image/png', b'123')])
        self.assertIn(mime.split('boundary=')[1].encode(), body)
        self.assertIn(b'name="input_image_0"', body)
        self.assertIn(b'123', body)

    def test_generation_response_parsing(self):
        image = b'\xff\xd8\xffimage'
        response = io.BytesIO(json.dumps({'success': True, 'result': {'image': base64.b64encode(image).decode()}}).encode())
        with patch.dict(os.environ, {'CLOUDFLARE_ACCOUNT_ID': 'a' * 32, 'CLOUDFLARE_API_TOKEN': 'fake'}), \
             patch('urllib.request.urlopen', return_value=response) as mocked:
            result = cf.run({'operation': 'generate', 'prompt': 'owl', 'size': '1024x1024'})
        self.assertEqual(cf.image_bytes(result), image)
        request = mocked.call_args.args[0]
        self.assertIn(b'name="prompt"', request.data)
        self.assertIn(b'owl', request.data)
        self.assertIn('boundary=', request.headers['Content-type'])


if __name__ == '__main__':
    unittest.main()

import importlib.util
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import server


ROOT = Path(__file__).parent / 'hermes_plugins'


def import_plugin(filename, name):
    spec = importlib.util.spec_from_file_location(name, filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeContext:
    def __init__(self):
        self.tools = {}
        self.provider = None

    def register_tool(self, **kwargs):
        self.tools[kwargs['name']] = kwargs

    def register_image_gen_provider(self, provider):
        self.provider = provider


class HermesPluginTests(unittest.TestCase):
    def test_feedback_registration_and_ack_flow(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(server, 'DATA', Path(temp)):
            image = server.new_image('data:image/png;base64,iVBORw0KGgpvaw==')
            meta = server.read_meta(image['id'])
            meta['annotations'] = [{'id': 'a' * 32, 'revision': 1, 'comment': 'Make it blue'}]
            server.save_meta(image['id'], meta)
            job = server.create_submission(image['id'], 1, ['a' * 32])
            self.assertEqual(len(server.pending_events()), 1)
            fake = FakeContext()
            plugin = import_plugin(ROOT / 'image_primitive' / '__init__.py', 'test_image_plugin')
            plugin.register(fake)
            self.assertEqual(set(fake.tools), {'image_feedback_inbox', 'image_feedback_ack',
                                              'image_review_queue', 'image_review_process', 'image_review_wait',
                                              'image_artifact_inspect', 'image_annotation_edit'})
            with patch.object(plugin, 'api', return_value={'events': server.pending_events()}):
                result = json.loads(fake.tools['image_feedback_inbox']['handler']({}))
            self.assertEqual(result['events'][0]['submission_id'], job['id'])
            server.update_submission(job['id'], notified=True)
            self.assertEqual(server.pending_events(), [])

    def test_native_provider_registration_and_generation(self):
        package = types.ModuleType('agent')
        module = types.ModuleType('agent.image_gen_provider')
        module.DEFAULT_ASPECT_RATIO = 'landscape'
        module.ImageGenProvider = type('ImageGenProvider', (), {})
        module.resolve_aspect_ratio = lambda value: value
        module.save_b64_image = lambda value, **kw: '/tmp/mock-generated.png'
        module.success_response = lambda **kw: {'success': True, **kw}
        module.error_response = lambda **kw: {'success': False, **kw}
        with patch.dict(sys.modules, {'agent': package, 'agent.image_gen_provider': module}):
            plugin = import_plugin(ROOT / 'image_gen' / 'image_primitive' / '__init__.py', 'test_provider_plugin')
            fake = FakeContext()
            plugin.register(fake)
            self.assertEqual(fake.provider.name, 'image-primitive-gen')
            with patch.object(plugin, 'service', return_value={'id': 'c' * 32, 'revision': 1, 'url': '/image'}), \
                 patch.object(plugin.urllib.request, 'urlopen') as urlopen:
                response = urlopen.return_value.__enter__.return_value
                response.read.return_value = b'\x89PNG\r\n\x1a\nimage'
                response.headers.get_content_type.return_value = 'image/png'
                result = fake.provider.generate('owl')
            self.assertTrue(result['success'], result)
            self.assertEqual(result['modality'], 'text')
            self.assertIn('image_id', result.get('extra', result))


if __name__ == '__main__':
    unittest.main()

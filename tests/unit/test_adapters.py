"""Adapter regressions: scoped auth, no server ack, new API endpoints."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import tempfile
import types
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent.parent


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeCtx:
    def __init__(self):
        self.tools = {}
        self.provider = None

    def register_tool(self, **kwargs):
        self.tools[kwargs['name']] = kwargs

    def register_image_gen_provider(self, provider):
        self.provider = provider


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.saved = {k: os.environ.get(k) for k in
                      ('EMAGR_AGENT_TOKEN', 'EMAGR_URL', 'IMAGE_PRIMITIVE_URL',
                       'EMAGR_ALLOWED_IMAGE_ROOTS', 'EMAGR_ALLOWED_REFERENCE_HOSTS')}
        os.environ['EMAGR_AGENT_TOKEN'] = 'fake-agent-token'
        os.environ['EMAGR_URL'] = 'http://127.0.0.1:9999'

    def tearDown(self):
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_feedback_plugin_sends_bearer_and_json_content_type(self):
        plugin = load(ROOT / 'hermes_plugins/image_primitive/__init__.py', 'adapter_feedback')
        response = io.BytesIO(json.dumps({'events': []}).encode())
        with patch.object(plugin, 'authorized_opener') as opener:
            opener.return_value.open.return_value = response
            plugin.api('/v1/artifacts', {'x': 1})
        request = opener.return_value.open.call_args.args[0]
        self.assertEqual(request.get_header('Authorization'), 'Bearer fake-agent-token')
        self.assertEqual(request.get_header('Content-type'), 'application/json')

    def test_feedback_plugin_refuses_unauthenticated_calls(self):
        plugin = load(ROOT / 'hermes_plugins/image_primitive/__init__.py', 'adapter_no_token')
        os.environ.pop('EMAGR_AGENT_TOKEN', None)
        with self.assertRaises(RuntimeError):
            plugin.api('/v1/artifacts')

    def test_ack_tool_never_calls_server(self):
        plugin = load(ROOT / 'hermes_plugins/image_primitive/__init__.py', 'adapter_ack')
        ctx = FakeCtx()
        plugin.register(ctx)
        with patch.object(plugin.urllib.request, 'urlopen') as call:
            result = json.loads(ctx.tools['image_feedback_ack']['handler'](
                {'event_id': 'a' * 32}))
        call.assert_not_called()
        self.assertTrue(result['success'])
        self.assertIn('notification', result['note'])

    def test_process_tool_uses_new_jobs_endpoint(self):
        plugin = load(ROOT / 'hermes_plugins/image_primitive/__init__.py', 'adapter_process')
        ctx = FakeCtx()
        plugin.register(ctx)
        with patch.object(plugin, 'api', return_value={
                'status': 'processing', 'started': True}) as call:
            result = json.loads(ctx.tools['image_review_process']['handler'](
                {'submission_id': 'b' * 32}))
        self.assertIn('/v1/jobs/' + 'b' * 32 + '/process', call.call_args.args[0])
        self.assertIn('image_review_wait', result['note'])

    def test_cli_bridge_uses_bearer_token(self):
        cli = load(ROOT / 'hermes_tool.py', 'adapter_cli')
        response = io.BytesIO(json.dumps({'artifacts': []}).encode())
        with patch.object(cli, 'authorized_opener') as opener:
            opener.return_value.open.return_value = response
            cli.request('/v1/artifacts')
        self.assertEqual(opener.return_value.open.call_args.args[0].get_header('Authorization'),
                         'Bearer fake-agent-token')

    def test_image_gen_provider_sends_bearer_token(self):
        package = types.ModuleType('agent')
        module = types.ModuleType('agent.image_gen_provider')
        module.DEFAULT_ASPECT_RATIO = 'landscape'
        module.ImageGenProvider = type('ImageGenProvider', (), {})
        module.resolve_aspect_ratio = lambda value: value
        module.save_b64_image = lambda value, **kw: '/tmp/mock.png'
        module.success_response = lambda **kw: {'success': True, **kw}
        module.error_response = lambda **kw: {'success': False, **kw}
        with patch.dict('sys.modules', {'agent': package, 'agent.image_gen_provider': module}):
            provider = load(ROOT / 'hermes_plugins/image_gen/image_primitive/__init__.py',
                            'adapter_imagegen')
        response = io.BytesIO(json.dumps({'artifacts': []}).encode())
        with patch.object(provider, 'authorized_opener') as opener:
            opener.return_value.open.return_value = response
            provider.service('/v1/artifacts/generate', {'prompt': 'x'})
        self.assertEqual(opener.return_value.open.call_args.args[0].get_header('Authorization'),
                         'Bearer fake-agent-token')

    def _load_imagegen(self):
        package = types.ModuleType('agent')
        module = types.ModuleType('agent.image_gen_provider')
        module.DEFAULT_ASPECT_RATIO = 'landscape'
        module.ImageGenProvider = type('ImageGenProvider', (), {})
        module.resolve_aspect_ratio = lambda value: value
        module.save_b64_image = lambda value, **kw: '/tmp/mock.png'
        module.success_response = lambda **kw: {'success': True, **kw}
        module.error_response = lambda **kw: {'success': False, **kw}
        with patch.dict('sys.modules', {'agent': package, 'agent.image_gen_provider': module}):
            return load(ROOT / 'hermes_plugins/image_gen/image_primitive/__init__.py',
                        'adapter_imagegen_policy')

    def test_reference_policy_denies_local_paths_by_default(self):
        provider = self._load_imagegen()
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'ref.png'
            path.write_bytes(b'\x89PNG\r\n\x1a\n')
            os.environ.pop('EMAGR_ALLOWED_IMAGE_ROOTS', None)
            with self.assertRaises(ValueError):
                provider.source_data_url(str(path))
            os.environ['EMAGR_ALLOWED_IMAGE_ROOTS'] = root
            self.assertTrue(provider.source_data_url(str(path)).startswith('data:image/png;base64,'))

    def test_reference_policy_denies_unlisted_https_hosts(self):
        provider = self._load_imagegen()
        os.environ.pop('EMAGR_ALLOWED_REFERENCE_HOSTS', None)
        with self.assertRaises(ValueError):
            provider.source_data_url('https://example.com/ref.png')
        os.environ['EMAGR_ALLOWED_REFERENCE_HOSTS'] = 'example.com'
        with patch.object(provider, '_no_redirect_opener') as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.headers.get_content_type.return_value = 'image/png'
            response.read.return_value = b'\x89PNG\r\n\x1a\n'
            self.assertTrue(provider.source_data_url(
                'https://example.com/ref.png').startswith('data:image/png;base64,'))

    def test_reference_policy_rejects_loopback_and_redirects(self):
        provider = self._load_imagegen()
        os.environ['EMAGR_ALLOWED_REFERENCE_HOSTS'] = '127.0.0.1,example.com'
        with self.assertRaises(ValueError):
            provider.source_data_url('https://127.0.0.1/ref.png')

        opener = provider._no_redirect_opener()
        deny = next(h for h in opener.handlers if type(h).__name__ == 'DenyRedirect')
        with self.assertRaises(ValueError):
            deny.redirect_request(None, None, 302, 'redirect', {}, 'https://unlisted.example/a')

    def test_no_adapter_calls_removed_ack_endpoint(self):
        for path in (ROOT / 'hermes_plugins/image_primitive/__init__.py',
                     ROOT / 'hermes_plugins/image_gen/image_primitive/__init__.py',
                     ROOT / 'hermes_tool.py'):
            self.assertNotIn('/ack', path.read_text(), path.name)


if __name__ == '__main__':
    unittest.main()

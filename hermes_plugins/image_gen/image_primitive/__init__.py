"""Native Hermes image_generate provider for Emagr.

Uses Hermes' ImageGenProvider interface and the authenticated Emagr API.
Reference-guided edits use a full-canvas selection mask and the synchronous
edit alias; completion is verified from the returned job/revision state.
"""
import base64
import json
import os
from pathlib import Path
import urllib.request

from agent.image_gen_provider import (
    DEFAULT_ASPECT_RATIO, ImageGenProvider, error_response,
    resolve_aspect_ratio, save_b64_image, success_response,
)

MAX_SOURCE_BYTES = 15 * 1024 * 1024


def base_url():
    return os.environ.get('EMAGR_URL', os.environ.get(
        'IMAGE_PRIMITIVE_URL', 'http://127.0.0.1:8769')).rstrip('/')


def authorized_opener():
    """Token-bearing requests must never follow a redirect to another host."""
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            raise RuntimeError('unexpected redirect rejected for authenticated request')
    return urllib.request.build_opener(NoRedirect)


def token():
    """Read the scoped agent credential from env or a protected token file."""
    path = os.environ.get('EMAGR_AGENT_TOKEN_FILE', '')
    if path:
        target = Path(path).expanduser()
        mode = target.stat().st_mode & 0o777
        if mode & 0o077:
            raise RuntimeError('EMAGR_AGENT_TOKEN_FILE must not be group/world readable')
        value = target.read_text().strip()
    else:
        value = os.environ.get('EMAGR_AGENT_TOKEN', '')
    if not value:
        raise RuntimeError('EMAGR_AGENT_TOKEN (or EMAGR_AGENT_TOKEN_FILE) is required for Emagr API access')
    return value


def service(path, body=None, *, binary=False):
    token_value = token()
    data = None if body is None else json.dumps(body).encode()
    headers = {'Authorization': 'Bearer ' + token_value}
    if data is not None:
        headers['Content-Type'] = 'application/json'
    request = urllib.request.Request(base_url() + path, data=data,
                                     method='POST' if data is not None else 'GET',
                                     headers=headers)
    with authorized_opener().open(request, timeout=240) as response:
        if binary:
            return response.read(MAX_SOURCE_BYTES + 1), response.headers.get_content_type()
        return json.load(response)


def artifact_image_path(path):
    """Only relative Emagr revision-image paths may receive the bearer token."""
    import re
    if not isinstance(path, str) or not re.fullmatch(
            r'/v1/(?:artifacts|images)/[a-f0-9]{32}/revisions/[1-9][0-9]*', path):
        raise ValueError('refusing to authenticate a non-Emagr image URL')
    return path


def full_mask_data_url(width, height):
    try:
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError('Pillow is required for reference-guided edits') from exc
    import io
    buffer = io.BytesIO()
    Image.new('L', (int(width), int(height)), 255).save(buffer, format='PNG')
    return 'data:image/png;base64,' + base64.b64encode(buffer.getvalue()).decode()


def _csv_env(name: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in os.environ.get(name, '').split(',') if part.strip())


def _no_redirect_opener():
    class DenyRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            raise ValueError('redirects are not allowed for reference images')
    return urllib.request.build_opener(DenyRedirect)


def source_data_url(source):
    """Resolve a reference image under an explicit filesystem/network policy.

    Default policy is deny-all for local paths and HTTPS URLs. Set
    EMAGR_ALLOWED_IMAGE_ROOTS to directories the agent may read and/or
    EMAGR_ALLOWED_REFERENCE_HOSTS to HTTPS hosts it may fetch. Inline
    data:image URLs remain permitted but are size-capped.
    """
    if source.startswith('data:image/'):
        raw = base64.b64decode(source.split(',', 1)[1], validate=True) \
            if ';base64,' in source else source.split(',', 1)[1].encode()
        if len(raw) > MAX_SOURCE_BYTES:
            raise ValueError('image source too large')
        return source
    if source.startswith('https://'):
        from urllib.parse import urlparse
        parsed = urlparse(source)
        allowed = {host.lower() for host in _csv_env('EMAGR_ALLOWED_REFERENCE_HOSTS')}
        if parsed.scheme != 'https' or not parsed.hostname or \
                parsed.hostname.lower() not in allowed:
            raise ValueError('HTTPS reference host is not allowed by policy')
        import ipaddress
        try:
            address = ipaddress.ip_address(parsed.hostname)
            if address.is_private or address.is_loopback or address.is_reserved or \
                    address.is_link_local:
                raise ValueError('internal/reserved reference addresses are not allowed')
        except ValueError as exc:
            if str(exc).startswith('internal/reserved'):
                raise
        with _no_redirect_opener().open(source, timeout=30) as response:
            mime = response.headers.get_content_type()
            raw = response.read(MAX_SOURCE_BYTES + 1)
    else:
        roots = [Path(root).expanduser().resolve() for root in _csv_env('EMAGR_ALLOWED_IMAGE_ROOTS')]
        if not roots:
            raise ValueError('local reference files are not allowed by policy')
        path = Path(source).expanduser().resolve()
        if not any(path.is_relative_to(root) for root in roots):
            raise ValueError('local reference path is outside allowed roots')
        if not path.is_file() or path.stat().st_size > MAX_SOURCE_BYTES:
            raise ValueError('image source must be a local file below 15 MiB')
        raw = path.read_bytes()
        import mimetypes
        mime = mimetypes.guess_type(path.name)[0]
    if len(raw) > MAX_SOURCE_BYTES or mime not in ('image/png', 'image/jpeg', 'image/webp'):
        raise ValueError('unsupported or oversized image source')
    return 'data:' + mime + ';base64,' + base64.b64encode(raw).decode()


class PrimitiveImageGenProvider(ImageGenProvider):
    @property
    def name(self):
        return 'image-primitive-gen'

    @property
    def display_name(self):
        return 'Emagr (image workspace)'

    def is_available(self):
        try:
            return bool(token())
        except Exception:
            return False

    def list_models(self):
        return [{'id': 'emagr-default', 'display': 'Emagr configured provider',
                 'strengths': 'Authenticated generation and reference-guided edits'}]

    def default_model(self):
        return 'emagr-default'

    def capabilities(self):
        return {'modalities': ['text', 'image'], 'max_reference_images': 1}

    def generate(self, prompt, aspect_ratio=DEFAULT_ASPECT_RATIO, *, image_url=None,
                 reference_image_urls=None, **kwargs):
        aspect_ratio = resolve_aspect_ratio(aspect_ratio)
        size = {'landscape': '1216x832', 'portrait': '832x1216', 'square': '1024x1024'}[aspect_ratio]
        model = self.default_model()
        try:
            if not prompt or not prompt.strip():
                raise ValueError('prompt required')
            source = image_url or next(iter(reference_image_urls or []), None)
            if source:
                artifact = service('/v1/artifacts/import', {'data_url': source_data_url(source)})
                revision = artifact['revisions'][-1]
                saved = service(f"/v1/artifacts/{artifact['id']}/annotations", {
                    'revision': artifact['revision'],
                    'annotations': [{'comment': prompt, 'mask_data_url': full_mask_data_url(
                        revision['width'], revision['height'])}]})
                artifact = service(f"/v1/images/{artifact['id']}/edit", {
                    'revision': artifact['revision'],
                    'annotation_ids': [saved['annotations'][0]['id']]})
                modality = 'image'
            else:
                artifact = service('/v1/artifacts/generate', {'prompt': prompt, 'size': size})
                modality = 'text'
            revisions = artifact.get('revisions') or []
            revision = revisions[-1] if revisions else {}
            url_path = artifact_image_path(revision.get('url') or artifact['url'])
            binary, mime = service(url_path, binary=True)
            if len(binary) > MAX_SOURCE_BYTES:
                raise ValueError('image response too large')
            ext = {'image/png': 'png', 'image/jpeg': 'jpg', 'image/webp': 'webp'}[mime]
            image = str(save_b64_image(base64.b64encode(binary).decode(),
                                       prefix='emagr', extension=ext))
            return success_response(image=image, model=model, prompt=prompt,
                                    aspect_ratio=aspect_ratio, provider=self.name, modality=modality,
                                    extra={'image_id': artifact['id'],
                                           'revision': revision.get('number', artifact.get('revision', 1)),
                                           'editor_url': base_url() + '/'})
        except Exception as exc:
            return error_response(error=str(exc), error_type=type(exc).__name__,
                                  provider=self.name, model=model, prompt=prompt,
                                  aspect_ratio=aspect_ratio)


def register(ctx):
    ctx.register_image_gen_provider(PrimitiveImageGenProvider())

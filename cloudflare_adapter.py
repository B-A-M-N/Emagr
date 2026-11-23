"""Cloudflare Workers AI FLUX.2 Klein 4B HTTP adapter.

The hosted model accepts multipart image references under 512x512, not native masks.
For masked editing we composite the edited image through the user's mask locally.
Requires Pillow for editing; generation uses only Python's standard library.
"""
import base64
import io
import json
import os
import re
import urllib.error
import urllib.request
import uuid


MODEL = '@cf/black-forest-labs/flux-2-klein-4b'


def multipart(fields, files):
    boundary = 'imageprimitive-' + uuid.uuid4().hex
    parts = []
    for key, value in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
    for name, filename, mime, data in files:
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{filename}"\r\nContent-Type: {mime}\r\n\r\n'.encode() + data + b'\r\n')
    parts.append(f'--{boundary}--\r\n'.encode())
    return b''.join(parts), f'multipart/form-data; boundary={boundary}'


def image_bytes(data_url):
    match = re.fullmatch(r'data:(image/(?:png|jpeg|webp));base64,([A-Za-z0-9+/=]+)', data_url or '')
    if not match:
        raise ValueError('invalid image data URL')
    return base64.b64decode(match.group(2), validate=True)


def run(payload):
    account = os.environ.get('CLOUDFLARE_ACCOUNT_ID', '')
    token = os.environ.get('CLOUDFLARE_API_TOKEN', '')
    if not account or not token:
        raise ValueError('CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN required')
    if not re.fullmatch(r'[a-fA-F0-9]{32}', account):
        raise ValueError('invalid Cloudflare account ID')

    operation = payload.get('operation')
    prompt = payload.get('prompt', '')
    if operation not in ('generate', 'edit') or not isinstance(prompt, str) or not prompt.strip():
        raise ValueError('operation and prompt required')
    size = payload.get('size', '1024x1024')
    if not re.fullmatch(r'[1-9][0-9]{1,3}x[1-9][0-9]{1,3}', size):
        raise ValueError('invalid size')
    width, height = (int(value) for value in size.split('x'))
    if not 256 <= width <= 1920 or not 256 <= height <= 1920:
        raise ValueError('Cloudflare dimensions must be 256–1920')
    files = []
    original = mask = None
    if operation == 'edit':
        try:
            from PIL import Image, ImageOps
        except ImportError as exc:
            raise ValueError('Pillow required for editing: pip install Pillow') from exc
        original = Image.open(io.BytesIO(image_bytes(payload.get('image_data_url')))).convert('RGBA')
        mask_url = payload.get('mask_data_url')
        if mask_url:
            mask_image = Image.open(io.BytesIO(image_bytes(mask_url))).convert('RGBA')
            if mask_image.size != original.size:
                raise ValueError('selection mask dimensions do not match original')
            # Browser mask is opaque white where edits are permitted, black otherwise.
            mask = mask_image.getchannel('R')
        # Cloudflare currently requires image references strictly smaller than 512x512.
        reference = original.convert('RGB')
        reference.thumbnail((511, 511), Image.Resampling.LANCZOS)
        buffer = io.BytesIO()
        reference.save(buffer, 'PNG')
        files.append(('input_image_0', 'reference.png', 'image/png', buffer.getvalue()))
        prompt = ('Edit image 0 according to this instruction while preserving the same layout, '
                  'composition and unmentioned details: ' + prompt)

    body, content_type = multipart({'prompt': prompt, 'width': width, 'height': height}, files)
    endpoint = f'https://api.cloudflare.com/client/v4/accounts/{account}/ai/run/{MODEL}'
    request = urllib.request.Request(endpoint, body, {'Authorization': 'Bearer ' + token,
                                                     'Content-Type': content_type}, method='POST')
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            result = json.load(response)
    except urllib.error.HTTPError as error:
        raise ValueError(f'Cloudflare HTTP {error.code}: {error.read(2048).decode(errors="replace")}') from error
    if result.get('success') is False:
        raise ValueError('Cloudflare inference error: ' + str(result.get('errors'))[:1000])
    image = result.get('result', {}).get('image')
    if not isinstance(image, str):
        raise ValueError('Cloudflare response missing result.image')
    output = base64.b64decode(image, validate=True)
    if original is not None and mask is not None:
        from PIL import Image
        edited = Image.open(io.BytesIO(output)).convert('RGBA')
        if edited.size != original.size:
            edited = edited.resize(original.size, Image.Resampling.LANCZOS)
        composite = Image.composite(edited, original, mask)
        buffer = io.BytesIO()
        composite.save(buffer, format='PNG')
        output = buffer.getvalue()
        mime = 'image/png'
    else:
        mime = ('image/png' if output.startswith(b'\x89PNG') else
                'image/jpeg' if output.startswith(b'\xff\xd8\xff') else
                'image/webp' if output.startswith(b'RIFF') else None)
    if not mime:
        raise ValueError('unsupported Cloudflare image format')
    return 'data:' + mime + ';base64,' + base64.b64encode(output).decode()

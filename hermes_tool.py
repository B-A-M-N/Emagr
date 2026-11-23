#!/usr/bin/env python3
"""Authenticated CLI bridge from Hermes (or any shell agent) to Emagr.

All requests carry the scoped agent bearer token. Mutations never rely on
browser cookies or CSRF exemptions. Set EMAGR_AGENT_TOKEN (or
EMAGR_AGENT_TOKEN_FILE) and optionally EMAGR_URL (default
http://127.0.0.1:8769). Token-bearing requests never follow redirects.
"""
import argparse
import base64
import json
import mimetypes
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

MAX_SOURCE_BYTES = 15 * 1024 * 1024


def base_url():
    return os.environ.get('EMAGR_URL', os.environ.get(
        'IMAGE_PRIMITIVE_URL', 'http://127.0.0.1:8769')).rstrip('/')


def token():
    path = os.environ.get('EMAGR_AGENT_TOKEN_FILE', '')
    if path:
        target = Path(path).expanduser()
        if target.stat().st_mode & 0o077:
            raise RuntimeError('EMAGR_AGENT_TOKEN_FILE must not be group/world readable')
        value = target.read_text().strip()
    else:
        value = os.environ.get('EMAGR_AGENT_TOKEN', '')
    if not value:
        raise RuntimeError('EMAGR_AGENT_TOKEN (or EMAGR_AGENT_TOKEN_FILE) is required')
    return value


def authorized_opener():
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            raise RuntimeError('unexpected redirect rejected for authenticated request')
    return urllib.request.build_opener(NoRedirect)


def request(path, body=None):
    token_value = token()
    payload = None if body is None else json.dumps(body).encode()
    headers = {'Authorization': 'Bearer ' + token_value}
    if payload is not None:
        headers['Content-Type'] = 'application/json'
    req = urllib.request.Request(base_url() + path, data=payload, headers=headers,
                                 method='POST' if payload is not None else 'GET')
    try:
        with authorized_opener().open(req, timeout=240) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        details = error.read(4096).decode(errors='replace')
        raise RuntimeError(f'Emagr HTTP {error.code}: {details}') from error


def data_url(source):
    if source.startswith('data:image/'):
        return source
    path = Path(source)
    if not path.is_file() or path.stat().st_size > MAX_SOURCE_BYTES:
        raise ValueError('image source must be a local file below 15 MiB')
    mime = mimetypes.guess_type(path.name)[0]
    if mime not in ('image/png', 'image/jpeg', 'image/webp'):
        raise ValueError('unsupported image type')
    return 'data:' + mime + ';base64,' + base64.b64encode(path.read_bytes()).decode()


def main():
    parser = argparse.ArgumentParser(description='Agent bridge to Emagr')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('list')
    generate = commands.add_parser('generate')
    generate.add_argument('prompt')
    generate.add_argument('--size', default='1024x1024')
    for name in ('inspect', 'annotations', 'get'):
        cmd = commands.add_parser(name)
        cmd.add_argument('job_id' if name == 'get' else 'image_id')
    edit = commands.add_parser('edit')
    edit.add_argument('image_id')
    edit.add_argument('revision', type=int)
    edit.add_argument('annotation_id')
    for name in ('claim', 'renew', 'release'):
        cmd = commands.add_parser(name)
        cmd.add_argument('job_id')
    publish = commands.add_parser('publish')
    publish.add_argument('job_id')
    publish.add_argument('image_source')
    publish.add_argument('--parent-revision-id', default=None)
    args = parser.parse_args()

    if args.command == 'list':
        result = request('/v1/artifacts')
    elif args.command == 'generate':
        result = request('/v1/artifacts/generate', {'prompt': args.prompt, 'size': args.size})
    elif args.command == 'inspect':
        result = request(f'/v1/artifacts/{args.image_id}')
    elif args.command == 'annotations':
        result = request(f'/v1/artifacts/{args.image_id}/annotations')
    elif args.command == 'edit':
        job = request(f'/v1/artifacts/{args.image_id}/submissions', {
            'image_id': args.image_id, 'revision': args.revision,
            'annotation_ids': [args.annotation_id]})
        result = request(f"/v1/jobs/{job['id']}/process", {})
    elif args.command == 'get':
        result = request(f'/v1/jobs/{args.job_id}')
    elif args.command == 'claim':
        result = request(f'/v1/jobs/{args.job_id}/claim', {})
    elif args.command == 'renew':
        result = request(f'/v1/jobs/{args.job_id}/renew', {})
    elif args.command == 'release':
        result = request(f'/v1/jobs/{args.job_id}/release', {})
    else:
        result = request(f'/v1/jobs/{args.job_id}/publish', {
            'data_url': data_url(args.image_source),
            'parent_revision_id': args.parent_revision_id})
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (RuntimeError, ValueError, urllib.error.URLError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)

"""Hermes plugin: authenticated client for the Emagr visual workspace.

All mutations use a scoped agent bearer token. Notification delivery is never
treated as job completion; there is no acknowledgement endpoint that could
suppress further delivery without processing work.
"""
import json
import os
import stat
import threading
from pathlib import Path
import time
import urllib.error
import urllib.request

_ACKED_LOCALLY = set()


def base_url():
    return os.environ.get('EMAGR_URL', os.environ.get(
        'IMAGE_PRIMITIVE_URL', 'http://127.0.0.1:8769')).rstrip('/')


def token():
    """Read the scoped agent credential from env or a protected token file."""
    path = os.environ.get('EMAGR_AGENT_TOKEN_FILE', '')
    if path:
        target = Path(path).expanduser()
        mode = stat.S_IMODE(target.stat().st_mode)
        if mode & 0o077:
            raise RuntimeError('EMAGR_AGENT_TOKEN_FILE must not be group/world readable')
        value = target.read_text().strip()
    else:
        value = os.environ.get('EMAGR_AGENT_TOKEN', '')
    if not value:
        raise RuntimeError('EMAGR_AGENT_TOKEN (or EMAGR_AGENT_TOKEN_FILE) is required for Emagr API access')
    return value


def authorized_opener():
    """Token-bearing requests must never follow a redirect to another host."""
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            raise RuntimeError('unexpected redirect rejected for authenticated request')
    return urllib.request.build_opener(NoRedirect)


def api(path, payload=None):
    """Authenticated same-origin JSON client. No credentials are ever logged."""
    token_value = token()
    data = None if payload is None else json.dumps(payload).encode()
    headers = {'Authorization': 'Bearer ' + token_value}
    if data is not None:
        headers['Content-Type'] = 'application/json'
    request = urllib.request.Request(
        base_url() + path, data=data,
        method='POST' if data is not None else 'GET', headers=headers)
    with authorized_opener().open(request, timeout=30) as response:
        return json.load(response)


def register(ctx):
    def tool(name, description, properties, required, fn):
        schema = {'name': name, 'description': description, 'parameters': {
            'type': 'object', 'properties': properties, 'required': required}}

        def handler(params, **kwargs):
            del kwargs
            try:
                return json.dumps(fn(params or {}))
            except (ValueError, RuntimeError, urllib.error.URLError) as exc:
                return json.dumps({'success': False, 'error': str(exc)})

        ctx.register_tool(name=name, toolset='image_primitive', schema=schema,
                          handler=handler, description=description)

    def inbox(params):
        events = api('/v1/events?after=0').get('events', [])
        return {'events': [e for e in events if e.get('event_id') not in _ACKED_LOCALLY]}

    def acknowledge(params):
        # Local bookkeeping only. There is no server ack: a receipt is not a
        # processing result and must never stop event delivery.
        _ACKED_LOCALLY.add(params['event_id'])
        return {'success': True, 'locally_acknowledged': params['event_id'],
                'note': 'notification receipt only; job completion is tracked separately'}

    def detail(params):
        return api('/v1/artifacts/' + params['image_id'])

    def queue(params):
        return {'jobs': api('/v1/jobs').get('jobs', [])}

    def process(params):
        job = api('/v1/jobs/' + params['submission_id'] + '/process', {})
        return {'submission_id': params['submission_id'], 'status': job.get('status'),
                'started': job.get('started', False),
                'note': 'submission accepted; call image_review_wait before claiming completion'}

    def wait_for_result(params):
        job_id = params['submission_id']
        deadline = time.monotonic() + min(max(int(params.get('timeout_seconds', 120)), 1), 180)
        while True:
            job = api('/v1/jobs/' + job_id)
            if job.get('status') in ('completed', 'failed', 'cancelled') or \
                    time.monotonic() >= deadline:
                if job.get('error_code') == 'branch_conflict':
                    job['note'] = ('branch conflict: candidate was preserved but not adopted '
                                   'as the active branch head')
                return job
            time.sleep(2)

    def edit(params):
        artifact = api('/v1/artifacts/' + params['image_id'])
        if not any(a['id'] == params['annotation_id'] for a in artifact.get('annotations', [])):
            raise ValueError('annotation not found on artifact')
        job = api('/v1/artifacts/' + params['image_id'] + '/submissions', {
            'image_id': params['image_id'], 'revision': params['revision'],
            'annotation_ids': [params['annotation_id']]})
        api('/v1/jobs/' + job['id'] + '/process', {})
        return {'submission_id': job['id'], 'status': 'queued',
                'note': 'edit submitted; verify via image_review_wait and inspect the candidate',
                'artifact': artifact['id']}

    tool('image_feedback_inbox', 'List unacknowledged human feedback events from Emagr.',
         {}, [], inbox)
    tool('image_feedback_ack', 'Mark a delivered notification handled locally (not a job result).',
         {'event_id': {'type': 'string'}}, ['event_id'], acknowledge)
    tool('image_review_queue', 'List durable Emagr jobs and processing states.',
         {}, [], queue)
    tool('image_review_process', 'Claim and start an Emagr job; returns its current status.',
         {'submission_id': {'type': 'string'}}, ['submission_id'], process)
    tool('image_review_wait', 'Wait for an Emagr job terminal status; returns durable state.',
         {'submission_id': {'type': 'string'}, 'timeout_seconds': {'type': 'integer'}},
         ['submission_id'], wait_for_result)
    tool('image_artifact_inspect', 'Read an Emagr artifact, revisions and annotations.',
         {'image_id': {'type': 'string'}}, ['image_id'], detail)
    tool('image_annotation_edit', 'Submit a saved visual region comment as an Emagr edit job.',
         {'image_id': {'type': 'string'}, 'revision': {'type': 'integer'},
          'annotation_id': {'type': 'string'}},
         ['image_id', 'revision', 'annotation_id'], edit)

    # Explicit opt-in injection with a bound session. Delivery is a notification
    # receipt, never proof that the job was processed. Pending work is preserved
    # on failure and remains available through the inbox tool.
    if os.environ.get('EMAGR_AUTO_RELAY') == '1' or \
            os.environ.get('IMAGE_PRIMITIVE_AUTO_RELAY') == '1':
        def relay():
            session_key = os.environ.get('EMAGR_HERMES_SESSION_KEY', '')
            gateway_ok = os.environ.get('EMAGR_GATEWAY_INJECTION') == '1'
            if not session_key or not gateway_ok:
                return  # unauthorized or unbound: pull-only via the inbox tool
            while True:
                try:
                    for event in api('/v1/events?after=0').get('events', []):
                        event_id = event.get('event_id')
                        if not event_id or event_id in _ACKED_LOCALLY:
                            continue
                        message = ('Emagr feedback: ' + json.dumps(event) +
                                   '. Use image_review_queue / image_review_process / '
                                   'image_review_wait; delivery is not job completion.')
                        if ctx.inject_message(message, role='user', session_key=session_key):
                            _ACKED_LOCALLY.add(event_id)  # local only; no server ack
                except (OSError, ValueError, KeyError, TypeError):
                    pass  # keep pending work; never acknowledge failed delivery
                time.sleep(3)

        threading.Thread(target=relay, daemon=True, name='emagr-relay').start()

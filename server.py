#!/usr/bin/env python3
"""Loopback image artifact + annotation server (Python stdlib only)."""
import base64
import json
import os
import re
import threading
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("IMAGE_DATA_DIR", str(ROOT / "data"))).resolve()
WEB = ROOT / "workspace.html"
LOCK = threading.RLock()
MAX_BYTES = 15 * 1024 * 1024
ID_RE = re.compile(r"^[a-f0-9]{32}$")
SUPPORTED = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def queue_read():
    queue_file = DATA / 'submissions.json'
    return json.loads(queue_file.read_text()) if queue_file.exists() else []


def queue_write(queue):
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = DATA / 'submissions.tmp'
    tmp.write_text(json.dumps(queue, indent=2))
    tmp.replace(DATA / 'submissions.json')


def create_submission(image_id, revision, ids):
    with LOCK:
        meta = read_meta(image_id)
        require_revision(meta, revision)
        if not isinstance(ids, list) or not 1 <= len(ids) <= 20 or len(set(ids)) != len(ids):
            raise ApiError(400, '1-20 distinct annotation IDs required')
        matches = [a for a in meta['annotations'] if a['id'] in ids and a['revision'] == revision]
        if len(matches) != len(ids):
            raise ApiError(400, 'unknown or stale annotations')
        existing = {a for item in queue_read() for a in item['annotation_ids']
                    if item['status'] not in ('failed', 'cancelled')}
        if any(item_id in existing for item_id in ids):
            raise ApiError(409, 'annotation already submitted')
        job = {'id': uuid.uuid4().hex, 'image_id': image_id, 'revision': revision,
               'annotation_ids': ids, 'status': 'queued', 'notified_at': None,
               'created_at': utc_now(), 'updated_at': utc_now(), 'completed_annotation_ids': []}
        queue = queue_read()
        queue.append(job)
        queue_write(queue)
        return job


def update_submission(submission_id, *, status=None, notified=False, error=None, completed_id=None):
    with LOCK:
        queue = queue_read()
        job = next((item for item in queue if item['id'] == submission_id), None)
        if job is None:
            raise ApiError(404, 'submission not found')
        if status:
            job['status'] = status
        if notified:
            job['notified_at'] = utc_now()
        if error is not None:
            job['error'] = str(error)[:2000]
        if completed_id:
            job['completed_annotation_ids'].append(completed_id)
        job['updated_at'] = utc_now()
        queue_write(queue)
        return job


def append_edited_revision(image_id, annotation_id, source_revision):
    with LOCK:
        meta = read_meta(image_id)
        annotation = next((a for a in meta['annotations']
                           if a['id'] == annotation_id and a['revision'] == source_revision), None)
        if annotation is None:
            raise ApiError(404, 'original annotation not found')
        current = meta['revision']
        image = image_data_url(image_id, meta)
    output = adapter({'operation': 'edit', 'prompt': annotation['comment'],
                      'size': '1024x1024', 'image_data_url': image,
                      'mask_data_url': annotation.get('mask_data_url')})
    raw, mime = decode_image(output)
    with LOCK:
        meta = read_meta(image_id)
        if meta['revision'] != current:
            raise ApiError(409, 'image was revised during edit')
        revision = current + 1
        filename = f"{revision}{SUPPORTED[mime]}"
        (image_dir(image_id) / filename).write_bytes(raw)
        meta['revision'] = revision
        meta['operation'] = 'edit'
        meta['revisions'].append({'number': revision, 'file': filename, 'mime': mime,
                                  'source_annotation_ids': [annotation_id]})
        save_meta(image_id, meta)
        return present(meta)


def process_submission(submission_id):
    try:
        with LOCK:
            job = next((item for item in queue_read() if item['id'] == submission_id), None)
            if job is None or job['status'] not in ('queued', 'reserved'):
                raise ApiError(409, 'submission not queued')
            if read_meta(job['image_id'])['revision'] != job['revision']:
                raise ApiError(409, 'submission is stale: image changed')
            update_submission(submission_id, status='processing')
        for annotation_id in job['annotation_ids']:
            append_edited_revision(job['image_id'], annotation_id, job['revision'])
            update_submission(submission_id, completed_id=annotation_id)
        update_submission(submission_id, status='completed')
    except Exception as exc:
        update_submission(submission_id, status='failed', error=str(exc))


def process_reserved_submission(submission_id):
    process_submission(submission_id)


def recover_interrupted_submissions():
    with LOCK:
        queue = queue_read()
        changed = False
        for job in queue:
            if job['status'] in ('reserved', 'processing'):
                job['status'] = 'failed'
                job['error'] = 'Service restarted while processing; inspect revisions before resubmitting.'
                job['updated_at'] = utc_now()
                changed = True
        if changed:
            queue_write(queue)


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def decode_image(data_url):
    if not isinstance(data_url, str):
        raise ApiError(400, "data_url required")
    match = re.fullmatch(r"data:(image/(?:png|jpeg|webp));base64,([A-Za-z0-9+/=]+)", data_url)
    if not match or len(match.group(2)) > MAX_BYTES * 2:
        raise ApiError(400, "unsupported or excessive image data URL")
    try:
        raw = base64.b64decode(match.group(2), validate=True)
    except ValueError:
        raise ApiError(400, "invalid image base64")
    if not raw or len(raw) > MAX_BYTES:
        raise ApiError(413, "image too large or empty")
    mime = match.group(1)
    signatures = {"image/png": raw.startswith(b"\x89PNG\r\n\x1a\n"),
                  "image/jpeg": raw.startswith(b"\xff\xd8\xff"),
                  "image/webp": raw.startswith(b"RIFF") and raw[8:12] == b"WEBP"}
    if not signatures[mime]:
        raise ApiError(400, "image signature mismatch")
    return raw, mime


def image_dir(image_id):
    if not ID_RE.fullmatch(image_id):
        raise ApiError(404, "image not found")
    directory = DATA / image_id
    if not directory.is_dir():
        raise ApiError(404, "image not found")
    return directory


def read_meta(image_id):
    return json.loads((image_dir(image_id) / "meta.json").read_text())


def save_meta(image_id, meta):
    directory = image_dir(image_id)
    tmp = directory / "meta.tmp"
    tmp.write_text(json.dumps(meta, indent=2))
    tmp.replace(directory / "meta.json")


def new_image(data_url, prompt="", operation="import"):
    raw, mime = decode_image(data_url)
    with LOCK:
        image_id = uuid.uuid4().hex
        directory = DATA / image_id
        directory.mkdir(parents=True)
        ext = SUPPORTED[mime]
        filename = f"1{ext}"
        (directory / filename).write_bytes(raw)
        meta = {"id": image_id, "revision": 1, "prompt": prompt, "operation": operation,
                "revisions": [{"number": 1, "file": filename, "mime": mime}], "annotations": []}
        save_meta(image_id, meta)
        return present(meta)


def present(meta):
    result = dict(meta)
    result["url"] = f"/v1/images/{meta['id']}/revisions/{meta['revision']}"
    return result


def adapter(payload):
    provider = os.environ.get("IMAGE_PROVIDER", "cloudflare")
    if provider == "cloudflare":
        from cloudflare_adapter import run
        try:
            return run(payload)
        except ValueError as exc:
            raise ApiError(502, str(exc)) from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise ApiError(502, f"Cloudflare connection failed: {type(exc).__name__}") from exc
    if provider != "http":
        raise ApiError(500, "unsupported image provider")
    url = os.environ.get("IMAGE_ADAPTER_URL")
    if not url:
        raise ApiError(503, "IMAGE_ADAPTER_URL not configured")
    if urlparse(url).scheme not in ("http", "https"):
        raise ApiError(500, "invalid adapter URL")
    headers = {"Content-Type": "application/json"}
    if os.environ.get("IMAGE_ADAPTER_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["IMAGE_ADAPTER_TOKEN"]
    req = urllib.request.Request(url, json.dumps(payload).encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=180) as response:
            result = json.load(response)
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise ApiError(502, f"image adapter failed: {type(exc).__name__}")
    if not isinstance(result, dict) or "data_url" not in result:
        raise ApiError(502, "adapter returned no data_url")
    decode_image(result["data_url"])
    return result["data_url"]


def image_data_url(image_id, meta):
    item = meta["revisions"][-1]
    raw = (image_dir(image_id) / item["file"]).read_bytes()
    return f"data:{item['mime']};base64,{base64.b64encode(raw).decode()}"


def require_revision(meta, revision):
    if type(revision) is not int or revision != meta["revision"]:
        raise ApiError(409, "stale revision; reload before editing")


def pending_events():
    events = []
    for item in queue_read():
        if item['status'] == 'queued' and not item.get('notified_at'):
            events.append({'event_id': item['id'], 'submission_id': item['id'],
                           'image_id': item['image_id'], 'revision': item['revision'],
                           'annotation_ids': item['annotation_ids'],
                           'image_url': f"/v1/images/{item['image_id']}/revisions/{item['revision']}"})
    return events[:100]


class Handler(BaseHTTPRequestHandler):
    def respond(self, status, data):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length < 1 or length > MAX_BYTES * 3:
            raise ApiError(413, "invalid request size")
        try:
            value = json.loads(self.rfile.read(length))
        except (ValueError, UnicodeDecodeError):
            raise ApiError(400, "invalid JSON")
        if not isinstance(value, dict):
            raise ApiError(400, "object required")
        return value

    def dispatch(self, method):
        path = urlparse(self.path).path
        if method == "GET" and path == "/":
            data = WEB.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if method == "GET" and path == "/v1/images":
            items = [present(json.loads(p.read_text())) for p in DATA.glob("*/meta.json")]
            return self.respond(200, {"images": items[-100:]})
        if method == "GET" and path == "/v1/events":
            with LOCK:
                return self.respond(200, {"events": pending_events()})
        if method == 'GET' and path == '/v1/submissions':
            with LOCK:
                return self.respond(200, {'submissions': queue_read()[-100:]})
        if method == 'POST' and path == '/v1/submissions':
            body = self.body()
            return self.respond(201, create_submission(body.get('image_id', ''),
                                                        body.get('revision'), body.get('annotation_ids')))
        submission_action = re.fullmatch(r'/v1/submissions/([a-f0-9]{32})/(process|cancel)', path)
        if method == 'POST' and submission_action:
            submission_id, action = submission_action.groups()
            with LOCK:
                job = next((j for j in queue_read() if j['id'] == submission_id), None)
                if job is None:
                    raise ApiError(404, 'submission not found')
                if job['status'] != 'queued':
                    raise ApiError(409, 'submission is not queued')
                if action == 'cancel':
                    return self.respond(200, update_submission(submission_id, status='cancelled'))
                # Reserve queue ownership before starting the worker.
                update_submission(submission_id, status='reserved')
            threading.Thread(target=process_reserved_submission, args=(submission_id,), daemon=True).start()
            return self.respond(202, {'submission_id': submission_id, 'status': 'reserved'})
        ack = re.fullmatch(r"/v1/events/([a-f0-9]{32})/ack", path)
        if method == "POST" and ack:
            with LOCK:
                return self.respond(200, update_submission(ack.group(1), notified=True))
        if method == "POST" and path == "/v1/images/import":
            body = self.body()
            return self.respond(201, new_image(body.get("data_url"), operation="import"))
        if method == "POST" and path == "/v1/images/generate":
            body = self.body()
            prompt = body.get("prompt")
            if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 10000:
                raise ApiError(400, "valid prompt required")
            size = body.get("size", "1024x1024")
            if not re.fullmatch(r"[1-9][0-9]{1,3}x[1-9][0-9]{1,3}", str(size)):
                raise ApiError(400, "invalid size")
            return self.respond(201, new_image(adapter({"operation": "generate", "prompt": prompt, "size": size}), prompt, "generate"))

        match = re.fullmatch(r"/v1/images/([a-f0-9]{32})(?:/(annotations|edit|revisions/([0-9]+)))?", path)
        if not match:
            raise ApiError(404, "not found")
        image_id, action, number = match.groups()
        with LOCK:
            meta = read_meta(image_id)
            if method == "GET" and action is None:
                return self.respond(200, present(meta))
            if method == "GET" and action == "annotations":
                return self.respond(200, {"annotations": meta["annotations"], "revision": meta["revision"]})
            if method == "GET" and number:
                item = next((x for x in meta["revisions"] if x["number"] == int(number)), None)
                if item is None:
                    raise ApiError(404, "revision not found")
                raw = (image_dir(image_id) / item["file"]).read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", item["mime"])
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)
                return
            if method == "POST" and action == "annotations":
                body = self.body()
                require_revision(meta, body.get("revision"))
                entries = body.get("annotations")
                if not isinstance(entries, list) or not 1 <= len(entries) <= 20:
                    raise ApiError(400, "1-20 annotations required")
                created = []
                for entry in entries:
                    if not isinstance(entry, dict) or not isinstance(entry.get("comment"), str) or not entry["comment"].strip() or len(entry["comment"]) > 4000:
                        raise ApiError(400, "annotation comment required")
                    if "mask_data_url" in entry:
                        decode_image(entry["mask_data_url"])
                    created.append({"id": uuid.uuid4().hex, "revision": meta["revision"], "comment": entry["comment"], "mask_data_url": entry.get("mask_data_url")})
                meta["annotations"].extend(created)
                save_meta(image_id, meta)
                return self.respond(201, {"annotations": created})
            if method == "POST" and action == "edit":
                body = self.body()
                require_revision(meta, body.get("revision"))
                ids = body.get("annotation_ids")
                if not isinstance(ids, list) or not ids or len(ids) > 20:
                    raise ApiError(400, "annotation_ids required")
                selected = [a for a in meta["annotations"] if a["id"] in ids and a["revision"] == meta["revision"]]
                if len(selected) != len(set(ids)):
                    raise ApiError(400, "unknown or stale annotation")
                # One mask per request preserves precise selection semantics.
                if len(selected) != 1:
                    raise ApiError(400, "edit one annotation at a time")
                annotation = selected[0]
                output = adapter({"operation": "edit", "prompt": annotation["comment"],
                                  "size": "1024x1024",
                                  "image_data_url": image_data_url(image_id, meta),
                                  "mask_data_url": annotation["mask_data_url"]})
                raw, mime = decode_image(output)
                revision = meta["revision"] + 1
                filename = f"{revision}{SUPPORTED[mime]}"
                (image_dir(image_id) / filename).write_bytes(raw)
                meta["revision"] = revision
                meta["operation"] = "edit"
                meta["revisions"].append({"number": revision, "file": filename, "mime": mime, "source_annotation_ids": ids})
                save_meta(image_id, meta)
                return self.respond(201, present(meta))
        raise ApiError(405, "method not allowed")

    def do_GET(self):
        self.handle_method("GET")

    def do_POST(self):
        self.handle_method("POST")

    def handle_method(self, method):
        try:
            self.dispatch(method)
        except ApiError as exc:
            self.respond(exc.status, {"error": str(exc)})
        except Exception:
            self.respond(500, {"error": "internal server error"})


if __name__ == "__main__":
    DATA.mkdir(parents=True, exist_ok=True)
    recover_interrupted_submissions()
    port = int(os.environ.get("IMAGE_PORT", "8769"))
    print(f"Image Primitive: http://127.0.0.1:{port}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()

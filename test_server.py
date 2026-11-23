import base64
import tempfile
import unittest
import threading
import json
import http.client
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
import server

PNG = b'\x89PNG\r\n\x1a\n' + b'fake image payload'
DATA_URL = 'data:image/png;base64,' + base64.b64encode(PNG).decode()


class StorageTests(unittest.TestCase):
    def test_http_workspace_and_submission_endpoints(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(server, 'DATA', Path(temp)):
            listener = ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
            thread = threading.Thread(target=listener.serve_forever, daemon=True)
            thread.start()
            connection = http.client.HTTPConnection('127.0.0.1', listener.server_port)
            try:
                connection.request('GET', '/')
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                self.assertIn(b'Submit review to agent', response.read())
                connection.request('POST', '/v1/images/import', json.dumps({'data_url': DATA_URL}),
                                   {'Content-Type': 'application/json'})
                response = connection.getresponse()
                self.assertEqual(response.status, 201)
                image = json.loads(response.read())
                connection.request('POST', f"/v1/images/{image['id']}/annotations",
                                   json.dumps({'revision': 1, 'annotations': [{'comment': 'Test edit'}]}),
                                   {'Content-Type': 'application/json'})
                response = connection.getresponse()
                annotation = json.loads(response.read())['annotations'][0]
                connection.request('POST', '/v1/submissions',
                                   json.dumps({'image_id': image['id'], 'revision': 1,
                                               'annotation_ids': [annotation['id']]}),
                                   {'Content-Type': 'application/json'})
                response = connection.getresponse()
                self.assertEqual(response.status, 201)
                self.assertEqual(json.loads(response.read())['status'], 'queued')
                connection.request('GET', '/v1/events')
                response = connection.getresponse()
                self.assertEqual(len(json.loads(response.read())['events']), 1)
            finally:
                connection.close()
                listener.shutdown()
                listener.server_close()
                thread.join(timeout=2)
    def test_multi_annotation_submission_creates_ordered_revisions(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(server, 'DATA', Path(temp)):
            item = server.new_image(DATA_URL)
            meta = server.read_meta(item['id'])
            ids = ['a' * 32, 'b' * 32]
            meta['annotations'] = [
                {'id': entry, 'revision': 1, 'comment': 'modify '+entry[0], 'mask_data_url': None}
                for entry in ids]
            server.save_meta(item['id'], meta)
            job = server.create_submission(item['id'], 1, ids)
            self.assertEqual(server.pending_events()[0]['submission_id'], job['id'])
            with patch.object(server, 'adapter', return_value=DATA_URL):
                server.process_submission(job['id'])
            finished = next(x for x in server.queue_read() if x['id'] == job['id'])
            self.assertEqual(finished['status'], 'completed')
            self.assertEqual(finished['completed_annotation_ids'], ids)
            self.assertEqual(server.read_meta(item['id'])['revision'], 3)

    def test_roundtrip_and_revision_conflict(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(server, 'DATA', Path(temp)):
            item = server.new_image(DATA_URL)
            self.assertEqual(item['revision'], 1)
            self.assertEqual(server.read_meta(item['id'])['revision'], 1)
            self.assertTrue((Path(temp) / item['id'] / '1.png').exists())
            with self.assertRaises(server.ApiError) as error:
                server.require_revision(server.read_meta(item['id']), 2)
            self.assertEqual(error.exception.status, 409)

    def test_invalid_content_rejected(self):
        with self.assertRaises(server.ApiError):
            server.decode_image('data:image/png;base64,' + base64.b64encode(b'not png').decode())


if __name__ == '__main__':
    unittest.main()

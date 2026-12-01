# SPDX-License-Identifier: LGPL-3.0-or-later

"""Offline HTTP and Unix-socket regression tests for the administrator viewer."""
from contextlib import ExitStack
import http.client
import json
import socket
import sys
import tempfile
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch


class IdentityService(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.checks.append(self.headers.get('Authorization'))
        roles = {'Bearer sample-admin': ('active', 'admin'),
                 'Bearer sample-user': ('active', 'user'),
                 'Bearer inactive-admin': ('inactive', 'admin')}
        identity = roles.get(self.headers.get('Authorization'))
        if self.path != '/api/v1/auth/me' or identity is None:
            self.send_error(401)
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({'code': 0, 'data': {
            'status': identity[0], 'role': identity[1]}}).encode())

    def log_message(self, *args):
        pass


class ViewerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        contexts = ExitStack()
        cls.addClassCleanup(contexts.close)
        cls.work = Path(contexts.enter_context(tempfile.TemporaryDirectory()))
        cls.host = ThreadingHTTPServer(('localhost', 0), IdentityService)
        cls.host.checks = []
        cls.cfg = types.SimpleNamespace(
            origin='https://portal.example', slug='research-group', prefix='/_pelican/research-group/',
            group_id=7, group_label='Research <team>', data_dir=cls.work,
            socket_path=cls.work / 'agent.sock', bind_host='localhost', bind_port=0,
            auth_url=f'http://localhost:{cls.host.server_port}/api/v1/auth/me',
        )
        # Production configuration may be absent during discovery. Give this
        # suite isolated module instances and restore the caller's imports.
        settings = types.ModuleType('settings')
        settings.cfg = cls.cfg
        contexts.enter_context(patch.dict(sys.modules, {'settings': settings}))
        contexts.enter_context(patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]), *sys.path]))
        for name in ('viewer', 'manual_request', 'history_archive', 'render'):
            sys.modules.pop(name, None)
        import viewer
        import history_archive
        cls.viewer = viewer
        cls.archive = history_archive
        cls.server = viewer.ThreadingHTTPServer(('localhost', 0), viewer.Handler)
        cls.server.report_path = cls.work / 'report.json'
        cls.server.auth_url = cls.cfg.auth_url
        for server in (cls.host, cls.server):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            cls.addClassCleanup(server.server_close)
            cls.addClassCleanup(server.shutdown)

    def request(self, method, path, bearer=None, origins=(), payload=None):
        client = http.client.HTTPConnection('localhost', self.server.server_port, timeout=3)
        try:
            client.putrequest(method, path)
            if bearer is not None:
                client.putheader('Authorization', 'Bearer ' + bearer)
            for origin in origins:
                client.putheader('Origin', origin)
            body = json.dumps(payload).encode() if payload is not None else b''
            if method == 'POST':
                client.putheader('Content-Type', 'application/json')
                client.putheader('Content-Length', str(len(body)))
            client.endheaders(body)
            response = client.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            client.close()

    def test_reports_require_active_admin(self):
        for path in (self.viewer.NATIVE_PAGE, self.cfg.prefix + 'history',
                     self.cfg.prefix + 'report/' + 'f' * 32):
            for token, expected in ((None, 401), ('expired', 401), ('inactive-admin', 401),
                                    ('sample-user', 403)):
                with self.subTest(path=path, token=token):
                    status, headers, _ = self.request('GET', path, token)
                    self.assertEqual(status, expected)
                    self.assertIn('no-store', headers['Cache-Control'])

    def test_configured_routes_and_archive(self):
        day = '2026-01-15'
        ids = ['timer-' + day, 'timer-' + day + '-0800', 'timer-' + day + '-1300', 'f' * 32]
        batches = [{'date': day, 'started_at': day + 'T13:00:00+08:00', 'finished_at': None,
                    'run_id': key, 'source': 'timer' if key.startswith('timer-') else 'manual',
                    'status': 'complete', 'rows': [{'status': 'ok', 'account_name': 'Sample member',
                      'html': '<svg viewBox="0 0 20 20"><circle cx="10" cy="10" r="7"/></svg>'}]}
                   for key in ids]
        self.server.report_path.write_text(json.dumps(
            {'version': 1, 'group_id': self.cfg.group_id, 'model': 'sample-model', 'days': batches[:3]}))
        self.archive.archive_old(self.server.report_path, batches[3:])
        status, _, md = self.request('GET', self.viewer.NATIVE_PAGE, 'sample-admin')
        self.assertEqual(status, 200)
        for key in ids:
            self.assertIn((self.cfg.prefix + 'view/' + key).encode(), md)
            status, _, data = self.request('GET', self.cfg.prefix + 'report/' + key, 'sample-admin')
            self.assertEqual(status, 200)
            result = json.loads(data)
            self.assertEqual(result['group'], self.cfg.group_label)
            self.assertEqual(result['days'][0]['run_id'], key)
            row = result['days'][0]['rows'][0]
            self.assertEqual(row['account'], 'Sample member')
            self.assertIn('script-src', row['preview'])
        status, headers, page = self.request('GET', self.cfg.prefix)
        self.assertEqual(status, 200)
        self.assertIn("frame-ancestors 'self'", headers['Content-Security-Policy'])
        self.assertIn(b'data-menu="/custom/research-group"', page)
        self.assertIn(b'data-origin="https://portal.example"', page)
        self.assertIn(b'Research &lt;team&gt;', page)
        self.assertNotIn(b'Sample member', page)

    def test_foreign_missing_or_duplicate_origin_rejected_before_auth(self):
        count = len(self.host.checks)
        for origins in ((), ('null',), ('https://unrelated.example',),
                        (self.cfg.origin, 'https://unrelated.example')):
            status, _, _ = self.request('POST', self.cfg.prefix + 'run', 'sample-admin',
                                         origins, {'request_id': 'b' * 32})
            self.assertEqual(status, 403)
        self.assertEqual(count, len(self.host.checks))

    def test_manual_request_requires_active_admin_and_valid_id(self):
        path = self.cfg.prefix + 'run'
        origins = (self.cfg.origin,)
        for role, expected in ((None, 401), ('inactive-admin', 401), ('sample-user', 403)):
            status, _, _ = self.request('POST', path, role, origins, {'request_id': 'b' * 32})
            self.assertEqual(status, expected)
        for malformed in ({'request_id': 'no'}, {'request_id': 'b' * 32, 'token': 'extra'}):
            self.assertEqual(self.request('POST', path, 'sample-admin', origins, malformed)[0], 400)

    def test_account_retry_rejects_invalid_targets_and_forwards_only_keys(self):
        path = self.cfg.prefix + 'run'
        origin = (self.cfg.origin,)
        payload = {'request_id': 'b' * 32, 'run_id': 'timer-2030-01-02-1300', 'account_key': 'account-3'}
        self.assertEqual(self.request('POST', path, 'sample-user', origin, payload)[0], 403)
        self.assertEqual(self.request('POST', path, 'sample-admin', origin,
                                      {**payload, 'account_key': 'account-3\nextra'})[0], 400)
        self.assertEqual(self.request('POST', path, 'sample-admin', origin,
                                      {**payload, 'run_id': 'timer-2030-02-31-1300'})[0], 400)
        from manual_request import socket as runner_socket
        original = runner_socket.socket
        with patch.object(runner_socket, 'socket') as factory:
            worker_conn = MagicMock()
            worker_conn.__enter__.return_value = worker_conn
            worker_conn.makefile.return_value.__enter__.return_value.readline.return_value = b'ineligible\n'
            factory.side_effect = lambda family=socket.AF_INET, *args, **kwargs: (
                worker_conn if family == socket.AF_UNIX else original(family, *args, **kwargs))
            self.assertEqual(self.request('POST', path, 'sample-admin', origin, payload)[0], 422)
            worker_conn.sendall.assert_called_once_with(
                f"{payload['request_id']} {payload['run_id']} {payload['account_key']}\n".encode())

    def test_only_request_id_is_delivered_to_local_runner(self):
        request_id = 'b' * 32
        observed = []
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(self.cfg.socket_path))
            listener.listen()
            listener.settimeout(3)

            def runner():
                for reply in (b'accepted\n', b'busy\n'):
                    client, _ = listener.accept()
                    with client, client.makefile('rb') as stream:
                        observed.append(stream.readline(128))
                        client.sendall(reply)

            thread = threading.Thread(target=runner, daemon=True)
            thread.start()
            try:
                for expected in (202, 409):
                    status, _, data = self.request('POST', self.cfg.prefix + 'run', 'sample-admin',
                                                   (self.cfg.origin,), {'request_id': request_id})
                    self.assertEqual(status, expected)
                    if status == 202:
                        self.assertEqual(json.loads(data), {'state': 'accepted', 'run_id': request_id})
            finally:
                thread.join(4)
                self.cfg.socket_path.unlink(missing_ok=True)
        self.assertEqual(observed, [(request_id + '\n').encode()] * 2)


if __name__ == '__main__':
    unittest.main()

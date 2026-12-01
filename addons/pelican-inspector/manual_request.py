# SPDX-License-Identifier: LGPL-3.0-or-later

"""Authenticated HTTP entry point for an on-demand SVG inspection."""
import json
import re
import socket

from settings import cfg

RUN_PATH = cfg.prefix + 'run'
MANUAL_ID = re.compile(r'[0-9a-f]{32}')


def handle_post(handler, admin_status):
    def reply(status, **data):
        handler.send(status, json.dumps(data).encode())

    if handler.path != RUN_PATH:
        return reply(404)
    if handler.headers.get_all('Origin') != [cfg.origin]:
        return reply(403)
    status = admin_status(handler.headers.get('Authorization'), handler.server.auth_url)
    if status != 200:
        return reply(status)
    if handler.headers.get_content_type() != 'application/json':
        return reply(415)
    length = handler.headers.get('Content-Length', '')
    if not re.fullmatch(r'[0-9]{1,3}', length) or not 0 < int(length) <= 256:
        return reply(400)
    try:
        body = json.loads(handler.rfile.read(int(length)))
    except (ValueError, RecursionError):
        return reply(400)
    if not isinstance(body, dict) or set(body) != {'request_id'}:
        return reply(400)
    run_id = body['request_id']
    if not isinstance(run_id, str) or not MANUAL_ID.fullmatch(run_id):
        return reply(400)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(12)
            client.connect(str(cfg.socket_path))
            client.sendall(run_id.encode('ascii') + b'\n')
            with client.makefile('rb') as response:
                state = response.readline(32).strip()
    except OSError:
        return reply(503, state='unavailable')
    if state == b'accepted':
        return reply(202, state='accepted', run_id=run_id)
    if state == b'busy':
        return reply(409, state='busy')
    return reply(503, state='unavailable')

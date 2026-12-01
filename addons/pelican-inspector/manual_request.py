# SPDX-License-Identifier: LGPL-3.0-or-later

"""Authenticated HTTP entry point for an on-demand SVG inspection."""
import json
import re
import socket

from history_archive import valid_run_id

from settings import cfg

RUN_PATH = cfg.prefix + 'run'
MANUAL_ID = re.compile(r'[0-9a-f]{32}')
ACCOUNT_KEY = re.compile(r'[A-Za-z]+-[1-9][0-9]{0,18}')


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
    if not isinstance(body, dict) or body.keys() not in (
            {'request_id'}, {'request_id', 'run_id', 'account_key'}):
        return reply(400)
    run_id = body['request_id']
    if not isinstance(run_id, str) or not MANUAL_ID.fullmatch(run_id):
        return reply(400)
    parts = [run_id]
    if 'run_id' in body:
        target, account = body['run_id'], body['account_key']
        if not valid_run_id(target) or not isinstance(account, str) or not ACCOUNT_KEY.fullmatch(account):
            return reply(400)
        parts.extend((target, account))
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(12)
            client.connect(str(cfg.socket_path))
            client.sendall((' '.join(parts) + '\n').encode('ascii'))
            with client.makefile('rb') as response:
                state = response.readline(32).strip()
    except OSError:
        return reply(503, state='unavailable')
    if state == b'accepted':
        return reply(202, state='accepted', run_id=run_id)
    if state == b'ineligible':
        return reply(422, state='ineligible')
    if state == b'busy':
        return reply(409, state='busy')
    return reply(503, state='unavailable')

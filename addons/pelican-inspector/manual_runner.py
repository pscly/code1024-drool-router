# SPDX-License-Identifier: LGPL-3.0-or-later

"""Handle one request delivered by the permission-restricted systemd socket."""
import fcntl
import socket

import worker
from history_archive import valid_run_id
from manual_request import ACCOUNT_KEY, MANUAL_ID


def execute(connection, data_dir):
    connection.settimeout(5)
    with connection.makefile('rb') as request:
        line = request.readline(128)
    try:
        parts = line.decode('ascii').removesuffix('\n').split(' ')
    except UnicodeError:
        parts = []
    if (not line.endswith(b'\n') or len(parts) not in (1, 3) or not MANUAL_ID.fullmatch(parts[0])
            or (len(parts) == 3 and (not valid_run_id(parts[1]) or not ACCOUNT_KEY.fullmatch(parts[2])))):
        connection.sendall(b'invalid\n')
        return
    request_id = parts[0]
    report_path = data_dir / 'report.json'

    def accepted():
        # A disconnected browser may retry the same ID. Finish the persisted run.
        try:
            connection.sendall(b'accepted\n')
        except OSError:
            pass

    with (data_dir / '.worker.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            runs = worker.load_report(report_path)['days']
            if len(parts) == 1:
                registered = any(d.get('run_id') == request_id for d in runs)
            else:
                target, account_key = parts[1:]
                registered = any(
                    row.get('account') == account_key and request_id in row.get('retry_requests', [])
                    for day in runs if (day.get('run_id') or 'timer-' + day['date']) == target
                    for row in day['rows']
                )
            if registered:
                accepted()
            else:
                connection.sendall(b'busy\n')
            return
        if len(parts) == 1:
            worker.collect(report_path, manual_id=request_id, on_started=accepted)
        elif not worker.retry_account(report_path, *parts[1:], request_id, accepted):
            connection.sendall(b'ineligible\n')


if __name__ == '__main__':
    with socket.socket(fileno=0) as client:
        execute(client, worker.DATA)

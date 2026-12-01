# SPDX-License-Identifier: LGPL-3.0-or-later

"""Handle one request delivered by the permission-restricted systemd socket."""
import fcntl
import socket

import worker
from manual_request import MANUAL_ID


def execute(connection, data_dir):
    connection.settimeout(5)
    with connection.makefile('rb') as request:
        line = request.readline(34)
    try:
        run_id = line.decode('ascii').removesuffix('\n')
    except UnicodeError:
        run_id = ''
    if len(line) != 33 or not line.endswith(b'\n') or not MANUAL_ID.fullmatch(run_id):
        connection.sendall(b'invalid\n')
        return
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
            if any(d.get('run_id') == run_id for d in runs):
                accepted()
            else:
                connection.sendall(b'busy\n')
            return
        worker.collect(report_path, manual_id=run_id, on_started=accepted)


if __name__ == '__main__':
    with socket.socket(fileno=0) as client:
        execute(client, worker.DATA)

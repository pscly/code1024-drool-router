# SPDX-License-Identifier: LGPL-3.0-or-later

"""Render systemd units and an Nginx include for one inspection group."""
import argparse
import re
from pathlib import Path
from textwrap import dedent


def units(slug, port):
    if len(slug) > 23 or not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", slug):
        raise ValueError("Invalid instance slug")
    if not 1024 <= port <= 65535:
        raise ValueError("Invalid port")
    base = f"pelican-{slug}"
    data = f"/var/lib/pelican-inspector/{slug}"
    common = dedent(f"""\
        WorkingDirectory=/opt/pelican-inspector
        EnvironmentFile=/etc/pelican-inspector/{slug}.env
        Environment=PYTHONDONTWRITEBYTECODE=1
        UMask=0077
        NoNewPrivileges=yes
        PrivateTmp=yes
        ProtectHome=yes
        ProtectSystem=strict
        """)
    python = "/opt/pelican-inspector/.venv/bin/python"
    worker = common + f"ReadWritePaths={data}\n"
    files = {
        f"{base}-view.service": (
            f"[Unit]\nDescription=Inspection gallery ({slug})\n\n[Service]\n"
            f"User={base}\nGroup={base}\n{common}ExecStart={python} viewer.py\n"
            "Restart=on-failure\n\n[Install]\nWantedBy=multi-user.target\n"),
        f"{base}-manual.socket": (
            f"[Unit]\nDescription=Manual inspection trigger ({slug})\n\n[Socket]\n"
            f"ListenStream=/run/pelican-inspector-{slug}.sock\nSocketGroup={base}\n"
            "SocketMode=0660\nAccept=yes\nRemoveOnStop=yes\n\n[Install]\nWantedBy=sockets.target\n"),
        f"{base}-manual@.service": (
            f"[Unit]\nDescription=Manual inspection ({slug})\n\n[Service]\n"
            f"{worker}StandardInput=socket\nStandardOutput=journal\n"
            f"StandardError=journal\nExecStart={python} manual_runner.py\n"),
    }
    for slot in ("0800", "1300"):
        name = f"{base}-{slot}"
        files[name + ".service"] = (
            f"[Unit]\nDescription=Scheduled inspection ({slug} {slot})\n\n[Service]\n"
            f"Type=oneshot\nTimeoutStartSec=infinity\n{worker}ExecStart={python} worker.py --slot {slot}\n")
        files[name + ".timer"] = (
            f"[Unit]\nDescription=Inspection timer ({slug} {slot})\n\n[Timer]\n"
            f"OnCalendar=*-*-* {slot[:2]}:{slot[2:]}:00 Asia/Shanghai\n"
            "AccuracySec=1s\nPersistent=true\n\n[Install]\nWantedBy=timers.target\n")
    locations = [f"= /api/v1/pages/{slug}", f"^~ /_pelican/{slug}/"]
    files[base + ".nginx.conf"] = "\n".join(
        f"location {location} {{\n"
        f"    proxy_pass http://127.0.0.1:{port};\n"
        "    proxy_set_header Authorization $http_authorization;\n"
        "    proxy_set_header Origin $http_origin;\n"
        '    proxy_set_header Cookie "";\n'
        "    proxy_cache off;\n"
        "}\n" for location in locations)
    return files


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("slug")
    parser.add_argument("port", type=int)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    result = units(args.slug, args.port)
    args.output.mkdir(parents=True, exist_ok=True)
    for name, content in result.items():
        (args.output / name).write_text(content, encoding="utf-8")

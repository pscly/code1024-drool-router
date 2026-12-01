# SPDX-License-Identifier: LGPL-3.0-or-later

"""Per-instance configuration shared by the viewer and the worker."""
import ipaddress
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


def required(name):
    value = os.environ.get("PELICAN_" + name, "").strip()
    if not value or any(ord(ch) < 32 for ch in value):
        raise ValueError("Set PELICAN_" + name)
    return value


def instance_slug(value):
    if not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", value) or len(value) > 23:
        raise ValueError("Use a lowercase instance slug of up to 23 letters, digits and hyphens")
    return value


def web_endpoints():
    origin = required("ORIGIN")
    web = urlsplit(origin)
    if (web.scheme != "https" or not web.hostname or web.username is not None or
            origin != f"https://{web.netloc}" or "\\" in origin or any(ch.isspace() for ch in origin)):
        raise ValueError("PELICAN_ORIGIN must be a bare HTTPS origin")
    auth = required("AUTH_URL")
    endpoint = urlsplit(auth)
    try:
        loopback = ipaddress.ip_address(endpoint.hostname or "").is_loopback
    except ValueError:
        loopback = False
    trusted = ((endpoint.scheme == "https" and endpoint.netloc == web.netloc)
               or (loopback and endpoint.scheme in {"http", "https"}))
    if (not trusted or endpoint.username is not None or endpoint.query or endpoint.fragment
            or endpoint.path != "/api/v1/auth/me" or "\\" in auth):
        raise ValueError("Use /api/v1/auth/me on the gateway origin or a loopback address")
    return origin, auth


@dataclass(frozen=True)
class Settings:
    slug: str
    group_id: int
    group_label: str
    model: str
    origin: str
    auth_url: str
    bind_port: int
    pg_container: str
    pg_database: str
    pg_user: str

    @property
    def bind_host(self):
        return "127.0.0.1"

    @property
    def data_dir(self):
        return Path("/var/lib/pelican-inspector") / self.slug

    @property
    def socket_path(self):
        return Path(f"/run/pelican-inspector-{self.slug}.sock")

    @property
    def prefix(self):
        return f"/_pelican/{self.slug}/"

    @classmethod
    def from_environment(cls):
        slug = instance_slug(required("SLUG"))
        group_id = int(required("GROUP_ID"))
        port = int(required("BIND_PORT"))
        if not (0 < group_id < 2**63 and 1024 <= port <= 65535):
            raise ValueError("Invalid group ID or viewer port")
        origin, auth = web_endpoints()
        return cls(slug, group_id, required("GROUP_LABEL"), required("MODEL"), origin, auth,
                   port, required("PG_CONTAINER"), required("PG_DATABASE"), required("PG_USER"))


cfg = Settings.from_environment()

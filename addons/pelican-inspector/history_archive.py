# SPDX-License-Identifier: LGPL-3.0-or-later

"""Durable full-run archive for the viewer and collector."""

import fcntl
import json
import os
import re
import tempfile
from datetime import date
from pathlib import Path


_TIMER_PATTERN = r"timer-([0-9]{4}-[0-9]{2}-[0-9]{2})(?:-(?:0800|1300))?"
RUN_PATTERN = rf"(?:{_TIMER_PATTERN}|[0-9a-f]{{32}})"
_INDEX = "index.json"
_KEYS = {"date", "run_id", "source", "started_at", "finished_at", "status", "rows_count"}


def valid_run_id(value, expected_day=None):
    if not isinstance(value, str):
        return False
    if re.fullmatch(r"[0-9a-f]{32}", value):
        return True
    match = re.fullmatch(_TIMER_PATTERN, value)
    if not match:
        return False
    try:
        date.fromisoformat(match.group(1))
    except ValueError:
        return False
    return expected_day is None or expected_day == match.group(1)


def _validate_meta(meta):
    if not isinstance(meta, dict) or set(meta) != _KEYS or not valid_run_id(meta["run_id"], meta["date"]):
        raise ValueError("INVALID_ARCHIVE_METADATA")
    day = meta["date"]
    if not isinstance(day, str) or date.fromisoformat(day).isoformat() != day:
        raise ValueError("INVALID_ARCHIVE_DATE")
    timer = meta["run_id"].startswith("timer-")
    if meta["source"] != ("timer" if timer else "manual"):
        raise ValueError("INVALID_ARCHIVE_SOURCE")
    if (not isinstance(meta["status"], str) or not meta["status"]
            or type(meta["rows_count"]) is not int or meta["rows_count"] < 0
            or any(meta[k] is not None and not isinstance(meta[k], str) for k in ("started_at", "finished_at"))):
        raise ValueError("INVALID_ARCHIVE_METADATA")


def _summary(batch):
    if not isinstance(batch, dict) or not isinstance(batch.get("rows"), list):
        raise ValueError("INVALID_ARCHIVE_RECORD")
    meta = {k: batch.get(k) for k in _KEYS if k != "rows_count"}
    meta["rows_count"] = len(batch["rows"])
    _validate_meta(meta)
    return meta


def _read(path):
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


def _atomic_json(path, value, gid):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=".new-", delete=False) as handle:
        tmp = Path(handle.name)
        try:
            os.fchown(handle.fileno(), -1, gid)
            os.fchmod(handle.fileno(), 0o640)
            json.dump(value, handle, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def _order(meta):
    return meta["date"], meta["started_at"] or "", meta["run_id"]


def archived_index(report_path):
    """Read the small manifest only. Its replacement is atomic for readers."""
    try:
        rows = _read(Path(report_path).parent / "history" / _INDEX)
    except FileNotFoundError:
        return []
    if not isinstance(rows, list):
        raise ValueError("INVALID_ARCHIVE_INDEX")
    for meta in rows:
        _validate_meta(meta)
    if len({m["run_id"] for m in rows}) != len(rows):
        raise ValueError("DUPLICATE_ARCHIVE_ID")
    return sorted(rows, key=_order, reverse=True)


def archived_run(report_path, run_id):
    """Read a requested history record without loading any other artwork."""
    if not valid_run_id(run_id):
        return None
    try:
        batch = _read(Path(report_path).parent / "history" / (run_id + ".json"))
    except FileNotFoundError:
        return None
    if _summary(batch)["run_id"] != run_id:
        raise ValueError("ARCHIVE_ID_MISMATCH")
    return batch


def archive_old(report_path, expired_days):
    """Archive complete batch contents before the caller evicts them from the live report."""
    if not expired_days:
        return
    parent = Path(report_path).parent
    history = parent / "history"
    gid = parent.stat().st_gid
    history.mkdir(mode=0o750, exist_ok=True)
    folder = os.open(history, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(folder, fcntl.LOCK_EX)
        os.fchown(folder, -1, gid)
        os.fchmod(folder, 0o750)
        previous = archived_index(report_path)
        by_id = {m["run_id"]: m for m in previous}
        for batch in expired_days:
            meta = _summary(batch)
            run_id = meta["run_id"]
            existing = archived_run(report_path, run_id)
            if existing is not None and existing != batch:
                raise ValueError("ARCHIVE_RECORD_CONFLICT")
            if run_id in by_id and by_id[run_id] != meta:
                raise ValueError("ARCHIVE_METADATA_CONFLICT")
            if existing is None:
                _atomic_json(history / (run_id + ".json"), batch, gid)
            by_id[run_id] = meta
        # First make all full records durable, then publish the new manifest.
        os.fsync(folder)
        manifest = sorted(by_id.values(), key=_order, reverse=True)
        if manifest != previous:
            _atomic_json(history / _INDEX, manifest, gid)
        os.fsync(folder)
        parent_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
    finally:
        os.close(folder)

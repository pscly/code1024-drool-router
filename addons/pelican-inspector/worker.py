# SPDX-License-Identifier: LGPL-3.0-or-later

"""Collect scheduled or manually requested SVG samples for one configured group."""
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import history_archive
import probe
from settings import cfg


DATA = cfg.data_dir
SHANGHAI = ZoneInfo("Asia/Shanghai")
SLOTS = ("0800", "1300")
# Keep this membership clause identical for inventory and immediate preflight.
MEMBERS = """
FROM account_groups ag JOIN groups g ON g.id = ag.group_id
JOIN accounts a ON a.id = ag.account_id
LEFT JOIN proxies p ON p.id = a.proxy_id
WHERE ag.group_id = :'group_id'::bigint AND g.platform = 'openai' AND g.status = 'active'
  AND g.deleted_at IS NULL
  AND a.deleted_at IS NULL
"""

INVENTORY_SQL = """
SELECT COALESCE(json_agg(json_build_object('id',a.id,'name',a.name)
                         ORDER BY a.id), '[]'::json)
""" + MEMBERS
SNAPSHOT_SQL = """
SELECT CASE
 WHEN a.platform IS DISTINCT FROM 'openai' OR a.type IS DISTINCT FROM 'oauth'
   THEN json_build_object('skip','UNSUPPORTED_ACCOUNT')
 WHEN NULLIF(btrim(a.credentials->>'base_url'), '') IS NOT NULL
   OR NULLIF(btrim(a.extra->>'base_url'), '') IS NOT NULL
   OR COALESCE(a.credentials->'header_overrides','null'::jsonb) NOT IN ('null','{}','[]','""')
   OR COALESCE(a.extra->'header_overrides','null'::jsonb) NOT IN ('null','{}','[]','""')
   THEN json_build_object('skip','CUSTOM_UPSTREAM_UNSUPPORTED')
 WHEN a.status IS DISTINCT FROM 'active' OR a.schedulable IS NOT TRUE THEN json_build_object('skip','ACCOUNT_INACTIVE')
 WHEN a.auto_pause_on_expired IS TRUE AND a.expires_at <= now() THEN json_build_object('skip','ACCOUNT_EXPIRED')
 WHEN a.rate_limit_reset_at > now() OR a.overload_until > now()
   OR a.temp_unschedulable_until > now() THEN json_build_object('skip','ACCOUNT_UNAVAILABLE')
 WHEN p.id IS NULL OR p.status IS DISTINCT FROM 'active' OR p.deleted_at IS NOT NULL THEN json_build_object('skip','PROXY_UNAVAILABLE')
 WHEN p.expires_at <= now() THEN json_build_object('skip','PROXY_EXPIRED')
 WHEN jsonb_typeof(a.credentials->'model_mapping') NOT IN ('object', 'null')
   OR COALESCE((a.credentials->'model_mapping')->> :'probe_model', :'probe_model') <> :'probe_model'
   THEN json_build_object('skip','MODEL_MAPPING_MISMATCH')
 ELSE json_build_object(
   'account',json_build_object('id',a.id,'platform',a.platform,'type',a.type,'proxy_id',a.proxy_id,
     'credentials',json_build_object('access_token',a.credentials->>'access_token',
       'chatgpt_account_id',a.credentials->>'chatgpt_account_id')),
   'proxy',json_build_object('id',p.id,'protocol',p.protocol,'host',p.host,'port',p.port,
     'username',p.username,'password',p.password,'status',p.status))
 END """ + MEMBERS + " AND a.id = :'account_id'::bigint"


class ReadError(RuntimeError):
    pass


def read_db(sql: str, account_id: int = 0):
    # No supplied credentials, account data, or endpoint ever enter argv or logs.
    cmd = [
        "docker", "exec", "-i", "--", cfg.pg_container, "psql", "-w", "-XqAt",
        "-v", "ON_ERROR_STOP=1", "-U", cfg.pg_user, "-d", cfg.pg_database,
        "-v", f"group_id={cfg.group_id}", "-v", f"probe_model={cfg.model}",
        "-v", f"account_id={account_id}",
    ]
    query = "BEGIN READ ONLY; SET LOCAL statement_timeout='5s';\n" + sql + ";\nCOMMIT;\n"
    try:
        result = subprocess.run(cmd, input=query, capture_output=True, text=True,
                                timeout=15, check=True)
        value = result.stdout.strip()
        return json.loads(value) if value else None
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ReadError("DATABASE_READ_FAILED") from None


def now() -> datetime:
    return datetime.now(SHANGHAI)


def stamp() -> str:
    return now().isoformat(timespec="seconds")


def new_report() -> dict:
    return {"version": 1, "group": cfg.group_label, "group_id": cfg.group_id,
            "timezone": "Asia/Shanghai", "model": probe.MODEL, "days": []}


def load_report(path: Path) -> dict:
    try:
        with path.open(encoding="utf-8") as handle:
            report = json.load(handle)
    except FileNotFoundError:
        return new_report()
    if report.get("version") != 1 or report.get("group_id") != cfg.group_id or not isinstance(report.get("days"), list):
        raise ValueError("INVALID_REPORT")
    return report


def save_report(report: dict, path: Path) -> None:
    report["updated_at"] = stamp()
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=".report-", delete=False) as handle:
        tmp = Path(handle.name)
        try:
            # Directory can be owned by the viewer's primary/supplementary group.
            os.fchown(handle.fileno(), -1, path.parent.stat().st_gid)
            os.fchmod(handle.fileno(), 0o640)
            json.dump(report, handle, ensure_ascii=False, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(tmp, path)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            tmp.unlink(missing_ok=True)


def new_row(account_id: int, account_name: str) -> dict:
    return {"account": f"account-{account_id}", "account_name": account_name, "status": "pending", "score": None, "duration_ms": None,
            "finished_at": None, "input_tokens": None, "output_tokens": None, "proxy_id": None,
            "code": None, "html": None}


def mark_interrupted(day: dict) -> None:
    for row in day["rows"]:
        if row["status"] == "running":
            row.update(status="interrupted", finished_at=stamp(), code="PREVIOUS_RUN_INTERRUPTED")


def finish_day(day: dict) -> None:
    states = [row["status"] for row in day["rows"]]
    if not states:
        day["status"] = "failed"
        day["code"] = day.get("code") or "NO_GROUP_ACCOUNTS"
    elif all(s in {"ok", "review"} for s in states):
        day["status"] = "complete"
    elif any(s in {"ok", "review"} for s in states):
        day["status"] = "partial"
    else:
        day["status"] = "failed"
    day["finished_at"] = stamp()


def valid_manual_id(request_id: str) -> bool:
    return isinstance(request_id, str) and bool(re.fullmatch("[a-f0-9]{32}", request_id))


def prepare_history(path: Path, report: dict, today: date, selected_id: str) -> None:
    oldest = today - timedelta(days=6)
    expired = []
    recent = []
    seen = set()
    for run in report["days"]:
        # Before manual triggers, each day had exactly one scheduled run.
        run.setdefault("source", "timer")
        if run["source"] == "timer":
            legacy_id = "timer-" + run["date"]
            run.setdefault("run_id", legacy_id)
            if run["run_id"] not in (legacy_id, *(f"{legacy_id}-{slot}" for slot in SLOTS)):
                raise ValueError("INVALID_SCHEDULED_ID")
        elif run["source"] != "manual" or not valid_manual_id(run.get("run_id")):
            raise ValueError("INVALID_MANUAL_ID")
        if run["run_id"] in seen:
            raise ValueError("DUPLICATE_RUN_ID")
        seen.add(run["run_id"])
        run.setdefault("started_at", None)
        mark_interrupted(run)
        if date.fromisoformat(run["date"]) < oldest:
            expired.append(run)
        else:
            recent.append(run)
        # We hold the sole worker lock. A different running row cannot be live.
        if run["date"] < today.isoformat():
            pending = [row for row in run["rows"] if row["status"] == "pending"]
            for row in pending:
                row.update(status="skipped", finished_at=stamp(), code="MISSED_WINDOW")
            if pending or run["status"] == "running":
                finish_day(run)
        elif run["status"] == "running" and run["run_id"] != selected_id:
            finish_day(run)
            if not run["rows"] or any(row["status"] == "pending" for row in run["rows"]):
                run["code"] = "PREVIOUS_RUN_INTERRUPTED"
    if expired:
        # Freeze normalized rows before archiving. A crash after the archive commits
        # and before the prune must replay identical content, including timestamps.
        save_report(report, path)
        history_archive.archive_old(path, expired)
        report["days"] = recent


def collect(path: Path, manual_id: str | None = None,
            on_started: Callable[[], None] | None = None, *,
            slot: str | None = None, scheduled_at: datetime | None = None) -> int:
    """Caller owns the exclusive worker lock through the entire invocation.

    on_started is called after durable registration (also for duplicate requests).
    No database read or model request occurs before this synchronous callback.
    """
    moment = now()
    today = moment.date()
    if manual_id is not None:
        if not valid_manual_id(manual_id) or slot is not None or scheduled_at is not None:
            raise ValueError("INVALID_MANUAL_ID")
        run_id = manual_id
    else:
        if slot is not None and slot not in SLOTS:
            raise ValueError("INVALID_SLOT")
        # Capture the intended day before blocking on the shared lock. A delayed
        # activation must never bill tomorrow or claim a future slot after reboot.
        requested = (scheduled_at or moment).astimezone(SHANGHAI)
        due = requested.strftime("%H%M")
        if slot is None:
            slot = next((s for s in reversed(SLOTS) if s <= due), None)
        if requested.date() != today or slot is None or due < slot:
            return 0
        legacy_id = "timer-" + today.isoformat()
        run_id = legacy_id + "-" + slot
    report = load_report(path)
    if slot == "0800":
        # A legacy once-daily run occupies today's morning slot. Keep its existing ID
        # and results, including row-level deduplication when it was interrupted.
        old_morning = any(
            r["date"] == today.isoformat() and r.get("source", "timer") == "timer"
            and r.get("run_id", legacy_id) == legacy_id for r in report["days"]
        )
        if old_morning and not any(r.get("run_id") == run_id for r in report["days"]):
            run_id = legacy_id
    prepare_history(path, report, today, run_id)
    day = next((run for run in report["days"] if run["run_id"] == run_id), None)
    if day is None and manual_id is not None:
        archived = history_archive.archived_run(path, manual_id)
        if archived is not None:
            save_report(report, path)
            if on_started is not None:
                on_started()
            return 0 if archived["status"] == "complete" else 1
    parameters = test_parameters()
    if day is None:
        day = {**parameters, "date": today.isoformat(), "run_id": run_id,
               "source": "manual" if manual_id else "timer", "started_at": stamp(),
               "finished_at": None, "status": "running", "code": None, "rows": []}
        if slot is not None:
            day["slot"] = slot
        report["days"].insert(0, day)
    retry_codes = {"DATABASE_READ_FAILED", "NO_GROUP_ACCOUNTS", "PREVIOUS_RUN_INTERRUPTED"}
    done = day["date"] != today.isoformat() or (
        day["finished_at"] and day.get("code") not in retry_codes
    )
    if not done and any(day.get(key) != value for key, value in parameters.items()):
        # The previous configuration may already have produced results in this run.
        # Keep them intact and forbid resuming the same ID with a different task.
        for row in day["rows"]:
            if row["status"] == "pending":
                row.update(status="skipped", code="TEST_PARAMETERS_CHANGED", finished_at=stamp())
        finish_day(day)
        if day["status"] != "complete":
            day["code"] = "TEST_PARAMETERS_CHANGED"
        done = True
    if not done:
        day.update(status="running", code=None, finished_at=None)
    save_report(report, path)
    if on_started is not None:
        on_started()
    if done:
        return 0 if day["status"] == "complete" else 1
    try:
        members = read_db(INVENTORY_SQL)
        if not isinstance(members, list) or any(
            not isinstance(m, dict) or type(m.get("id")) is not int or m["id"] <= 0
            or not isinstance(m.get("name"), str) for m in members
        ):
            raise ReadError("INVALID_INVENTORY")
    except ReadError:
        day.update(status="failed", code="DATABASE_READ_FAILED", finished_at=stamp())
        save_report(report, path)
        return 1
    known = {r["account"] for r in day["rows"]}
    for member in members:
        if f"account-{member['id']}" not in known:
            day["rows"].append(new_row(member["id"], member["name"]))
    day.update(status="running", code=None, finished_at=None)
    save_report(report, path)
    for row in day["rows"]:
        if row["status"] != "pending":
            continue
        if now().date() != today:
            row.update(status="skipped", code="MISSED_WINDOW", finished_at=stamp())
            continue
        collect_row(report, path, row, today)
    finish_day(day)
    if any(r["status"] == "pending" for r in day["rows"]):
        day["code"] = "DATABASE_READ_FAILED"
    save_report(report, path)
    return 0 if day["status"] == "complete" else 1


RETRY_DELAYS = (5, 10, 20, 40, 60)
RETRYABLE_ERRORS = {
    "DATABASE_READ_FAILED", "UPSTREAM_INCOMPLETE", "UPSTREAM_TIMEOUT",
    "NETWORK_ERROR", "STREAM_INTERRUPTED", "REQUEST_DEADLINE",
    "PROXY_CONNECTION_FAILED", "EMPTY_RESPONSE", "UPSTREAM_MARKUP_PAGE",
}


def retryable(code):
    return (code in RETRYABLE_ERRORS or code in {"UPSTREAM_HTTP_408", "UPSTREAM_HTTP_429"}
            or bool(re.fullmatch(r"UPSTREAM_HTTP_5[0-9]{2}", code or "")))


def test_parameters():
    return {"prompt": probe.PROMPT, "effort": probe.EFFORT, "model": probe.MODEL, "instructions": probe.INSTRUCTIONS}


def collect_row(report, path, row, today):
    account_id = int(row["account"].removeprefix("account-"))
    for attempt in range(len(RETRY_DELAYS) + 1):
        if now().date() != today:
            row.update(status="skipped", code="MISSED_WINDOW", finished_at=stamp())
            save_report(report, path)
            return
        row.update(status="running", code=None, finished_at=None, attempts=attempt + 1)
        save_report(report, path)
        try:
            collect_attempt(report, path, row, account_id, today)
        except ReadError:
            row.update(status="pending", code="DATABASE_READ_FAILED", finished_at=stamp())
        if attempt == len(RETRY_DELAYS) or not retryable(row.get("code")):
            if row["status"] == "pending":
                row["status"] = "error"
            save_report(report, path)
            return
        row.update(status="running", finished_at=None)
        save_report(report, path)
        time.sleep(RETRY_DELAYS[attempt])


def collect_attempt(report, path, row, account_id, today):
    snapshot = read_db(SNAPSHOT_SQL, account_id)
    if not snapshot or "skip" in snapshot:
        row.update(status="skipped", code=(snapshot or {}).get("skip", "LEFT_GROUP"),
                   finished_at=stamp())
        save_report(report, path)
        return
    row["proxy_id"] = snapshot["proxy"]["id"]
    save_report(report, path)  # Persist before sending any billable traffic.
    if now().date() != today:
        row.update(status="skipped", code="MISSED_WINDOW", finished_at=stamp())
        save_report(report, path)
        return
    started = time.monotonic()
    try:
        result = probe.draw(snapshot["account"], snapshot["proxy"])
        html = result["html"]
        valid = bool(re.search(r"<svg\b[^>]*>[\s\S]*?</svg\s*>", html, re.IGNORECASE))
        row.update(status="ok" if valid else "review", code=None if valid else "SVG_MISSING",
                   html=html, input_tokens=result["input_tokens"], output_tokens=result["output_tokens"])
        if result.get("upstream_effort"):
            row["upstream_effort"] = result["upstream_effort"]
    except probe.ProbeError as exc:
        code = getattr(exc, "code", str(exc))
        row.update(status="error", code=code if re.fullmatch(r"[A-Z][A-Z0-9_]{0,47}", code) else "PROBE_ERROR")
    except Exception:
        row.update(status="error", code="PROBE_ERROR")
    finally:
        del snapshot
    row.update(duration_ms=round((time.monotonic() - started)*1000), finished_at=stamp())


def retry_account(path, run_id, account_key, request_id, on_started):
    """Under the worker lock, retry one failed row in a recent report."""
    report = load_report(path)
    day = next((run for run in report["days"]
                if (run.get("run_id") or "timer-" + run["date"]) == run_id), None)
    today = now().date()
    if day is None or not today - timedelta(days=6) <= date.fromisoformat(day["date"]) <= today:
        return False
    row = next((item for item in day["rows"] if item["account"] == account_key), None)
    if row is None:
        return False
    requests = row.setdefault("retry_requests", [])
    if request_id in requests:
        on_started()
        return True
    if (row["status"] not in {"error", "interrupted"} and
            not (row["status"] == "running" and requests)):
        return False
    if any(day.get(key) != value for key, value in test_parameters().items()):
        return False
    requests.append(request_id)
    day.update(status="running", finished_at=None, code=None)
    row.update(status="running", code=None, finished_at=None, attempts=0, retried_at=stamp())
    save_report(report, path)
    on_started()
    try:
        collect_row(report, path, row, today)
    finally:
        if row["status"] == "running":
            row.update(status="interrupted", finished_at=stamp(), code="PREVIOUS_RUN_INTERRUPTED")
        finish_day(day)
        save_report(report, path)
    return True


def main() -> int:
    argv = sys.argv[1:]
    manual_id = slot = None
    if len(argv) == 2 and argv[0] == "--manual" and valid_manual_id(argv[1]):
        manual_id = argv[1]
    elif len(argv) == 2 and argv[0] == "--slot" and argv[1] in SLOTS:
        slot = argv[1]
    elif argv:
        print("Usage: worker.py [--slot 0800|1300 | --manual <32 lowercase hex digits>]", file=sys.stderr)
        return 2
    scheduled_at = None if manual_id else now()
    os.umask(0o077)
    try:
        with (DATA / ".worker.lock").open("a") as handle:
            # A timer arriving during a manual run must execute after the active run.
            fcntl.flock(handle, fcntl.LOCK_EX)
            return collect(DATA / "report.json", manual_id=manual_id, slot=slot, scheduled_at=scheduled_at)
    except Exception:
        # Avoid exception repr/tracebacks in journald; local report remains recoverable.
        print("WORKER_FAILED", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

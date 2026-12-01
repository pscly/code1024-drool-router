# SPDX-License-Identifier: LGPL-3.0-or-later

"""Offline tests of schedule deduplication and the fixed-destination probe."""

import importlib.util
import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4


def load_module(name):
    path = Path(__file__).resolve().parents[1] / (name + ".py")
    spec = importlib.util.spec_from_file_location("fixture_" + name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class WorkerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.report_path = Path(directory.name) / "report.json"
        config = ModuleType("settings")
        config.cfg = SimpleNamespace(
            data_dir=self.report_path.parent, group_id=7, group_label="Example",
            model="fixture-model", pg_container="fixture-db", pg_database="fixtures",
            pg_user="fixture_reader",
        )
        with patch.dict(sys.modules, {"settings": config}):
            self.probe = load_module("probe")
            archive = load_module("history_archive")
            with patch.dict(sys.modules, {"probe": self.probe, "history_archive": archive}):
                self.worker = load_module("worker")
        self.account = {
            "id": 1, "proxy_id": 2, "platform": "openai", "type": "oauth",
            "credentials": {"access_token": uuid4().hex, "chatgpt_account_id": uuid4().hex},
        }
        self.proxy = {"id": 2, "protocol": "socks5", "host": "fixture-proxy",
                      "port": 1000, "status": "active"}

    def sample(self, sql, account_id=0):
        if sql == self.worker.INVENTORY_SQL:
            return [{"id": self.account["id"], "name": "Fixture"}]
        self.assertEqual((sql, account_id), (self.worker.SNAPSHOT_SQL, self.account["id"]))
        return {"account": self.account, "proxy": self.proxy}

    def collect(self, hour, **options):
        current = datetime(2030, 1, 2, hour, tzinfo=self.worker.SHANGHAI)
        with patch.object(self.worker, "now", return_value=current):
            return self.worker.collect(self.report_path, **options)

    def test_slots_and_manual_requests_are_independent_and_idempotent(self):
        result = {"html": "<svg></svg>", "input_tokens": 1, "output_tokens": 2}
        with patch.object(self.worker, "read_db", side_effect=self.sample), \
             patch.object(self.probe, "draw", return_value=result) as draw:
            self.assertEqual(self.collect(7, slot="0800"), 0)
            self.assertFalse(self.report_path.exists())
            self.assertEqual(self.collect(8, slot="0800"), 0)
            self.assertEqual(self.collect(9), 0)
            self.assertEqual(self.collect(9, slot="1300"), 0)
            self.assertEqual(self.collect(13, slot="1300"), 0)
            self.assertEqual(self.collect(15), 0)
            manual_id = uuid4().hex
            self.assertEqual(self.collect(15, manual_id=manual_id), 0)
            self.assertEqual(self.collect(15, manual_id=manual_id), 0)
        self.assertEqual(draw.call_count, 3)
        runs = json.loads(self.report_path.read_text())["days"]
        self.assertEqual([r["run_id"] for r in runs],
                         [manual_id, "timer-2030-01-02-1300", "timer-2030-01-02-0800"])
        self.assertTrue(all(r["rows"][0]["account"] == "account-1" for r in runs))

    def test_temporary_failure_rechecks_binding_and_retries_up_to_five_times(self):
        failure = self.probe.ProbeError("UPSTREAM_INCOMPLETE")
        with patch.object(self.worker, "read_db", side_effect=self.sample) as db, \
             patch.object(self.probe, "draw", side_effect=failure) as draw, \
             patch.object(self.worker.time, "sleep") as sleep:
            self.assertEqual(self.collect(13, slot="1300"), 1)
        self.assertEqual(draw.call_count, 6)
        self.assertEqual(db.call_count, 7)
        self.assertEqual(sleep.call_count, 5)
        row = json.loads(self.report_path.read_text())["days"][0]["rows"][0]
        self.assertEqual((row["status"], row["code"], row["attempts"]),
                         ("error", "UPSTREAM_INCOMPLETE", 6))

    def test_auto_retry_uses_latest_binding_after_transient_failure(self):
        new_proxy = {**self.proxy, "id": 9}
        rebound = {**self.account, "proxy_id": 9}
        snapshots = [[{"id": self.account["id"], "name": "Fixture"}],
                     self.sample(self.worker.SNAPSHOT_SQL, 1),
                     {"account": rebound, "proxy": new_proxy}]
        result = {"html": "<svg></svg>", "input_tokens": 1, "output_tokens": 2}
        with patch.object(self.worker, "read_db", side_effect=snapshots), \
             patch.object(self.probe, "draw", side_effect=[
                 self.probe.ProbeError("UPSTREAM_INCOMPLETE"), result]) as draw, \
             patch.object(self.worker.time, "sleep"):
            self.assertEqual(self.collect(13, slot="1300"), 0)
        self.assertEqual(draw.call_count, 2)
        draw.assert_called_with(rebound, new_proxy)
        row = json.loads(self.report_path.read_text())["days"][0]["rows"][0]
        self.assertEqual((row["status"], row["attempts"], row["proxy_id"]), ("ok", 2, 9))

    def test_manual_retry_updates_only_target_and_replayed_id_is_free(self):
        good = self.worker.new_row(2, "Already passed")
        good.update(status="ok", html="<svg></svg>")
        bad = self.worker.new_row(1, "Needs retry")
        bad.update(status="error", code="UPSTREAM_INCOMPLETE")
        report = self.worker.new_report()
        run = "timer-2030-01-02-1300"
        report["days"].append({
            **self.worker.test_parameters(), "run_id": run, "status": "partial",
            "date": "2030-01-02", "rows": [good, bad],
        })
        self.worker.save_report(report, self.report_path)
        request_id = uuid4().hex
        current = datetime(2030, 1, 2, 13, tzinfo=self.worker.SHANGHAI)
        result = {"html": "<svg></svg>", "input_tokens": 1, "output_tokens": 2}
        accepted = MagicMock()
        with patch.object(self.worker, "now", return_value=current), \
             patch.object(self.worker, "read_db", side_effect=self.sample) as db, \
             patch.object(self.probe, "draw", return_value=result) as draw:
            self.assertFalse(self.worker.retry_account(
                self.report_path, run, "account-2", uuid4().hex, accepted))
            for _ in range(2):
                self.assertTrue(self.worker.retry_account(
                    self.report_path, run, "account-1", request_id, accepted))
        draw.assert_called_once_with(self.account, self.proxy)
        db.assert_called_once_with(self.worker.SNAPSHOT_SQL, 1)
        self.assertEqual(accepted.call_count, 2)
        updated = json.loads(self.report_path.read_text())["days"][0]
        self.assertEqual(updated["status"], "complete")
        self.assertEqual(updated["rows"][0], good)
        self.assertEqual(updated["rows"][1]["status"], "ok")

    def test_legacy_morning_and_cross_midnight_wait(self):
        day = {"date": "2030-01-02", "source": "timer", "run_id": "timer-2030-01-02",
               "started_at": "2030-01-02T09:00:00+08:00", "finished_at": "2030-01-02T09:02:00+08:00",
               "status": "complete", "code": None, "rows": []}
        report = self.worker.new_report()
        report["days"].append(day)
        self.worker.save_report(report, self.report_path)
        previous_day = datetime(2030, 1, 1, 13, tzinfo=self.worker.SHANGHAI)
        with patch.object(self.worker, "read_db") as db, patch.object(self.probe, "draw") as draw:
            self.assertEqual(self.collect(10, slot="0800"), 0)
            self.assertEqual(self.collect(14, slot="1300", scheduled_at=previous_day), 0)
            db.assert_not_called()
            draw.assert_not_called()
        self.assertEqual(json.loads(self.report_path.read_text())["days"], [day])

    def test_database_parameters_are_separate_from_the_read_only_query(self):
        with patch.object(self.worker.subprocess, "run", return_value=SimpleNamespace(stdout="{}")) as run:
            self.worker.read_db(self.worker.SNAPSHOT_SQL, self.account["id"])
        args = run.call_args.args[0]
        sql = run.call_args.kwargs["input"]
        self.assertIn("group_id=7", args)
        self.assertIn("account_id=1", args)
        self.assertIn("probe_model=fixture-model", args)
        self.assertTrue(sql.startswith("BEGIN READ ONLY;"))
        for key in ["group_id", "account_id", "probe_model"]:
            self.assertIn(":'" + key + "'", sql)
        self.assertNotIn("fixture-model", sql)
        self.assertNotIn("sh", args)

    def test_invalid_proxy_never_attempts_a_request(self):
        with patch.object(self.probe.requests, "Session") as session:
            for proxy, code in [(None, "PROXY_MISSING"), ({**self.proxy, "id": 3}, "PROXY_ID_MISMATCH"),
                                ({**self.proxy, "status": "inactive"}, "PROXY_INACTIVE")]:
                with self.subTest(code=code):
                    with self.assertRaises(self.probe.ProbeError) as error:
                        self.probe.draw(self.account, proxy)
                    self.assertEqual(error.exception.code, code)
            session.assert_not_called()

    def test_request_uses_the_assigned_proxy_and_fixed_vendor_endpoint(self):
        completed = {"status": "completed", "output_text": "<svg></svg>",
                     "usage": {"input_tokens": 8, "output_tokens": 12},
                     "reasoning": {"effort": self.probe.EFFORT}}
        response = MagicMock(status_code=200)
        response.iter_content.return_value = [json.dumps(completed).encode()]
        with patch.object(self.probe.requests, "Session") as factory:
            session = factory.return_value.__enter__.return_value
            session.post.return_value.__enter__.return_value = response
            result = self.probe.draw(self.account, self.proxy)
        self.assertEqual(result["html"], "<svg></svg>")
        self.assertEqual(result["upstream_effort"], self.probe.EFFORT)
        self.assertEqual((result["input_tokens"], result["output_tokens"]), (8, 12))
        self.assertIs(session.trust_env, False)
        session.post.assert_called_once()
        args, kwargs = session.post.call_args
        self.assertEqual(args[0], "https://chatgpt.com/backend-api/codex/responses")
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(kwargs["proxies"], {scheme: "socks5h://fixture-proxy:1000" for scheme in ("http", "https")})
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer " + self.account["credentials"]["access_token"])
        self.assertEqual(kwargs["headers"]["ChatGPT-Account-Id"], self.account["credentials"]["chatgpt_account_id"])
        self.assertEqual(kwargs["json"]["model"], "fixture-model")
        self.assertEqual(kwargs["json"]["reasoning"], {"effort": self.probe.EFFORT})
        self.assertEqual(kwargs["json"]["input"][0]["content"][0]["text"], self.probe.PROMPT)
        self.assertFalse(kwargs["json"]["store"])


if __name__ == "__main__":
    unittest.main()

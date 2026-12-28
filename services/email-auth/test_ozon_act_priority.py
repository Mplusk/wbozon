from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import market_cooldown
import market_specs
import ozon_act_jobs
import ozon_act_policy


class AcceptancePriorityTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = str(Path(tmp.name, "finance"))
        self.creds = {"client_id": "123", "api_key": "fixture"}
        self.cipher = AESGCM(b"q" * 32)
        self.store = ozon_act_jobs.Store(self.directory, self.creds, self.cipher)
        clock = patch("ozon_act_jobs.time.time", return_value=1000)
        self.now = clock.start()
        self.addCleanup(clock.stop)
        env = patch.dict("os.environ", {"MCP_OZON_ACT_PRIORITY_AGING_SECONDS": "10"})
        env.start()
        self.addCleanup(env.stop)

    def enqueue(self, order_id, **options):
        return self.store.request({"order_id": order_id, **options})

    def finish(self, claim, state="completed", wait=0):
        result = {"items": [], "source_complete": state == "completed"}
        self.assertTrue(self.store.finish(*claim, result, state, self.now.return_value + wait))

    def test_contract_and_local_scheduling_only(self):
        props, required = market_specs.schema("ozon_supply_acts")
        self.assertEqual(props["priority"]["enum"], ["low", "normal", "high"])
        self.assertNotIn("priority", required)
        for invalid in ("urgent", 1, True, None):
            with self.assertRaises(ValueError):
                self.enqueue(1, priority=invalid)
        with self.assertRaises(ValueError):
            market_specs.validate("ozon_balance", {"priority": "high"})
        for invalid in ("0", "-1", "2.5", "86401"):
            with patch.dict("os.environ", {"MCP_OZON_ACT_PRIORITY_AGING_SECONDS": invalid}):
                with self.assertRaises(ValueError):
                    ozon_act_policy.settings()
        first = self.enqueue(1, priority="low")
        other = self.store.request({"order_id": 1, "priority": "normal"}, "a" * 64)
        raised = self.enqueue("1", priority="high")
        self.assertEqual(first["task_id"], raised["task_id"])
        self.assertNotEqual(raised["task_id"], other["task_id"])
        self.assertEqual(self.enqueue(1)["priority"], "high")
        poll = self.store.request({"task_id": first["task_id"], "priority": "low"})
        self.assertEqual(poll["priority"], "high")
        claim = self.store.claim()
        self.assertEqual(claim[2]["query"], {"order_id": "1"})
        self.assertEqual(claim[2]["given"], {"order_id": "1"})
        self.finish(claim)
        self.assertEqual(self.enqueue(1, priority="low")["task_id"], first["task_id"])
        self.assertEqual(self.enqueue(1)["priority"], "high")

    def test_restart_priority_fifo_scope_and_lease(self):
        low = self.enqueue(1, priority="low")
        normal = self.enqueue(2)
        high1 = self.enqueue(3, priority="high")
        high2 = self.enqueue(4, priority="high")
        self.assertEqual(normal["priority"], "normal")
        restarted = ozon_act_jobs.Store(self.directory, self.creds, self.cipher)
        other = ozon_act_jobs.Store(self.directory, dict(self.creds, client_id="456"), self.cipher)
        other.request({"order_id": 1, "priority": "high"})
        self.assertEqual(restarted.health()["active_by_priority"], {"low": 1, "normal": 1, "high": 2})
        self.assertEqual(other.health()["active_by_priority"], {"low": 0, "normal": 0, "high": 1})
        for expected in (high1, high2, normal, low):
            claim = restarted.claim()
            self.assertEqual(claim[0], expected["task_id"])
            self.assertIsNone(self.store.claim())
            self.finish(claim)
        self.assertIsNone(restarted.claim())
        self.assertEqual(restarted.health()["active_jobs"], 0)

    def test_aging_from_due_prevents_starvation_but_resets_on_retry(self):
        low = self.enqueue(1, priority="low")
        for i in range(1, 20):
            self.now.return_value = 1000 + i
            high = self.enqueue(i + 1, priority="high")
            claim = self.store.claim()
            self.assertEqual(claim[0], high["task_id"])
            self.finish(claim)
        self.assertEqual(self.enqueue(1)["effective_priority"], "normal")
        self.now.return_value = 1020
        high = self.enqueue(21, priority="high")
        self.assertEqual(self.enqueue(1)["effective_priority"], "high")
        claim = self.store.claim()
        self.assertEqual(claim[0], low["task_id"])
        self.finish(claim, "retry_scheduled", 30)
        self.now.return_value = 1050
        self.assertEqual(self.enqueue(1)["effective_priority"], "low")
        self.assertEqual(self.store.claim()[0], high["task_id"])

    def test_local_method_wait_never_spends_network_budget_or_blocks_ready_work(self):
        def deferred(*_):
            raise market_cooldown.MethodLimited("cooldown", 42)

        high = self.enqueue(1, priority="high")
        low = self.enqueue(2, priority="low")
        with patch.dict("os.environ", {"MCP_OZON_ACT_MAX_ATTEMPTS": "1"}):
            for i in range(3):
                claim = self.store.claim()
                self.assertEqual(claim[0], high["task_id"])
                self.assertEqual(claim[2]["outer_attempts"], 0)
                self.assertTrue(ozon_act_jobs.execute_claim(self.store, claim, deferred))
                waiting = self.enqueue(1, priority="high")
                self.assertEqual(waiting["job_state"], "waiting_rate_limit")
                self.assertEqual(waiting["source_issues"][0]["reason"], "local_limiter")
                self.assertIsNone(waiting["source_issues"][0]["http_status"])
                self.assertEqual(waiting["retry_after_seconds"], 42)
                if i == 0:
                    ready = self.store.claim()
                    self.assertEqual(ready[0], low["task_id"])
                    self.finish(ready)
                self.now.return_value += 41
                self.assertIsNone(self.store.claim())
                self.now.return_value += 1
        self.assertEqual(self.store.claim()[2]["outer_attempts"], 0)

    def test_paused_budget_requires_explicit_resume_and_preserves_due(self):
        paused = self.enqueue(1, priority="low")
        self.finish(self.store.claim(), "paused", 120)
        for args in ({"priority": "high"}, {"force_refresh": True}):
            result = self.enqueue(1, **args)
            self.assertEqual(result["task_id"], paused["task_id"])
            self.assertEqual(result["priority"], "low")
            self.assertEqual(result["job_state"], "paused")
        self.assertIsNone(self.store.claim())
        resumed = self.store.request({"task_id": paused["task_id"], "resume": True, "priority": "high"})
        self.assertEqual(resumed["priority"], "high")
        self.assertEqual(resumed["retry_after_seconds"], 120)
        self.assertIsNone(self.store.claim())
        self.now.return_value += 120
        claim = self.store.claim()
        self.assertEqual(claim[0], paused["task_id"])
        self.assertTrue(claim[2]["resume"])

    def test_expired_pause_or_older_generation_does_not_mask_latest_result(self):
        old = self.enqueue(1)
        self.finish(self.store.claim(), "paused")
        self.now.return_value += 86400 * ozon_act_policy.settings()["retention_days"] + 1
        new = self.enqueue(1)
        self.assertNotEqual(old["task_id"], new["task_id"])
        with self.assertRaises(ozon_act_jobs.InvalidTask):
            self.store.request({"task_id": old["task_id"], "resume": True})
        self.finish(self.store.claim())
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("UPDATE ozon_act_jobs SET updated=? WHERE task=?", (self.now.return_value, old["task_id"]))
        self.assertEqual(self.enqueue(1)["task_id"], new["task_id"])

    def test_backward_compatible_storage_and_orphan_cleanup(self):
        legacy = self.enqueue(1)
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("DROP TABLE ozon_act_priority")
        restarted = ozon_act_jobs.Store(self.directory, self.creds, self.cipher)
        self.assertEqual(restarted.request({"task_id": legacy["task_id"]})["priority"], "normal")
        extra = self.enqueue(2, priority="high")
        with closing(sqlite3.connect(self.store.path)) as db, db:
            self.assertEqual(len(db.execute("PRAGMA table_info(ozon_act_jobs)").fetchall()), 14)
            db.execute("DELETE FROM ozon_act_jobs WHERE task=?", (extra["task_id"],))
        self.assertEqual(restarted.claim()[0], legacy["task_id"])
        with closing(sqlite3.connect(self.store.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM ozon_act_priority").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()

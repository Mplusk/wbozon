import json
import time
import unittest
from unittest.mock import patch

import ozon_act_jobs
import ozon_account_quota
import portal
import test_portal


class BridgeTests(unittest.TestCase):
    setUp = test_portal.Tests.setUp
    tearDown = test_portal.Tests.tearDown
    request = test_portal.Tests.request

    def test_only_bridge_can_tick_and_tick_processes_a_persisted_read(self):
        creds = {"client_id": "123", "api_key": "synthetic-key"}
        self.vault.save("ozon", creds)
        ozon_account_quota.Quota(self.app.finance_gate_dir, creds, activate=True)
        store = ozon_act_jobs.Store(self.app.finance_gate_dir, creds, self.vault.aead)
        first = store.request({"order_id": 42})
        def dispatch(operation, query, account, directory, **kwargs):
            self.assertEqual(operation, "ozon_supply_acts")
            self.assertEqual(query["order_id"], "42")
            self.assertEqual(account, creds)
            self.assertTrue(kwargs["acceptance_job"]["task"].startswith("mcpact_"))
            return {"tool": operation, "status": "ready", "items": [{"sku": 7}],
                    "source_complete": True, "complete": True, "source_issues": []}
        data = {"operation": "ozon_acts_tick", "arguments": {}}
        self.assertTrue(self.request("/api/read", "POST", data, auth=None)["status"].startswith("401"))
        with patch.object(portal, "provider_read", side_effect=dispatch):
            response = self.request("/api/read", "POST", data, auth=self.token)
            self.assertTrue(response["status"].startswith("200"))
            self.assertEqual(json.loads(response["body"])["status"], "scheduled")
            for _ in range(200):
                current = store.request({"task_id": first["task_id"]})
                if current["job_state"] == "completed":
                    break
                time.sleep(0.01)
        self.assertEqual(current["items"], [{"sku": 7}])
        self.assertTrue(current["complete"])


if __name__ == "__main__":
    unittest.main()

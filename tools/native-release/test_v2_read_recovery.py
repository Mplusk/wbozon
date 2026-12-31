"""Pin the only reviewed retry transition without admitting altered code."""
import tempfile
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

import check_v2_rollback as rollback

OLD = 'c69c7cafb388ef8c3ab86217b51a0dd0d67fa379'
NEW = '38b088216e5cc3e54dde5a5720ee626244b74f76'


class WafRetryReleaseTests(unittest.TestCase):
    def test_exact_release_admitted_and_altered_cooldown_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old, new = root / 'old', root / 'new'
            rollback.export_service(OLD, old)
            rollback.export_service(NEW, new)
            hashes = rollback.assert_next_sources(old, new, NEW, root / 'check', rollback.WAF_RETRY_PARENT)
            self.assertEqual(hashes, (rollback.WAF_RETRY_PARENT, rollback.WAF_RETRY_CANDIDATE))
            with (new / 'market_cooldown.py').open('ab') as stream:
                stream.write(b'\n# altered cooldown\n')
            # Pretend the inventory check matched: the independent byte pins
            # must still reject an otherwise unreviewed cooldown transition.
            with patch.object(rollback, 'service_digest', side_effect=[
                    rollback.WAF_RETRY_PARENT, rollback.WAF_RETRY_CANDIDATE,
                    rollback.WAF_RETRY_CANDIDATE]):
                with self.assertRaisesRegex(AssertionError, 'unreviewed shared cooldown'):
                    rollback.assert_next_sources(old, new, NEW, root / 'mutated', rollback.WAF_RETRY_PARENT)

    def test_exact_ozon_bridge_and_tampered_cooldown(self):
        old_ref = '8229f45f444109ae945623ba9577b956fcf87268'
        new_ref = '2ff4278c29716ae319a85f994f5ac29aa0e88385'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old, new = root / 'old', root / 'new'
            rollback.export_service(old_ref, old)
            rollback.export_service(new_ref, new)
            result = rollback.assert_next_sources(old, new, new_ref, root / 'check', rollback.OZON_QUOTA_BRIDGE_PARENT)
            self.assertEqual(result, (rollback.OZON_QUOTA_BRIDGE_PARENT, rollback.OZON_QUOTA_BRIDGE_CANDIDATE))
            with (new / 'market_cooldown.py').open('ab') as stream:
                stream.write(b'\n# altered cooldown\n')
            with patch.object(rollback, 'service_digest', side_effect=[
                    rollback.OZON_QUOTA_BRIDGE_PARENT, rollback.OZON_QUOTA_BRIDGE_CANDIDATE,
                    rollback.OZON_QUOTA_BRIDGE_CANDIDATE]):
                with self.assertRaisesRegex(AssertionError, 'unreviewed shared cooldown'):
                    rollback.assert_next_sources(old, new, new_ref, root / 'mutated', rollback.OZON_QUOTA_BRIDGE_PARENT)

    def test_exact_ozon_activation_and_tampered_cooldown(self):
        old_ref = '2ff4278c29716ae319a85f994f5ac29aa0e88385'
        new_ref = '9ae33b76aa5ed939ce08c784c82b8e7e8d7ca81f'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old, new = root / 'old', root / 'new'
            rollback.export_service(old_ref, old)
            rollback.export_service(new_ref, new)
            result = rollback.assert_next_sources(old, new, new_ref, root / 'check', rollback.OZON_QUOTA_ACTIVE_PARENT)
            self.assertEqual(result, (rollback.OZON_QUOTA_ACTIVE_PARENT, rollback.OZON_QUOTA_ACTIVE_CANDIDATE))
            with (new / 'market_cooldown.py').open('ab') as stream:
                stream.write(b'\n# altered cooldown\n')
            with patch.object(rollback, 'service_digest', side_effect=[
                    rollback.OZON_QUOTA_ACTIVE_PARENT, rollback.OZON_QUOTA_ACTIVE_CANDIDATE,
                    rollback.OZON_QUOTA_ACTIVE_CANDIDATE]):
                with self.assertRaisesRegex(AssertionError, 'unreviewed shared cooldown'):
                    rollback.assert_next_sources(old, new, new_ref, root / 'mutated', rollback.OZON_QUOTA_ACTIVE_PARENT)

    def test_exact_ozon_trace_transition_and_tampered_cooldown(self):
        old_ref = '23050e4fba70b94f6b53984f8bcb4394319d514d'
        new_ref = '3fa3ee48d87f1d289478237837560cc88755f7c0'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old, new = root / 'old', root / 'new'
            rollback.export_service(old_ref, old)
            rollback.export_service(new_ref, new)
            result = rollback.assert_next_sources(old, new, new_ref, root / 'check', rollback.OZON_QUOTA_TRACE_PARENT)
            self.assertEqual(result, (rollback.OZON_QUOTA_TRACE_PARENT, rollback.OZON_QUOTA_TRACE_CANDIDATE))
            with (new / 'market_cooldown.py').open('ab') as stream:
                stream.write(b'\n# altered cooldown\n')
            with patch.object(rollback, 'service_digest', side_effect=[
                    rollback.OZON_QUOTA_TRACE_PARENT, rollback.OZON_QUOTA_TRACE_CANDIDATE,
                    rollback.OZON_QUOTA_TRACE_CANDIDATE]):
                with self.assertRaisesRegex(AssertionError, 'unreviewed shared cooldown'):
                    rollback.assert_next_sources(old, new, new_ref, root / 'mutated', rollback.OZON_QUOTA_TRACE_PARENT)

    def test_exact_ozon_pages_transition_and_tampered_cooldown(self):
        old_ref = '3fa3ee48d87f1d289478237837560cc88755f7c0'
        new_ref = 'eb43a464f6b63404a1a71a7156d481b1f30bb439'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old, new = root / 'old', root / 'new'
            rollback.export_service(old_ref, old)
            rollback.export_service(new_ref, new)
            parent, approved = rollback.OZON_QUOTA_TRACE_CANDIDATE, rollback.OZON_PAGES_CANDIDATE
            result = rollback.assert_next_sources(old, new, new_ref, root / 'check', parent)
            self.assertEqual(result, (parent, approved))
            with (new / 'market_cooldown.py').open('ab') as stream:
                stream.write(b'\n# altered cooldown\n')
            with patch.object(rollback, 'service_digest', side_effect=[parent, approved, approved]):
                with self.assertRaisesRegex(AssertionError, 'unreviewed shared cooldown'):
                    rollback.assert_next_sources(old, new, new_ref, root / 'mutated', parent)

    def test_exact_ozon_only_transition_and_tampered_cooldown(self):
        old_ref = 'eb43a464f6b63404a1a71a7156d481b1f30bb439'
        new_ref = subprocess.check_output(['git', '-C', str(rollback.REPO), 'rev-parse', 'HEAD'], text=True).strip()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old, new = root / 'old', root / 'new'
            rollback.export_service(old_ref, old)
            rollback.export_service(new_ref, new)
            parent, approved = rollback.OZON_PAGES_CANDIDATE, rollback.OZON_ONLY_CANDIDATE
            result = rollback.assert_next_sources(old, new, new_ref, root / 'check', parent)
            self.assertEqual(result, (parent, approved))
            with (new / 'market_cooldown.py').open('ab') as stream:
                stream.write(b'\n# altered cooldown\n')
            with patch.object(rollback, 'service_digest', side_effect=[parent, approved, approved]):
                with self.assertRaisesRegex(AssertionError, 'unreviewed shared cooldown'):
                    rollback.assert_next_sources(old, new, new_ref, root / 'mutated', parent)


if __name__ == '__main__':
    unittest.main()

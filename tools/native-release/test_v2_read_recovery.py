"""Pin the only reviewed retry transition without admitting altered code."""
import tempfile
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


if __name__ == '__main__':
    unittest.main()

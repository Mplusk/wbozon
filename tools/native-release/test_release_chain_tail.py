import unittest

from check_release_chain import verify_systemd_tail


class SystemdRecoveryChainTests(unittest.TestCase):
    def test_latest_reviewed_transitions_and_same_release_are_required(self):
        sha="1"*40
        workflow=(f'  --successor {sha} "$earlier" \\\n'
                  f'  --successor {sha} "$previous" \\\n'
                  '  --successor "$GITHUB_SHA" "$packaged"\n'
                  '  check_pair "$earlier" "$previous"\n'
                  '  check_pair "$previous" "$packaged"\n'
                  '  check_pair "$packaged" "$packaged"\n')
        verify_systemd_tail(workflow)
        with self.assertRaisesRegex(ValueError,"skip or reorder"):
            verify_systemd_tail(workflow.replace('  check_pair "$previous" "$packaged"\n',''))
        with self.assertRaisesRegex(ValueError,"skip or reorder"):
            verify_systemd_tail(workflow.replace('  check_pair "$earlier" "$previous"',
                                                '  check_pair "$earlier" "$packaged"'))
        with self.assertRaisesRegex(ValueError,"skip or reorder"):
            verify_systemd_tail(workflow.replace('  check_pair "$packaged" "$packaged"\n',''))


if __name__ == "__main__":
    unittest.main()

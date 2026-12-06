import unittest

import check_v2_rollback as rollback


class CatalogTransitionTests(unittest.TestCase):
    def setUp(self):
        self.base = {f'base_tool_{i}' for i in range(58)}

    def test_marking_addition_and_later_unchanged_release(self):
        marking = self.base | rollback.OZON_MARKING_TOOLS
        rollback.check_v2_tool_transition(self.base, marking)
        rollback.check_v2_tool_transition(marking, marking)

    def test_marking_cannot_be_removed_on_forward_transition(self):
        with self.assertRaisesRegex(AssertionError, 'disappeared'):
            rollback.check_v2_tool_transition(self.base | rollback.OZON_MARKING_TOOLS, self.base)

    def test_unreviewed_addition_and_partial_calculator_are_rejected(self):
        with self.assertRaisesRegex(AssertionError, 'unexpected'):
            rollback.check_v2_tool_transition(self.base, self.base | {'unreviewed_tool'})
        with self.assertRaisesRegex(AssertionError, 'four tools together'):
            rollback.check_v2_tool_transition(self.base, self.base | {next(iter(rollback.CALCULATOR_TOOLS))})

    def test_existing_group_transition_rules_remain_enforced(self):
        before = self.base | rollback.SELLER_GROUPS
        after = self.base | rollback.V3_SELLER_VIEWS | rollback.OZON_MARKING_TOOLS
        rollback.check_v2_tool_transition(before, after)
        with self.assertRaisesRegex(AssertionError, 'disappeared'):
            rollback.check_v2_tool_transition(before, before - {next(iter(rollback.SELLER_GROUPS))})


if __name__ == '__main__':
    unittest.main()

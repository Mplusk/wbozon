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

    def test_review_reads_are_atomic_and_never_grant_write(self):
        updated = self.base | {'ozon_review_info', 'ozon_review_comments'}
        rollback.check_v2_tool_transition(self.base, updated)
        rollback.check_v2_tool_transition(updated, updated)
        for missing in ('ozon_review_info', 'ozon_review_comments'):
            with self.assertRaisesRegex(AssertionError, 'two review reads'):
                rollback.check_v2_tool_transition(self.base, updated - {missing})
        for before in (self.base, updated):
            with self.assertRaises(AssertionError):
                rollback.check_v2_tool_transition(before, updated | {'ozon_review_reply'})
        with self.assertRaisesRegex(AssertionError, 'disappeared'):
            rollback.check_v2_tool_transition(updated, self.base)

    def test_unreviewed_addition_and_partial_calculator_are_rejected(self):
        with self.assertRaisesRegex(AssertionError, 'unexpected'):
            rollback.check_v2_tool_transition(self.base, self.base | {'unreviewed_tool'})
        with self.assertRaisesRegex(AssertionError, 'four tools together'):
            rollback.check_v2_tool_transition(self.base, self.base | {next(iter(rollback.CALCULATOR_TOOLS))})

    def test_customer_and_finance_reads_are_a_separate_read_only_successor(self):
        before = self.base | rollback.OZON_PROMOTION_PREVIEW
        after = before | rollback.OZON_REALIZATION_REPORTS
        rollback.check_v2_tool_transition(before, after)
        rollback.check_v2_tool_transition(after, after)
        for missing in rollback.OZON_REALIZATION_REPORTS:
            with self.assertRaises(AssertionError):
                rollback.check_v2_tool_transition(before, after - {missing})
        with self.assertRaises(AssertionError):
            rollback.check_v2_tool_transition(before, after | {'unreviewed_tool'})
        with self.assertRaises(AssertionError):
            rollback.check_v2_tool_transition(after, before)

    def test_cargo_read_is_a_separate_read_only_successor(self):
        before = self.base | rollback.OZON_REALIZATION_REPORTS
        after = before | rollback.OZON_CARGO_READ
        rollback.check_v2_tool_transition(before, after)
        rollback.check_v2_tool_transition(after, after)
        with self.assertRaises(AssertionError):
            rollback.check_v2_tool_transition(after, before)
        with self.assertRaises(AssertionError):
            rollback.check_v2_tool_transition(before, after | {'unreviewed_tool'})

    def test_customer_and_cargo_can_be_released_together_without_partial_sets(self):
        before = self.base | rollback.OZON_PROMOTION_PREVIEW
        added = rollback.OZON_REALIZATION_REPORTS | rollback.OZON_CARGO_READ
        after = before | added
        rollback.check_v2_tool_transition(before, after)
        rollback.check_v2_tool_transition(after, after)
        for missing in rollback.OZON_REALIZATION_REPORTS:
            with self.assertRaises(AssertionError):
                rollback.check_v2_tool_transition(before, after - {missing})
        with self.assertRaises(AssertionError):
            rollback.check_v2_tool_transition(before, after | {'unreviewed_tool'})

    def test_existing_group_transition_rules_remain_enforced(self):
        before = self.base | rollback.SELLER_GROUPS
        after = self.base | rollback.V3_SELLER_VIEWS | rollback.OZON_MARKING_TOOLS
        rollback.check_v2_tool_transition(before, after)
        with self.assertRaisesRegex(AssertionError, 'disappeared'):
            rollback.check_v2_tool_transition(before, before - {next(iter(rollback.SELLER_GROUPS))})


if __name__ == '__main__':
    unittest.main()

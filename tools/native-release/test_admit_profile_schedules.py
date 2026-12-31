import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import admit_profile_schedules as admission


OZON_INVENTORY = '44201bd9dd8264a98166d14b07caa433ea565e55d8e686172e3add3774c8adf2'
CHECKED_PRICE_INVENTORY = '12cbe4ee0bcb2046c604f160c629c4376fb623873be5cc560e0018eed15f6716'
INBOX_INVENTORY = '48487d18cf402fd18450373a134c34c048309c5da821b9211d370d0691e07c8f'
SEARCH_INVENTORY = '09eb6169fb3821e1e939f1671953953aa2ed1e2a1aff8b226dc18690785707f0'
SECURITY_INVENTORY = '724c79392b5b5f5ff3b0bb694361f0b7db33ee9aebb411c16a823992c8236096'
WAF_INVENTORY = '87cb16624f139bc8cdb983cfbd10bb5b8254445e936e6f0f7350191377b8d36f'
REVIEWS_INVENTORY = 'b6a5e03b429df62ace10b6fb8be8e518d7c39e59fc7939d207a81988a4dace8a'
DEVELOPMENT_INVENTORY = '627c82fa42fef6ee3087c07806228561ad0c24b04ab7912d0c09ff7c932795ac'
SUPPLY_INVENTORY = 'b0d5e7ba2b503efb4b77eb4303ed5c43bb837bcd213d73235ba1de87a55cd3ac'
PROMOTION_INVENTORY = '7290bdac3be4cb456bbce6cee573ee04a600979660f4ed99092eb13a33b5a13a'
REALIZATION_INVENTORY = '9816b1ae6aa8c89194c470e20a5dbb5bc3748fa32df1a89bfd7c22f41cbd4e58'
CARGO_INVENTORY = 'f969bf43f3084e33463d79374e753adfba1d9dd969d0b66aab10706081e4c6a7'
OZON_QUOTA_BRIDGE = (b'    # Compatible Ozon acceptance queue and account quota bridge.\n'
    b"    'fee93a261cac9c6959d634a95530875cf4fce62a3a252a69f73ec48e09a21368',\n")
OZON_QUOTA_ACTIVE = (b'    # Activate the sticky Ozon quota and durable acceptance queue.\n'
    b"    'fd7e9acca96ad8015bb7ff590e7f901b12886ccaed100aecc6bc66b9a2073928',\n")
OZON_FAIR_SCAN = (b'    # Continue acceptance orders with adaptive account pacing and trace identifiers.\n'
    b"    '9af623b898cbdfa2231b8beec84c7b090ff2b3ed58e1bb48d5a89d023fdd241e',\n"
    b'    # Shared act cooldown, queue priorities and paginated finance.\n'
    b"    'c8b27edf6271a451db69eb8d3a0a558592f1feb8dd849fdff8f61d4a534a0307',\n"
    b'    # One inbox row per Ozon article and retirement of the secondary seller catalog.\n'
    b"    '6e95bce0b062fbf92183d3a43dd5f97718536e9e46a367b61b3eded5586a1627',\n"
    b'    # Retire the content workspace, scheduler and associated API.\n'
    b"    'fe476d2c25919b4f5550048e3866509045d9430ba93b779dc95ed8bda1f80f64',\n")
OZON_ADDITION = (b'    # Ozon numbered realization reports, marking and catalog updates.\n'
                 + ("    '" + OZON_INVENTORY + "',\n").encode('ascii'))
ANALYTICS_CONTROLLER_SHA = '2a036cabac15362c5fe2a3593e141d2d02301a647a550be6834e43342c4fc937'
CHECKED_PRICE_SCHEMA = b"    '51061c0e78da7c5c873dc44267cf13a539d76a90e43b6c89976bf11047953b7d',\n"
CHECKED_PRICE_ADDITION = (b'    # Owner-confirmed price and promotion proposals with revalidation.\n'
    b"    '12cbe4ee0bcb2046c604f160c629c4376fb623873be5cc560e0018eed15f6716',\n")
INBOX_ADDITION = (b'    # Calculator inbox identity suggestions require explicit matching.\n'
    b"    '48487d18cf402fd18450373a134c34c048309c5da821b9211d370d0691e07c8f',\n")
SEARCH_ADDITION = (b'    # Calculator product table searches marketplace articles and identifiers.\n'
    b"    '09eb6169fb3821e1e939f1671953953aa2ed1e2a1aff8b226dc18690785707f0',\n")
SECURITY_ADDITION = (b'    # Owner sessions, client-specific MCP reports and atomic calculator imports.\n'
    + ("    '" + SECURITY_INVENTORY + "',\n").encode('ascii'))
WAF_ADDITION = (b'    # Owner WAF dashboard and bounded retry protection for marketplace reads.\n'
    + ("    '" + WAF_INVENTORY + "',\n").encode('ascii'))
REVIEWS_ADDITION = (b'    # Scoped Ozon review previews and single-use reply confirmations.\n'
    + ("    '" + REVIEWS_INVENTORY + "',\n").encode('ascii'))
DEVELOPMENT_ADDITION = (b'    # Ozon product observations and gated development proposals.\n'
    + ("    '" + DEVELOPMENT_INVENTORY + "',\n").encode('ascii'))
SUPPLY_ADDITION = (b'    # Read-only Ozon FBO supply preview and draft slot lookup.\n'
    + ("    '" + SUPPLY_INVENTORY + "',\n").encode('ascii'))
PROMOTION_ADDITION = (b'    # Read-only Ozon promotion preview.\n'
    + ("    '" + PROMOTION_INVENTORY + "',\n").encode('ascii'))
CARGO_ADDITION = (b'    # Read-only Ozon customer views and FBO cargo structure.\n'
    + ("    '" + CARGO_INVENTORY + "',\n").encode('ascii'))
RECEIPT_BEFORE = (b"        atomic_json(self.active, {'release': name, 'manifest': sha, 'txn': j['txn'],\n"
                  b"                                 'previous': j['old'] if name == j['new'] else j['previous']})\n")
RECEIPT_AFTER = (b"        # A same-release restart must retain the last distinct rollback target.\n"
                 b"        atomic_json(self.active, {'release': name, 'manifest': sha, 'txn': j['txn'],\n"
                 b"                                 'previous': j['old'] if name == j['new'] and j['old'] != j['new'] else j['previous']})\n")


def analytics_controller():
    current = Path(__file__).with_name('cd.py').read_bytes().replace(b'\r\n', b'\n')
    previous = (current.replace(OZON_FAIR_SCAN, b'', 1).replace(OZON_QUOTA_ACTIVE, b'', 1).replace(OZON_QUOTA_BRIDGE, b'', 1).replace(RECEIPT_AFTER, RECEIPT_BEFORE, 1)
                .replace(OZON_ADDITION, b'', 1).replace(CHECKED_PRICE_SCHEMA, b'', 1)
                .replace(CHECKED_PRICE_ADDITION, b'', 1).replace(INBOX_ADDITION, b'', 1)
                .replace(SEARCH_ADDITION, b'', 1).replace(SECURITY_ADDITION, b'', 1)
                .replace(WAF_ADDITION, b'', 1).replace(REVIEWS_ADDITION, b'', 1)
                .replace(DEVELOPMENT_ADDITION, b'', 1).replace(SUPPLY_ADDITION, b'', 1)
                .replace(PROMOTION_ADDITION, b'', 1)
                .replace(CARGO_ADDITION, b'', 1))
    if (current.count(OZON_FAIR_SCAN) != 1 or current.count(OZON_QUOTA_ACTIVE) != 1 or current.count(OZON_QUOTA_BRIDGE) != 1 or current.count(RECEIPT_AFTER) != 1
            or current.count(OZON_ADDITION) != 1 or current.count(CHECKED_PRICE_SCHEMA) != 1
            or current.count(CHECKED_PRICE_ADDITION) != 1
            or current.count(INBOX_ADDITION) != 1
            or current.count(SEARCH_ADDITION) != 1
            or current.count(SECURITY_ADDITION) != 1
            or current.count(WAF_ADDITION) != 1
            or current.count(REVIEWS_ADDITION) != 1
            or current.count(DEVELOPMENT_ADDITION) != 1
            or current.count(SUPPLY_ADDITION) != 1
            or current.count(PROMOTION_ADDITION) != 1
            or current.count(CARGO_ADDITION) != 1
            or admission.digest(previous) != ANALYTICS_CONTROLLER_SHA):
        raise AssertionError('Unexpected Ozon controller')
    return previous


def products_controller():
    installed = analytics_controller()
    addition = ("    '" + admission.ANALYTICS[2] + "',\n").encode('ascii')
    previous = installed.replace(addition, b'', 1)
    if installed.count(addition) != 1 or admission.digest(previous) != admission.ANALYTICS[3]:
        raise AssertionError('Unexpected product schedules controller')
    return previous


def profiles_controller():
    installed = products_controller()
    addition = ("    '" + admission.PRODUCTS[2] + "',\n").encode('ascii')
    previous = installed.replace(addition, b'', 1)
    if installed.count(addition) != 1 or admission.digest(previous) != admission.PRODUCTS[3]:
        raise AssertionError('Unexpected profile schedules controller')
    return previous


def accounts_controller():
    installed = profiles_controller()
    addition = ("    '" + admission.APPROVED + "',\n").encode('ascii')
    if installed.count(addition) != 1:
        raise AssertionError('Expected reviewed profile schedules inventory')
    previous = installed.replace(addition, b'', 1)
    if admission.digest(previous) != admission.CONTROLLER_SHA:
        raise AssertionError('Unexpected accounts controller')
    return previous


class AdmissionTests(unittest.TestCase):
    def test_admit_adjacent_successor(self):
        old = accounts_controller()
        new = profiles_controller()
        self.assertEqual(admission.candidate(old), new)
        self.assertEqual(admission.candidate(new), new)
        self.assertNotEqual(len(old), len(new))
        with self.assertRaises(ValueError):
            admission.candidate(old + b'\n')

    def test_product_successor(self):
        new = products_controller()
        self.assertEqual(admission.candidate(profiles_controller(), admission.PRODUCTS), new)
        self.assertEqual(admission.candidate(new, admission.PRODUCTS), new)
        with self.assertRaises(ValueError):
            admission.candidate(accounts_controller(), admission.PRODUCTS)

    def test_analytics_successor(self):
        new = analytics_controller()
        self.assertEqual(admission.candidate(products_controller(), admission.ANALYTICS), new)
        self.assertEqual(admission.candidate(new, admission.ANALYTICS), new)
        with self.assertRaises(ValueError):
            admission.candidate(profiles_controller(), admission.ANALYTICS)

    @unittest.skipUnless(sys.platform == 'linux', 'native release controller')
    def test_rollback(self):
        import cd
        for src, dst in [(admission.PREVIOUS,admission.APPROVED), (admission.APPROVED,admission.PREVIOUS)]:
            with patch.object(cd, 'market_inventory', side_effect=[src,dst]):
                self.assertEqual(cd.market_transition('old','new'), 'preserve_blocked_finance')
        unrelated_predecessor = cd.MARKET_REPORT_SUCCESSORS[cd.MARKET_REPORT_SUCCESSORS.index(admission.PREVIOUS) - 1]
        with patch.object(cd, 'market_inventory', side_effect=[unrelated_predecessor, admission.APPROVED]):
            with self.assertRaises(cd.ReleaseError):
                cd.market_transition('old','new')
        for src, dst in [(admission.APPROVED, admission.PRODUCTS[2]), (admission.PRODUCTS[2], admission.APPROVED)]:
            with patch.object(cd, 'market_inventory', side_effect=[src, dst]):
                self.assertEqual(cd.market_transition('old','new'), 'preserve_blocked_finance')
        for src, dst in [(admission.PRODUCTS[2], admission.ANALYTICS[2]), (admission.ANALYTICS[2], admission.PRODUCTS[2])]:
            with patch.object(cd, 'market_inventory', side_effect=[src, dst]):
                self.assertEqual(cd.market_transition('old','new'), 'preserve_blocked_finance')
        for src, dst in [(admission.ANALYTICS[2], OZON_INVENTORY), (OZON_INVENTORY, admission.ANALYTICS[2])]:
            with patch.object(cd, 'market_inventory', side_effect=[src, dst]):
                self.assertEqual(cd.market_transition('old','new'), 'preserve_blocked_finance')
        for src, dst in [(OZON_INVENTORY, CHECKED_PRICE_INVENTORY), (CHECKED_PRICE_INVENTORY, OZON_INVENTORY)]:
            with patch.object(cd, 'market_inventory', side_effect=[src, dst]):
                self.assertEqual(cd.market_transition('old','new'), 'preserve_blocked_finance')
        for src, dst in [(CHECKED_PRICE_INVENTORY, INBOX_INVENTORY), (INBOX_INVENTORY, CHECKED_PRICE_INVENTORY)]:
            with patch.object(cd, 'market_inventory', side_effect=[src, dst]):
                self.assertEqual(cd.market_transition('old','new'), 'preserve_blocked_finance')
        for src, dst in [(INBOX_INVENTORY, SEARCH_INVENTORY), (SEARCH_INVENTORY, INBOX_INVENTORY)]:
            with patch.object(cd, 'market_inventory', side_effect=[src, dst]):
                self.assertEqual(cd.market_transition('old','new'), 'preserve_blocked_finance')
        for src, dst in [(SEARCH_INVENTORY, SECURITY_INVENTORY), (SECURITY_INVENTORY, SEARCH_INVENTORY)]:
            with patch.object(cd, 'market_inventory', side_effect=[src, dst]):
                self.assertEqual(cd.market_transition('old','new'), 'preserve_blocked_finance')
        for src, dst in [(SECURITY_INVENTORY, WAF_INVENTORY), (WAF_INVENTORY, SECURITY_INVENTORY)]:
            with patch.object(cd, 'market_inventory', side_effect=[src, dst]):
                self.assertEqual(cd.market_transition('old','new'), 'preserve_blocked_finance')
        for src, dst in [(WAF_INVENTORY, REVIEWS_INVENTORY), (REVIEWS_INVENTORY, WAF_INVENTORY)]:
            with patch.object(cd, 'market_inventory', side_effect=[src, dst]):
                self.assertEqual(cd.market_transition('old','new'), 'preserve_blocked_finance')
        for src, dst in [(REVIEWS_INVENTORY, DEVELOPMENT_INVENTORY), (DEVELOPMENT_INVENTORY, REVIEWS_INVENTORY)]:
            with patch.object(cd, 'market_inventory', side_effect=[src, dst]):
                self.assertEqual(cd.market_transition('old','new'), 'preserve_blocked_finance')
        for src, dst in [(DEVELOPMENT_INVENTORY, SUPPLY_INVENTORY), (SUPPLY_INVENTORY, DEVELOPMENT_INVENTORY)]:
            with patch.object(cd, 'market_inventory', side_effect=[src, dst]):
                self.assertEqual(cd.market_transition('old','new'), 'preserve_blocked_finance')
        for src, dst in [(SUPPLY_INVENTORY, PROMOTION_INVENTORY), (PROMOTION_INVENTORY, SUPPLY_INVENTORY)]:
            with patch.object(cd, 'market_inventory', side_effect=[src, dst]):
                self.assertEqual(cd.market_transition('old','new'), 'preserve_blocked_finance')
        for src, dst in [(PROMOTION_INVENTORY, CARGO_INVENTORY), (CARGO_INVENTORY, PROMOTION_INVENTORY)]:
            with patch.object(cd, 'market_inventory', side_effect=[src, dst]):
                self.assertEqual(cd.market_transition('old','new'), 'preserve_blocked_finance')
        with patch.object(cd, 'market_inventory', side_effect=[PROMOTION_INVENTORY, REALIZATION_INVENTORY]):
            with self.assertRaises(cd.ReleaseError):
                cd.market_transition('old','new')
        with patch.object(cd, 'market_inventory', side_effect=[SUPPLY_INVENTORY, CARGO_INVENTORY]):
            with self.assertRaises(cd.ReleaseError):
                cd.market_transition('old','new')
        with patch.object(cd, 'market_inventory', side_effect=[DEVELOPMENT_INVENTORY, PROMOTION_INVENTORY]):
            with self.assertRaises(cd.ReleaseError):
                cd.market_transition('old','new')
        with patch.object(cd, 'market_inventory', side_effect=[REVIEWS_INVENTORY, SUPPLY_INVENTORY]):
            with self.assertRaises(cd.ReleaseError):
                cd.market_transition('old','new')
        with patch.object(cd, 'market_inventory', side_effect=[WAF_INVENTORY, DEVELOPMENT_INVENTORY]):
            with self.assertRaises(cd.ReleaseError):
                cd.market_transition('old','new')
        with patch.object(cd, 'market_inventory', side_effect=[SECURITY_INVENTORY, REVIEWS_INVENTORY]):
            with self.assertRaises(cd.ReleaseError):
                cd.market_transition('old','new')
        with patch.object(cd, 'market_inventory', side_effect=[SEARCH_INVENTORY, WAF_INVENTORY]):
            with self.assertRaises(cd.ReleaseError):
                cd.market_transition('old','new')
        with patch.object(cd, 'market_inventory', side_effect=[INBOX_INVENTORY, SECURITY_INVENTORY]):
            with self.assertRaises(cd.ReleaseError):
                cd.market_transition('old','new')
        with patch.object(cd, 'market_inventory', side_effect=[CHECKED_PRICE_INVENTORY, SEARCH_INVENTORY]):
            with self.assertRaises(cd.ReleaseError):
                cd.market_transition('old','new')
        with patch.object(cd, 'market_inventory', side_effect=[OZON_INVENTORY, INBOX_INVENTORY]):
            with self.assertRaises(cd.ReleaseError):
                cd.market_transition('old','new')
        with patch.object(cd, 'market_inventory', side_effect=[admission.ANALYTICS[2], CHECKED_PRICE_INVENTORY]):
            with self.assertRaises(cd.ReleaseError):
                cd.market_transition('old','new')
        with patch.object(cd, 'market_inventory', side_effect=[admission.PRODUCTS[2], OZON_INVENTORY]):
            with self.assertRaises(cd.ReleaseError):
                cd.market_transition('old','new')

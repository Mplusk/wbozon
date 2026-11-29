import gc
import json
import os
import secrets
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import content_factory_accounts as accounts
from portal import Vault


class AccountsTests(unittest.TestCase):
    A = '17841400000000001'
    B = '17841400000000002'

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.vault = Vault(os.path.join(self.temp.name, 'vault.sqlite'), secrets.token_bytes(32))

    def tearDown(self):
        gc.collect()
        self.temp.cleanup()

    def test_upgrade_keeps_existing_destination_until_owner_selects_verified_account(self):
        state = accounts.public_state(self.vault)
        self.assertEqual(state, {'revision': 0, 'selected_account_id': accounts.LEGACY_ACCOUNT_ID,
            'accounts': [{'instagram_account_id': accounts.LEGACY_ACCOUNT_ID, 'status': 'verified', 'username': 'sidzenshop'}]})
        pending = accounts.add(self.vault, self.A, 0)
        self.assertEqual(pending['accounts'][1]['status'], 'pending')
        self.assertEqual(pending, accounts.add(self.vault, self.A, pending['revision']))
        with self.assertRaises(ValueError):
            accounts.select(self.vault, self.A, 1)
        check = accounts.challenge(self.vault, now=100)
        self.assertTrue(check['pending'])
        self.assertEqual(check['instagram_account_id'], self.A)
        self.assertEqual(len(check['nonce']), 43)
        self.assertEqual(pending, accounts.public_state(self.vault))
        self.assertEqual(accounts.challenge(self.vault, now=101), {'pending': False})
        self.assertTrue(accounts.complete(self.vault, self.A, check['nonce'], 'verified', 'second.shop', now=102)['updated'])
        self.assertEqual(accounts.selected_account_id(self.vault), accounts.LEGACY_ACCOUNT_ID)
        with self.assertRaises(accounts.AccountConflict):
            accounts.select(self.vault, self.A, 1)
        state = accounts.select(self.vault, self.A, 2)
        self.assertEqual(state['selected_account_id'], self.A)
        self.assertEqual(state['accounts'][1]['username'], 'second.shop')
        with self.assertRaises(ValueError):
            accounts.remove(self.vault, self.A, 3)
        accounts.remove(self.vault, accounts.LEGACY_ACCOUNT_ID, 3)
        self.assertEqual(accounts.public_state(self.vault)['accounts'], state['accounts'][1:])
        with closing(sqlite3.connect(self.vault.path)) as db:
            self.assertEqual(accounts.selected_account_id(self.vault, db=db), self.A)
            events = db.execute('SELECT event FROM content_factory_account_audit ORDER BY id').fetchall()
            self.assertEqual([event for (event,) in events], ['request_verification', 'verified', 'select', 'remove'])
        with open(self.vault.path, 'rb') as vaultfile:
            data = vaultfile.read()
            self.assertNotIn(check['nonce'].encode(), data)
            self.assertNotIn(b'second.shop', data)

    def test_reject_replays_swapped_and_removed_accounts_without_automatic_retry(self):
        accounts.add(self.vault, self.A, 0)
        accounts.add(self.vault, self.B, 1)
        first = accounts.challenge(self.vault, now=10)
        second = accounts.challenge(self.vault, now=10)
        self.assertNotEqual(first['nonce'], second['nonce'])
        self.assertFalse(accounts.complete(self.vault, self.B, first['nonce'], 'verified', 'other', now=11)['updated'])
        accounts.remove(self.vault, self.B, 2)
        self.assertFalse(accounts.complete(self.vault, self.B, second['nonce'], 'verified', 'other', now=11)['updated'])
        self.assertTrue(accounts.complete(self.vault, self.A, first['nonce'], 'denied', now=11)['updated'])
        self.assertFalse(accounts.complete(self.vault, self.A, first['nonce'], 'verified', 'one', now=12)['updated'])
        self.assertEqual(accounts.challenge(self.vault, now=1000), {'pending': False})
        accounts.add(self.vault, self.A, 4)
        again = accounts.challenge(self.vault, now=1000)
        self.assertNotEqual(again['nonce'], first['nonce'])
        self.assertFalse(accounts.complete(self.vault, self.A, first['nonce'], 'verified', 'one', now=1001)['updated'])
        self.assertTrue(accounts.complete(self.vault, self.A, again['nonce'], 'error', now=1001)['updated'])
        self.assertEqual(accounts.challenge(self.vault, now=2000), {'pending': False})

    def test_expiry_at_deadline_fails_closed_with_either_order_of_callbacks(self):
        accounts.add(self.vault, self.A, 0)
        check = accounts.challenge(self.vault, now=100)
        deadline = 100 + accounts.LEASE_SECONDS
        self.assertFalse(accounts.complete(self.vault, self.A, check['nonce'], 'verified', 'one', now=deadline)['updated'])
        state = accounts.public_state(self.vault)
        self.assertEqual(state['accounts'][1]['status'], 'error')
        accounts.add(self.vault, self.A, state['revision'])
        next_check = accounts.challenge(self.vault, now=deadline)
        deadline += accounts.LEASE_SECONDS
        self.assertEqual(accounts.challenge(self.vault, now=deadline), {'pending': False})
        self.assertFalse(accounts.complete(self.vault, self.A, next_check['nonce'], 'verified', 'one', now=deadline)['updated'])
        self.assertEqual(accounts.public_state(self.vault)['accounts'][1]['status'], 'error')

    def test_concurrent_owner_updates_and_worker_leases(self):
        def submit(account_id):
            try:
                accounts.add(self.vault, account_id, 0)
                return True
            except accounts.AccountConflict:
                return False
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(submit, [self.A, self.B])), [False, True])
            leases = list(pool.map(lambda _: accounts.challenge(self.vault), range(2)))
            self.assertEqual(sum(reply['pending'] for reply in leases), 1)
            lease = next(reply for reply in leases if reply['pending'])
            def verify(_):
                return accounts.complete(self.vault, lease['instagram_account_id'], lease['nonce'], 'verified', 'ig')['updated']
            self.assertEqual(sorted(pool.map(verify, range(2))), [False, True])

    def test_validation_and_tampered_state(self):
        for invalid in (self.A + '/media', '', '01', '０', 123, None, '2' * 33, '1\n'):
            with self.assertRaises(ValueError): accounts.add(self.vault, invalid, 0)
        with self.assertRaises(ValueError): accounts.add(self.vault, self.A, False)
        with self.assertRaises(ValueError): accounts.remove(self.vault, accounts.LEGACY_ACCOUNT_ID, 0)
        accounts.add(self.vault, self.A, 0)
        lease = accounts.challenge(self.vault)
        state = accounts.public_state(self.vault)
        self.assertNotIn('lease', json.dumps(state))
        for status, username in [('verified', ''), ('verified', '<a>'), ('denied', 'unexpected'), ('active', 'name')]:
            with self.assertRaises(ValueError): accounts.complete(self.vault, self.A, lease['nonce'], status, username)
        state['selected_account_id'] = self.A
        self.vault.save(accounts.SLOT, state)
        with self.assertRaises(ValueError): accounts.selected_account_id(self.vault)

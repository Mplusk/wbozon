import json
import unittest
from unittest.mock import patch

import content_factory_accounts as accounts
import content_factory_live_schedule as schedule
import test_portal


class AnalyticsPortal(unittest.TestCase):
    request = test_portal.Tests.request
    tearDown = test_portal.Tests.tearDown

    def setUp(self):
        test_portal.Tests.setUp(self)

    def test_verified_account_list_requires_worker_token(self):
        schedule.create_claim_token(self.vault)
        token = self.vault.read(schedule.CLAIM_TOKEN_SLOT)['token']
        second = '17841490000000019'
        accounts.add(self.vault, second, 0)
        path = '/api/content-factory/analytics/accounts'
        denied = self.request(path, auth='x'*43, cookie=False, origin=False)
        self.assertTrue(denied['status'].startswith('401'))
        reply = self.request(path, auth=token, cookie=False, origin=False)
        self.assertEqual(reply['status'], '200 OK')
        self.assertEqual(json.loads(reply['body']), {'accounts':[
            {'id':accounts.LEGACY_ACCOUNT_ID, 'username':'sidzenshop'}]})

    def test_owner_filter_accepts_only_known_account(self):
        with patch('content_factory.snapshot', return_value={'workflow':{}, 'status':'unavailable'}):
            good = self.request(headers={'QUERY_STRING':'tab=content-factory&instagram_account='+accounts.LEGACY_ACCOUNT_ID})
            self.assertEqual(good['status'], '200 OK')
            bad = self.request(headers={'QUERY_STRING':'tab=content-factory&instagram_account=12345'})
            self.assertTrue(bad['status'].startswith('400'))
            duplicate = self.request(headers={'QUERY_STRING':'tab=content-factory&instagram_account=all&instagram_account=all'})
            self.assertTrue(duplicate['status'].startswith('400'))

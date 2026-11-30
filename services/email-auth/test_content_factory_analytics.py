import json
import os
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import content_factory_analytics as analytics


class AnalyticsTests(unittest.TestCase):
    now = datetime(2026,11,30,12,tzinfo=timezone.utc)
    account = '123456789'

    def row(self):
        return {'instagram_account_id':self.account,'sampled_at':'2026-11-30T08:00:00Z',
                'since':'2026-11-02T00:00:00Z','until':'2026-11-30T00:00:00Z',
                'reach_days_json':json.dumps([{'end_time':'2026-11-29T08:00:00Z','value':21}]),
                'views_total':37.0,'reach_status':'ok','views_status':'ok'}

    def test_success_and_partial_pages(self):
        post = {'instagram_account_id':self.account,'post_id':'4567','status':'published',
                'published_at':'2026-11-29T12:00:00Z','media_type':'reel'}
        def fetch(token, table):
            return ([post, {**post,'post_id':None}, {**post,'status':'ready'}],True) if table == analytics.QUEUE else ([self.row()],False)
        with patch.object(analytics,'_all',side_effect=fetch):
            result = analytics.collect('dummy',self.now)
        self.assertEqual(len(result['publications']['items']),1)
        self.assertTrue(result['publications']['has_more'])
        entry = result['insights']['accounts'][0]
        self.assertEqual(entry['views_total'],37)
        self.assertFalse(entry['stale'])
        self.assertEqual(json.loads(entry['reach_days_json'])[0]['value'],21)

    def test_duplicate_and_stale(self):
        row = self.row()
        with patch.object(analytics,'_all',side_effect=[([],False),([row,row],False)]):
            self.assertEqual(analytics.collect('dummy',self.now)['insights']['accounts'],[])
        old = dict(row,sampled_at='2026-11-01T08:00:00Z')
        self.assertTrue(analytics._insight(old,self.now)['stale'])

    def test_unavailable_and_empty(self):
        with patch.object(analytics,'_all',side_effect=ValueError):
            result = analytics.collect('dummy',self.now)
        self.assertEqual(result['insights']['status'],'unavailable')
        with patch.object(analytics,'_all',return_value=([],False)):
            result = analytics.collect('dummy',self.now)
        self.assertEqual(result['publications'],{'status':'available','items':[],'has_more':False})

    def test_cursor_loop_fails_closed(self):
        with patch.object(analytics,'_page',return_value={'data':[],'nextCursor':'same'}):
            with self.assertRaises(ValueError):
                analytics._all('dummy',analytics.QUEUE)

    def test_isolated_worker_does_not_write_bytecode(self):
        # The release checker hashes the packaged tree after the service tests.
        # Isolated mode ignores PYTHONDONTWRITEBYTECODE, so exercise the actual
        # subprocess invocation with invalid input to stop before network access.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            shutil.copy(Path(analytics.__file__), root / 'content_factory_analytics.py')
            shutil.copy(Path(analytics.content_factory.__file__), root / 'content_factory.py')
            original_run = subprocess.run
            def run_worker(args, **kwargs):
                kwargs['input'] = b'x'
                return original_run(args, **kwargs)
            with patch.object(analytics, '__file__', str(root / 'content_factory_analytics.py')), \
                    patch.object(analytics.content_factory, '_token', return_value='x'*16), \
                    patch.object(analytics.subprocess, 'run', side_effect=run_worker), \
                    patch.dict(os.environ, {'PYTHONDONTWRITEBYTECODE':'1'}):
                self.assertEqual(analytics.snapshot(object())['insights']['status'], 'unavailable')
            self.assertFalse((root / '__pycache__').exists())

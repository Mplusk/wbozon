import io
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
import watch


class WatchTests(unittest.TestCase):
    def test_event_window(self):
        prefix = b'event=portal_edge request_id=' + b'a'*32
        line = prefix + b' profile="mcp" status=429 matched=false rule=0 failure=false ms='
        data = b'ignore private-fixture\n' + b''.join(line+str(ms).encode()+b'\n' for ms in range(1,21))
        summary = watch.event_summary(io.BytesIO(data))
        self.assertEqual(summary['profiles']['mcp']['p95_ms'], 19)
        self.assertEqual(summary['alerts'], ['mcp_limited'])
        self.assertNotIn('private-fixture',str(summary))
        self.assertNotIn('a'*32,str(summary))
        self.assertIn('inspection_failed', watch.event_summary(io.BytesIO(
            line.replace(b'failure=false', b'failure=true')+b'3\n'))['alerts'])
        self.assertIn('no_edge_events',watch.event_summary(io.BytesIO())['alerts'])
        self.assertIn('event_overflow',watch.event_summary(io.BytesIO(b'x'*2048))['alerts'])

    def test_backup_age(self):
        now=datetime(2026,1,1,tzinfo=timezone.utc)
        record=dict(state='uploaded_and_verified',last_success=now.isoformat())
        self.assertTrue(watch.backup_ok(record,now+timedelta(hours=24)))
        self.assertFalse(watch.backup_ok(record,now+timedelta(hours=31)))
        self.assertFalse(watch.backup_ok(record,now-timedelta(seconds=1)))
        for broken in (None, {}, dict(record,state='failed'),dict(record,last_success='invalid')):
            self.assertFalse(watch.backup_ok(broken,now))

    @patch('watch.http.client.HTTPSConnection')
    def test_external(self, mock):
        conn=mock.return_value
        conn.sock.getpeercert.return_value={'notAfter':'Jan 1 00:00:00 2099 GMT'}
        conn.getresponse.return_value.status=200
        conn.getresponse.return_value.read.return_value=b'{"status":"ok"}'
        self.assertEqual(list(watch.public()),[])
        conn.getresponse.return_value.status=503
        self.assertEqual(list(watch.public()),['health_failed'])
        conn.connect.side_effect=OSError('private')
        self.assertEqual(list(watch.public()),['tls_or_health_failed'])

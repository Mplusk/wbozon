import gzip
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import dashboard
import geo_update


NOW = datetime(2026,12,15,12,tzinfo=timezone.utc)


def line(stamp, profile="mcp", matched=False, country="RU", decision="allow", status=200, mode="observe", failure=False):
    message = ('event=portal_edge request_id='+'a'*32+f' profile="{profile}" status={status} '
               f'matched={str(matched).lower()} rule=0 failure={str(failure).lower()} country={country} '
               f'decision={decision} mode={mode} geo_db=ready ms=4')
    return json.dumps({"MESSAGE":message,"__REALTIME_TIMESTAMP":str(int(stamp.timestamp()*1_000_000))}).encode()


def observed():
    return [line(NOW-timedelta(days=days,hours=i)) for days in (0,1,2,3) for i in range(8)]


def eligible(rows):
    summary = dashboard.summarise(rows, NOW)
    summary["geo"] = {"status":"available"}
    return summary


class DashboardTests(unittest.TestCase):
    def test_counts_countries_and_blocks_without_addresses(self):
        rows=[line(NOW,decision="geo",country="CN",status=403),line(NOW,decision="scanner",status=429)]
        result=dashboard.summarise(rows,NOW)
        self.assertEqual(result["traffic"]["total"],2)
        self.assertEqual(result["countries"]["CN"],1)
        self.assertEqual(result["decisions"]["scanner"],1)
        self.assertNotIn("192.0.2.1",str(result))
        self.assertNotIn("a"*32,str(result))
        self.assertFalse(result["observation"])

    def test_staging_waits_72_hours_sample_and_zero_matches(self):
        summary=eligible(observed())
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(dashboard.advance(summary,d,NOW),"mcp")
            policy=json.loads((Path(d)/"crs-profiles.json").read_text())
            self.assertEqual(policy["profiles"],["mcp"])
            self.assertIsNone(dashboard.advance(summary,d,NOW+timedelta(hours=1)))
        for rows in (observed()[:-8], observed()+[line(NOW,matched=True,decision="observe")]):
            with tempfile.TemporaryDirectory() as d:
                self.assertIsNone(dashboard.advance(eligible(rows),d,NOW))
        summary["log_truncated"]=True
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(dashboard.advance(summary,d,NOW))

    def test_failed_and_matched_responses_prevent_activation(self):
        for bad in (line(NOW,status=500),
                    line(NOW,status=503,decision="failure",failure=True),
                    line(NOW,status=403,decision="observe",matched=True)):
            summary=eligible(observed()+[bad])
            with self.subTest(bad=bad), tempfile.TemporaryDirectory() as d:
                self.assertIsNone(dashboard.advance(summary,d,NOW))
        failed_only=eligible([line(NOW,status=500)])
        self.assertEqual(failed_only["observation"]["mcp"]["errors"],1)
        self.assertIsNone(failed_only["observation"]["mcp"]["first"])

    def test_stale_geo_database_or_runtime_prevents_activation(self):
        summary=eligible(observed())
        summary["geo"]={"status":"unavailable"}
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(dashboard.advance(summary,d,NOW))
        summary=eligible(observed())
        summary["geo_runtime"]="unknown"
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(dashboard.advance(summary,d,NOW))


class GeoUpdateTests(unittest.TestCase):
    def test_verified_database_replacement_and_failed_update_preserves_old(self):
        content=b"sample database"*100
        digest=hashlib.sha1(content,usedforsecurity=False).hexdigest()
        path="https://download.db-ip.com/free/dbip-country-lite-2026-12.mmdb.gz"
        page=('<dt>Format</dt><dd>MMDB</dd><dt>SHA1SUM</dt><dd>'+digest+
              '</dd><a href="'+path+'">Download</a>').encode()
        def source(url,limit):
            return page if url==geo_update.PAGE else gzip.compress(content)
        with tempfile.TemporaryDirectory() as d, patch("geo_update.subprocess.run") as valid:
            self.assertEqual(geo_update.update(d,"validator",source,NOW),"updated")
            self.assertEqual((Path(d)/"country.mmdb").read_bytes(),content)
            self.assertEqual(geo_update.update(d,"validator",source,NOW),"current")
            self.assertEqual(valid.call_count,1)
            def bad(url,limit):
                return page if url==geo_update.PAGE else gzip.compress(b"wrong"*300)
            (Path(d)/"country.mmdb").write_bytes(b"previous")
            with self.assertRaises(ValueError):
                geo_update.update(d,"validator",bad,NOW)
            self.assertEqual((Path(d)/"country.mmdb").read_bytes(),b"previous")

    def test_untrusted_or_stale_sources_are_rejected(self):
        self.assertRaises(ValueError,geo_update.published,b"no source",NOW)
        with self.assertRaises(ValueError):
            geo_update.fetch("https://example.invalid/file",1)


if __name__ == "__main__":
    unittest.main()

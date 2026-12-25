import copy
import tempfile
import time
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import external_mcp
import market_specs
import ozon_review_inbox as inbox


class ReviewInboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.creds = {"client_id": "synthetic", "api_key": "synthetic-key"}
        self.args = {"date_from": "2026-12-01", "date_to": "2026-12-25", "limit": 3}
        self.data = [self.fixture("one", text="Полезный отзыв", status="PROCESSED"),
                     self.fixture("two", text="Ответ уже есть", comments=1),
                     self.fixture("three", text=""),
                     self.fixture("four", text="Проверить позже")]
        self.calls = []
        mock = patch("ozon_review_inbox.dev.fetch", side_effect=self.fetch)
        mock.start()
        self.addCleanup(mock.stop)
        comments = patch("ozon_review_inbox._comment_fetch", side_effect=self.fetch_comments)
        comments.start()
        self.addCleanup(comments.stop)

    @staticmethod
    def fixture(ident, *, text, status="NEW", comments=0):
        return {"id": ident, "sku": 123456, "published_at": "2026-12-24T10:00:00Z",
                "rating": 5, "status": status, "text": text, "comments_amount": comments,
                "photos_amount": 0, "videos_amount": 0, "photos": [], "videos": []}

    def fetch(self, operation, body, creds, directory, deadline):
        self.calls.append(operation)
        if operation == "ozon_reviews_list_v2":
            start = next((i + 1 for i, row in enumerate(self.data) if row["id"] == body["last_id"]), 0)
            rows = copy.deepcopy(self.data[start:start + 20])
            return {"reviews": rows, "has_next": start + len(rows) < len(self.data),
                    "last_id": rows[-1]["id"] if rows else ""}, "2026-12-25T14:00:00Z"
        if operation == "ozon_post_v2_review_info":
            if body["review_id"] == "four":
                raise urllib.error.HTTPError("", 403, "Forbidden", {}, None)
            return copy.deepcopy(next(row for row in self.data if row["id"] == body["review_id"])), "2026-12-25T14:00:01Z"
        raise AssertionError("Unexpected Ozon operation")

    def fetch_comments(self, body, creds, directory, deadline):
        self.calls.append("ozon_list_comments")
        comments = []
        if body["review_id"] == "two" and body["offset"] == 0:
            comments = [{"id": "comment-two", "review_id": "two", "is_owner": True,
                         "is_published": False, "is_rejected": False}]
        return {"comments": comments}, "2026-12-25T14:00:02Z"

    def read(self, args=None, creds=None):
        args = args or self.args
        market_specs.validate("ozon_review_inbox", args)
        return inbox.read(args, creds or self.creds, self.tmp.name, time.monotonic() + 20)

    def test_pages_count_verified_and_unverified_without_treating_status_as_reply(self):
        first = self.read()
        self.assertEqual(first["status"], "in_progress")
        self.assertFalse(first["complete"])
        self.assertEqual(first["summary"]["candidate_for_reply"], 1)
        self.assertEqual(first["summary"]["seller_reply_exists"], 1)
        self.assertEqual(first["summary"]["rating_only"], 1)
        self.assertFalse(first["items"][0]["seller_reply_present"])
        self.assertEqual(first["items"][0]["status"], "PROCESSED")
        self.assertEqual(first["items"][1]["seller_reply_moderation"], "pending_moderation")
        self.assertFalse(first["items"][2]["can_reply"])
        second = self.read(dict(self.args, inbox_cursor=first["next_cursor"]))
        self.assertEqual(second["status"], "partial")
        self.assertFalse(second["complete"])
        self.assertEqual(second["summary"]["observed_reviews"], 4)
        self.assertEqual(second["summary"]["unverified"], 1)
        self.assertIsNone(second["items"][0]["seller_reply_present"])
        self.assertEqual(second["items"][0]["source_issue"]["http_status"], 403)
        self.assertEqual(second["source_issues"][0]["http_status"], 403)
        self.assertEqual(second["coverage"], "partial_period")
        self.assertEqual(second["timezone"], "UTC")
        self.assertIsNone(second["next_cursor"])
        self.assertTrue(second["untrusted_data"])
        self.assertNotIn("ozon_post_v1_review_comment_create", self.calls)

    def test_cursor_is_bound_to_account_and_period(self):
        cursor = self.read()["next_cursor"]
        other = dict(self.creds, client_id="different-seller")
        with self.assertRaises(ValueError):
            self.read(dict(self.args, inbox_cursor=cursor), other)
        with self.assertRaises(ValueError):
            self.read(dict(self.args, date_from="2026-12-02", inbox_cursor=cursor))

    def test_complete_only_after_every_page_is_checked(self):
        self.data.pop()
        result = self.read()
        self.assertEqual(result["status"], "complete")
        self.assertTrue(result["complete"])
        self.assertEqual(result["coverage"], "observed_period")
        self.assertTrue(result["account_id"])
        self.assertEqual(result["summary"]["observed_reviews"], 3)
        self.assertIsNone(result["next_cursor"])

    def test_unsigned_media_is_exposed_but_incomplete_media_is_not_complete(self):
        self.data = [self.fixture("photo", text="")]
        self.data[0].update(photos_amount=1, photos=[{"url": "https://example.com/a.jpg", "width": 100}])
        result = self.read()
        self.assertEqual(result["items"][0]["disposition"], "candidate_for_reply")
        self.assertTrue(result["complete"])
        self.data[0]["photos"][0]["url"] = "https://example.com/a.jpg?token=private"
        result = self.read()
        self.assertIsNone(result["items"][0]["photos"])
        self.assertEqual(result["summary"]["media_unverified"], 1)
        self.assertFalse(result["complete"])
        self.assertNotIn("token=private", str(result))

    def test_tool_is_read_only_and_limit_is_bounded(self):
        tool = next(item for item in external_mcp.TOOLS if item["name"] == "ozon_review_inbox")
        self.assertTrue(tool["annotations"]["readOnlyHint"])
        self.assertEqual(tool["inputSchema"]["properties"]["limit"]["maximum"], 3)
        with self.assertRaises(ValueError):
            self.read(dict(self.args, limit=4))

    def test_comment_429_is_unknown_and_never_counted_as_unanswered(self):
        self.data = [self.fixture("one", text="Отзыв")]
        with patch("ozon_review_inbox._comment_fetch",
                   side_effect=urllib.error.HTTPError("", 429, "Too Many Requests", {}, None)):
            result = self.read()
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["summary"]["candidate_for_reply"], 0)
        self.assertIsNone(result["items"][0]["seller_reply_present"])
        self.assertEqual(result["items"][0]["source_issue"]["http_status"], 429)

    def test_repeated_identity_and_unconfirmed_next_page_fail_closed(self):
        self.data = [self.fixture("same", text=""), self.fixture("same", text="")]
        with self.assertRaises(ValueError):
            self.read()
        with patch("ozon_review_inbox.dev.fetch", return_value=(
                {"reviews": [], "has_next": True}, "2026-12-25T14:00:00Z")):
            with self.assertRaises(ValueError):
                self.read()

    def test_future_days_are_not_reported_as_a_complete_empty_queue(self):
        self.data = []
        future = (datetime.now(timezone.utc).date()+timedelta(days=1)).isoformat()
        result = self.read({"date_from":future,"date_to":future,"limit":1})
        self.assertEqual(result["status"], "partial")
        self.assertFalse(result["complete"])
        self.assertEqual(result["provisional_dates"], [future])
        self.assertEqual(result["source_issues"][0]["status"], "future_dates_not_observable")


if __name__ == "__main__":
    unittest.main()

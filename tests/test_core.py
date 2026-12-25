"""Tests for the parts that need no network."""
import tempfile
import unittest
from pathlib import Path

from models import Job
from sanitizer import clean_text, post_txt
from storage import Storage


class CoreTests(unittest.TestCase):
    def test_sanitizer_removes_footer_and_urls(self) -> None:
        raw = "Pack 1\nhttps://mega.nz/x\nJoin our channel\nCredit: maker"
        self.assertEqual(clean_text(raw, ["join our"]), "Pack 1\n\nCredit: maker")

    def test_pending_markers(self) -> None:
        self.assertIn("Link: Pending", post_txt(Job(1, [1])))

    def test_queue_dedup_and_retry(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            store = Storage(Path(d) / "q.db")
            job = store.add("k", Job(1, [1], resolved_url="u"))
            self.assertIsNone(store.add("k", Job(1, [2])))
            self.assertTrue(store.url_seen("u", job.post_number + 1))
            job.approved = True
            job.retry()
            store.save(job)
            self.assertEqual(store.next_due().status, "approved")
            store.db.close()

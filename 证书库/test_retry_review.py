import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import fitz

import codex_review
from library import Library
from recognition import native_single_page
from retry_review import ReviewBatch


FORM = ("示例制剂,注射剂\n英国，法国\n鲁20300001号\nNo.Shandong20300001\n"
        "2032-03-12Marth 12th 2032\n山东省药品监督管理局\n2030-03-13March 13, 2030")


class RetryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.lib = Library(self.root, ai_review=True)

    def test_structure_reuse_never_shares_fields_or_pdf(self):
        batch = ReviewBatch(self.lib)
        result = [{"first_page": 1, "last_page": 1, "kind": "CPP", "version": "原件", "number": "private"}]
        with patch("retry_review.proposed_documents", return_value=result) as query:
            a = batch.propose([FORM], "one.ofd")
            b = batch.propose([FORM.replace("0001", "0002")], "two.ofd")
            self.assertEqual(a, b)
            self.assertNotIn("number", b[0])
            self.assertEqual(query.call_count, 1)
            batch.propose([FORM], "a.pdf")
            batch.propose([FORM], "b.pdf")
            self.assertEqual(query.call_count, 3)
        self.assertNotIn("2030", json.dumps(codex_review.evidence([FORM], True)))

    def test_outage_persists_and_resume_is_idempotent(self):
        with patch("retry_review.proposed_documents", side_effect=RuntimeError("额度不足")) as query:
            for idx in range(2):
                path = self.root / f"sample{idx}.pdf"
                with fitz.open() as pdf:
                    pdf.new_page().insert_text((30, 40), str(idx))
                    pdf.save(path)
                self.lib.import_file(path, self.lib.stamp(path), recognized_pages=["unclassified"])
            self.assertEqual(query.call_count, 1)
        restarted = Library(self.root, ai_review=True)
        self.assertEqual(restarted.listing("review", "", "", "")["pending_reviews"], 2)
        with patch("retry_review.proposed_documents", return_value=[]) as query:
            restarted.scan()
            self.assertFalse(query.called)
            with restarted.connect() as db:
                db.execute("UPDATE review_backoff SET retry_after=0")
            restarted.scan()
            restarted.scan()
            self.assertEqual(query.call_count, 2)
        result = restarted.listing("review", "", "", "")
        self.assertEqual(result["pending_reviews"], 0)
        self.assertEqual(len(result["items"]), 2)
        self.assertTrue(all("未确认该页段" in r["note"] for r in result["items"]))

    def test_legacy_dates_and_conflicts(self):
        self.assertEqual(native_single_page("示例制剂", FORM)["expiry"], "2032-03-12")
        self.assertEqual(native_single_page("示例制剂", FORM.replace("12th 2032", "12th 232"))["state"],
                         "date_pending")

    def test_isolated_session_and_no_fallback_on_limit(self):
        responses = [SimpleNamespace(returncode=0, stdout="Logged in using ChatGPT", stderr=""),
                     SimpleNamespace(returncode=1, stdout="usage_limit_reached", stderr="")]
        with patch.object(codex_review, "codex_executable", return_value=["cli"]), \
                patch("codex_review.subprocess.run", side_effect=responses) as run:
            with self.assertRaisesRegex(RuntimeError, "额度"):
                codex_review.proposed_documents([FORM], str(self.root), True)
            args = run.call_args.args[0]
            self.assertIn("--ephemeral", args)
            self.assertNotIn("resume", args)
            self.assertNotIn("20300001", run.call_args.kwargs["input"])
            self.assertNotIn("CODEX_THREAD_ID", run.call_args.kwargs["env"])
            self.assertEqual(run.call_count, 2)

import os
import tempfile

import unittest
from pathlib import Path
from unittest.mock import patch

import fitz

from codex_review import evidence
from library import Library
from recognition import apply_ai_cpp, recognize


class FormTests(unittest.TestCase):
    pages = [
        "药品出口销售证明\n鲁00000000号\n进口国（地区）：\n法国，英国\nFrance, United Kingdom",
        "成品（FPP）的剂型：\n注射用示例，注射剂\n1.2处方组成\n甲1g，乙0.5g，1.50g（C16H19）\n1.3",
        "正文\n" * 15 + "证明有效期：2035-06-21\nValidity of the certificate:21/06/2035",
        "签发日期：2032-06-22\nAPOSTILLE",
    ]

    def test_form_spanning_pages(self):
        items = evidence(self.pages)
        self.assertIn("法国，英国", items[0]["importing_countries"])
        self.assertEqual(items[1]["strength"], ["1.50g"])
        self.assertIn("证明有效期：2035-06-21", items[2]["lines"])
        meta = recognize("delivery", self.pages, True)
        self.assertEqual(meta["title"], "注射用示例 1.50g")
        self.assertEqual(meta["countries"], "法国，英国")
        self.assertEqual(meta["expiry"], "2035-06-21")
        proposal = dict(meta, countries=["法国", "英国"])
        self.assertEqual(apply_ai_cpp(meta, proposal)["state"], "active")
        for changes in ({"expiry": "2032-06-22"}, {"countries": ["英国"]}, {"title": "注射用示例 1g"}):
            self.assertEqual(apply_ai_cpp(meta, proposal | changes)["state"], "review")

    def test_structural_evidence_only(self):
        for items in (evidence(self.pages, True), evidence(self.pages + ["仅供备案"])):
            self.assertTrue(all(set(item) == {"page", "signals"} for item in items))


class IntakeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.lib = Library(Path(tmp.name), ai_review=True)
        self.path = self.lib.root / "sample.pdf"
        self.path.write_bytes(b"unreadable")
        os.utime(self.path, (1, 1))
        mcp = patch("library.GreenShield")
        self.call = mcp.start().return_value.__enter__.return_value.call
        self.addCleanup(mcp.stop)

    @patch("library.SETTINGS", {})
    def test_default_mode(self):
        self.call.side_effect = [{"ok": True}, {"status": "encrypted"}, {"status": "pending"}]
        self.lib.scan()
        self.assertEqual(self.call.call_args.args[0], "request_decryption")
        self.assertFalse(self.call.call_args.kwargs["force"])

    @patch("library.SETTINGS", {"apply_for_unreadable_files": True})
    def test_direct_batch_then_local_retry(self):
        other = self.lib.root / "test.ofd"
        other.write_bytes(b"PKbroken")
        os.utime(other, (1, 1))
        self.call.return_value = {"status": "submitted_unverified"}
        self.lib.scan()
        self.call.assert_called_once()
        self.assertEqual(self.call.call_args.args[0], "request_decryption")
        self.assertTrue(self.call.call_args.kwargs["force"])
        self.assertEqual(set(self.call.call_args.kwargs["paths"]), {str(self.path), str(other)})
        self.lib.scan()
        self.call.assert_called_once()
        self.lib.scan(force=True)
        self.assertEqual(self.call.call_count, 2)
        self.assertEqual(self.path.read_bytes(), b"unreadable")
        with fitz.open() as pdf:
            pdf.new_page()
            self.path.write_bytes(pdf.tobytes())
        os.utime(self.path, (2, 2))
        with patch.object(self.lib, "import_file") as process:
            self.lib.scan()
            self.lib.scan()
            process.assert_called_once_with(self.path, self.lib.stamp(self.path))
        self.assertEqual(self.call.call_count, 2)

    @patch("library.SETTINGS", {"apply_for_unreadable_files": True})
    def test_bad_pdf_and_copy_in_progress(self):
        self.path.write_bytes(b"%PDF-invalid")
        self.lib.scan()
        self.call.assert_not_called()
        os.utime(self.path, (2, 2))
        self.call.return_value = {"status": "pending"}
        self.lib.scan()
        self.lib.scan()
        self.call.assert_called_once()


if __name__ == "__main__":
    unittest.main()

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import fitz

from library import Library, fingerprint
from recognition import metadata


class IdentityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.lib = Library(Path(tmp.name))
        self.base = metadata("CPP", "海牙认证", "示例制剂 1.5g", "法国，英国",
                             "鲁00000001号", "2035-06-21", "active")
        self.serial = 0

    def deliver(self, *records):
        self.serial += 1
        path = self.lib.root / f"new{self.serial}.pdf"
        with fitz.open() as pdf:
            for i, record in enumerate(records):
                pdf.new_page().insert_text((30, 50), f"APOSTILLE No. {self.serial}-{i}")
            pdf.save(path)
        digest = fingerprint(path)
        pages = [m["number"] + f"\n附加证明书编号 {self.serial}-{i}" for i, m in enumerate(records)]
        self.lib.import_file(path, self.lib.stamp(path), [(i, i, m) for i, m in enumerate(records, 1)], pages)
        self.assertFalse(path.exists())
        return digest

    def items(self, view="cpp"):
        return self.lib.listing(view, "", "", "")["items"]

    def test_different_apostilles_and_exact_duplicate(self):
        digest = self.deliver(self.base)
        old, = self.items()
        new = self.deliver(dict(self.base, number="鲁 ０００００００１ 号", title="示例制剂1.5g", countries="英国、法国"))
        self.assertNotEqual(new, digest)
        self.assertEqual(self.items(), [old])
        self.assertEqual(self.items("review"), [])
        self.assertEqual(fingerprint(self.lib.document_path(old["id"])), digest)
        self.assertEqual(len(list(self.lib.active.rglob("*.pdf"))), 2)
        with self.lib.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM sources").fetchone()[0], 1)
        path = self.lib.root / "renamed.pdf"
        shutil.copyfile(self.lib.document_path(old["id"]), path)
        self.lib.import_file(path, self.lib.stamp(path))
        self.assertFalse(path.exists())
        self.assertEqual(self.items(), [old])

    def test_different_versions_and_numbers(self):
        self.deliver(self.base, dict(self.base, version="公证件"), dict(self.base, version="原件"),
                     dict(self.base, number="鲁00000002号"))
        self.assertEqual(len(self.items()), 4)

    def test_review_conflicts_and_resolution(self):
        self.deliver(self.base)
        old, = self.items()
        for change in ({"title": "示例制剂 15g"}, {"expiry": "2036-06-21"}, {"countries": "英国"},
                       {"state": "review"}, {"number": ""}, {"number": "鲁000000O1号"}):
            self.deliver(dict(self.base, **change))
            candidate, = self.items("review")
            self.assertIn("疑似重复", candidate["note"])
            self.assertEqual(candidate["matches"][0]["id"], old["id"])
            with self.assertRaises(ValueError):
                self.lib.update(candidate["id"], {})
            self.lib.confirm_duplicate(candidate["id"], old["id"])
            self.assertEqual(self.items(), [old])
        self.assertEqual(len(list(self.lib.active.rglob("*.pdf"))), 2)

    def test_shared_source_and_in_batch_match(self):
        digest = self.deliver(self.base, self.base, dict(self.base, countries="英国"),
                              dict(self.base, number="鲁00000003号"))
        self.assertEqual(len(self.items()), 2)
        candidate, = self.items("review")
        self.lib.confirm_duplicate(candidate["id"], candidate["matches"][0]["id"])
        self.assertEqual(fingerprint(self.lib.locate("来源", digest, "new1.pdf")), digest)
        self.assertEqual(len(self.items()), 2)
        self.deliver(self.base, dict(self.base, number="鲁00000004号"))
        self.assertEqual(len(self.items()), 3)

    def test_missing_archive_never_drops_delivery(self):
        self.deliver(self.base)
        old, = self.items()
        self.lib.document_path(old["id"]).unlink()
        self.deliver(self.base)
        item, = self.items("review")
        self.assertIn("无法核验", item["note"])
        with self.assertRaises(ValueError):
            self.lib.confirm_duplicate(item["id"], old["id"])
        self.assertTrue(self.lib.document_path(item["id"]).exists())

    def test_identity_check_runs_on_unverified_import(self):
        self.deliver(self.base)
        for evidence in ("鲁00000001号\nAPOSTILLE", "APOSTILLE"):
            path = self.lib.root / "scan.pdf"
            with fitz.open() as pdf:
                pdf.new_page()
                pdf.save(path)
            with patch("library.recognize", return_value=self.base):
                self.lib.import_file(path, self.lib.stamp(path), recognized_pages=[evidence])
        self.assertEqual(len(self.items()), 1)
        self.assertEqual(len(self.items("review")), 1)

    def test_repeated_splits_keep_absolute_page_numbers(self):
        path = self.lib.root / "bundle.pdf"
        with fitz.open() as pdf:
            for i in range(4):
                pdf.new_page()
            pdf.save(path)
        self.lib.import_file(path, self.lib.stamp(path), [(1, 4, metadata(title="package"))], ["x"] * 4)
        self.lib.split(self.items("review")[0]["id"], [2])
        second = next(i for i in self.items("review") if i["first_page"] == 2)
        self.lib.split(second["id"], [3])
        self.assertEqual(sorted((r["first_page"], r["last_page"]) for r in self.items("review")),
                         [(1, 1), (2, 2), (3, 4)])


if __name__ == "__main__":
    unittest.main()

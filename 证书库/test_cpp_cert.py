import contextlib
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

import cpp_cert as cli


class CliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.out = self.root / "exports"
        self.index = self.root / "证书库" / "数据" / "证书索引.sqlite3"
        self.index.parent.mkdir(parents=True)
        self.identity = "a" * 32
        with contextlib.closing(sqlite3.connect(self.index)) as db:
            db.execute("""CREATE TABLE certificates (
                id,kind,title,number,version,countries,expiry,state,filename,
                body,workshops,manufacturer,site,issuer)""")
            for key, countries, expiry, state in [
                    ("a", "法国，印度", "2099-01-01", "active"),
                    ("b", "印度尼西亚", "2098-01-01", "active"),
                    ("c", "印度", "2001-01-01", "active"),
                    ("d", "印度", "2099-01-01", "review"),
                    ("e", "印度", "", "date_pending"),
                    ("f", "印度", "unknown", "active")]:
                db.execute("INSERT INTO certificates VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           (key * 32, "CPP", "样品片 1.5g", "TEST-" + key, "原件",
                            countries, expiry, state, "sample.pdf", "Example Tablet",
                            "", "", "", ""))
            db.commit()
        self.pdf = self.root / "已入库" / "证书" / self.identity / "sample.pdf"
        self.pdf.parent.mkdir(parents=True)
        self.pdf.write_bytes(b"%PDF-1.7\nfixture\n%%EOF")

    def call(self, *args):
        return cli.run(cli.arguments().parse_args(list(map(str, args))), self.root)

    def test_read_only(self):
        before = self.index.read_bytes()
        self.assertEqual(self.call("doctor")["records"], 6)
        self.assertNotIn("body", self.call("show", self.identity))
        self.assertIn("body", self.call("show", self.identity, "--text"))
        with self.assertRaises(ValueError):
            self.call("show", "missing")
        self.assertEqual(self.index.read_bytes(), before)
        self.index.rename(self.index.with_suffix(".bak"))
        with self.assertRaises(sqlite3.OperationalError):
            self.call("doctor")
        self.assertFalse(self.index.exists())

    def test_filters(self):
        result = self.call("search", "样品", "1.5 g", "--country", "印度", "--kind", "cpp")
        self.assertEqual([r["id"] for r in result["items"]], [self.identity])
        self.assertEqual(self.call("search", "15g")["total"], 0)
        self.assertEqual(self.call("search", "tablet")["total"], 0)
        page = self.call("search", "tablet", "--body", "--limit", 1, "--offset", 1)
        self.assertEqual(page["total"], 2)
        self.assertEqual(page["items"][0]["number"], "TEST-b")
        self.assertEqual(self.call("search", "--version", "公证件")["total"], 0)
        self.assertEqual(self.call("search", "--status", "expired")["total"], 1)
        self.assertEqual(self.call("search", "--status", "date_pending")["total"], 2)

    def test_export(self):
        args = ("export", self.identity, "--out", self.out, "--name", "copy.pdf")
        self.assertTrue(self.call(*args, "--dry-run")["dry_run"])
        self.assertFalse(self.out.exists())
        expected = self.pdf.read_bytes()
        item = self.call(*args)["files"][0]
        self.assertEqual(item["sha256"], hashlib.sha256(expected).hexdigest())
        self.assertEqual((self.out / "copy.pdf").read_bytes(), expected)
        with self.assertRaises(FileExistsError):
            self.call(*args)
        self.assertEqual(self.pdf.read_bytes(), expected)

    def test_unsafe_exports(self):
        for key in "cdef":
            with self.assertRaises(ValueError):
                self.call("export", self.identity, key * 32, "--out", self.out)
        for path in (self.root, self.root / "已入库" / "copies", self.root / "过期"):
            with self.assertRaises(ValueError):
                self.call("export", self.identity, "--out", path)
        for name in ("../escape.pdf", "NUL.pdf", "other.ofd"):
            with self.assertRaises(ValueError):
                self.call("export", self.identity, "--out", self.out, "--name", name)
        self.pdf.write_bytes(b"unreadable")
        with self.assertRaises(ValueError):
            self.call("export", self.identity, "--out", self.out)
        self.assertFalse(self.out.exists())

    def test_json_error(self):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            self.assertEqual(cli.main(["show", "--json"]), 2)
        self.assertFalse(json.loads(stream.getvalue())["ok"])

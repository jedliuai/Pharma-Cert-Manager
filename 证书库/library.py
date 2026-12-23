import hashlib
import logging
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import time
import zipfile
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from threading import RLock
from uuid import uuid4
from zoneinfo import ZoneInfo

import fitz

from conversion import convert_ofd
from identity import candidates, compact, uncertainty
from retry_review import ReviewBatch, RETRY_SCHEMA
from recognition import (KINDS, VERSIONS, apply_ai_cpp, gmp_workshops, native_certificate_metadata,
                         normalized, ofd_pages, page_ranges, pdf_text_pages, recognize, text_pages,
                         validated_ai_ranges)
from shield import GreenShield
from settings import SETTINGS
from supplier_eu_gmp import SUPPLIER_FIELDS, SUPPLIER_KIND


ROOT = Path(__file__).resolve().parent.parent
METADATA = ("kind", "version", "title", "countries", "number", "expiry", "state", "note", "workshops",
            *SUPPLIER_FIELDS)
CERTIFICATE_COLUMNS = ("id", "source", "first_page", "last_page", "filename", "body", *METADATA, "search_key")
SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    digest TEXT PRIMARY KEY, name TEXT NOT NULL, raw_name TEXT NOT NULL,
    scanned INTEGER NOT NULL, imported TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS certificates (
    id TEXT PRIMARY KEY, source TEXT NOT NULL REFERENCES sources(digest),
    first_page INTEGER NOT NULL, last_page INTEGER NOT NULL, filename TEXT NOT NULL,
    body TEXT NOT NULL, kind TEXT NOT NULL, version TEXT NOT NULL, title TEXT NOT NULL,
    countries TEXT NOT NULL, number TEXT NOT NULL, expiry TEXT NOT NULL,
    state TEXT NOT NULL, note TEXT NOT NULL, search_key TEXT NOT NULL,
    workshops TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS certificate_listing ON certificates(state, kind, expiry, version);
CREATE INDEX IF NOT EXISTS certificate_source ON certificates(source);
CREATE TABLE IF NOT EXISTS inbox (
    name TEXT PRIMARY KEY, stamp TEXT NOT NULL, state TEXT NOT NULL,
    message TEXT NOT NULL, checked REAL NOT NULL
);
"""


def today():
    return datetime.now(ZoneInfo("Asia/Shanghai")).date()


def five_years_after(value):
    year = value.year + 5
    try:
        return value.replace(year=year)
    except ValueError:
        return value.replace(year=year, day=28)


def fingerprint(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def safe_text(value):
    return re.sub(r'[\x00-\x1f<>:"/\\|?*]', " ", value).strip(" .")[:105]


def filename_for(meta, source_name, first, last, total):
    if meta["number"]:
        country = re.split(r"[,，、]", meta["countries"])[0] if meta["version"] != "原件" else ""
        parts = [meta["number"], meta["title"], country,
                 meta["version"] if meta["version"] != "原件" else ""]
        name = " ".join(part for part in parts if part)
    elif meta["title"] and meta["title"] != Path(source_name).stem:
        name = " ".join(filter(None, (meta["title"], meta["version"] if meta["version"] != "原件" else "")))
    else:
        name = Path(source_name).stem
        if (first, last) != (1, total):
            name += f" 第{first}-{last}页"
    return (safe_text(name) or "资质证书") + ".pdf"


def make_pdf(source, destination, first, last):
    with fitz.open(source) as pdf:
        if not (1 <= first <= last <= len(pdf)):
            raise ValueError("页码超出 PDF 范围")
        if (first, last) == (1, len(pdf)):
            shutil.copyfile(source, destination)
            return
        with fitz.open() as result:
            result.insert_pdf(pdf, from_page=first - 1, to_page=last - 1)
            result.save(destination, garbage=3, deflate=True)


class Library:
    def __init__(self, root=ROOT, ai_review=False):
        self.root = root
        self.ai_review = ai_review
        self.data = root / "证书库" / "数据"
        self.data.mkdir(parents=True, exist_ok=True)
        self.db = self.data / "证书索引.sqlite3"
        self.active = root / "已入库"
        self.expired = root / "过期"
        self.active.mkdir(exist_ok=True)
        self.expired.mkdir(exist_ok=True)
        self.lock = RLock()
        self.seen = {}
        self.reviews = ReviewBatch(self)
        with self.connect() as db:
            db.executescript(SCHEMA)
            db.executescript(RETRY_SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            columns = {column["name"] for column in db.execute("PRAGMA table_info(certificates)")}
            for field in ("workshops", *SUPPLIER_FIELDS):
                if field not in columns:
                    db.execute(f"ALTER TABLE certificates ADD COLUMN {field} TEXT NOT NULL DEFAULT ''")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.db, timeout=15)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("PRAGMA secure_delete = ON")
            with db:
                yield db
        finally:
            db.close()

    def managed(self, base, category, identity, name):
        if (not re.fullmatch(r"[0-9a-f]{32}|[0-9a-f]{64}", identity)
                or not name or Path(name).name != name or base.is_symlink() or base.is_junction()):
            raise ValueError("归档路径无效")
        folder = base / category / identity
        for part in (folder.parent, folder):
            if part.is_symlink() or part.is_junction():
                raise ValueError("归档目录指向外部位置")
        path = folder / name
        if path.is_symlink():
            raise ValueError("归档文件指向外部位置")
        return path

    def locate(self, category, identity, filename):
        for base in (self.active, self.expired):
            path = self.managed(base, category, identity, filename)
            if path.is_file():
                return path
        return None

    def publish(self, staged, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        staged.replace(path)

    @contextmanager
    def archive_batch(self):
        created = []
        try:
            yield created
        except BaseException:
            for file in created:
                file.unlink(missing_ok=True)
            raise

    def record(self, name, stamp, state, message):
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO inbox VALUES (?,?,?,?,?)",
                       (name, stamp, state, message, time.time()))

    def inbox(self):
        return sorted((path for path in self.root.iterdir()
                       if path.suffix.lower() in {".ofd", ".pdf"} and path.is_file()
                       and not path.is_symlink()), key=lambda path: (path.suffix.lower(), path.name))

    @staticmethod
    def stamp(path):
        stat = path.stat()
        return f"{stat.st_size}:{stat.st_mtime_ns}"

    @staticmethod
    def can_open(path):
        with path.open("rb") as source:
            start = source.read(1024)
        if path.suffix.lower() == ".ofd":
            if not start.startswith(b"PK"):
                return False
            try:
                with zipfile.ZipFile(path) as archive:
                    return bool(archive.read("OFD.xml"))
            except (zipfile.BadZipFile, KeyError, RuntimeError):
                return False
        if b"%PDF-" not in start:
            return False
        try:
            with fitz.open(path) as pdf:
                return pdf.is_pdf and not pdf.needs_pass and len(pdf) > 0
        except (fitz.FileDataError, RuntimeError, ValueError):
            return False

    def request_unreadable(self, deliveries):
        direct = SETTINGS.get("apply_for_unreadable_files") is True
        # Keep normal detection for installations without the direct-application setting.
        batch_size = 100 if direct else 1
        for offset in range(0, len(deliveries), batch_size):
            batch = []
            for path, stamp in deliveries[offset:offset + batch_size]:
                try:
                    if (path.parent == self.root and not path.is_symlink() and self.stamp(path) == stamp
                            and not self.can_open(path)):
                        batch.append((path, stamp))
                except OSError as error:
                    self.record(path.name, stamp, "error", str(error)[:800])
            if not batch:
                continue
            paths = [str(path) for path, _ in batch]
            try:
                with GreenShield() as shield:
                    if not direct:
                        if not shield.call("green_shield_status").get("ok"):
                            raise RuntimeError("绿盾服务不可用")
                        check = shield.call("check_decryption_status", paths=paths)
                        if check["status"] != "encrypted":
                            raise ValueError("绿盾未确认加密，文件仍无法读取。尚未进入证书核对。")
                    result = shield.call("request_decryption", paths=paths, force=direct,
                                         reason="解密投递到证书库的文件，以便本机识别并核对证书",
                                         timeout_seconds=10)
                if result["status"] not in {"decrypted", "already_decrypted", "pending", "encrypted",
                                            "submitted", "submitted_unverified"}:
                    raise RuntimeError("绿盾解密状态 " + result["status"])
                logging.info("绿盾解密申请 %s，返回状态 %s", [p.name for p, _ in batch], result["status"])
            except Exception as error:
                logging.exception("绿盾申请未完成 %s", [p.name for p, _ in batch])
                for path, stamp in batch:
                    self.record(path.name, stamp, "error", "绿盾申请未完成，稍后重试。" + str(error)[:500])
                continue
            for path, stamp in batch:
                self.record(path.name, stamp, "pending", "已申请绿盾解密，文件可读后自动核对。扫描新文件可重新申请。")

    def scan(self, force=False):
        self.maintain()
        self.reviews = ReviewBatch(self)
        if self.ai_review and force:
            with self.connect() as db:
                db.execute("DELETE FROM review_backoff")
                db.execute("UPDATE review_queue SET retry_after=0")
        ready, unreadable = [], []
        for path in self.inbox():
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue
            stamp = f"{stat.st_size}:{stat.st_mtime_ns}"
            old = self.seen.get(path.name)
            self.seen[path.name] = stamp
            if time.time() - stat.st_mtime < 8 or (old is not None and old != stamp):
                continue
            with self.connect() as db:
                prior = db.execute("SELECT * FROM inbox WHERE name=?", (path.name,)).fetchone()
            same = prior and prior["stamp"] == stamp
            if same and prior["state"] == "error" and not force and time.time() - prior["checked"] < 180:
                continue
            try:
                if self.can_open(path):
                    ready.append((path, stamp))
                elif force or not same or prior["state"] != "pending":
                    unreadable.append((path, stamp))
            except OSError as error:
                self.record(path.name, stamp, "error", str(error)[:800])
        self.request_unreadable(unreadable)
        for path, stamp in ready:
            try:
                if path.is_symlink() or self.stamp(path) != stamp:
                    continue
                self.record(path.name, stamp, "processing", "正在本机读取和识别证书")
                self.import_file(path, stamp)
            except Exception as error:
                logging.exception("无法导入 %s", path.name)
                self.record(path.name, stamp, "error", str(error)[:800])
        with self.connect() as db:
            live = {path.name for path in self.inbox()}
            for row in db.execute("SELECT name FROM inbox").fetchall():
                if row["name"] not in live:
                    db.execute("DELETE FROM inbox WHERE name=?", (row["name"],))
        if self.ai_review:
            self.reviews.retry_pending(fingerprint)
        self.maintain()

    def import_file(self, path, stamp, verified=None, recognized_pages=None):
        with tempfile.TemporaryDirectory(dir=self.data) as temp:
            workspace = Path(temp)
            raw = workspace / ("source" + path.suffix.lower())
            shutil.copyfile(path, raw)
            digest = fingerprint(raw)
            if self.stamp(path) != stamp:
                raise ValueError("文件仍在写入，等待下次扫描")
            with self.connect() as db:
                exists = db.execute("SELECT raw_name FROM sources WHERE digest=?", (digest,)).fetchone()
            if exists:
                with self.lock:
                    # The digest stays indexed after a source is removed by retention.
                    if exists["raw_name"]:
                        archived = self.locate("来源", digest, exists["raw_name"])
                        if not archived or fingerprint(archived) != digest:
                            raise ValueError("归档来源文件无法核验，已保留投递文件")
                    if not self.remove_delivery(path, stamp, digest):
                        raise ValueError("投递文件已变化，等待下次扫描")
                    logging.info("已删除重复投递文件 %s", path.name)
                return
            if raw.suffix == ".ofd":
                pdf_path = raw.with_suffix(".pdf")
                convert_ofd(raw, pdf_path)
                pages = ofd_pages(raw)
                native = native_certificate_metadata(path.stem, pages)
                scanned = False
            else:
                pdf_path = raw
                native = None
                if recognized_pages is not None:
                    pages, scanned = recognized_pages, True
                else:
                    pages = pdf_text_pages(raw)
                    native = native_certificate_metadata(path.stem, pages)
                    if native:
                        scanned = False
                    else:
                        def show_progress(current, total):
                            self.record(path.name, stamp, "processing", f"本机 OCR 正在识别第 {current} / {total} 页")
                        pages, scanned = text_pages(raw, pages, on_ocr=show_progress)
            ranges, ambiguous = page_ranges(pages)
            proposals = {}
            ai_failure = ""
            if self.ai_review and verified is None:
                self.record(path.name, stamp, "processing", "Codex 正在核对证书和拆分页码")
                # Keep the AI process in a separate directory without the source PDF or OFD.
                try:
                    groups = self.reviews.propose(pages, path.name)
                    ai_ranges = validated_ai_ranges(groups, pages)
                    if ai_ranges and len(ranges) == 1:
                        ranges, ambiguous = ai_ranges, False
                    elif len(groups) > 1 and len(ranges) == 1 and not native:
                        ambiguous = True
                    proposals = {(group["first_page"], group["last_page"]): group for group in groups}
                    logging.info("Codex 核对完成 %s，建议 %d 份，采用 %d 个页段", path.name, len(groups), len(ranges))
                except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, RuntimeError) as error:
                    # Never log subprocess input or stderr, which may include evidence.
                    ai_failure = str(error) if isinstance(error, RuntimeError) else (
                        "调用超时" if isinstance(error, subprocess.TimeoutExpired) else type(error).__name__)
                    logging.warning("Codex 核对未完成 %s [%s]，使用本地识别", path.name, ai_failure)
            if ambiguous or len(ranges) != 1:
                native = None
            with fitz.open(pdf_path) as pdf:
                if len(pdf) != len(pages):
                    raise ValueError("识别页数与 PDF 不一致")
                if raw.suffix == ".pdf" and pdf.get_sigflags() > 0 and len(ranges) > 1:
                    ranges, ambiguous = [(1, len(pages))], True
            specs = verified or []
            if not verified:
                for first, last in ranges:
                    meta = native or recognize(path.stem, pages[first - 1:last], scanned, ambiguous)
                    if scanned and not ambiguous:
                        meta = apply_ai_cpp(meta, proposals.get((first, last)))
                    if ai_failure:
                        meta = dict(meta, note=(meta["note"] + f" Codex 未完成核对（{ai_failure}），已按本地识别结果处理。").strip())
                    elif self.ai_review and meta["state"] == "review":
                        status = "Codex 已核对" if (first, last) in proposals else "Codex 未确认该页段"
                        meta = dict(meta, note=f"{status}。{meta['note']}")
                    specs.append((first, last, meta))
            if ([page for first, last, _ in specs for page in range(first, last + 1)]
                    != list(range(1, len(pages) + 1))):
                raise ValueError("拆分后的页码未完整覆盖原始文件")
            with self.lock:
                if self.stamp(path) != stamp or fingerprint(path) != digest:
                    raise ValueError("文件在识别期间发生变化，等待下次扫描")
                raw_name = path.name
                raw_target = self.managed(self.active, "来源", digest, raw_name)
                with self.archive_batch() as created, self.connect() as db:
                    db.execute("INSERT INTO sources(digest,name,raw_name,scanned) VALUES (?,?,?,?)",
                               (digest, path.name, raw_name, int(scanned)))
                    for first, last, meta in specs:
                        self.add_certificate(db, digest, path.name, pdf_path, pages,
                                             first, last, meta, workspace, created, trusted=bool(verified))
                    if not db.execute("SELECT 1 FROM certificates WHERE source=?", (digest,)).fetchone():
                        # All page groups were already covered. Never leave a dangling source.
                        db.execute("DELETE FROM sources WHERE digest=?", (digest,))
                    elif raw_target.exists():
                        if fingerprint(raw_target) != digest:
                            raise ValueError("已有同名来源文件且内容不同")
                    else:
                        staged = workspace / "archive"
                        shutil.copyfile(raw, staged)
                        self.publish(staged, raw_target)
                        created.append(raw_target)
                    if ai_failure:
                        db.execute("INSERT OR IGNORE INTO review_queue(source) SELECT digest FROM sources WHERE digest=?",
                                   (digest,))
                self.remove_delivery(path, stamp, digest)

    def remove_delivery(self, path, stamp, digest):
        if (path.parent.resolve() != self.root.resolve() or path.is_symlink()
                or self.stamp(path) != stamp or fingerprint(path) != digest):
            return False
        mode = path.stat().st_mode
        readonly = not mode & stat.S_IWRITE
        if readonly:
            path.chmod(mode | stat.S_IWRITE)
        try:
            path.unlink()
        except OSError:
            if readonly and path.exists():
                path.chmod(mode)
            raise
        with self.connect() as db:
            db.execute("DELETE FROM inbox WHERE name=?", (path.name,))
        return True

    def archive_verified(self, row):
        try:
            if not row["raw_name"]:
                return False
            raw = self.locate("来源", row["source"], row["raw_name"])
            pdf = self.locate("证书", row["id"], row["filename"])
            if not raw or not pdf or fingerprint(raw) != row["source"]:
                return False
            with fitz.open(pdf) as doc:
                if not doc.is_pdf or doc.needs_pass or len(doc) != row["last_page"] - row["first_page"] + 1:
                    return False
                if raw.suffix.lower() == ".pdf":
                    with fitz.open(raw) as source:
                        if source.needs_pass or len(source) < row["last_page"]:
                            return False
                        if len(source) == len(doc):
                            return fingerprint(pdf) == row["source"]
                return True
        except (OSError, RuntimeError, ValueError, fitz.FileDataError):
            return False

    def duplicate_reason(self, meta, matches, body, source_name, trusted=False, current_source=None):
        if len(matches) != 1:
            return "有多份相似记录"
        existing = matches[0]
        reason = uncertainty(dict(meta), existing)
        if reason:
            return reason
        if not trusted and compact(meta["number"]) not in compact(body):
            return "正文未核实主证书编号"
        if source_name.lower().endswith(".ofd") and not existing["raw_name"].lower().endswith(".ofd"):
            return "新文件含 OFD 原件，请核对电子签名"
        if existing["source"] != current_source and not self.archive_verified(existing):
            return "库内原件或 PDF 无法核验"
        return ""

    def add_certificate(self, db, digest, source_name, pdf, pages, first, last, meta, workspace, created,
                        *, exclude="", trusted=False):
        identity = uuid4().hex
        output = filename_for(meta, source_name, first, last, len(pages))
        body = "\n\f\n".join(pages[first - 1:last])
        meta = dict(meta)
        if meta["kind"] == "GMP":
            meta["workshops"] = meta.get("workshops") or gmp_workshops(body)
        else:
            meta["workshops"] = meta.get("workshops", "") if meta["kind"] != "CPP" else ""
        for field in SUPPLIER_FIELDS:
            meta.setdefault(field, "")
        matches = candidates(db, meta, exclude)
        if matches:
            reason = self.duplicate_reason(meta, matches, body, source_name, trusted,
                                           current_source=digest if not exclude else None)
            if not reason:
                logging.info("跳过重复证书 %s 第 %d–%d 页，保留 %s", source_name, first, last, matches[0]["id"])
                return
            meta.update(state="review", note=f"疑似重复，{reason}。{meta['note']}".strip())
        search = self.search_key(meta, source_name, body)
        staged = workspace / (identity + ".pdf")
        make_pdf(pdf, staged, first, last)
        target = self.managed(self.active, "证书", identity, output)
        self.publish(staged, target)
        created.append(target)
        columns = ", ".join(CERTIFICATE_COLUMNS)
        placeholders = ", ".join("?" for _ in CERTIFICATE_COLUMNS)
        db.execute(f"INSERT INTO certificates ({columns}) VALUES ({placeholders})",
                   (identity, digest, first, last, output, body,
                    *(meta[key] for key in METADATA), search))
        return identity

    @staticmethod
    def search_key(meta, source_name, body):
        fields = [meta[key] for key in ("title", "countries", "number", "version", "kind", "workshops",
                                       *SUPPLIER_FIELDS)]
        if meta["kind"] != "CPP" or meta["state"] == "review":
            fields.extend((source_name, body))
        return "|" + "|".join(normalized(value) for value in fields) + "|"

    @staticmethod
    def archive_state(row, day):
        if row["state"] == "review":
            return "review"
        if row["expiry"] and row["expiry"] < day.isoformat():
            return "expired"
        return "active"

    def maintain(self):
        day = today()
        with self.lock, self.connect() as db:
            rows = db.execute("SELECT * FROM certificates").fetchall()
            by_source = {}
            for row in rows:
                state = self.archive_state(row, day)
                by_source.setdefault(row["source"], []).append((row, state))
                path = self.locate("证书", row["id"], row["filename"])
                if path:
                    base = self.expired if state == "expired" else self.active
                    target = self.managed(base, "证书", row["id"], row["filename"])
                    if path != target:
                        self.publish(path, target)
            for source in db.execute("SELECT * FROM sources WHERE raw_name != ''").fetchall():
                children = by_source.get(source["digest"], [])
                if not children:
                    continue
                overdue = {row["id"] for row, state in children if state == "expired"
                           and five_years_after(date.fromisoformat(row["expiry"])) < day}
                raw = self.locate("来源", source["digest"], source["raw_name"])
                if overdue:
                    if not all(self.locate("证书", row["id"], row["filename"])
                               for row, _ in children if row["id"] not in overdue):
                        continue
                    if raw:
                        raw.unlink()
                    db.execute("UPDATE sources SET raw_name='' WHERE digest=?", (source["digest"],))
                elif raw:
                    base = self.expired if all(state == "expired" for _, state in children) else self.active
                    target = self.managed(base, "来源", source["digest"], source["raw_name"])
                    if raw != target:
                        self.publish(raw, target)
            for row in rows:
                if (self.archive_state(row, day) != "expired" or
                        five_years_after(date.fromisoformat(row["expiry"])) >= day):
                    continue
                source = db.execute("SELECT raw_name FROM sources WHERE digest=?", (row["source"],)).fetchone()
                if source["raw_name"]:
                    continue
                path = self.locate("证书", row["id"], row["filename"])
                if path:
                    path.unlink()
                db.execute("DELETE FROM certificates WHERE id=?", (row["id"],))
                if not db.execute("SELECT 1 FROM certificates WHERE source=?", (row["source"],)).fetchone():
                    db.execute("UPDATE sources SET name='' WHERE digest=?", (row["source"],))

    def listing(self, view, query, version, kind):
        fields = ", ".join(f"c.{field}" for field in ("id", *METADATA, "filename", "first_page", "last_page"))
        args = []
        filters = []
        date_string = today().isoformat()
        if view == "review":
            filters.append("c.state = 'review'")
        else:
            filters.append("c.state != 'review'")
            filters.append("c.expiry != '' AND c.expiry < ?" if view == "expired" else "(c.expiry = '' OR c.expiry >= ?)")
            args.append(date_string)
        if view == "cpp":
            filters.append("c.kind = 'CPP'")
        elif view == "supplier":
            filters.append("c.kind = ?")
            args.append(SUPPLIER_KIND)
        elif view == "other":
            filters.append("c.kind NOT IN ('CPP', ?)")
            args.append(SUPPLIER_KIND)
        if version:
            filters.append("c.version = ?")
            args.append(version)
        if kind:
            filters.append("c.kind = ?")
            args.append(kind)
        for word in (normalized(word) for word in re.split(r"[\s，,、]+", query) if word):
            if word:
                filters.append("instr(c.search_key, ?) > 0")
                args.append(word)
        with self.connect() as db:
            entries = db.execute(
                f"SELECT {fields},s.name AS source_name FROM certificates c JOIN sources s ON s.digest=c.source "
                f"WHERE {' AND '.join(filters)} ORDER BY c.expiry DESC, c.title, c.id",
                args,
            ).fetchall()
            counts = db.execute(
                "SELECT COUNT(*) FILTER(WHERE state != 'review' AND (expiry='' OR expiry>=?) AND kind='CPP') cpp, "
                "COUNT(*) FILTER(WHERE state != 'review' AND (expiry='' OR expiry>=?) AND kind NOT IN ('CPP', ?)) other, "
                "COUNT(*) FILTER(WHERE state != 'review' AND (expiry='' OR expiry>=?) AND kind=?) supplier, "
                "COUNT(*) FILTER(WHERE state='review') review, "
                "COUNT(*) FILTER(WHERE state!='review' AND expiry!='' AND expiry<?) expired FROM certificates",
                (date_string, date_string, SUPPLIER_KIND, date_string, SUPPLIER_KIND, date_string),
            ).fetchone()
            jobs = db.execute("SELECT name,state,message FROM inbox ORDER BY checked DESC").fetchall()
            pending = db.execute("SELECT count(*) FROM review_queue").fetchone()[0]
            cooldown = db.execute("SELECT retry_after FROM review_backoff").fetchone()
            items = [dict(row) for row in entries]
            if view == "review":
                for item in items:
                    item["matches"] = [
                        {key: row[key] for key in ("id", "number", "title", "version", "expiry", "countries")}
                        for row in candidates(db, item, item["id"]) if row["state"] != "review"
                    ]
        totals = dict(counts)
        supplier_count = totals.pop("supplier")
        return dict(items=items, counts=totals, supplier_count=supplier_count, pending_reviews=pending,
                    next_review=cooldown[0] if cooldown else 0,
                    jobs=[dict(row) for row in jobs])

    def get(self, identity):
        with self.connect() as db:
            row = db.execute("SELECT c.*, s.name AS source_name FROM certificates c JOIN sources s "
                             "ON s.digest=c.source WHERE c.id=?", (identity,)).fetchone()
        if not row:
            raise FileNotFoundError("证书不存在")
        return row

    def document_path(self, identity):
        row = self.get(identity)
        path = self.locate("证书", identity, row["filename"])
        if not path:
            raise FileNotFoundError("归档 PDF 不存在")
        return path

    def update(self, identity, data, *, maintain=True):
        with self.lock:
            row = self.get(identity)
            meta = {key: str(data.get(key, row[key])).strip()[:2000] for key in METADATA}
            if meta["kind"] not in KINDS or meta["version"] not in VERSIONS or not meta["title"]:
                raise ValueError("请填写名称、类型和版本")
            expiry = meta["expiry"]
            if meta["kind"] == SUPPLIER_KIND:
                if not meta["manufacturer"] or not meta["number"]:
                    raise ValueError("请填写供应商名称和证书编号")
            else:
                for field in SUPPLIER_FIELDS:
                    meta[field] = ""
            for field in ("expiry", "inspection_date", "issued_date", "reference_date"):
                value = meta[field]
                if value and date.fromisoformat(value).isoformat() != value:
                    raise ValueError("日期格式应为年-月-日")
            date_pending = not expiry and data.get("date_pending") is True
            if not expiry and not date_pending and data.get("no_expiry") is not True:
                raise ValueError("请填写有效期，或选择暂缺日期或无固定有效期")
            if "note" not in data and row["state"] == "review":
                meta["note"] = ""
            if meta["kind"] == "CPP":
                meta["workshops"] = ""
            if date_pending and not meta["note"]:
                meta["note"] = "证书已归类，确切到期日待补。"
            if (expiry and row["state"] == "date_pending" and "note" not in data
                    and meta["kind"] != SUPPLIER_KIND):
                meta["note"] = ""
            meta["state"] = "date_pending" if date_pending else "active"
            changed = any(compact(row[k]) != compact(meta[k]) for k in ("kind", "version", "number"))
            if (row["state"] == "review" or changed) and data.get("distinct") is not True:
                with self.connect() as db:
                    if candidates(db, meta, identity):
                        raise ValueError("已有相似证书，请核对后选择保留库内证书，或确认这是不同证书。")
            search = self.search_key(meta, row["source_name"], row["body"])
            current = self.document_path(identity)
            with self.archive_batch() as created, self.connect() as db:
                total = db.execute("SELECT MAX(last_page) FROM certificates WHERE source=?",
                                   (row["source"],)).fetchone()[0]
                name = filename_for(meta, row["source_name"], row["first_page"], row["last_page"], total)
                target = self.managed(self.active, "证书", identity, name)
                if name != current.name:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(current, target)
                    created.append(target)
                assignments = ", ".join(f"{field}=?" for field in METADATA)
                db.execute(f"UPDATE certificates SET {assignments}, search_key=?, filename=? WHERE id=?",
                           (*(meta[key] for key in METADATA), search, name, identity))
            if name != current.name:
                current.unlink()
            if maintain:
                self.maintain()

    def drop_review(self, db, row):
        """Remove the review entry only. A shared scan belongs to its remaining children."""
        files = [self.document_path(row["id"])]
        db.execute("DELETE FROM certificates WHERE id=? AND state='review'", (row["id"],))
        if not db.execute("SELECT 1 FROM certificates WHERE source=?", (row["source"],)).fetchone():
            source = db.execute("SELECT raw_name FROM sources WHERE digest=?", (row["source"],)).fetchone()
            if source["raw_name"]:
                raw = self.locate("来源", row["source"], source["raw_name"])
                if not raw or fingerprint(raw) != row["source"]:
                    raise ValueError("待复核来源已变化，保留文件待核查")
                files.append(raw)
            db.execute("DELETE FROM sources WHERE digest=?", (row["source"],))
            db.execute("DELETE FROM review_queue WHERE source=?", (row["source"],))
        return files

    def confirm_duplicate(self, identity, keep):
        with self.lock:
            row = self.get(identity)
            if row["state"] != "review":
                raise ValueError("只能对待复核证书确认重复")
            with self.connect() as db:
                target = next((m for m in candidates(db, row, identity)
                               if m["id"] == keep and m["state"] != "review"), None)
                if not target or not self.archive_verified(target):
                    raise ValueError("库内证书已变化或文件无法核验，请重新核对")
                files = self.drop_review(db, row)
            for file in files:
                file.unlink()
            logging.info("复核确认重复 %s，保留 %s", identity, keep)

    def split(self, identity, breaks):
        with self.lock, tempfile.TemporaryDirectory(dir=self.data) as temp:
            row = self.get(identity)
            if row["state"] != "review":
                raise ValueError("拆分页码仅用于待复核文件")
            first, last = row["first_page"], row["last_page"]
            boundaries = [first] + list(breaks) + [last + 1]
            if not breaks or boundaries != sorted(set(boundaries)):
                raise ValueError("请输入范围内按升序排列的起始页")
            source_pdf = self.document_path(identity)
            with fitz.open(source_pdf) as pdf:
                if pdf.get_sigflags() > 0:
                    raise ValueError("该 PDF 有数字签名，请提供各份签名原件")
                if len(pdf) != last - first + 1:
                    raise ValueError("归档页数已变动")
            pages = row["body"].split("\n\f\n")
            with self.archive_batch() as created, self.connect() as db:
                for start, end in zip(boundaries, boundaries[1:]):
                    a, b = start - first + 1, end - first
                    meta = recognize(Path(row["source_name"]).stem, pages[a - 1:b], True)
                    child = self.add_certificate(db, row["source"], row["source_name"], source_pdf,
                                                 pages, a, b, meta, Path(temp), created, exclude=identity)
                    if child:
                        db.execute("UPDATE certificates SET first_page=?,last_page=? WHERE id=?",
                                   (start, end - 1, child))
                files = self.drop_review(db, row)
            for file in files:
                file.unlink()

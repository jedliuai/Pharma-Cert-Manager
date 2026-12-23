"""Recover missed reviews from the local index without re-importing deliveries."""
import json
import logging
import re
import subprocess
import tempfile
import time
from pathlib import Path

from codex_review import evidence, proposed_documents
from identity import candidates, compact, country_set
from recognition import apply_ai_cpp, native_certificate_metadata, ofd_pages


FAILURE = re.compile(r"Codex (?:本轮)?未完成核对(?:（[^）]*）)?，已按本地识别结果处理。")
RETRY_SCHEMA = """
CREATE TABLE IF NOT EXISTS review_queue (
    source TEXT PRIMARY KEY, retry_after INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS review_backoff (
    id INTEGER PRIMARY KEY CHECK(id=1), attempts INTEGER NOT NULL, retry_after INTEGER NOT NULL
);
INSERT OR IGNORE INTO review_queue(source)
SELECT source FROM certificates WHERE note LIKE '%Codex %未完成核对%已按本地识别结果处理%';
"""


class ReviewBatch:
    def __init__(self, lib):
        self.lib = lib
        self.structures = {}
        self.calls = 0

    def paused(self):
        with self.lib.connect() as db:
            return bool(db.execute("SELECT 1 FROM review_backoff WHERE retry_after>?", (time.time(),)).fetchone())

    def propose(self, pages, name):
        ofd = name.lower().endswith(".ofd")
        key = json.dumps(evidence(pages, True), ensure_ascii=False) if ofd else None
        if key in self.structures:
            return self.structures[key]
        if self.paused():
            raise RuntimeError("等待自动补核")
        self.calls += 1
        try:
            with tempfile.TemporaryDirectory(prefix="cpp-ai-review-") as directory:
                groups = proposed_documents(pages, directory, structure_only=ofd, source_name=name)
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            with self.lib.connect() as db:
                row = db.execute("SELECT attempts FROM review_backoff").fetchone()
                attempt = min(5, row[0] + 1 if row else 1)
                delay = min(3600, 300 * 2 ** (attempt - 1))
                db.execute("INSERT OR REPLACE INTO review_backoff VALUES (1,?,?)", (attempt, int(time.time()) + delay))
            logging.warning("Codex 核对暂停 %d 秒，恢复后自动补核 [%s]", delay, type(exc).__name__)
            raise
        with self.lib.connect() as db:
            db.execute("DELETE FROM review_backoff")
        if ofd:
            # Only page boundaries and classifications are reusable, never product fields.
            groups = [{k: g[k] for k in ("first_page", "last_page", "kind", "version")} for g in groups]
            self.structures[key] = groups
        return groups

    def retry_pending(self, fingerprint):
        if self.paused():
            return
        with self.lib.connect() as db:
            tasks = db.execute("SELECT q.source,s.name,s.raw_name FROM review_queue q "
                               "JOIN sources s ON q.source=s.digest WHERE q.retry_after<=? ORDER BY q.rowid",
                               (time.time(),)).fetchall()
        initial_calls = self.calls
        for task in tasks:
            if self.calls - initial_calls >= 3:
                break
            try:
                self._retry(task, fingerprint)
            except Exception as exc:
                logging.warning("补核暂缓 %s [%s]", task["name"], type(exc).__name__)
                if self.paused():
                    break
                with self.lib.connect() as db:
                    db.execute("UPDATE review_queue SET retry_after=? WHERE source=?",
                               (int(time.time()) + 1800, task["source"]))

    def _retry(self, task, fingerprint):
        lib = self.lib
        source = task["source"]
        with lib.connect() as db:
            rows = db.execute("SELECT * FROM certificates WHERE source=? ORDER BY first_page", (source,)).fetchall()
            if not any(FAILURE.search(r["note"]) for r in rows):
                db.execute("DELETE FROM review_queue WHERE source=?", (source,))
                return
        raw = lib.locate("来源", source, task["raw_name"]) if task["raw_name"] else None
        if not raw or fingerprint(raw) != source:
            raise ValueError("来源无法核验")
        ofd = raw.suffix.lower() == ".ofd"
        if ofd:
            pages = ofd_pages(raw)
        else:
            pages = [page for r in rows for page in r["body"].split("\n\f\n")]
            import fitz
            with fitz.open(raw) as doc:
                if len(pages) != len(doc):
                    raise ValueError("索引没有覆盖全部页面")
        for row in rows:
            if row["body"] != "\n\f\n".join(pages[row["first_page"] - 1:row["last_page"]]):
                raise ValueError("归档与原识别内容不符")
        groups = self.propose(pages, task["name"])
        with lib.lock:
            if fingerprint(raw) != source:
                raise ValueError("核对期间来源有变化")
            for row in rows:
                if not FAILURE.search(row["note"]):
                    continue
                current = lib.get(row["id"])
                if any(current[k] != row[k] for k in row.keys()):
                    continue
                proposal = next((g for g in groups if g["first_page"] == row["first_page"]
                                 and g["last_page"] == row["last_page"]), None)
                self._apply(row, proposal, ofd, task["name"])
            with lib.connect() as db:
                db.execute("DELETE FROM review_queue WHERE source=?", (source,))
            logging.info("Codex 已补核 %s，建议 %d 份", task["name"], len(groups))

    def _apply(self, row, proposal, ofd, name):
        lib = self.lib
        note = FAILURE.sub("", row["note"]).strip()
        new = None
        if ofd and row["state"] != "review" and proposal:
            local = native_certificate_metadata(Path(name).stem, row["body"].split("\n\f\n"))
            if local and (local["kind"] != proposal["kind"] or local["version"] != proposal["version"]
                          or compact(local["number"]) != compact(row["number"])
                          or local["expiry"] != row["expiry"]
                          or country_set(local["countries"]) != country_set(row["countries"])):
                note = "补核结果与原索引存在差异，请核对原件。" + note
                with lib.connect() as db:
                    db.execute("UPDATE certificates SET state='review',note=? WHERE id=?", (note, row["id"]))
                return
        if proposal and row["state"] == "review" and "疑似重复" not in note and "合扫" not in note:
            if ofd:
                new = native_certificate_metadata(Path(name).stem, row["body"].split("\n\f\n"))
            elif row["kind"] == "CPP":
                new = apply_ai_cpp(dict(row), proposal)
        if new and new["state"] != "review" and all(new[k] == proposal[k] for k in ("kind", "version")):
            with lib.connect() as db:
                found = candidates(db, new, row["id"])
            if not found:
                lib.update(row["id"], dict(new, date_pending=new["state"] == "date_pending",
                                           no_expiry=not new["expiry"]), maintain=False)
                return
            note = "疑似重复，请对照库内证书核实原件。"
            if ofd:
                fields = ("kind", "version", "title", "countries", "number", "expiry")
                merged = dict(row) | new | {"state": "review"}
                search = lib.search_key(merged, name, row["body"])
                with lib.connect() as db:
                    db.execute("UPDATE certificates SET kind=?,version=?,title=?,countries=?,number=?,expiry=?,"
                               "search_key=?,note=? WHERE id=?",
                               (*(merged[k] for k in fields), search, note, row["id"]))
                return
        if not proposal:
            note = "Codex 未确认该页段，请核对。" + note
        elif row["state"] == "review":
            note = "Codex 已补核页段。" + note
        with lib.connect() as db:
            db.execute("UPDATE certificates SET note=? WHERE id=? AND note=?", (note, row["id"], row["note"]))

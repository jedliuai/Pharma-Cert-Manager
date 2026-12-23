"""Offline, read-only access to the certificate index and archived PDF copies."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import unicodedata
from contextlib import closing
from datetime import date, datetime, timedelta, timezone


ROOT = Path(__file__).resolve().parents[1]
FIELDS = "id,kind,title,number,version,countries,expiry,state"
SEARCH = ("title", "number", "countries", "workshops", "manufacturer", "site", "issuer")


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def arguments():
    parser = Parser(prog="cpp-cert", description="离线只读查询本机证书索引，按完整 ID 导出 PDF。")
    parser.add_argument("--json", action="store_true", help="输出 JSON，支持放在子命令后")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("doctor", help="检查本机索引和记录数")
    search = commands.add_parser("search", help="按字段搜索，返回证书 ID，默认只查有效记录")
    search.add_argument("terms", nargs="*", help="多个关键词须全部命中，忽略空格和大小写")
    search.add_argument("--country", help="完整国家或地区名，逐项匹配")
    search.add_argument("--kind", help="证书类型，如 CPP、GMP")
    search.add_argument("--version", help="证书版本，如 原件、海牙认证、公证件")
    search.add_argument("--body", action="store_true", help="同时检索已存正文，不重新识别")
    search.add_argument("--status", default="active",
                        choices=["active", "expired", "review", "date_pending", "all"])
    search.add_argument("--limit", type=int, default=30, help="每页 1 至 500 条")
    search.add_argument("--offset", type=int, default=0)
    show = commands.add_parser("show", help="按完整 ID 查看详情，--text 附已存原始正文")
    show.add_argument("id")
    show.add_argument("--text", action="store_true")
    export = commands.add_parser("export", help="复制已确认的有效 PDF，不覆盖文件")
    export.add_argument("ids", nargs="+", metavar="ID")
    export.add_argument("--out", required=True, type=Path, help="导出目录，避开投递根目录和归档区")
    export.add_argument("--name", help="单份导出时指定 PDF 文件名")
    export.add_argument("--dry-run", action="store_true", help="只检查计划，不写文件")
    return parser


def normalize(value):
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())


def country(value):
    key = normalize(value).replace("內", "内")
    return {"委内": "委内瑞拉", "venezuela": "委内瑞拉", "usa": "美国",
            "uk": "英国", "france": "法国", "germany": "德国"}.get(key, key)


def status(row, today):
    if row["state"] == "review":
        return "review"
    if row["expiry"]:
        try:
            if date.fromisoformat(row["expiry"]) < today:
                return "expired"
        except ValueError:
            return "date_pending"
    elif row["kind"] == "CPP":
        return "date_pending"
    return row["state"]


def search(db, args, today):
    if not 1 <= args.limit <= 500 or args.offset < 0:
        raise ValueError("limit 须在 1 至 500 之间，offset 不得小于零")
    terms = [normalize(term) for term in args.terms]
    keys = SEARCH + (("body",) if args.body else ())
    sql = f"SELECT {FIELDS},workshops,manufacturer,site,issuer"
    if args.body:
        sql += ",body"
    sql += " FROM certificates ORDER BY expiry DESC, title, id"
    results = []
    total = 0
    for row in db.execute(sql):
        current = status(row, today)
        if args.status not in (current, "all"):
            continue
        if any(getattr(args, key) and normalize(getattr(args, key)) != normalize(row[key])
               for key in ("kind", "version")):
            continue
        if args.country and country(args.country) not in {
                country(item) for item in re.split(r"[,，、;；/|\n]+", row["countries"])}:
            continue
        if terms:
            fields = [normalize(row[key]) for key in keys]
            if not all(any(term in field for field in fields) for term in terms):
                continue
        if args.offset <= total < args.offset + args.limit:
            item = {key: row[key] for key in FIELDS.split(",")}
            item["status"] = current
            results.append(item)
        total += 1
    return {"total": total, "offset": args.offset, "items": results}


def detail(db, identity, today, text=False):
    row = db.execute("SELECT * FROM certificates WHERE id=?", (identity,)).fetchone()
    if row is None:
        raise ValueError(f"未找到证书 ID {identity}")
    result = dict(row, status=status(row, today))
    result.pop("search_key", None)
    if not text:
        result.pop("body")
    return result


def pdf_name(name):
    if (not name or Path(name).suffix.lower() != ".pdf" or name != Path(name).name
            or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
            or re.match(r"(?i)^(con|prn|aux|nul|com\d|lpt\d)\s*\.", name)):
        raise ValueError("需要不含路径的 PDF 文件名")
    return name


def export_files(db, args, today, root):
    out = args.out.resolve()
    if out.exists() and not out.is_dir():
        raise NotADirectoryError(str(out))
    if out == root or any(out.is_relative_to((root / d).resolve()) for d in ("已入库", "过期")):
        raise ValueError("请在投递根目录和归档区以外选择导出目录")
    if args.name is not None and len(args.ids) != 1:
        raise ValueError("--name 仅支持单份导出")
    plan = []
    names = set()
    archive = (root / "已入库" / "证书").resolve()
    for identity in args.ids:
        item = detail(db, identity, today)
        if item["status"] != "active" or not re.fullmatch("[0-9a-f]{32}", identity):
            raise ValueError(f"{identity} 未确认有效，无法导出")
        name = pdf_name(item["filename"])
        source = archive / identity / name
        if source.resolve(strict=True) != source:
            raise ValueError("归档路径异常")
        with source.open("rb") as stream:
            if b"%PDF-" not in stream.read(1024):
                raise ValueError(f"{identity} 的归档文件无法作为 PDF 读取")
        target = out / pdf_name(args.name if args.name is not None else name)
        if target.exists() or target.is_symlink() or target.name.casefold() in names:
            raise FileExistsError(f"文件名冲突 {target}")
        names.add(target.name.casefold())
        plan.append((source, target, {"id": identity, "path": str(target)}))
    if not args.dry_run:
        out.mkdir(parents=True, exist_ok=True)
        created = []
        try:
            for source, target, info in plan:
                with source.open("rb") as src, target.open("xb") as dst:
                    created.append(target)
                    shutil.copyfileobj(src, dst)
                    src.seek(0)
                    info["sha256"] = hashlib.file_digest(src, "sha256").hexdigest()
                with target.open("rb") as copied:
                    if hashlib.file_digest(copied, "sha256").hexdigest() != info["sha256"]:
                        raise OSError("导出副本校验失败")
        except BaseException:
            for target in created:
                target.unlink(missing_ok=True)
            raise
    return {"dry_run": args.dry_run, "files": [item for _, _, item in plan]}


def run(args, root=ROOT):
    today = datetime.now(timezone(timedelta(hours=8))).date()
    index = root / "证书库" / "数据" / "证书索引.sqlite3"
    with closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        if args.command == "doctor":
            count = db.execute("SELECT count(*) FROM certificates").fetchone()[0]
            return {"offline": True, "auth_required": False, "read_only": True,
                    "records": count, "today": today.isoformat()}
        if args.command == "search":
            return search(db, args, today)
        if args.command == "show":
            return detail(db, args.id, today, args.text)
        return export_files(db, args, today, root)


def main(argv):
    machine = "--json" in argv
    try:
        args = arguments().parse_args([arg for arg in argv if arg != "--json"])
        result = run(args)
    except (OSError, sqlite3.Error, ValueError) as exc:
        if machine:
            print(json.dumps({"ok": False, "error": str(exc)}))
        else:
            print(str(exc), file=sys.stderr)
        return 2
    if machine:
        print(json.dumps({"ok": True, "data": result}))
    elif args.command == "search":
        print(f"共 {result['total']} 条")
        for row in result["items"]:
            print("\t".join(row[key] for key in ("id", "title", "countries", "number",
                                              "version", "expiry", "status")))
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

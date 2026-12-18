"""Compare the underlying certificate, independently of authentication serials."""
import re
import unicodedata

from recognition import normalized
from supplier_eu_gmp import SUPPLIER_FIELDS, SUPPLIER_KIND


def compact(value):
    # Keep punctuation: 1.5 g is not 15 g, and A-12 is not A1-2.
    return "".join(unicodedata.normalize("NFKC", value or "").casefold().split())


def country_set(value):
    return {normalized(part) for part in re.split(r"[,，、;；\n]+", value) if part.strip()}


def plausible_number(value):
    return (len(normalized(value)) >= 4 and any(char.isdigit() for char in value)
            and not re.search(r"认字第|附加证明|apostille", value))


def candidates(db, meta, exclude=""):
    number, title = compact(meta["number"]), compact(meta["title"])
    found = []
    for row in db.execute(
        "SELECT c.*, s.raw_name FROM certificates c JOIN sources s ON c.source=s.digest "
        "WHERE c.kind=? AND c.version=? AND c.id<>? ORDER BY c.state='review', c.rowid",
        (meta["kind"], meta["version"], exclude),
    ):
        other = compact(row["number"])
        if number and other:
            if normalized(number) != normalized(other):
                # Common OCR substitutions only suggest a review, never a deletion.
                table = str.maketrans({"o": "0", "i": "1", "l": "1"})
                if normalized(number).translate(table) != normalized(other).translate(table):
                    continue
        elif not title or title != compact(row["title"]):
            continue
        found.append(row)
    return found


def uncertainty(meta, row):
    """An empty reason means the independently identified records agree."""
    number = compact(meta["number"])
    if not plausible_number(number) or number != compact(row["number"]):
        return "主证书编号缺失或不一致"
    if not compact(meta["title"]) or compact(meta["title"]) != compact(row["title"]):
        return "品名、规格或证书名称不一致"
    if country_set(meta["countries"]) != country_set(row["countries"]):
        return "国家或地区不一致"
    if meta["kind"] == "CPP" and not country_set(meta["countries"]):
        return "进口国缺失"
    if not meta["expiry"] or meta["expiry"] != row["expiry"]:
        return "有效期缺失或不一致"
    if any(compact(meta.get(key, "")) != compact(row[key]) for key in ("workshops", *SUPPLIER_FIELDS)):
        return "范围、生产商、场地或签发信息不一致"
    if meta["kind"] == SUPPLIER_KIND and not (row["manufacturer"] and row["site"]):
        return "供应商或场地缺失"
    if meta["state"] == "review" or row["state"] == "review":
        return "证书身份或页段仍需核对"
    return ""

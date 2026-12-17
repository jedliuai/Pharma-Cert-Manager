import re
from datetime import date

from settings import SETTINGS, filing_notice


SUPPLIER_KIND = "供应商 EU GMP"
SUPPLIER_FIELDS = ("manufacturer", "site", "issuer", "inspection_date", "issued_date", "reference_date")
DATE = r"(?:\d{4}-\d{1,2}-\d{1,2}|\d{1,2}[./-]\d{1,2}[./-]\d{4})"
EU_AUTHORITIES = {
    "austria": "奥地利", "belgium": "比利时", "bulgaria": "保加利亚", "croatia": "克罗地亚",
    "cyprus": "塞浦路斯", "czech republic": "捷克", "czechia": "捷克", "denmark": "丹麦",
    "estonia": "爱沙尼亚", "finland": "芬兰", "france": "法国", "germany": "德国",
    "greece": "希腊", "hungary": "匈牙利", "iceland": "冰岛", "ireland": "爱尔兰",
    "italy": "意大利", "latvia": "拉脱维亚", "liechtenstein": "列支敦士登", "lithuania": "立陶宛",
    "luxembourg": "卢森堡", "malta": "马耳他", "netherlands": "荷兰", "norway": "挪威",
    "poland": "波兰", "portugal": "葡萄牙", "romania": "罗马尼亚", "slovakia": "斯洛伐克",
    "slovenia": "斯洛文尼亚", "spain": "西班牙", "sweden": "瑞典",
}
SCOPE_LABELS = {
    "sterile api production": "无菌原料药",
    "api intermediate production": "原料药中间体",
    "drug product intermediate production": "制剂中间体",
}
SUBSTANCE_NAMES = SETTINGS.get("substance_names", {})


def document_date(value):
    if not value:
        return ""
    parts = re.split(r"[./-]", value)
    if len(parts[0]) != 4:
        parts.reverse()
    try:
        return date(*(int(part) for part in parts)).isoformat()
    except ValueError:
        return ""


def date_after(label, text):
    match = re.search(label + r"\s*(" + DATE + ")", text, re.I)
    return document_date(match[1]) if match else ""


def inspection_reference(value):
    inspected = date.fromisoformat(value)
    try:
        return inspected.replace(year=inspected.year + 3).isoformat()
    except ValueError:
        return inspected.replace(year=inspected.year + 3, day=28).isoformat()


def supplier_scope(pages):
    groups = []
    active_substances = []
    for page in pages:
        lines = [line.strip() for line in page.splitlines() if line.strip() and not line.strip().isdigit()]
        group = None
        reading_substances = False
        for line in lines:
            label = SCOPE_LABELS.get(line.rstrip(":：").lower())
            if label:
                group = [label]
                groups.append(group)
            elif group and re.match(r"workshop\s+[\w/.-]", line, re.I):
                group.append(re.sub(r"^workshop", "车间", line, flags=re.I))
            elif re.match(r"(?:für|for)\s+(?:das|the)\b", line, re.I):
                group = None
            if re.search(r"(?:wirkstoff\s*/\s*)?active substance\s*[:：]\s*$", line, re.I):
                reading_substances = True
                continue
            if reading_substances and (re.match(r"\d+\.\d+", line) or "仅供" in line):
                reading_substances = False
            if reading_substances:
                alias = SUBSTANCE_NAMES.get(line.lower())
                active_substances.append(f"{alias}（{line}）" if alias else line)
    sections = ["\n".join(group) for group in groups if len(group) > 1]
    if active_substances:
        sections.append("证书列明原料药 " + "、".join(dict.fromkeys(active_substances)))
    return "\n".join(sections)


def recognize_supplier_eu_gmp(pages, version):
    page = next((part for part in pages if re.search(
        r"certificate\s+of\s+gmp\s+compliance\s+of\s+a\s+manufacturer|GMP-Zertifikat", part, re.I,
    ) and re.search(r"\bPart\s*1\b|\bTeil\s*1\b", part, re.I)), "")
    if not page or not re.search(r"2001/83/EC|EudraGMDP", "\n".join(pages), re.I):
        return None
    lines = [line.strip() for line in page.splitlines() if line.strip() and not line.strip().isdigit()]
    heading = next(((index, match[1].strip()) for index, line in enumerate(lines)
                    if (match := re.fullmatch(r"(?:Der Betrieb\s*/\s*)?(?:The\s+)?manufacturer\s*:?\s*(.*)",
                                              line, re.I))), None)
    if not heading:
        return None
    index, manufacturer = heading
    if not manufacturer:
        index += 1
        if index >= len(lines):
            return None
        manufacturer = lines[index]
    company = re.sub(r"\W", "", manufacturer.casefold())
    own_names = [re.sub(r"\W", "", name.casefold()) for name in SETTINGS.get("own_manufacturer_names", [])]
    if len(company) < 5 or any(name and company.startswith(name) for name in own_names):
        return None
    code = re.search(r"certificate\s*(?:no\.?|number)\s*[:：]\s*([A-Z0-9][A-Z0-9/ .-]{2,100})",
                     page, re.I)
    if not code:
        return None
    number = re.sub(r"\s*([-/.])\s*", r"\1", code[1].strip())
    site_lines = []
    for line in lines[index + 1:index + 7]:
        if re.search(r"^(?:wurde|has been inspected|issued|in accordance|part\s|teil\s)", line, re.I):
            break
        site_lines.append(re.sub(r"^site address\s*[:：]\s*", "", line, flags=re.I))
    site = ", ".join(filter(None, site_lines))
    alias = SETTINGS.get("manufacturer_aliases", {}).get(company, {})
    site_terms = alias.get("site_matches", [])
    if site_terms and alias.get("site_display") and all(term.casefold() in site.casefold() for term in site_terms):
        site = alias["site_display"] + "\n" + site
    authority = re.search(r"competent\s+authority\s+of\s+(.+?)\s+confirms", page, re.I | re.S)
    country_name = re.sub(r"\s+", " ", authority[1]).strip() if authority else ""
    country = EU_AUTHORITIES.get(country_name.lower(), country_name)
    body = "\n".join(pages)
    prose = re.sub(r"(?m)^[ \t]*\d+[ \t]*\r?\n", "", body)
    if re.search(r"\bBASG\b", page) and country_name.lower() in ("", "austria"):
        country, issuer = "奥地利", "BASG（奥地利联邦卫生安全局）"
    else:
        issuer = lines[0] if re.search(r"authority|ministry|agency|organisation|organization|office", lines[0], re.I) else ""
    inspection = date_after(r"(?:which was conducted|latest inspection)\s+on", "\n".join(lines))
    expiry = date_after(r"(?:valid until|gültig bis)\s*[:：]?", prose)
    signed = date_after(r"(?:issuance date|date of issue|signed on)\s*[:：]?", prose)
    if not signed and "This document has been officially signed" in pages[-1]:
        dates = re.findall(DATE, pages[-1].split("This document has been officially signed", 1)[1])
        signed = document_date(dates[-1]) if dates else ""
    reference = inspection_reference(inspection) if inspection and re.search(
        r"three\s+years\s+have\s+elapsed\s+since", prose, re.I,
    ) else ""
    scope = supplier_scope(pages)
    note = []
    if notice := filing_notice(body):
        note.append(f"文件水印注明{notice}。")
    if reference and not expiry:
        note.append("检查参考日按证书所述的三年时限计算，具体期限以证书限制或说明为准。")
    return dict(kind=SUPPLIER_KIND, version=version, title=alias.get("name", manufacturer) + "｜EU GMP",
                countries=country, number=number, expiry=expiry, state="active" if expiry else "date_pending",
                note=" ".join(note), workshops=scope, manufacturer=manufacturer, site=site,
                issuer=issuer, inspection_date=inspection, issued_date=signed, reference_date=reference)

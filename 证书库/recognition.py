import re
import unicodedata
import zipfile
from datetime import date
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import PurePosixPath
from xml.etree import ElementTree

import fitz
from supplier_eu_gmp import SUPPLIER_KIND, recognize_supplier_eu_gmp


KINDS = ("CPP", "GMP", SUPPLIER_KIND, "GLP", "欧盟原料药证明", "营业执照", "生产许可证", "ISO", "其他资质")
VERSIONS = ("原件", "海牙认证", "公证件")
NS = {"o": "http://www.ofdspec.org/2016"}
DATE = r"((?:19|20)\d{2})\s*[-./年]\s*(\d{1,2})\s*[-./月]\s*(\d{1,2})日?"
NUMBER = r"鲁\s*\d{8}\s*号"
CPP_LABEL = re.compile(r"药品出口销售证明|certificate\s*of\s*a\s*pharmaceutical\s*product", re.I)
TYPES = {
    "CPP": CPP_LABEL,
    "GLP": re.compile(r"acta\s*de\s*inspecci[oó]n\s*al\s*cumplimiento\s*de\s*las\s*buenas\s*pr[aá]cticas\s*de\s*laboratorio|GLP\s*inspection\s*report", re.I),
    "欧盟原料药证明": re.compile(r"出口欧盟原料药证明|written\s*confirmation\s*for\s*active\s*substances\s*exported\s*to\s*the\s*European\s*Union", re.I),
    "GMP": re.compile(r"(?:^|\n)[^\n]{0,40}(?:GMP\s*(?:Certificate|证书)|药品GMP证书)|certificado\s*de\s*buenas\s*pr[aá]cticas\s*de\s*manufactura|certificaci[oó]n\s*(?:en|de)?\s*buenas\s*pr[aá]cticas\s*de\s*manufactura|certificate\s*of\s*(?:good manufacturing practice|GMP compliance)", re.I),
    "营业执照": re.compile(r"营\s*业\s*执\s*照|business\s*licen[cs]e", re.I),
    "生产许可证": re.compile(r"生\s*产\s*许\s*可\s*证|manufactur(?:ing|er)[ -]+licen[cs]e", re.I),
    "ISO": re.compile(r"\bISO\s*\d{4,5}\b", re.I),
}
EXPIRY = re.compile(r"(?:有效期\s*(?:至|到)|证明的?有效期|失效日期|截止日期|有效期限\s*至|expir(?:y|ation|es)(?:\s*date)?|valid\s*(?:until|through)|v[aá]lido\s*hasta)\s*[:：\s]*" + DATE, re.I)
SPANISH_EXPIRY = re.compile(r"validohasta(?:el)?(\d{1,2})de([a-z]+)de((?:19|20)\d{2})")
SPANISH_MONTHS = "enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre".split()
ENGLISH_MONTHS = "January February March April May June July August September October November December".split()
COUNTRY_ALIASES = {
    "俄罗斯联邦": "俄罗斯", "俄联邦": "俄罗斯", "刚果（金）": "刚果民主共和国",
    "刚果(金)": "刚果民主共和国", "中非共和国": "中非", "象牙海岸": "科特迪瓦",
    "越南社会主义共和国": "越南",
    "多米尼加共和国": "多米尼加",
}
FILENAME_COUNTRIES = """阿富汗 安哥拉 巴基斯坦 巴勒斯坦 贝宁 博茨瓦纳 丹麦 刚果民主共和国 科特迪瓦 马拉维 纳米比亚 索马里 叙利亚 也门 约旦 苏丹 南苏丹 所罗门群岛 斐济 瓦努阿图 巴布亚新几内亚 古巴 萨尔瓦多 尼加拉瓜 危地马拉 洪都拉斯 厄瓜多尔 多米尼加 哥斯达黎加 秘鲁 土库曼斯坦 蒙古 玻利维亚 哥伦比亚 塔吉克斯坦 乌兹别克斯坦 巴拿马 哈萨克斯坦 俄罗斯 吉尔吉斯斯坦 毛里塔尼亚 乍得 中非 埃及 基里巴斯 智利 巴西 委内瑞拉 老挝 马来西亚 缅甸 菲律宾 柬埔寨 布基纳法索 加纳 喀麦隆 肯尼亚 马里 莫桑比克 尼日利亚 赞比亚 塞内加尔 斯威士兰 乌拉圭 巴拉圭 乌克兰 津巴布韦 塞拉利昂 乌干达 摩洛哥 希腊 科索沃 朝鲜 墨西哥 摩尔多瓦 多哥 加蓬 泰国 坦桑尼亚 白俄罗斯 伊拉克 毛里求斯 利比里亚 海地 埃塞俄比亚 布隆迪 格鲁吉亚 莱索托 伊朗 越南 印度 印度尼西亚 阿尔及利亚 突尼斯 南非 沙特阿拉伯 阿联酋 英国 法国 德国 美国 加拿大 日本 韩国 澳大利亚 新西兰 新加坡 波兰 意大利 西班牙""".split()


def normalized(text):
    text = unicodedata.normalize("NFKC", text).casefold()
    for alias, name in COUNTRY_ALIASES.items():
        text = text.replace(unicodedata.normalize("NFKC", alias).casefold(), name)
    return "".join(char for char in text if char.isalnum())


def parse_date(match):
    if not match:
        return ""
    try:
        return date(*(int(part) for part in match.groups())).isoformat()
    except ValueError:
        return ""


def metadata(kind="其他资质", version="原件", title="", countries="", number="",
             expiry="", state="review", note="", workshops=""):
    return dict(kind=kind, version=version, title=title, countries=countries,
                number=number, expiry=expiry, state=state, note=note, workshops=workshops)


def ofd_pages(path):
    def read(archive, name):
        return ElementTree.fromstring(archive.read(str(name)))

    def entry(base, value):
        return PurePosixPath(value.lstrip("/")) if value.startswith("/") else base / value

    pages = []
    with zipfile.ZipFile(path) as archive:
        root = read(archive, "OFD.xml")
        for node in root.findall("o:DocBody/o:DocRoot", NS):
            doc_path = PurePosixPath(node.text)
            document = read(archive, doc_path)
            layout = {
                item.get("ID"): item.get("BaseLoc")
                for item in document.findall("o:CommonData/o:TemplatePage", NS)
            }
            for page in document.findall("o:Pages/o:Page", NS):
                xml = read(archive, entry(doc_path.parent, page.get("BaseLoc")))
                lines = [item.text.strip() for item in xml.findall(".//o:TextCode", NS)
                         if item.text and item.text.strip()]
                for template in xml.findall("o:Template", NS):
                    location = layout.get(template.get("TemplateID"))
                    if location:
                        t_xml = read(archive, entry(doc_path.parent, location))
                        lines.extend(item.text.strip() for item in t_xml.findall(".//o:TextCode", NS)
                                     if item.text and item.text.strip())
                pages.append("\n".join(lines))
    return pages


def matching_english_date(text, value):
    parts = date.fromisoformat(value)
    month = ENGLISH_MONTHS[parts.month - 1]
    if month == "March":
        month = "(?:March|Marth)"
    day = rf"0?{parts.day}(?:st|nd|rd|th)?"
    return bool(re.search(
        rf"(?<![A-Za-z])(?:{month}\s+{day}|{day}\s+{month})\s*[,，]?\s*{parts.year}\b", text, re.I,
    ))


def native_single_page(stem, page):
    lines = [line.strip() for line in page.splitlines() if line.strip()]
    number = re.search(NUMBER, page)
    if number and "山东省药品监督管理局" in page:
        code = re.search(r"\d{8}", number[0])[0]
        if not re.search(r"No\s*\.?\s*Shandong\s*" + code, page, re.I):
            return None
        countries = ""
        for index, line in enumerate(lines):
            if re.fullmatch(r"[\u4e00-\u9fff，、]+", line) and (
                line.split("，", 1)[0] in FILENAME_COUNTRIES or line.count("，") >= 3
            ):
                countries = line
                for continuation in lines[index + 1:]:
                    if not re.fullmatch(r"[\u4e00-\u9fff，、]+", continuation):
                        break
                    if "，" not in continuation:
                        break
                    countries += continuation
                break
        product = re.search(
            r"(?m)^([\u4e00-\u9fffA-Za-z0-9()（）%]+)(?:\s*[,，]\s*(灭菌注射用水))?"
            r"\s*[,，]\s*(化学原料药|原料药|注射剂|片剂|胶囊剂|颗粒剂|气雾剂|口服溶液剂|口服混悬剂)", page)
        dates = set()
        iso_dates = []
        for index, line in enumerate(lines):
            expiry = parse_date(re.match(r"((?:19|20)\d{2})-(\d{1,2})-(\d{1,2})(?!\d)", line))
            if expiry:
                iso_dates.append(expiry)
                if matching_english_date(" ".join(lines[index:index + 2]), expiry):
                    dates.add(expiry)
        # Some templates print the issue and expiry dates in the same bilingual format.
        # XML element order is not chronological. Require a matching issue year.
        if len(iso_dates) == len(dates) == 2 and min(dates)[:4] == code[:4] and max(dates)[:4] > code[:4]:
            dates = {max(dates)}
        elif len(iso_dates) != 1:
            dates.clear()
        if countries and product and iso_dates:
            title = re.sub(r"^" + NUMBER + r"\s*", "", stem).strip()
            if product[1] in title:
                title = title[title.index(product[1]):]
            if title.endswith("（" + countries + "）"):
                title = title[:-(len(countries) + 2)]
            if not normalized(title).startswith(normalized(product[1])):
                title = product[1]
                size = re.search(r"(\d+(?:\.\d+)?\s*ml)\s*\[", page, re.I)
                if size:
                    title += size[1]
            if product[2] and product[2] not in title:
                water = re.search(r"注射用水[，,][^\n]*?[,，]\s*(\d+(?:\.\d+)?\s*ml)\b", page, re.I)
                title += "+" + product[2] + (water[1] if water else "")
            if "原料药" in product[3] and "原料药" not in title:
                title += "（原料药）"
            if len(dates) != 1:
                return metadata("CPP", "原件", title, countries, normalized(number[0]), "", "date_pending",
                                "有效期中英文未能唯一核实，暂缓自动过期归档。")
            return metadata("CPP", "原件", title, countries, normalized(number[0]), dates.pop(), "active")
        return None

    if len(lines) < 12 or not re.fullmatch(r"SD\d{6}", lines[0]) or lines[0] != lines[1]:
        return None
    substances = [match[1] for match in re.finditer(r"(?m)^([\u4e00-\u9fff]+)[A-Za-z][A-Za-z ]+$", page)
                  if match[1] != "化学合成"]
    licence = re.search(r"(?mi)^Lu(\d{8})$", page)
    paired = []
    for index, line in enumerate(lines[1:], 1):
        value = parse_date(re.fullmatch(r"((?:19|20)\d{2})年(\d{1,2})月(\d{1,2})日", line))
        if value and matching_english_date(lines[index - 1], value):
            paired.append(value)
    if (licence and "鲁" + licence[1] in lines and "Chemical synthesis" in page
            and len(paired) == 3 and paired[0] <= paired[2] < paired[1] and substances):
        names = "、".join(dict.fromkeys(substances))
        registrations = list(dict.fromkeys(re.findall(r"Y\d{11}", page)))
        scope = [f"原料药 {names}", "生产活动 化学合成"]
        if registrations:
            scope.append("原料药登记号 " + "、".join(registrations))
        return metadata("欧盟原料药证明", "原件", names + "｜出口欧盟原料药证明",
                        "欧盟", lines[0], paired[1], "active", workshops="\n".join(scope))
    return None


def native_certificate_metadata(stem, pages):
    if len(pages) == 1:
        return native_single_page(stem, pages[0])
    if len(pages) not in (5, 6):
        return None
    cover = pages[0].splitlines()
    number = re.fullmatch(NUMBER, cover[0]) if cover else None
    end = [line.strip() for line in pages[4].splitlines() if line.strip()]
    has_authority = any("药品监督管理局" in line for line in end)
    if len(cover) < 6 or not number or not has_authority:
        return None
    candidates = []
    for index, line in enumerate(end[:-1]):
        expiry = parse_date(re.fullmatch(DATE, line))
        if expiry:
            confirmation = date.fromisoformat(expiry).strftime("%d/%m/%Y")
            if end[index + 1] == confirmation:
                candidates.append(expiry)
    if len(set(candidates)) != 1 or "中华人民共和国" not in cover[:4]:
        return None
    countries = next((cover[i + 1] for i, line in enumerate(cover[:-1])
                      if "REPUBLIC OF CHINA" in line.upper()), "")
    filename_title = re.sub(r"^" + NUMBER + r"\s*", "", stem).strip()
    product_lines = pages[1].splitlines()
    native_title = re.split(r"[,，]", product_lines[0], maxsplit=1)[0].strip() if product_lines else ""
    title = (filename_title if native_title and normalized(native_title) in normalized(filename_title)
             else native_title or filename_title)
    if not title or not countries:
        return None
    return metadata("CPP", "原件", title, countries, number[0].replace(" ", ""),
                    candidates[0], "active")


@lru_cache(maxsize=1)
def ocr_engine():
    from rapidocr_onnxruntime import RapidOCR
    return RapidOCR(intra_op_num_threads=3, inter_op_num_threads=2)


def pdf_text_pages(path):
    with fitz.open(path) as pdf:
        if pdf.needs_pass or not len(pdf):
            raise ValueError("PDF 有口令保护或没有可读页面")
        return [page.get_text().strip() for page in pdf]


def dense_country_lines(img, hits):
    """Read small-print rows between the bilingual country labels and the product."""
    import numpy as np

    labels = [(box, text) for box, text, _ in hits]
    start = next((i for i, (_, text) in enumerate(labels) if re.search(NUMBER, text)), None)
    end = next((i for i, (_, text) in enumerate(labels) if "产品名称与剂型" in text), None)
    if start is None or end is None or start >= end:
        return []
    region = labels[start + 1:end]
    if not any(re.search(r"Importing\s*Country|进口国", text, re.I) for _, text in region):
        return []
    # Anchor the two cells to the short language labels, excluding adjacent fields.
    anchors = [box for box, text in region if re.fullmatch(r"(?:中文|英文)\W*", text)]
    if len(anchors) != 2:
        return []
    left = int(max(box[1][0] for box in anchors)) + 1
    rules = np.flatnonzero((img[:, :, 0] < 150).mean(axis=1) > .42)
    extra = []
    for box in anchors:
        middle = int((box[0][1] + box[2][1]) / 2)
        before, after = rules[rules < middle], rules[rules > middle]
        if not len(before) or not len(after):
            continue
        top, bottom = before[-1] + 1, after[0]
        if not 10 <= bottom - top <= len(img) * .08:
            continue
        cell = img[top:bottom, left:]
        borders = np.flatnonzero((cell[:, :, 0] < 150).mean(axis=0) > .85)
        if not len(borders) or borders[0] < img.shape[1] * .2:
            continue
        cell = cell[:, :borders[0]]
        ink = np.flatnonzero((cell[:, :, 0] < 150).mean(axis=1) > .06)
        rows = np.split(ink, np.flatnonzero(np.diff(ink) > 1) + 1)
        for row in rows:
            if len(row) < 5 or len(row) > len(cell) * .8:
                continue
            stripe = cell[max(0, row[0] - 1):row[-1] + 2]
            words, _ = ocr_engine()(stripe[:, :, ::-1].copy(), use_det=False, use_cls=False)
            extra.extend(hit[1] for hit in words or [])
    return extra


def text_pages(path, embedded, on_ocr=None):
    import numpy as np
    pages = []
    scanned = False
    with fitz.open(path) as pdf:
        for page, text in zip(pdf, embedded, strict=True):
            corrupted = sum(unicodedata.category(char) == "Cc" and char not in "\r\n\t\f"
                            for char in text)
            if len(normalized(text)) < 55 or corrupted > 4:
                scanned = True
                if on_ocr:
                    on_ocr(page.number + 1, len(pdf))
                scale = min(2.4, 2200 / max(page.rect.width, page.rect.height))
                pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
                img = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, 3)
                hits, _ = ocr_engine()(img[:, :, ::-1].copy(), use_cls=True)
                text = "\n".join(hit[1] for hit in (hits or [])) or text
                if CPP_LABEL.search(text) and (extra := dense_country_lines(img, hits or [])):
                    text = re.sub(r"进口国[^\n]*|Importing\s*Country[^\n]*",
                                  lambda match: match[0] + "\n" + "\n".join(extra), text, count=1, flags=re.I)
            pages.append(text)
    return pages, scanned


def is_apostille(text):
    exact = re.search(r"(?mi)^\s*APOST[I1L]LL?[EÉ]\s*$|海牙公约|Convention\s*de\s*La\s*Haye", text)
    return bool(exact or ("附加证明书编号" in text and "文书出具国" in text))


def gmp_workshops(text):
    folded = "".join(char for char in unicodedata.normalize("NFKD", text).casefold()
                     if not unicodedata.combining(char))
    sections = re.split(r"(?m)^\s*resuelve\s*$", folded)
    scope = sections[-1] if len(sections) > 1 else folded
    sequence = r"(\d{2,6}(?:(?:\s*[,，、]\s*|\s+(?:and|y|和|及)\s+)\d{2,6})*)"
    categories = {
        "车间": r"(?:\bwork\s*shops?\b|\btaller(?:es)?\b|车间)\s*(?:n(?:ro|o)\.?\s*)?[:：]?\s*" + sequence,
        "生产线": r"(?:\blineas?\b|\bproduction\s+lines?\b|生产线)\s*[:：]?\s*" + sequence,
    }
    records = []
    for label, pattern in categories.items():
        numbers = [number for group in re.findall(pattern, scope) for number in re.findall(r"\d+", group)]
        if label == "车间":
            numbers.extend(re.findall(r"(?<!\d)(\d{2,6})\s*(?:号\s*)?车间", scope))
        if numbers:
            records.append(label + " " + "、".join(dict.fromkeys(numbers)))
    for line in text.splitlines():
        line = line.strip()
        if re.fullmatch(r"[\u4e00-\u9fff（）()]{3,34}车间", line):
            records.append(line)
    if "invima" in folded:
        compact = re.sub(r"\s+", "", scope)
        if "polvosparareconstituir" in compact or "polvosparainyeccion" in compact:
            records.append("粉针剂")
        if "liofilizadosparainyeccion" in compact:
            records.append("冻干粉针剂")
        if "solucionesparenteralesdepequenovolumen" in compact:
            records.append("小容量注射液")
    return "\n".join(dict.fromkeys(records))


def glp_scope(text):
    records = []
    findings = re.split(r"(?im)^\s*(?:VI\.?\s*)?TECHNICAL\s*CONCEPT\s*$", text, maxsplit=1)[-1]
    compact = normalized(findings)
    materials = ("rawmaterial", "water", "finishedproduct", "semifinishedproduct", "packagingmaterial")
    if "qualitycontrolanalysis" in compact and all(material in compact for material in materials):
        records.append("实验室质检范围 原料、水、成品、半成品以及一级和二级包装材料")
    methods = ("physicochemical", "microbiological", "analyticalmethodvalidation", "stabilitystudies")
    if all(method in compact for method in methods):
        records.append("物理、理化和微生物检验，分析方法验证、确认与转移，稳定性研究")
    workshop_lists = re.findall(
        r"\bself[\s-]*inspection\s+(?:to|of)\s+(?:the\s+)?workshops?\s+"
        r"(\d{2,6}(?:\s*[,，、]\s*\d{2,6})*)", text, re.I,
    )
    workshop_numbers = dict.fromkeys(number for group in workshop_lists for number in re.findall(r"\d+", group))
    if workshop_numbers:
        records.append("报告查阅的企业自检涉及车间 " + "、".join(workshop_numbers))
    return "\n".join(records)


def cover_number(text):
    if "国际贸易促进委员会" not in text and "international trade" not in text.lower():
        return None
    first = "".join(text.splitlines()[:2]).replace(" ", "")
    match = re.search(r"\d{8,}-0*(\d+)\1/(\d+)", first)
    return tuple(map(int, match.groups())) if match else None


def trade_certificate_cover(text):
    head = "\n".join(text.splitlines()[:14])
    return ("中国国际贸易促进委员会" in head
            and bool(re.search(r"(?mi)^\s*(?:证\s*明\s*书|CERTIFICATE)\s*$", head)))


def page_ranges(pages):
    covers = [(i + 1, cover) for i, page in enumerate(pages) if (cover := cover_number(page))]
    if len(covers) > 1 and covers[0][0] == 1:
        size = len(covers)
        ends = [page - 1 for page, _ in covers[1:]] + [len(pages)]
        if [key for _, key in covers] == [(i, size) for i in range(1, size + 1)]:
            ranges = list(zip((page for page, _ in covers), ends))
            if all(any(is_apostille(p) for p in pages[a - 1:b]) for a, b in ranges):
                return ranges, False
    cpp_starts = []
    numbers = set()
    for i, page in enumerate(pages, 1):
        match = re.search(NUMBER, page)
        if match and CPP_LABEL.search("\n".join(page.splitlines()[:8])):
            number = normalized(match[0])
            if number not in numbers:
                cpp_starts.append(i)
                numbers.add(number)
    wrappers = [i for i, page in enumerate(pages, 1) if trade_certificate_cover(page)]
    if len(wrappers) > 1 and wrappers[0] == 1:
        ranges = list(zip(wrappers, [i - 1 for i in wrappers[1:]] + [len(pages)]))
        if all(sum(first <= page <= last for page in cpp_starts) == 1
               and is_apostille(pages[last - 1]) for first, last in ranges):
            return ranges, False
    if not covers and len(cpp_starts) > 1 and cpp_starts[0] == 1 and not any(map(is_apostille, pages)):
        return list(zip(cpp_starts, [i - 1 for i in cpp_starts[1:]] + [len(pages)])), False
    ambiguous = len(covers) > 1 or len(cpp_starts) > 1 or sum(map(is_apostille, pages)) > 1
    return [(1, len(pages))], ambiguous


def validated_ai_ranges(groups, pages):
    if len(groups) < 2:
        return []
    seen = set()
    ranges = []
    for group in groups:
        first, last = group["first_page"], group["last_page"]
        contents = pages[first - 1:last]
        mains = [number.group() for page in contents
                 if CPP_LABEL.search("\n".join(page.splitlines()[:14]))
                 and (number := re.search(NUMBER, page))]
        if group["kind"] != "CPP" or len(mains) != 1:
            return []
        number = normalized(mains[0])
        if number in seen or number != normalized(group["number"]):
            return []
        if group["version"] == "海牙认证" and not is_apostille(contents[-1]):
            return []
        if not trade_certificate_cover(contents[0]) and not CPP_LABEL.search(
            "\n".join(contents[0].splitlines()[:14])
        ):
            return []
        seen.add(number)
        ranges.append((first, last))
    return ranges


def importing_country_block(page):
    if not CPP_LABEL.search(page) or not re.search(NUMBER, page):
        return ""
    match = re.search(r"(?:进[口只]国|Importing\s*Country)(.{1,1600}?)(?:产品名称|Name\s*and\s*Dosage)",
                      page, re.I | re.S)
    if not match:
        # On the multi-page form the product section starts on the following page.
        match = re.search(r"进[口只]国\s*[（(]地区[）)]\s*[:：]\s*(.{1,1200}?)(?=\n\s*1\.1|\Z)",
                          page, re.S)
    if not match:
        return ""
    return "\n".join(line for line in match[1].splitlines()
                     if not re.search(r"https?://|www\.|@|电话|传真", line, re.I))


def cpp_form_strength(text):
    # A total followed by the formula in parentheses, not the individual ingredient amounts.
    section = re.search(r"1\.2\s*处方组成(.{1,800}?)(?:1\.3|\Z)", text, re.S)
    if section:
        return re.search(r"[,，]\s*(\d+(?:\.\d+)?\s*(?:mg|ml|g|IU))\s*[(（]\s*C\d", section[1], re.I)


def apply_ai_cpp(meta, proposal):
    if not proposal or meta["kind"] != "CPP" or proposal["kind"] != "CPP":
        return meta
    if not meta["number"] or normalized(proposal["number"]) != normalized(meta["number"]):
        return meta
    if proposal["version"] != meta["version"]:
        return meta
    title = proposal["title"].strip()
    existing = normalized(meta["title"])
    if not title or len(title) > 105 or SequenceMatcher(None, existing, normalized(title)).ratio() < .72:
        return meta
    if re.findall(r"\d+(?:\.\d+)?", title) != re.findall(r"\d+(?:\.\d+)?", meta["title"]):
        return meta
    result = dict(meta, title=title)
    candidates = list(dict.fromkeys(name.strip() for name in proposal.get("countries", []) if name.strip()))
    proposed = {normalized(name) for name in candidates}
    local = {normalized(name) for name in re.split("[，、,]", meta["countries"]) if name.strip()}
    if not local or proposed != local:
        if candidates and local.issubset(proposed):
            result.update(countries="，".join(candidates), note="进口国已按 Codex 建议预填，请核对正文中的国家列表。")
        else:
            result["note"] = "进口国栏识别不完整或与 Codex 结果不一致，请核对正文。"
    elif meta["expiry"] and proposal["expiry"] == meta["expiry"]:
        result.update(state="active", note="")
    elif not meta["expiry"] and not proposal["expiry"]:
        result.update(state="date_pending", note="证书已归类，确切到期日待补。")
    else:
        result["note"] = "有效期与 Codex 结果不一致，请核对正文中的到期日。"
    return result


def recognize(stem, pages, scanned, ambiguous=False):
    body = "\n".join(pages)
    if ambiguous:
        return metadata(title=stem + "（合扫件）", note="检测到多套材料，需核对拆分页码")
    headers = ["\n".join(page.splitlines()[:14]) for page in pages]
    kind = next((name for name, pattern in TYPES.items()
                 if any(pattern.search(part) for part in (*headers, stem))), "其他资质")
    version = "原件"
    if "海牙" in stem or any(map(is_apostille, pages)):
        version = "海牙认证"
    elif re.search("公[证正]|notari[sz]", stem + "\n" + "\n".join(headers), re.I):
        version = "公证件"
    if not ambiguous and (supplier := recognize_supplier_eu_gmp(pages, version)):
        if not supplier["workshops"]:
            supplier["workshops"] = gmp_workshops(body)
        return supplier
    country = "，".join(name for name in FILENAME_COUNTRIES if name in stem)
    if kind == "CPP":
        block = "\n".join(importing_country_block(page) for page in pages)
        if block:
            names = re.findall("|".join(sorted(FILENAME_COUNTRIES, key=len, reverse=True)), block)
            country = "，".join(dict.fromkeys(names))
    number_match = re.search(NUMBER, body + "\n" + stem)
    number = re.sub(r"\s+", "", number_match[0]) if number_match else ""
    product = re.search(r"产品名称与剂型[^\n]*\n\s*中文\s*[:：]\s*([^\n]+)", body)
    if not product and kind == "CPP":
        product = re.search(r"中文\s*[:：,，]\s*([^\n]+)\n产品名称与剂型", body)
    if not product and kind == "CPP":
        product = re.search(r"[（(]FPP[）)]的剂型\s*[:：]\s*([^\n,，]+)[,，]", body, re.I)
    title = re.split("[,，]注射剂", product[1])[0].strip() if product else stem
    if kind == "CPP" and product and (strength := re.search(
        r"活性成分与规格[^\n]*\n[^\n]*?[,，:：]\s*(\d+(?:\.\d+)?\s*(?:mg|ml|g|IU))(?=[（(\s]|$)", body, re.I
    ) or cpp_form_strength(body)):
        if strength[1] not in title:
            title += " " + strength[1]
    date_values = {value for m in EXPIRY.finditer(body) if (value := parse_date(m))}
    text = unicodedata.normalize("NFKD", body.lower())
    compact = "".join(char for char in text if char.isascii() and char.isalnum())
    for day, month, year in SPANISH_EXPIRY.findall(compact):
        if month in SPANISH_MONTHS:
            try:
                date_values.add(date(int(year), SPANISH_MONTHS.index(month) + 1, int(day)).isoformat())
            except ValueError:
                continue
    expiry = next(iter(date_values)) if len(date_values) == 1 else ""
    if not ambiguous:
        compact_headers = [
            "".join(char for char in unicodedata.normalize("NFKD", head.lower())
                    if char.isascii() and char.isalnum())
            for head in headers
        ]
        if "invima" in compact:
            if kind == "GLP":
                return metadata("GLP", version, "哥伦比亚 INVIMA GLP 实验室检查报告",
                                "哥伦比亚", state="active", workshops=glp_scope(body))
            if any("certificadodebuenaspracticasdemanufactura" in head for head in compact_headers):
                certificate_numbers = set(re.findall(r"\bNo\.?\s*(\d{3,5}-20\d{2})\b", body, re.I))
                if expiry and len(certificate_numbers) == 1:
                    return metadata("GMP", version, "哥伦比亚 INVIMA GMP 证书", country or "哥伦比亚",
                                    certificate_numbers.pop(), expiry, "active")
            resolution_numbers = {
                match[1] for head in compact_headers
                if (match := re.search(r"resoluci[o06]?n(?:nro|no)?(20\d{8})de", head))
            }
            if (len(resolution_numbers) == 1 and "colombi" in compact
                    and "buenaspracticasdemanufactura" in compact):
                return metadata(
                    "GMP", version, "哥伦比亚 INVIMA GMP 决议", country or "哥伦比亚",
                    resolution_numbers.pop(), expiry, "active" if expiry else "date_pending",
                    "" if expiry else "决议有效期从正式生效日起算，请核实生效日期或关联证书。",
                )
    review = scanned or not expiry or kind == "其他资质"
    note = ("请核对 OCR 字段和有效期" if scanned
            else "请核对证书类型和有效期" if review else "")
    return metadata(kind, version, title, country, number, expiry, "review" if review else "active", note)

import json
import re
from pathlib import Path


SETTINGS_PATH = Path(__file__).resolve().parent / "数据" / "本机配置.json"
SETTINGS = json.loads(SETTINGS_PATH.read_text(encoding="utf-8-sig")) if SETTINGS_PATH.is_file() else {}


def filing_notice(text):
    match = re.search(r"仅供[^，。\r\n]{0,48}(?:备案|存档)(?:使用)?", text)
    return match[0] if match else ""

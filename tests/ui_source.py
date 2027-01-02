"""The workstation's own scripts as one text, in the order the page loads them, for the tests that read the source."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAGE = (ROOT / "public" / "index.html").read_text(encoding="utf-8")
WS_FILES = [ROOT / "public" / "static" / name for name in re.findall(r'src="/static/(ws/[\w-]+\.js)"', PAGE)]


def ws_source() -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in WS_FILES)

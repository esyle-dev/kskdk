from html.parser import HTMLParser
from pathlib import Path
from collections import Counter
import re, sys

ROOT = Path(__file__).resolve().parent
class Audit(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = []
        self.refs = []
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if a.get("id"):
            self.ids.append(a["id"])
        for key in ("src", "href"):
            value = a.get(key, "")
            if value and not value.startswith(("#", "https://", "http://", "data:", "mailto:", "tel:", "javascript:")):
                self.refs.append(value.split("?", 1)[0])

html = (ROOT / "index.html").read_text(encoding="utf-8")
parser = Audit()
parser.feed(html)
duplicates = [k for k, n in Counter(parser.ids).items() if n > 1]
if duplicates:
    raise SystemExit("Duplicate HTML ids: " + ", ".join(duplicates))
missing = [ref for ref in parser.refs if not (ROOT / ref).exists()]
if missing:
    raise SystemExit("Missing local assets: " + ", ".join(missing))
js = (ROOT / "site.js").read_text(encoding="utf-8")
for required in ("searchForm", "trendingResults", "waveResults", "libraryContent", "lyricsModal", "playerClose"):
    if f"$(''{required}'')" in js:
        raise SystemExit("Malformed selector: " + required)
    if f"$('{required}')" not in js and f'id="{required}"' not in html:
        raise SystemExit("Missing required UI binding: " + required)
if "async async function" in js:
    raise SystemExit("Malformed async declaration")
print(f"HTML audit passed: {len(parser.ids)} unique IDs, {len(parser.refs)} local references.")

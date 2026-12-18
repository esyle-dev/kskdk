from html.parser import HTMLParser
from pathlib import Path
from collections import Counter
import re

ROOT = Path(__file__).resolve().parent

class Audit(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = []
        self.refs = []
    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if attrs.get("id"):
            self.ids.append(attrs["id"])
        for key in ("src", "href"):
            value = attrs.get(key, "")
            if value and not value.startswith(("#", "https://", "http://", "data:", "mailto:", "tel:", "javascript:")):
                self.refs.append(value.split("?", 1)[0])

html = (ROOT / "index.html").read_text(encoding="utf-8")
parser = Audit()
parser.feed(html)
duplicates = [name for name, count in Counter(parser.ids).items() if count > 1]
if duplicates:
    raise SystemExit("Duplicate HTML ids: " + ", ".join(duplicates))

missing = [ref for ref in parser.refs if not (ROOT / ref).exists()]
if missing:
    raise SystemExit("Missing local assets: " + ", ".join(missing))

js = (ROOT / "site.js").read_text(encoding="utf-8")
html_ids = set(parser.ids)
dynamic_ids = {"backPlaylists", "playlistCoverFile"}
referenced_ids = set(re.findall(r"\$\('([^']+)'\)", js))
unknown_ids = sorted(referenced_ids - html_ids - dynamic_ids)
if unknown_ids:
    raise SystemExit("JS references missing HTML ids: " + ", ".join(unknown_ids))
if "async async function" in js:
    raise SystemExit("Malformed async declaration")
if "const copy={" not in js or "en:{discover:" not in js:
    raise SystemExit("Localization dictionary is malformed")
print(f"HTML audit passed: {len(html_ids)} unique IDs, {len(parser.refs)} local references, {len(referenced_ids)} JS selectors.")

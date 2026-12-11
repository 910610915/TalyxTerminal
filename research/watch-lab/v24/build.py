from dataset import ROOT, read, checked
from verify24 import hashes
import json

checked(hashes() == (ROOT / "reference.sha256").read_text(encoding="ascii"), "results")
data = read(ROOT / "results.json")
data["crash"] = read(ROOT / "crash.json")
data["diagnostics"] = read(ROOT / "diagnostics.json")
data["first"] = read(ROOT / "performance-first.json")["timing"]
html = (
    (ROOT / "template.html")
    .read_text(encoding="utf-8-sig")
    .replace(
        "__REPORT__",
        json.dumps(
            data, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).replace("<", r"\u003c"),
    )
)
(ROOT / "report.html").write_text(html, encoding="utf8")


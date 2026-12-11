from core import ROOT, LAB, read, digest, checked
import json

data = read(ROOT / "audit.json")
for group in ["cases", "peers"]:
    checked(
        all(
            r["sha"] == data["baseline"][group] and r["diff"] == 0
            for r in data[group]["runs"]
        ),
        "comparison",
    )
html = (
    (ROOT / "report.template.html")
    .read_text(encoding="utf-8-sig")
    .replace(
        "__DATA__",
        json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace(
            "<", r"\u003c"
        ),
    )
)
(ROOT / "report.html").write_text(html, encoding="utf8")
files = (
    list(ROOT.glob("*.py"))
    + list(ROOT.glob("*.html"))
    + list((ROOT / "index").glob("*"))
    + [
        ROOT / "audit.json",
        LAB / "v22/replay.json",
        LAB / "v23/sha256.json",
        LAB / "v23/result.json",
        LAB / "v22/engine.py",
        LAB / "v21/detector.py",
    ]
)
(ROOT / "manifest.json").write_text(
    json.dumps(
        {p.relative_to(LAB).as_posix(): digest(p) for p in sorted(files)}, indent=2
    ),
    encoding="utf8",
)

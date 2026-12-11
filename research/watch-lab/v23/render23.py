from sources import HERE, read, digest, LAB, checked
import json


def encode(p):
    return json.dumps(
        read(HERE / p), ensure_ascii=False, separators=(",", ":")
    ).replace("<", r"\u003c")


if __name__ == "__main__":
    html = (
        (HERE / "view.html")
        .read_text(encoding="utf-8-sig")
        .replace("__FORWARD__", encode("forward.json"))
        .replace("__RESULT__", encode("result.json"))
    )
    (HERE / "report.html").write_text(html, encoding="utf8")
    paths = [
        p for sub in ("public", "source") for p in (HERE / sub).iterdir() if p.is_file()
    ]
    for p in paths:
        if p.suffix == ".bin":
            checked(digest(p) == read(p.with_suffix(".meta.json"))["sha"], p.name)
    paths += (
        [
            HERE / k
            for k in (
                "archive.json",
                "result.json",
                "forward.json",
                "report.html",
                "view.html",
            )
        ]
        + [LAB / "v22/replay.json"]
        + list(HERE.glob("*.py"))
    )
    (HERE / "sha256.json").write_text(
        json.dumps(
            {p.relative_to(LAB).as_posix(): digest(p) for p in sorted(paths)}, indent=1
        ),
        encoding="utf8",
    )

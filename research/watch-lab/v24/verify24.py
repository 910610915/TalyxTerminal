"""Repeat with frozen data and check results independently of CPU timings."""

from dataset import ROOT, read, checked
import hashlib, json


def hashes():
    metrics = read(ROOT / "results.json")
    obj = {
        k: v
        for k, v in metrics.items()
        if k not in ("perf", "timing", "peakMB", "warm", "experiments", "txperf")
    }
    obj["experiments"] = {
        k: [v["audit"], v["compare"]] for k, v in metrics["experiments"].items()
    }
    obj["crash"] = read(ROOT / "crash.json")
    obj["diagnostics"] = read(ROOT / "diagnostics.json")
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


if __name__ == "__main__":
    f = ROOT / "reference.sha256"
    if not f.exists():
        f.write_text(hashes(), encoding="ascii")
    checked(hashes() == f.read_text(encoding="ascii"), "non-timing replay changed")
    print("Replay matches reference.", hashes())

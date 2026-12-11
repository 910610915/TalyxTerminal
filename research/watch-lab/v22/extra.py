from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
V = ROOT.parent / "v21"
sys.path.insert(0, str(V))
EXTRA = {
    "sh601398": "工商银行",
    "sz000001": "平安银行",
    "sz300502": "新易盛",
    "sh601899": "紫金矿业",
    "sz002371": "北方华创",
    "sh600276": "恒瑞医药",
    "sz000333": "美的集团",
}
if __name__ == "__main__":
    import fetch

    fetch.collect.D = ROOT / "source"
    fetch.collect.run([fetch.job(c, "sina") for c in EXTRA])

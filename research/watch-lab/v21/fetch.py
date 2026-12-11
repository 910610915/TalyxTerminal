"""Download public minute exports into this experiment only. Does not replace snapshots."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / "quality" / "crosscheck"))
import collect

collect.D = ROOT / "source"
codes = "sz002261 sz000425 sz000710 sz000596 sh600519 sh688981 sz300750".split()


def job(c, k):
    if k == "em":
        url, ref = collect.urls(c)["emtr"]
        return (c + "-" + k, url.replace("ndays=1", "ndays=5"), ref)
    if k == "tx":
        url, ref = collect.urls(c)["tx1"]
        return (c + "-" + k, url.replace(",,240", ",,2000"), ref)
    if k == "sina":
        return (
            c + "-" + k,
            f"https://quotes.sina.cn/cn/api/openapi.php/CN_MarketDataService.getKLineData?symbol={c}&scale=1&ma=no&datalen=1970",
            collect.sina,
        )


if __name__ == "__main__":
    from inputs_local import NAMES

    collect.run([job(c, "sina") for c in NAMES])

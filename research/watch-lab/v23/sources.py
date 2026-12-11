"""Freeze a manually defined, equal weight peer proxy. Tickers are explicit, never chosen on replay outcomes."""

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
LAB = HERE.parent
sys.path[:0] = [
    str(LAB / "v22"),
    str(LAB / "v21"),
    str(LAB),
    str(LAB.parent / "TalyxTerminal"),
]
from inputs_local import NAMES, DAYS, GRID, read, digest, symbol, checked, stamp
from extra import EXTRA

__all__ = [
    "HERE",
    "LAB",
    "ALL",
    "GRID",
    "DAYS",
    "PEERS",
    "EXTRA",
    "REQUIRED",
    "read",
    "digest",
    "symbol",
    "stamp",
    "checked",
]
ALL = {**NAMES, **EXTRA}


def code(n):
    return ("sh" if n[0] == "6" else "sz") + n


# First column indicates target stocks. Other constituents are reference only.
DEFS = {
    "计算机服务": ("002261", "600536 002368 002065 000977"),
    "工程机械": ("000425", "600031 000157 000528 600761"),
    "基因检测": ("000710", "300676 688289 300685 603882"),
    "白酒": ("000596 600519", "000858 000568 600809"),
    "半导体": ("688981 002371", "688012 603986 002049 688396"),
    "动力电池": ("300750", "300014 002074 300207 300438"),
    "服务器与计算机硬件": ("000977", "603019 000938 000066 600100"),
    "券商及金融科技": ("300059", "300033 600030 601688 600570"),
    "银行": ("600036 601398 000001", "601939 601288 601166"),
    "整车": ("002594", "600104 601633 000625 601238"),
    "水电": ("600900", "600025 600886 600674 600116"),
    "光通信": ("300308 300502", "300394 002281 600498"),
    "保险": ("601318", "601628 601601 601336"),
    "贵金属与有色": ("601899", "600547 600489 603993 600362"),
    "医药制造": ("600276", "600196 000963 002422 600535"),
    "家电": ("000333", "000651 600690 002508 000921"),
}
PEERS = {
    code(s): (name, [code(p) for p in (targets + " " + peers).split() if p != s])
    for name, (targets, peers) in DEFS.items()
    for s in targets.split()
}
assert set(PEERS) == set(ALL)
REQUIRED = sorted({p for _, basket in PEERS.values() for p in basket} - ALL.keys())
if __name__ == "__main__":
    import fetch

    fetch.collect.D = HERE / "source"
    fetch.collect.run([fetch.job(c, "sina") for c in REQUIRED])

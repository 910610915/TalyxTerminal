"""Check process isolation because pytest itself may have imported pandas already."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("package", [False, True])
def test_strategy_api_imports_tables_only_on_request(tmp_path, package):
    root = Path(__file__).resolve().parents[2]
    quant = root / "modules" / "quant"
    bootstrap = (
        f"sys.path[:0] = [{str(root)!r}, {str(root / 'sdk')!r}]\n"
        "import modules.quant.backend.engine_worker\n"
        "assert not any(k.endswith(('backend.freeze_store', 'backend.library')) for k in sys.modules)\n"
        "from modules.quant import talyx_quant as q\n"
        "from modules.quant.native.strategy_engine.loader import instantiate_strategy_from_source\n"
        "from modules.quant.native.strategy_presets import STRATEGY_MA_CROSS\n"
        "strategy = instantiate_strategy_from_source(STRATEGY_MA_CROSS, {'fast': 17}, common_dir='.')\n"
        "assert strategy.__class__.__name__ == 'Strategy'\n"
        if package else f"sys.path.insert(0, {str(quant)!r})\nimport talyx_quant as q\n"
    )
    code = "import sys\n" + bootstrap + """
from talyx_quant import param, StrategyContext
assert param is q.param and StrategyContext is q.StrategyContext
assert q.param("window", 20) == 20
assert q.choice("step", 2, (1,2)) == 2
assert q.pick("scores") is None
assert q.table("levels", [{"n":1}]) == [{"n":1}]
assert q.risk_size(1, 1000, 5, 100, 1) == 2
assert q.ops is not None and callable(q.alpha158) and callable(q.allocate)
assert set(q.__all__).issubset(dir(q))
assert not ({"pandas", "pyarrow"} & sys.modules.keys())
assert not any(k.endswith(("quant_api.notebook", "signal_engine")) for k in sys.modules)
assert len(q.ALPHA158_NAMES) == 157
assert not any(k.endswith("quant_api.notebook") for k in sys.modules)
from talyx_quant import LibraryValues, RunHandle, data, library, run, backtest
import pandas as pd
assert issubclass(LibraryValues, pd.DataFrame)
assert library is q.library and RunHandle is q.RunHandle
assert all(callable(fn) for fn in (run, backtest, data))
assert all(getattr(q, name) is not None for name in q.__all__)
"""
    result = subprocess.run([sys.executable, "-I", "-B", "-c", code], cwd=tmp_path, text=True,
                            capture_output=True, timeout=30, check=False)
    assert result.returncode == 0, result.stderr

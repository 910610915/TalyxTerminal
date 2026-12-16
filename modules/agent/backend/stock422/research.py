import itertools
import re

from .engine import LABEL


def check(flags, rule, verdict):
    if (
        not flags
        or len(flags) > 8
        or any(x is not True and x is not False and x is not None for x in flags)
    ):
        raise ValueError("无效子结论")
    op = rule[:2]
    if rule not in ("all", "any") and not re.fullmatch(r"(>=|<=|==)\d+", rule):
        raise ValueError("非法逻辑")

    def decide(v):
        if rule == "all":
            return all(v)
        if rule == "any":
            return any(v)
        n = int(rule[2:])
        if not 0 <= n <= len(v):
            raise ValueError("条件数越界")
        return {"<=": sum(v) <= n, ">=": sum(v) >= n, "==": sum(v) == n}[op]

    results = {
        decide(v) for v in itertools.product(*[(True, False) if f is None else (f,) for f in flags])
    }
    correct = LABEL[next(iter(results)) if len(results) == 1 else None]
    if correct != verdict:
        raise ValueError("结论与复核不一致")
    return correct

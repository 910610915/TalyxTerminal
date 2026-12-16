"""Map field provenance without importing third-party code."""

import hashlib
import json


def stamp(b, values):
    return {
        k: hashlib.sha256(
            json.dumps(
                [b["symbol"], b["monitor"]["day"], k, value], sort_keys=True, ensure_ascii=False
            ).encode()
        ).hexdigest()[:16]
        for k, value in values.items()
    }


RULE = """区分待核事实、解释和反证。比较按问句绑定的对象和时段。若问因果，比较可竞争解释，时间先后、共现和证据不足不等于已推翻；有排除性反例才证伪。仅在同口径下用数值，数据库可见性按首次采集判断，历史表述区分公开和实收。检查汇总能推出的边界。同源同项不重复计权。"""
MORE = """在同一JSON补充 fetch 数组，仅为解决原问题中还缺失的关键量，追加0到2个未取工具键，够用返回空。另给 checks 数组，每项含主张、引用(资料编号键名数组)、反证或缺口；存在竞争解释时分别列出，最多两项。"""
REVIEW = """用同一批材料核对初稿最脆弱的一步，找具体反例或替代解释。若出现追加资料，重新计算。区分证据缺失和矛盾，不强行反对。"""

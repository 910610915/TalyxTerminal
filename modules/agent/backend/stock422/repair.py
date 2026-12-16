import re


def quantity(s):
    if s.isascii():
        return int(s)

    def digit(d):
        return "零一二三四五六七八九".index(d.replace("两", "二"))

    if len(s) == 1 and s != "十":
        return digit(s)
    if s.count("十") == 1:
        x, y = s.split("十")
        return (digit(x) if x else 1) * 10 + (digit(y) if y else 0)
    raise ValueError("中文数字超出范围")


def direction(q):
    # A single signed displacement, no arbitrary clause rewriting.
    if not re.search("排名|名次|排位|位次", q) or re.search(
        "或者|且|同时|并且|并非|没有下降|没有上升|没有退|并未|未能|是否不再|至少.*至多|去年|去年同期|同比|较年初",
        q,
    ):
        return
    q = q.strip().rstrip("。？?！")
    d = r"(倒退|退后|下滑|落后|退步|下降|后移|后退|变差|前进|提升|改善|前移|上升|提高|进步)"
    c = r"(不小于|不低于|至少|达到|不少于|超过|多于|大于|不到|不足|少于|小于|至多|最多|不超过|恰好|正好)"
    match = re.search(
        c
        + "?"
        + d
        + "(?:了)?"
        + c
        + r"?([零一二三四五六七八九十两]+|\d{1,3})(?:名|位)(以上|以内)?(?:吗|呢)?$",
        q,
    )
    if not match:
        return
    left, verb, right, n, end = match.groups()
    if sum(bool(t) for t in (left, right, end)) > 1 or not re.search(
        "上次|上期|前次|前一期|前一次|前一回|上一次|前期|上回|之前|前后|前一轮|上一期|较前|上轮",
        q[: match.start()],
    ):
        return
    if re.search("不$|没$|未$|未曾$|和大盘|同行|同业|前两期|年初|上月|上周", q[: match.start()]):
        return
    cmp = left or right or end
    sign = (
        ">="
        if cmp in ("至少", "不低于", "不少于", "不小于", "达到", "以上")
        else "<="
        if cmp in ("不超过", "至多", "最多", "以内")
        else ">"
        if cmp in ("超过", "多于", "大于")
        else "<"
        if cmp in ("不到", "不足", "少于", "小于")
        else "=="
    )
    down = verb in "倒退 退后 下滑 落后 退步 下降 后移 后退 变差".split()
    num = quantity(n)
    if not num:
        return
    delta = "rank-prior" if down else "prior-rank"
    tests = [delta + sign + str(num)]
    # '后退不足三名' requires an actual drop, not an improvement.
    if sign in ("<", "<="):
        tests.insert(0, delta + ">0")
    return dict(mode="判断", tests=tests, rule="all", tools=[])

import re
import unicodedata
from collections import defaultdict

DAY = 86400000

def normalize(title):
    text = unicodedata.normalize("NFKC", title).casefold()
    return re.sub(r'[\s，,。！!：:【】“”"、]+', "", text)


def headline_key(title, name, kind):
    # Keep numerical signs, decimal points, dates and correction markers.
    text = normalize(title)
    if kind == "公告" and name:
        prefix = normalize(name)
        for _ in range(2):
            if not prefix or not text.startswith(prefix) or len(text) - len(prefix) < 4:
                break
            text = text[len(prefix) :]
    return text


def cluster(items):
    # Distinct documents of one publisher are not collapsed by title.
    groups = defaultdict(list)
    by_source = defaultdict(list)
    for r in items:
        if r["kind"] == "公告":
            by_source[r["subject"], r["payload"]["titleKey"], r["feed"]].append(
                r["published"]
            )

    def distinct(a, b):
        if a["kind"] != "公告":
            return True
        # If a matching title occurs twice nearby on either feed, don't guess a pairing.
        for left, right in ((a, b), (b, a)):
            times = by_source[
                left["subject"], left["payload"]["titleKey"], left["feed"]
            ]
            if sum(abs(t - right["published"]) < DAY for t in times) != 1:
                return False
        return True

    result = []
    for r in sorted(items, key=lambda a: (-a["published"], a["feed"], a["key"])):
        h = r["payload"]
        key = (r["subject"], r["kind"], h["titleKey"])
        limit = {"公告": DAY, "新闻": 3600000, "快讯": 900000}[r["kind"]]
        card = next(
            (
                q
                for q in groups[key]
                if len(key[-1]) >= 4
                and q["published"] - r["published"] < limit
                and all(
                    x["feed"] != r["feed"] and distinct(r, x) for x in q["evidence"]
                )
            ),
            None,
        )
        if not card:
            card = dict(
                title=h["title"],
                kind=r["kind"],
                published=r["published"],
                subject=r["subject"],
                evidence=[],
            )
            result.append(card)
            groups[key].append(card)
        card["evidence"].append(r)
    return result


def cards(scope, feed, rows):
    """Cluster only visible revisions. Keep the original rows in the research archive."""
    from .intel_events import group
    kind = "新闻" if feed=="news" else "公告"
    fallback = "新浪财经个股关联" if feed=="news" else "巨潮资讯"
    items=[]
    for r in rows:
        title=r["title"]
        meta=(r.get("detail") or "").splitlines()
        name=next((s[5:] for s in meta if s.startswith("主体 · ")),"")
        direct=kind=="公告" or (bool(r.get("provider")) and not (meta and meta[0].startswith("相关报道"))) or scope[:6] in title
        items.append(dict(subject=scope,kind=kind,published=r["at"],feed=r.get("provider") or fallback,
            key=r.get("url") or title,row=r,direct=direct,name=name,
            payload=dict(title=title,titleKey=headline_key(title,name,kind))))
    results=[]
    for event in group(cluster(items)):
        top=event["items"][0]
        info=top["info"]
        evidence=[e for i in event["items"] for e in i["evidence"]]
        count=len(evidence)
        item=dict(evidence[0]["row"])
        item["provider"]="、".join(dict.fromkeys(e["feed"] for e in evidence))
        heading=" · ".join([info["priority"],info["type"],info["stage"]])
        if count>1:
            heading+=f" · {count} 篇合并"
        lines=[heading,info["reason"]]
        if event["why"]:
            lines.append("合并依据 · "+"、".join(dict.fromkeys(event["why"])))
        elif count>1:
            lines.append("同题合并 · "+item["provider"])
        seen_body=False
        for e in evidence:
            row=e["row"]
            extra=(row.get("detail") or "").splitlines()
            for part in extra:
                if part.startswith("数据 · ") and part not in lines:
                    lines.append(part)
                if part.startswith("摘录 · ") and not seen_body:
                    lines.append(part)
                    seen_body=True
            url=row.get("url")
            if url:
                lines.append("原文 · "+e["feed"]+" "+' '.join(row["title"].split())+" · "+url)
        item["detail"]="\n".join(lines)
        if any("availableAt" in e["row"] for e in evidence):
            item["availableAt"]=max(e["row"].get("availableAt") or e["published"] for e in evidence)
        results.append(item)
    return results

def frozen_cards(scope, rows):
    docs = ("news","filings")
    output = [r for r in rows if r["kind"] not in docs]
    for feed in docs:
        output.extend(cards(scope,feed,[r for r in rows if r["kind"]==feed]))
    return sorted(output,key=lambda r:r["availableAt"],reverse=True)

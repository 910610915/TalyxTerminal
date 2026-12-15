"""@pyne"""
from datetime import UTC, datetime
from enum import StrEnum
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pynecore.lib import (
    bar_index,
    color,
    display,
    high,
    input,
    label,
    low,
    na,
    plot,
    script,
    signals,
    syminfo,
    yloc,
)

DESCRIPTION = "Plot external webhook, WebSocket, and SSE signals as chart labels with hover tooltips."
CATEGORY = "Signals"


class MatchMode(StrEnum):
    LOOSE = "loose"
    STRICT = "strict"


def _fmt_time(ms: float, tz_name: str) -> str:
    raw_tz = tz_name.strip() if tz_name else ""
    if raw_tz and raw_tz.upper() not in ("UTC", "ETC/UTC", "GMT"):
        try:
            dt = datetime.fromtimestamp(ms / 1000.0, ZoneInfo(raw_tz))
            tz_abbr = dt.tzname()
            abbr = tz_abbr if tz_abbr else raw_tz
            return f"{dt.strftime('%Y-%m-%d %H:%M:%S')} {abbr}"
        except (ZoneInfoNotFoundError, ValueError, OSError):
            pass
    return datetime.fromtimestamp(ms / 1000.0, UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def _fmt_num(val: float) -> str:
    return f"{val:g}"


def _classify_action(raw_action: str) -> tuple[str, str]:
    key = raw_action.strip().lower()
    if key in ("buy", "long"):
        return "bull", key.upper()
    if key in ("sell", "short"):
        return "bear", key.upper()
    if key == "close_long":
        return "neutral", "CLOSE L"
    if key == "close_short":
        return "neutral", "CLOSE S"
    if key == "close":
        return "neutral", "CLOSE"
    if key == "info":
        return "neutral", "INFO"
    if key:
        return "neutral", key[:10].upper()
    return "neutral", "SIG"


def _short_text(raw: str, fallback: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        return fallback
    first_line = cleaned.splitlines()[0].strip()
    if not first_line:
        return fallback
    if len(first_line) > 16:
        return first_line[:15] + "…"
    return first_line


@script.indicator(
    "External Signal Markers",
    shorttitle="Signals",
    overlay=True,
    behind_chart=False,
    max_labels_count=500,
)
def main(
    channel: str = input.signal_channel("", "Signal channel"),
    match_mode: MatchMode = input.enum(MatchMode.LOOSE, "Symbol match", options=[MatchMode.LOOSE, MatchMode.STRICT]),
    show_labels: bool = input.bool(True, "Show labels"),
    bull_color: color.Color = input.color(color.teal, "Bullish color"),
    bear_color: color.Color = input.color(color.red, "Bearish color"),
    neutral_color: color.Color = input.color(color.blue, "Neutral color"),
):
    is_loose = match_mode == MatchMode.LOOSE
    raw_events = signals.events(channel)
    matched: list[dict] = []
    for ev in raw_events:
        raw_sym = str(signals.field(ev, "symbol", "ticker", default="")).strip()
        if not raw_sym:
            if not is_loose:
                continue
        elif not signals.matches_symbol(raw_sym, loose=is_loose):
            continue
        matched.append(ev)

    matched_count = len(matched)
    plot(matched_count if matched_count > 0 else na(float), "Signals", display=display.data_window)

    if not show_labels or matched_count == 0:
        return

    ch_display = signals.channel_name(channel)
    chart_tz = str(syminfo.timezone) if syminfo.timezone else "UTC"
    tooltip_blocks: list[str] = []
    first_short = ""
    first_bull_short = ""
    first_bear_short = ""
    first_neutral_short = ""
    bull_votes = 0
    bear_votes = 0
    last_kind = "neutral"

    for ev in matched:
        raw_action = str(signals.field(ev, "action", "side", default="")).strip()
        kind, default_tag = _classify_action(raw_action)
        if kind == "bull":
            bull_votes += 1
        elif kind == "bear":
            bear_votes += 1
        last_kind = kind

        raw_sym = str(signals.field(ev, "symbol", "ticker", default="")).strip()
        raw_label = str(signals.field(ev, "label", "text", default="")).strip()
        raw_note = str(signals.field(ev, "note", "comment", "message", default="")).strip()
        if ev.get("contentType") == "text":
            payload_text = str(ev.get("payload") if ev.get("payload") is not None else "")
            if not raw_label:
                raw_label = payload_text
            if not raw_note:
                raw_note = payload_text

        tag = _short_text(raw_label, default_tag)
        if not first_short:
            first_short = tag
        if kind == "bull" and not first_bull_short:
            first_bull_short = tag
        elif kind == "bear" and not first_bear_short:
            first_bear_short = tag
        elif kind == "neutral" and not first_neutral_short:
            first_neutral_short = tag

        price_val = signals.num(ev, "price")
        tp_val = signals.num(ev, "tp", "take_profit")
        sl_val = signals.num(ev, "sl", "stop_loss")
        qty_val = signals.num(ev, "qty", "quantity", "size")

        header = f"{tag} · {raw_sym}" if raw_sym else tag
        lines = [header]
        if raw_action and raw_label and default_tag not in tag.upper():
            lines.append(f"Action: {default_tag}")
        if not na(price_val):
            lines.append(f"Price: {_fmt_num(price_val)}")
        risk_parts: list[str] = []
        if not na(tp_val):
            risk_parts.append(f"TP: {_fmt_num(tp_val)}")
        if not na(sl_val):
            risk_parts.append(f"SL: {_fmt_num(sl_val)}")
        if risk_parts:
            lines.append(" | ".join(risk_parts))
        if not na(qty_val):
            lines.append(f"Qty: {_fmt_num(qty_val)}")
        if raw_note and raw_note != raw_label:
            lines.append(f"Note: {raw_note}")
        elif raw_note and (len(raw_note) > 16 or "\n" in raw_note):
            lines.append(f"Note: {raw_note}")
        ev_cid = str(ev.get("channelId") if ev.get("channelId") else "")
        raw_ev_ch = str(ev.get("channelName") if ev.get("channelName") else "")
        ev_channel = raw_ev_ch if (raw_ev_ch and raw_ev_ch != ev_cid) else ch_display
        if ev_channel and ev_channel != ev_cid:
            lines.append(f"Channel: {ev_channel}")
        ev_time = ev.get("time")
        if isinstance(ev_time, (int, float)) and ev_time > 0:
            lines.append(f"Time: {_fmt_time(ev_time, chart_tz)}")
        tooltip_blocks.append("\n".join(lines))

    if bull_votes > bear_votes or (bull_votes == bear_votes and last_kind == "bull"):
        dominant_kind = "bull"
        marker_color = bull_color
        marker_style = label.style_label_up
        marker_yloc = yloc.belowbar
        marker_y = low
    elif bear_votes > bull_votes or (bull_votes == bear_votes and last_kind == "bear"):
        dominant_kind = "bear"
        marker_color = bear_color
        marker_style = label.style_label_down
        marker_yloc = yloc.abovebar
        marker_y = high
    else:
        dominant_kind = "neutral"
        marker_color = neutral_color
        marker_style = label.style_label_down
        marker_yloc = yloc.abovebar
        marker_y = high

    if dominant_kind == "bull" and first_bull_short:
        summary_short = first_bull_short
    elif dominant_kind == "bear" and first_bear_short:
        summary_short = first_bear_short
    elif dominant_kind == "neutral" and first_neutral_short:
        summary_short = first_neutral_short
    else:
        summary_short = first_short

    bar_text = summary_short if matched_count == 1 else f"{summary_short} (+{matched_count - 1})"
    full_tooltip = "\n---\n".join(tooltip_blocks)

    label.new(
        bar_index,
        marker_y,
        text=bar_text,
        yloc=marker_yloc,
        color=marker_color,
        style=marker_style,
        textcolor=color.white,
        tooltip=full_tooltip,
    )

"""@pyne"""
from pynecore.lib import (
    bar_index,
    barstate,
    box,
    chart,
    close,
    color,
    high,
    input,
    line,
    low,
    open,
    request,
    script,
    syminfo,
    time,
    time_close,
    timeframe,
    volume,
    xloc,
)
from pynecore.types import Persistent

from modules.chart.backend.pine.visible import right_margin
from modules.chart.backend.pine.volume_profile import distribution, lower_timeframe

DESCRIPTION = ("Visible Range Volume Profile: volume by price over the bars on screen from intrabars, up and "
               "down volume, the value area and the point of control, drawn against the right edge of the "
               "chart, the right edge of the bars, or the left edge. It is computed again as the chart scrolls.")
CATEGORY = 'Volume'


def profile(start, end, highs, lows, opens, closes, volumes, rows, value_area, colors, right=False,
            width_pct=30, loc=xloc.bar_time):
    """Boxes (up and down volume per price row) and the point-of-control line of one range (``colors``: up, down,
    point of control): Fixed Range Volume Profile's, with the volume per row counted by numpy; ``right`` draws
    the rows from the range's right edge leftwards, up volume against the edge (TradingView's default placement)."""
    up, down, bottom, step = distribution(highs, lows, opens, closes, volumes, rows)
    totals = [up[row] + down[row] for row in range(rows)]
    peak = max(totals)
    if peak <= 0:
        return [], []
    poc = totals.index(peak)
    inside, low_row, high_row = totals[poc], poc, poc
    while inside < sum(totals) * value_area / 100 and (low_row > 0 or high_row < rows - 1):
        below = totals[low_row - 1] if low_row > 0 else -1.0
        above = totals[high_row + 1] if high_row < rows - 1 else -1.0
        if above >= below:
            high_row += 1
            inside += above
        else:
            low_row -= 1
            inside += below
    up_color, down_color, poc_color = colors
    width = (end - start) * (width_pct / 100.0)
    by_index = loc == xloc.bar_index
    boxes = []
    for row in range(rows):
        strength = 30 if low_row <= row <= high_row else 70
        up_width = round(width * up[row] / peak) if by_index else int(width * up[row] / peak)
        down_width = round(width * down[row] / peak) if by_index else int(width * down[row] / peak)
        if right:
            up_span, down_span = (end - up_width, end), (end - up_width - down_width, end - up_width)
        else:
            up_span, down_span = (start, start + up_width), (start + up_width, start + up_width + down_width)
        row_bottom, row_top = bottom + row * step, bottom + (row + 1) * step
        if up[row] > 0 and up_width > 0:
            boxes.append(box.new(up_span[0], row_top, up_span[1], row_bottom, border_color=color.new(up_color, 100),
                                 bgcolor=color.new(up_color, strength), xloc=loc))
        if down[row] > 0 and down_width > 0:
            boxes.append(box.new(down_span[0], row_top, down_span[1], row_bottom, border_color=color.new(down_color, 100),
                                 bgcolor=color.new(down_color, strength), xloc=loc))
    middle = bottom + (poc + 0.5) * step
    return boxes, [line.new(start, middle, end, middle, xloc=loc, color=poc_color, width=2)]


@script.indicator('Visible Range Volume Profile', shorttitle='VRVP', overlay=True, max_boxes_count=500,
                  max_lines_count=500)
def main(rows: int = input.int(24, "Row size", minval=1, maxval=100),
         value_area: float = input.float(70.0, "Value area volume %", minval=1.0, maxval=100.0),
         width_pct: int = input.int(30, "Width %", minval=5, maxval=100),
         custom: bool = input.bool(False, "Use custom timeframe"),
         chosen: str = input.timeframe("1", "Timeframe"),
         placement: str = input.string("Chart right", "Placement",
                                       options=("Chart right", "Right of bars", "Left")),
         up_volume: color.Color = input.color(color.rgb(41, 98, 255), "Up Volume"),
         down_volume: color.Color = input.color(color.rgb(251, 192, 45), "Down Volume"),
         poc: color.Color = input.color(color.rgb(242, 54, 69), "POC")):
    lower = chosen if custom else lower_timeframe(timeframe.in_seconds())
    highs, lows, opens, closes, volumes = request.security_lower_tf(
        syminfo.tickerid, lower, (high, low, open, close, volume))
    # Intrabars of the bars from the left edge on; when the right edge follows the newest bar, the left
    # one moves with it, so each kept bar's time and first intrabar say where the range starts.
    range_highs: Persistent[list[float]] = []
    range_lows: Persistent[list[float]] = []
    range_opens: Persistent[list[float]] = []
    range_closes: Persistent[list[float]] = []
    range_volumes: Persistent[list[float]] = []
    bar_times: Persistent[list[int]] = []
    bar_indices: Persistent[list[int]] = []
    bar_starts: Persistent[list[int]] = []
    last_open: Persistent[int] = 0
    end: Persistent[int] = 0
    drawn_boxes: Persistent[list] = []
    drawn_lines: Persistent[list] = []
    left, right = chart.left_visible_bar_time, chart.right_visible_bar_time
    if left <= time <= right:
        bar_times.append(time)
        bar_indices.append(bar_index)
        bar_starts.append(len(range_highs))
        range_highs.extend(highs)
        range_lows.extend(lows)
        range_opens.extend(opens)
        range_closes.extend(closes)
        range_volumes.extend(volumes)
        last_open = time
        end = time_close
    if barstate.islast:
        for item in drawn_boxes:
            box.delete(item)
        for item in drawn_lines:
            line.delete(item)
        drawn_boxes.clear()
        drawn_lines.clear()
        first = 0
        while first < len(bar_times) and bar_times[first] < left:
            first += 1
        if first < len(bar_times):
            offset = bar_starts[first]
            if offset < len(range_highs):
                mode = "Chart right" if placement == "Right" else placement
                margin = right_margin() if mode == "Chart right" else 0
                count = len(bar_times) - first
                step = end - last_open
                contiguous = step > 0 and end - bar_times[first] == count * step
                if contiguous and margin > 0:
                    start_x, end_x, loc = bar_times[first], last_open + margin * step, xloc.bar_time
                elif not contiguous and (margin > 0 or count >= 2):
                    start_x, end_x, loc = bar_indices[first], bar_indices[-1] + (margin if margin > 0 else 1), xloc.bar_index
                else:
                    start_x, end_x, loc = bar_times[first], end, xloc.bar_time
                boxes, lines = profile(start_x, end_x, range_highs[offset:], range_lows[offset:],
                                       range_opens[offset:], range_closes[offset:], range_volumes[offset:], rows,
                                       value_area, (up_volume, down_volume, poc), mode != "Left", width_pct, loc)
                drawn_boxes.extend(boxes)
                drawn_lines.extend(lines)

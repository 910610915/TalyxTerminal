"""@pyne"""
from pynecore.lib import (
    close,
    color,
    display,
    hline,
    input,
    na,
    plot,
    request,
    script,
    syminfo,
    timeframe,
)

DESCRIPTION = ("Global long/short account ratio of the chart's perpetual contract (long accounts divided by short "
               "accounts), with derived long and short account percentages in the data window.")
CATEGORY = 'Derivatives'

@script.indicator('Long/Short Account Ratio', shorttitle='L/S Acc', overlay=False, precision=4)
def main(above_color: color.Color = input.color(color.teal, "Positive color"),
         below_color: color.Color = input.color(color.red, "Negative color")):
    ratio = request.security(syminfo.tickerid + "_LSAR", timeframe.period, close)
    valid = not na(ratio) and ratio >= 0.0
    long_pct = (100.0 * ratio / (1.0 + ratio)) if valid else na(float)
    short_pct = (100.0 / (1.0 + ratio)) if valid else na(float)
    plot(ratio, "Long/Short ratio", color=above_color if ratio >= 1.0 else below_color)
    plot(long_pct, "Long %", display=display.data_window)
    plot(short_pct, "Short %", display=display.data_window)
    hline(1.0, "Neutral", color=color.rgb(120, 123, 134), linestyle=hline.style_dotted)

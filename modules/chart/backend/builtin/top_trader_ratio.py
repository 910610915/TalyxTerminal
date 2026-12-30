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

DESCRIPTION = ("Top trader long/short account ratio and position ratio of the chart's perpetual contract, "
               "with derived top-trader long percentages in the data window.")
CATEGORY = 'Derivatives'

@script.indicator('Top Trader Long/Short Ratio', shorttitle='Top L/S', overlay=False, precision=4)
def main(account_color: color.Color = input.color(color.rgb(41, 98, 255), "Account color"),
         position_color: color.Color = input.color(color.orange, "Position color")):
    acc_ratio = request.security(syminfo.tickerid + "_TTAR", timeframe.period, close)
    pos_ratio = request.security(syminfo.tickerid + "_TTPR", timeframe.period, close)
    acc_long_pct = (100.0 * acc_ratio / (1.0 + acc_ratio)) if (not na(acc_ratio) and acc_ratio >= 0.0) else na(float)
    pos_long_pct = (100.0 * pos_ratio / (1.0 + pos_ratio)) if (not na(pos_ratio) and pos_ratio >= 0.0) else na(float)
    plot(acc_ratio, "Account ratio", color=account_color)
    plot(pos_ratio, "Position ratio", color=position_color)
    plot(acc_long_pct, "Top account long %", display=display.data_window)
    plot(pos_long_pct, "Top position long %", display=display.data_window)
    hline(1.0, "Neutral", color=color.rgb(120, 123, 134), linestyle=hline.style_dotted)

"""@pyne"""
from pynecore.lib import (
    close,
    color,
    hline,
    input,
    plot,
    request,
    script,
    syminfo,
    timeframe,
)

DESCRIPTION = ("Taker buy/sell volume ratio of the chart's perpetual contract (taker buy volume divided by "
               "taker sell volume); values above 1 indicate net aggressive buying.")
CATEGORY = 'Derivatives'

@script.indicator('Taker Buy/Sell Ratio', shorttitle='Taker B/S', overlay=False, precision=4)
def main(positive: color.Color = input.color(color.teal, "Positive color"),
         negative: color.Color = input.color(color.red, "Negative color")):
    ratio = request.security(syminfo.tickerid + "_TVR", timeframe.period, close)
    plot(ratio, "Taker ratio", color=positive if ratio >= 1.0 else negative)
    hline(1.0, "Neutral", color=color.rgb(120, 123, 134), linestyle=hline.style_dotted)

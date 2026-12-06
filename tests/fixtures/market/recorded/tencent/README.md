# Recorded Tencent quotes and trades

Captured on 2026-12-06 for the 2026-12-04 session. The quote and trade endpoints serve the latest session. Tests replay these files locally.

- [Quote snapshot for seven instruments](https://qt.gtimg.cn/q=sh600000,sz000001,sz300750,bj920000,sh688981,hk00700,usAAPL). `quotes-2026-12-04.txt` retains the provider's original bytes, decoded by the test as GB18030. The expected volumes and turnover come from the quote fields for each listing.
- [First page of trades for SZ 000001](https://stock.gtimg.cn/data/index.php?appn=detail&action=data&c=sz000001&p=0). `sz000001-trades-2026-12-04.txt` contains 70 trades from 09:25:00 to 09:33:24 local time. The wire format carries times of day, so the test supplies the session date.

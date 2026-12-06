# Recorded Eastmoney reports

Captured on 2026-12-06 from the [Eastmoney data center](https://datacenter-web.eastmoney.com/api/data/v1/get). Both raw responses use `columns=ALL`, `pageNumber=1`, `pageSize=5` and `sortTypes=-1`.

| File | reportName | filter | sortColumns |
| --- | --- | --- | --- |
| 301313-dragon-tiger.json | RPT_DAILYBILLBOARD_DETAILSNEW | `(SECURITY_CODE="301313")(TRADE_DATE<='2026-12-02')` | TRADE_DATE |
| 688819-margin.json | RPTA_WEB_RZRQ_GGMX | `(SCODE="688819")(DATE<='2026-12-01')` | DATE |

The first row in each file is the historical observation checked by the test. The report dates above are trading dates. The availability timestamps are computed separately by the parser.

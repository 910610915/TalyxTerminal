<p align="center">
  <img src="../../.github/assets/logo.png" width="120" alt="TalyxTerminal 標誌">
</p>

<h1 align="center">TalyxTerminal</h1>

<p align="center"><b>Build limitless.</b></p>

<p align="center">
  <a href="../../LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-1f1f1f?style=flat-square" alt="License: Apache-2.0"></a>
  <img src="https://img.shields.io/badge/platform-Windows%20x64-1f1f1f?style=flat-square" alt="Platform: Windows x64">
  <img src="https://img.shields.io/badge/python-3.13-1f1f1f?style=flat-square" alt="Python 3.13">
  <a href="https://github.com/talyxterminal/TalyxTerminal/releases"><img src="https://img.shields.io/github/v/release/talyxterminal/TalyxTerminal?style=flat-square&color=1f1f1f" alt="Latest release"></a>
  <a href="https://github.com/talyxterminal/TalyxTerminal/stargazers"><img src="https://img.shields.io/github/stars/talyxterminal/TalyxTerminal?style=flat-square&color=1f1f1f" alt="Stars"></a>
  <img src="https://img.shields.io/badge/free-open%20source-f36b21?style=flat-square" alt="Free and open source">
</p>

<p align="center">
  <a href="../../README.md">English</a> ·
  <a href="README.zh-CN.md">简体中文</a> ·
  <b>繁體中文</b> ·
  <a href="README.ja.md">日本語</a> ·
  <a href="README.ko.md">한국어</a> ·
  <a href="README.es.md">Español</a> ·
  <a href="README.ru.md">Русский</a>
</p>

**一個跑在你自己電腦上、從裡到外都開放的金融終端。**

圖表、研究，還有替你盯盤的 AI，都在同一個工作區裡。資料留在你的電腦上，金鑰握在你自己手裡。免費開源。

<p align="center"><img src="../../.github/assets/screenshot-chart-agent.png" alt="Chart 與 Agent 並排"></p>

## 生來開放

TalyxTerminal 不是一個大而全的應用程式，而是一層很薄的平台加上一組模組。

- **官方模組沒有特權。** 模組之間只透過各自公開的東西配合，官方模組和第三方模組用的是同一套契約。我們能做的，你也能做。
- **哪裡都能擴充。** 接入一個資料來源，Chart、Quant 和 Agent 立刻都能用；寫一個指標，圖表、警示和篩選都認得它。
- **人和 AI 用同一套動作。** 你在介面上能做的事，AI 也能做；外部 AI 工具可以透過 MCP 接進來，在同一個工作區裡工作。
- **Community** 是模組的家：有哪些模組、裝了哪些、在哪裡開啟。

<p align="center"><img src="../../.github/assets/screenshot-community.png" alt="Community"></p>

設計細節見 [docs/architecture.md](../architecture.md)（英文）；開發第三方模組或資料來源請見 [模組開發指南](../developer-guide.md)（英文）。

## 官方模組

**[Chart](../../modules/chart/README.md)：看圖與盯盤。** TradingView 風格的圖表，指標用 Python 寫。
- 數十個內建指標，十幾種圖型（含平均 K 線、磚形圖、卡吉圖、點數圖），一個工作區最多八張連動的圖
- 指標就是 Python：Pine 能表達的都能寫，還能用 scikit-learn、PyTorch 這類函式庫，把機器學習模型直接畫到圖上
- 訂單流足跡圖（Footprint）、流動性熱力圖與盤口深度（DOM），以及圖上財報、總經與新聞標記；價格、指標與畫線警示；K 線回放；依指標條件篩選一組商品

**[Quant](../../modules/quant/README.md)：量化研究與回測。** 從一個想法走到一個信得過的策略，全部執行在統一的 Python 3.13 環境中。
- 訊號研究：支援一行公式、多因子合成、表格機器學習模型（LightGBM、XGBoost、CatBoost、scikit-learn）或自訂 Python，幾秒內檢視 Rank IC、ICIR、分組報酬與模擬多空組合
- 策略回測：以 K 線模擬下單與帳戶，計入手續費、印花稅、價差、借券與資金費率，支援參數掃描、滾動驗證、未來資料檢查，以及包含淨值、回撤、危機時段、風格歸因、成本與容量的完整報告
- 資產配置（14 種內建方法或自訂 Python）、Python 筆記本，以及版本化快照資料庫，供下游研究與策略複用

<p align="center"><img src="../../.github/assets/screenshot-quant-results.png" alt="Quant 策略結果"></p>

**[Agent](../../modules/agent/README.md)：懂你工作區的 AI。** 接入你選的模型，它用的工具和你一樣。
- 讓它取資料、建圖、寫指標、跑回測，它的變更可以逐輪撤回
- Bot 有自己的職責、預算與時間表：開盤前寫好簡報，警示響了就醒來處理，也可以幾個一起協作
- 動手之前依你設定的權限徵求同意，並記下每個模型、每次執行花了多少錢

<p align="center"><img src="../../.github/assets/screenshot-bot.png" alt="正在工作的 Bot"></p>

**[Market](../../modules/market/README.md)：即時市場面板與所有行情資料的地基。** 其他模組都向 Market 要資料；資料從哪來、怎麼存，是 Market 的事。
- 涵蓋全球、美股、A 股、港股、台股與加密貨幣的即時總覽和熱力雲圖，含漲跌廣度、產業板塊圖、三大法人淨買賣、財報、異動榜與自選股
- 支援自訂公式的全市場選股器，以及整合總經數據、財報與新聞的事件日曆
- 開箱即用的免費資料來源（含免金鑰台灣證交所/櫃買官方源），並支援連接本機 MetaTrader 5（外匯、黃金、股指與 CFD）；讀資料先讀本機、離線可用，填上付費資料來源的金鑰即可自動切換

<p align="center"><img src="../../.github/assets/screenshot-market.png" alt="Market 美股總覽與標普 500 熱力雲圖"></p>

**[Developer](../../modules/developer/README.md)：寫模組與指標的地方。** 程式碼、文件與範例放在一起，支援免 Node 的 Python 模組熱重載與 VS Code 中斷點除錯。詳見 [模組開發指南](../developer-guide.md)（英文）。

<p align="center"><img src="../../.github/assets/screenshot-developer.png" alt="Developer 開發者首頁"></p>

## 社群模組

社群開發者編寫的模組與官方模組使用完全相同的公開契約。查看全部社群模組與作者，或提交你的模組：[docs/community-modules.md](../community-modules.md)。

## 使用指南

[簡體中文版](../user-guide.zh-CN.md)和[英文版](../user-guide.md)介紹安裝方式與各模組的用法。

## 快速開始

從 [Releases](https://github.com/talyxterminal/TalyxTerminal/releases) 下載安裝程式執行即可。也可以從原始碼執行：

```powershell
uv sync --python 3.13 --locked
npm --prefix web ci
npm --prefix desktop ci
npm --prefix desktop run build
.\desktop\node_modules\.bin\electron.cmd desktop
```

目前支援 Windows x64。完整的原始碼環境設定見 [docs/development.md](../development.md)（英文），第三方模組開發見 [docs/developer-guide.md](../developer-guide.md)（英文）。

## 資料從哪裡來

TalyxTerminal 在你的電腦上直接向資料來源取資料，不經過我們的伺服器。取過一次的資料存在本機，之後從本機讀取。

**加密貨幣**來自各交易所的官方 API 與歷史檔案。分鐘線、資金費率、未平倉量、多空比與主動買賣量都有完整歷史，指標可以直接讀取。各交易所能回溯多久不一樣，少數交易所在某些地區連不上。

**用股票資料做回測時，有幾件事要留意。**

- **美股。** Nasdaq 的免費名單只列出目前仍掛牌的股票。拿這份名單回測過去，會漏掉後來下市的公司。輸入付費的 Sharadar 金鑰，就能補上它有價格紀錄的下市美股。
- **中國 A 股。** Baostock 的免費資料包含下市股票，也能查到滬深 300、中證 500 和上證 50 每週有哪些成分股。回測採用股票當時的產業分類。TALYX 每季查一次，分類變動最多會晚一季才反映。
- **產業和放空。** 美股和港股回測仍沿用今天的產業分類。免費資料也查不到某天哪些股票借得到，所以回測放空時，預設想借的股票都借得到。

每個資料來源都有自己的使用條款，見 [docs/limits.md](../limits.md)（英文）。

## 路線圖

Trade（交易與實盤執行）· Community 模組市集

## 支持這個專案

如果 TalyxTerminal 對你有用，歡迎請作者喝杯咖啡。

<table>
  <tr>
    <td align="center"><img src="../../.github/assets/donate-alipay.png" width="220" alt="支付寶"><br>支付寶</td>
    <td align="center"><img src="../../.github/assets/donate-usdt-trc20.png" width="220" alt="USDT (TRC20)"><br>USDT · <b>僅限 TRC20</b><br><code>TJJGEou3agCdKMhvACfWc87ALykkTxtcRx</code></td>
  </tr>
</table>

USDT 只能走 TRC20（波場）網路。從其他網路轉入無法找回。

## 授權與致謝

TalyxTerminal 以 [Apache-2.0](../../LICENSE) 授權發布。它建立在許多開源專案之上，包括 TradingView Lightweight Charts、PyneCore、skfolio 與 LightGBM，詳見 [NOTICE](../../NOTICE)。

TalyxTerminal 不構成投資建議。

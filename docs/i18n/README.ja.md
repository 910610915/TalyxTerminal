<p align="center">
  <img src="../../.github/assets/logo.png" width="120" alt="TalyxTerminal ロゴ">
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
  <a href="README.zh-TW.md">繁體中文</a> ·
  <b>日本語</b> ·
  <a href="README.ko.md">한국어</a> ·
  <a href="README.es.md">Español</a> ·
  <a href="README.ru.md">Русский</a>
</p>

**自分のパソコンで動き、隅々までオープンな金融ターミナル。**

チャート、リサーチ、そして相場を見張ってくれる AI が、ひとつのワークスペースに揃っています。データは手元のマシンに、API キーはあなたの手に。無料でオープンソースです。

<p align="center"><img src="../../.github/assets/screenshot-chart-agent.png" alt="Chart と Agent を並べた画面"></p>

## 設計からオープン

TalyxTerminal はひとつの巨大なアプリケーションではありません。薄いプラットフォームと、いくつものモジュールでできています。

- **公式モジュールに特別扱いはありません。** モジュール同士は互いが公開しているものだけを通じて連携し、公式モジュールもサードパーティと同じ契約を使います。私たちが作れるものは、あなたにも作れます。
- **どこからでも拡張できます。** データソースをひとつ追加すれば、Chart も Quant も Agent もすぐに使えます。インジケーターを書けば、チャートもアラートもスクリーニングもそれを理解します。
- **人と AI は同じ操作を使います。** 画面でできることは AI にもでき、外部の AI ツールも MCP で接続して同じワークスペースで作業できます。
- **Community** はモジュールの居場所です。どんなモジュールがあり、何がインストール済みで、どこで開くのかがわかります。

<p align="center"><img src="../../.github/assets/screenshot-community.png" alt="Community"></p>

設計の詳細は [docs/architecture.md](../architecture.md)（英語）に、サードパーティのモジュールやデータソース開発は [モジュール開発ガイド](../developer-guide.md)（英語）にあります。

## 公式モジュール

**[Chart](../../modules/chart/README.md)：チャートと相場の監視。** インジケーターを Python で書ける、TradingView 風のチャート。
- 数十の組み込みインジケーター、平均足・練行足・カギ足・ポイント＆フィギュアを含む十数種のチャートタイプ、ワークスペースあたり最大 8 枚の連動チャート
- インジケーターは Python：Pine で表現できることはすべて書け、scikit-learn や PyTorch などのライブラリも使えるので、機械学習モデルをそのままチャートに描けます
- オーダーフローのフットプリントチャート、流動性ヒートマップ、板情報（DOM）、さらにチャート上の決算・経済指標・ニュースマーク；価格・インジケーター・描画ツールのアラート、バーリプレイ、インジケーター条件による銘柄スクリーニング

**[Quant](../../modules/quant/README.md)：クオンツリサーチとバックテスト。** アイデアから信頼できる戦略まで、統一された Python 3.13 環境で完結します。
- シグナル研究：1 行の数式、マルチファクター、表形式 ML モデル（LightGBM、XGBoost、CatBoost、scikit-learn）、カスタム Python に対応し、Rank IC・ICIR・分位リターン・ロングショート仮想ポートフォリオを検証
- 戦略バックテスト：手数料・印紙税・スプレッド・貸株料・資金調達コストを含むバー単位のシミュレーション。パラメータ探索、ウォークフォワード検証、ルックアヘッド検査、資産推移・ドローダウン・危機期間・スタイル要因・コスト・キャパシティの完全レポートを提供
- ポートフォリオ配分（14 種の組み込み手法またはカスタム Python）、対話型 Python ノートブック、下流の戦略から参照できるバージョン管理スナップショットライブラリ

<p align="center"><img src="../../.github/assets/screenshot-quant-results.png" alt="Quant の戦略結果"></p>

**[Agent](../../modules/agent/README.md)：ワークスペースを理解する AI。** 好きなモデルを接続でき、あなたと同じツールで作業します。
- データの取得、チャートの作成、インジケーターの作成、バックテストの実行を頼めて、変更はターンごとに元に戻せます
- Bot はそれぞれ役割、予算、スケジュールを持ちます。寄り付き前にブリーフを書き、アラートで目を覚まし、グループで協力することもできます
- 行動する前に、あなたが設定した権限に従って確認を求め、モデルごと・実行ごとのコストを記録します

<p align="center"><img src="../../.github/assets/screenshot-bot.png" alt="作業中の Bot"></p>

**[Market](../../modules/market/README.md)：ライブ市場ワークスペースとすべての市場データの土台。** 他のモジュールは Market にデータを求めます。データの出どころと保存方法は Market の仕事です。
- グローバル、米国株、中国 A 株、香港株、暗号資産のライブ概況とヒートマップ。騰落レシオ、セクターツリーマップ、決算、値上がり・値下がりランキング、ウォッチリストをひとまとめに表示
- カスタム数式が使える全市場スクリーナーと、経済指標・決算・ニュースを扱うイベントカレンダー
- すぐに使える無料データソースに加え、ローカル MetaTrader 5（FX・金・株価指数・CFD）にも対応。保存済みデータはオフラインでも利用でき、有料 API キーを追加すれば自動で切り替わります

<p align="center"><img src="../../.github/assets/screenshot-market.png" alt="Market 概況と S&P 500 ヒートマップ"></p>

**[Developer](../../modules/developer/README.md)：モジュールとインジケーターを書く場所。** コード、ドキュメント、サンプルが一か所に。Node.js 不要の Python ホットリロードと VS Code ブレークポイントデバッグに対応します。詳しくは [モジュール開発ガイド](../developer-guide.md)（英語）をご覧ください。

## コミュニティモジュール

コミュニティ製モジュールは公式モジュールと同じ公開契約で動作します。**Community › Installed › Install from file…** から `.zip` を選択してインストールできます：

- **[AssetFeed](https://github.com/assetfeed/talyx-market-data)** — Market 向けの暗号資産・米国株デイリー言及数およびセンチメントデータソース（`ASSETFEED:<SYMBOL>`）。ご自身の AssetFeed API キーが必要です。

> コミュニティモジュールは各作者によって独立して開発・保守されています。インストール前にサードパーティのコードとデータソースの利用規約をご確認ください。

## ユーザーガイド

インストール方法と各モジュールの使い方は、[英語版](../user-guide.md)または[簡体字中国語版](../user-guide.zh-CN.md)で確認できます。

## クイックスタート

[Releases](https://github.com/talyxterminal/TalyxTerminal/releases) からインストーラーをダウンロードして実行してください。ソースから動かすこともできます：

```powershell
uv sync --python 3.13 --locked
npm --prefix web ci
.\.venv\Scripts\python.exe -m host.desktop
```

現在は Windows x64 に対応しています。ソースからの完全なセットアップは [docs/development.md](../development.md)（英語）、サードパーティモジュール開発は [docs/developer-guide.md](../developer-guide.md)（英語）にあります。

## データの出どころ

TalyxTerminal はあなたのパソコンから直接データソースにアクセスします。私たちのサーバーを経由することはありません。一度取得したデータは手元に保存され、以後はそこから読み込みます。

**暗号資産**は各取引所の公式 API と履歴ファイルから取得します。分足、資金調達率、建玉、ロング／ショート比率、テイカー出来高は全履歴が揃い、インジケーターから直接読めます。遡れる期間は取引所ごとに異なり、一部の取引所は地域によっては接続できません。

**株式のバックテストで気をつけたいこと**

- **米国株。** Nasdaq の無料の銘柄一覧に載っているのは、現在上場している銘柄だけです。この一覧で過去の成績を調べると、その後上場廃止になった企業が抜けます。Sharadar の有料キーを登録すると、同社に株価の記録がある上場廃止銘柄を追加できます。
- **中国 A 株。** Baostock の無料データには上場廃止銘柄も含まれます。CSI 300、CSI 500、上証 50 の構成銘柄は週ごとに確認できます。バックテストでは当時の業種分類を使います。TALYX は四半期ごとに確認するため、業種の変更が反映されるまで最大で 1 四半期かかります。
- **業種と空売り。** 米国株と香港株では、過去の期間にも現在の業種分類を使います。無料データではその日にどの株を借りられたか分からないため、バックテストでは空売りする株を常に借りられるものとして計算します。

各データソースには独自の利用規約があります。[docs/limits.md](../limits.md)（英語）をご覧ください。

## ロードマップ

Trade（売買と実運用）· Community モジュールマーケットプレイス

## プロジェクトを支援する

TalyxTerminal が役に立ったら、作者にコーヒーを一杯ごちそうしていただけるとうれしいです。

<table>
  <tr>
    <td align="center"><img src="../../.github/assets/donate-alipay.png" width="220" alt="Alipay"><br>Alipay</td>
    <td align="center"><img src="../../.github/assets/donate-usdt-trc20.png" width="220" alt="USDT (TRC20)"><br>USDT · <b>TRC20 のみ</b><br><code>TJJGEou3agCdKMhvACfWc87ALykkTxtcRx</code></td>
  </tr>
</table>

USDT は TRC20（Tron）ネットワークでのみ送金してください。他のネットワークでの送金は取り戻せません。

## ライセンスと謝辞

TalyxTerminal は [Apache-2.0](../../LICENSE) ライセンスで公開されています。TradingView Lightweight Charts、PyneCore、skfolio、LightGBM をはじめ多くのオープンソースプロジェクトの上に成り立っています。詳しくは [NOTICE](../../NOTICE) をご覧ください。

TalyxTerminal は投資助言ではありません。

"""Market action inputs. Provider and stream protocols use the low-level types in models."""

from typing import Annotated, Literal, Self

from pydantic import Field, model_validator
from talyx_sdk.declare import Model
from talyx_sdk.i18n import t

from vocabulary.python.types import Symbol

from . import models as m

Symbols = Annotated[list[Symbol], Field(min_length=1, max_length=10000)]
# A date names a trading day; an instant must identify its time zone.
Moment = Annotated[
    str,
    Field(
        pattern=r"^\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,9})?)?(?:Z|[+-]\d{2}:\d{2}))?$"
    ),
]
Environment = Literal["production", "testnet", "demo"]
Adjustment = Literal["raw", "split", "split_dividend"]


class IntelligenceArchive(Model):
    symbols: Symbols
    cursor: Annotated[int, Field(ge=0)] = 0
    through: Annotated[int, Field(ge=0)] | None = None


class FundamentalsQuery(Model):
    symbol: Annotated[str, Field(pattern=r"^[0-9]{6}\.(SZ|SH|BJ)$")]
    asOf: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,9})?)?(Z|[+-]\d{2}:\d{2})$")] | None = None


class FundamentalViewQuery(FundamentalsQuery):
    periodEnd: Annotated[str, Field(pattern=r"^\d{4}-(03-31|06-30|09-30|12-31)$")] | None = None
    pitMode: Literal["strict", "statutory_lag"] | None = None
    fill: Literal["none", "await"] = "none"
    includeValuation: bool = False

    @model_validator(mode="after")
    def historical_is_offline(self) -> Self:
        if self.asOf and self.fill != "none":
            raise ValueError("Historical reads cannot request a refresh")
        return self


class IntelligenceQuery(Model):
    marketFunds: bool = False
    symbol: Annotated[str, Field(pattern=r"^[0-9]{6}\.(SZ|SH|BJ)$")] | None = None
    asOf: Moment | None = None


class IntelligencePageQuery(Model):
    symbol: Annotated[str, Field(pattern=r"^[0-9]{6}\.(SZ|SH|BJ)$")]
    kind: Literal["news", "filings", "daily", "intraday", "market_context"]
    asOf: Moment | None = None
    limit: Annotated[int, Field(ge=1, le=24)] = 8
    cursor: Annotated[str, Field(pattern=r"^[0-9]{1,5}-[a-f0-9]{32}$")] | None = None


class Page(Model):
    limit: Annotated[int, Field(gt=0, le=10000)] = 24
    cursor: str | None = None
    """nextCursor of the previous page."""


class ScanImport(Page):
    folder: m.Path
    spec: m.ImportSpec | None = None


class Search(Page):
    query: Annotated[str, Field(min_length=1, max_length=128)] | None = None
    venue: m.Venue | list[m.Venue] | None = None
    market: m.MarketCode | list[m.MarketCode] | None = None
    assetClass: m.AssetClass | list[m.AssetClass] | None = None
    marketType: str | None = None
    includeInactive: bool = False
    environment: Environment = "production"
    constraint: m.TradeSearchConstraint | None = None


class Get(Page):
    symbols: Annotated[list[Symbol], Field(min_length=1, max_length=500)] | None = None
    records: Annotated[list[m.Instrument], Field(min_length=1, max_length=500)] | None = None
    at: Moment | None = None
    environment: Environment = "production"
    include: list[Literal["codes"]] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_lookup(self) -> Self:
        if (self.symbols is None) == (self.records is None):
            raise ValueError(t("Supply either symbols or records"))
        if self.records and (
            "at" in self.model_fields_set or "environment" in self.model_fields_set
        ):
            raise ValueError(t("at and environment apply only to symbols"))
        return self


class Index(Model):
    symbol: Symbol
    """The index, e.g. ^GSPC (S&P 500)."""
    at: Moment | None = None
    """Only the members on this date; without it every member for its own time in the index within start..end."""


class ExactSeries(Model):
    instrumentId: str
    series: m.SeriesId

    @model_validator(mode="after")
    def same_instrument(self) -> Self:
        if self.instrumentId != self.series.instrumentId:
            raise ValueError(t("series.instrumentId must match instrumentId"))
        return self


class Targets(Model):
    symbols: Symbols | None = None
    """Market symbols (AAPL, 600519.SH, US:DASH, binance:BTC/USDT, okx:BTC/USDT:USDT) or instrumentIds."""
    index: Index | None = None

    @model_validator(mode="after")
    def one_target(self) -> Self:
        targets = ("symbols", "index", "series", "market")
        if (
            sum(getattr(self, key) is not None for key in targets if key in type(self).model_fields)
            != 1
        ):
            raise ValueError(
                "Supply exactly one target: "
                + ", ".join(k for k in targets if k in type(self).model_fields)
            )
        return self


class Window(Model):
    start: Moment | None = None
    """First day included: YYYY-MM-DD (exchange-local trading day for stocks, UTC for crypto) or a zoned ISO time."""
    end: Moment | None = None
    """Last day included; none means up to the latest."""


class ReadData(Targets, Window, Page):
    limit: Annotated[int, Field(gt=0, le=10000)] | None = None
    """Rows per symbol without start (default 24); with start, at most this many rows in the page."""
    data: str = "bars"
    """bars, derived_value (requires provider and key), or a crypto/microstructure series: funding_rate, open_interest,
    liquidations, long_short_account_ratio, top_trader_account_ratio, top_trader_position_ratio, taker_volume, option_metrics, quotes, trades."""
    provider: m.DerivedIdentifier | None = None
    """derived_value only: provider id supplying the custom numeric series (^[a-z][a-z0-9_-]{0,63}$)."""
    key: m.DerivedIdentifier | None = None
    """derived_value only: metric key within the provider (^[a-z][a-z0-9_-]{0,63}$)."""
    timeframe: m.Timeframe | None = None
    """1m, 5m, 1h, 4h, 1d, 1w, 1M ... (bars default 1d; optional for derived_value)."""
    adjustment: Adjustment | None = None
    """Stocks: split (default), split_dividend (total return) or raw (traded prices)."""
    anchor: Literal["earliest", "latest"] | None = None
    """Adjusted prices match actual prices at the latest bar (default) or the earliest."""
    priceBasis: Literal["last", "mark", "index", "premium"] | None = None
    """Derivatives: trade prices (last, default), mark, index or premium."""
    sessionScope: Literal["regular", "extended", "all", "continuous"] | None = None
    format: Literal["rows", "file"] = "rows"
    """file: the whole selection as one Parquet file (for Python)."""
    environment: Environment = "production"

    @model_validator(mode="after")
    def one_target(self) -> Self:
        if self.data == "derived_value":
            if not self.provider or not self.key:
                raise ValueError(t("derived_value requires provider and key"))
            if self.symbols is not None and self.index is not None:
                raise ValueError(t("Supply at most one target: symbols or index"))
            return self
        if self.provider is not None or self.key is not None:
            raise ValueError(t("provider and key apply only to derived_value"))
        return super().one_target()


class ReadDerivedCatalog(Page):
    limit: Annotated[int, Field(gt=0, le=500)] = 200
    instrumentId: Annotated[str | None, Field(min_length=1, max_length=256)] = None
    """Optional instrumentId to list matching instrument, matching asset, and all global derived_value metrics."""
    symbol: Symbol | None = None
    """Optional symbol (e.g. AAPL, binance:BTC/USDT:USDT) as an alternative to instrumentId."""
    provider: m.DerivedIdentifier | None = None
    """Optional filter to one provider id."""
    binding: Literal["instrument", "asset", "global"] | None = None
    """Optional filter by binding tier."""
    query: Annotated[str | None, Field(max_length=128)] = None
    """Optional case-insensitive filter across label, key, provider, sourceName, and description."""
    environment: Environment = "production"

    @model_validator(mode="after")
    def check_target(self) -> Self:
        if self.instrumentId is not None and self.symbol is not None:
            raise ValueError(t("Supply either instrumentId or symbol, not both"))
        return self


class Research(Targets, Window, Page):
    limit: Annotated[int, Field(gt=0, le=10000)] = 1000
    data: Literal[
        "actions",
        "factors",
        "members",
        "classification",
        "shares",
        "financials",
        "earnings_dates",
        "market_cap",
        "categories",
        "st",
        "dragon_tiger",
        "margin",
        "sectors",
        "breadth",
        "crypto_categories",
        "crypto_global",
    ]
    market: Literal["US", "CN", "HK", "TW", "crypto"] | None = None
    """Market scope for classification, sectors, breadth, crypto_categories, and crypto_global."""
    boardKind: Literal["industry", "concept"] | None = None
    """sectors only: CN industry or concept boards (default industry)."""
    sector: str | None = None
    """sectors only: return constituent stocks for this sector code or name."""
    at: Moment | None = None
    """The state on this date (members, classification, shares)."""
    asOf: Moment | None = None
    """Hide what was published after this time (point in time)."""
    scope: Literal["standard", "raw", "all"] = "standard"
    """financials only: standard (29 canonical metrics, default), raw (source-native concepts), or all. Auto-widens to all when metrics contains raw:* and scope is omitted."""
    metrics: list[str] | None = None
    """financials only: canonical metric names (e.g. revenue_ttm, roe_ttm) or raw source concepts (raw:sec:us-gaap:Revenues)."""
    periodKinds: list[Literal["TTM", "FQ", "FY", "MRQ", "YTD"]] | None = None
    """financials only: period types to keep (TTM, FQ, FY, MRQ, YTD)."""
    includeRevisions: bool = False
    """financials only: true returns all restatement revisions uncollapsed; false returns latest knownAt/revision per period."""
    includePrior: bool = False
    """shares and financials only: when true and start is set, also include the latest baseline row prior to start so day-1 carry-forward works without dropping start."""
    pitMode: Literal["strict", "statutory_lag"] | None = None
    """financials defaults to strict; shares omitted allows non-PIT fallback (e.g. HK / legacy market cap), while explicit strict or statutory_lag rejects non-PIT sources."""
    source: Annotated[str | None, Field(min_length=1, max_length=64)] = None
    """Optional explicit data source ID to read/fetch from."""
    format: Literal["rows", "file"] = "rows"
    """rows: paged JSON table (default); file: full selection as one Arrow Parquet file with coverage metadata in talyx.research.meta."""
    fill: Literal["none", "await"] = "await"
    """none: only what is stored locally; await: fetch missing data up to the 60-second guard (else fill_too_large)."""

    @model_validator(mode="before")
    @classmethod
    def _default_crypto_market(cls, raw):
        if isinstance(raw, dict) and not any(raw.get(k) is not None for k in ("symbols", "index", "market")):
            if raw.get("data") in ("crypto_categories", "crypto_global"):
                return {**raw, "market": "crypto"}
            if raw.get("data") == "sectors":
                return {**raw, "market": "CN"}
        return raw


class Quotes(Page):
    symbols: Annotated[list[Symbol], Field(min_length=1, max_length=100)]
    basis: Literal["last", "rolling_24h"] = "rolling_24h"
    """Crypto change basis; stocks always compare with the previous session close."""
    environment: Environment = "production"


class OptionChain(Page):
    symbol: Symbol
    expiry: Moment | None = None
    environment: Environment = "production"


class Coverage(Page):
    environment: Environment = "production"
    symbols: Symbols | None = None
    data: str | None = None
    timeframe: m.Timeframe | None = None
    group: Literal["dataset", "instrument"] = "dataset"
    market: str | None = None
    venue: str | None = None
    status: str | None = None
    query: str | None = None

    @model_validator(mode="after")
    def check_filters(self) -> Self:
        inventory_filters = {"group", "market", "venue", "query", "status"} & self.model_fields_set
        if self.symbols and inventory_filters:
            raise ValueError(
                t("{inventory_filters} filters the local inventory; omit symbols", inventory_filters=', '.join(sorted(inventory_filters)))
            )
        return self


class Terms(Window, Page):
    symbols: Symbols | None = None
    series: list[ExactSeries] | None = None
    allowMissingPrices: bool = False

    @model_validator(mode="after")
    def one_target(self) -> Self:
        if bool(self.symbols) == bool(self.series):
            raise ValueError(t("Supply either symbols or series"))
        return self


class Sessions(m.CalendarSessionsInput, Page):
    pass


class ReadSeries(Model):
    instrumentId: str
    series: m.SeriesId
    start: m.TimestampNs | None = None
    end: m.TimestampNs | None = None
    before: m.TimestampNs | None = None
    limit: Annotated[int, Field(ge=1, le=10000)] = 48
    fill: Literal["none", "await"] = "await"
    source: Annotated[str | None, Field(min_length=1, max_length=64)] = None
    """Optional explicit data source ID to use for this read."""
    environment: Environment = "production"


class Fetch(Targets, Window):
    series: Annotated[list[ExactSeries], Field(min_length=1, max_length=10000)] | None = None
    """For modules: exact Market series instead of symbols."""
    market: Annotated[str, Field(min_length=1, max_length=32)] | None = None
    """Whole market or venue code (e.g. CN, US, HK, binance) to fetch."""
    includeInactive: bool = False
    """With market: include delisted / inactive instruments."""
    data: Annotated[list[m.DataKindRef], Field(min_length=1, max_length=20)] | None = None
    """What to download: [{kind:"bars", timeframe:"1d"}, {kind:"funding_rate"}, {kind:"actions"} ...]."""
    billing: Literal["free", "paid"] = "free"
    """free: refuse usage-billed sources with payment_required; paid: authorize usage-billed requests."""
    maxCostUsd: Annotated[float | None, Field(ge=0.0)] = None
    """With billing='paid': hard USD ceiling (+10% tolerance); fails with cost_exceeded before billing if exceeded."""
    source: Annotated[str | None, Field(min_length=1, max_length=64)] = None
    """Optional explicit data source ID to use for this download."""
    pitMode: Literal["strict", "statutory_lag"] | None = None
    """Optional PIT routing mode for financials/shares downloads (strict vs statutory_lag)."""
    replaceSource: bool = False
    """When true with source (or a new preferred source), atomically replace stored series rows from that source."""
    environment: Environment = "production"


class EstimateFetch(Fetch):
    includeCost: bool = True
    """When false, performs a fast local routing check without querying upstream cost APIs."""


class LaunchSource(Model):
    source: Annotated[str, Field(min_length=1, max_length=64)]
    """Source id of a local program to start (e.g. mt5)."""
    terminalPath: Annotated[str | None, Field(min_length=1, max_length=1024)] = None
    """Optional discovered terminal executable path for sources that support multiple installations."""


class InstallMt5Bridge(Model):
    terminalPath: Annotated[str | None, Field(min_length=1, max_length=1024)] = None
    """Optional discovered MetaTrader 5 terminal path (.app bundle or terminal64.exe)."""


class ReadFootprint(Window):
    symbol: Symbol
    timeframe: m.Timeframe = "1m"
    mode: Literal["auto", "trades"] = "auto"
    """auto: real trades when available, falling back per-bar to lower-timeframe bars on >=5m; trades: real trades only."""
    priceStep: Annotated[float | None, Field(gt=0)] = None
    """Price bin width; omitted chooses a default step from traded prices."""
    imbalanceRatio: Annotated[float, Field(gt=1.0, le=100.0)] = 3.0
    minImbalanceRun: Annotated[int, Field(ge=1, le=20)] = 3
    limit: Annotated[int | None, Field(gt=0, le=5000)] = None
    """Maximum bars to return (defaults to fitting the 20,000-char AI budget)."""
    cursor: str | None = None
    """nextCursor of the previous page."""
    environment: Environment = "production"


class Export(Targets, Window):
    series: Annotated[list[ExactSeries], Field(min_length=1, max_length=10000)] | None = None
    """For modules: exact Market series instead of symbols."""
    data: str | None = None
    """bars, derived_value (with provider and key), a crypto series or a research kind (actions, members, ...)."""
    provider: m.DerivedIdentifier | None = None
    """derived_value only: provider id."""
    key: m.DerivedIdentifier | None = None
    """derived_value only: metric key."""
    timeframe: m.Timeframe | None = None
    adjustment: Adjustment | None = None
    fill: Literal["none", "missing"] = "missing"
    """missing: download what is missing first; none: only what is stored."""
    environment: Environment = "production"
    allowEmpty: bool = False
    format: Literal["parquet", "csv"] = "parquet"
    destination: m.Destination | None = None

    @model_validator(mode="after")
    def one_target(self) -> Self:
        if self.data == "derived_value":
            if not self.provider or not self.key:
                raise ValueError(t("derived_value requires provider and key"))
            count = sum(getattr(self, k) is not None for k in ("symbols", "index", "series"))
            if count > 1:
                raise ValueError(t("Supply at most one target: symbols, index, or series"))
            return self
        if self.provider is not None or self.key is not None:
            raise ValueError(t("provider and key apply only to derived_value"))
        return super().one_target()


class DeleteData(Model):
    op: Literal["delete"]
    environment: Environment = "production"
    """Environment of stored source series to delete."""
    symbols: Annotated[list[str] | None, Field(max_length=5000)] = None
    market: Annotated[str | None, Field(min_length=1, max_length=64)] = None
    """Delete stored dataset(s) matching this market (e.g. US, CN, HK, TW, FX, crypto, mt5, mt5:<server>) and kinds."""
    venue: Annotated[str | None, Field(min_length=1, max_length=64)] = None
    """Delete stored dataset(s) matching this exchange/venue id (e.g. binance, okx) and kinds."""
    kinds: Annotated[list[m.DataKindRef] | None, Field(max_length=20)] = None
    importId: str | None = None
    sourceId: str | None = None
    """Delete everything stored from this source (e.g. after unsubscribing)."""


class WriteData(Model):
    operation: m.Operation | m.ImportFolder | DeleteData


class ListDownloads(Page):
    op: Literal["list"]


class ChangeDownload(Model):
    op: Literal["cancel", "resume", "resume_paid", "inspect_resume"]
    jobId: str
    maxCostUsd: Annotated[float | None, Field(ge=0.0)] = None
    """With op='resume_paid': review/confirm USD ceiling (+10% tolerance) before resuming a paid job."""


class Downloads(Model):
    operation: ListDownloads | ChangeDownload


# ── watchlists & saved screens ──────────────────────────────────────────────


class ReadWatchlist(Model):
    view: Literal["list", "one"] = "list"
    watchlistId: Annotated[str | None, Field(min_length=1)] = None
    includeQuotes: bool = True
    cursor: str | None = None
    limit: Annotated[int | None, Field(ge=1, le=500)] = None


class WatchlistMemberInput(Model):
    instrument: m.Instrument | None = None
    symbol: Annotated[str | None, Field(min_length=1)] = None


class WatchlistSectionInput(Model):
    id: Annotated[str | None, Field(min_length=1)] = None
    name: Annotated[str | None, Field(max_length=120)] = None
    symbols: list[Symbol] | None = None
    instruments: list[m.Instrument] | None = None
    members: list[WatchlistMemberInput] | None = None


class WatchlistAddItem(Model):
    symbol: Annotated[str | None, Field(min_length=1)] = None
    instrument: m.Instrument | None = None
    section: Annotated[str | None, Field(max_length=120)] = None


class WatchlistCreate(Model):
    op: Literal["create"]
    name: Annotated[str, Field(min_length=1, max_length=120)]
    sections: list[WatchlistSectionInput] | None = None


class WatchlistUpdate(Model):
    op: Literal["update"]
    watchlistId: Annotated[str, Field(min_length=1)]
    revision: int
    name: Annotated[str | None, Field(min_length=1, max_length=120)] = None
    sections: list[WatchlistSectionInput] | None = None
    add: list[WatchlistAddItem] | None = None
    remove: list[Annotated[str, Field(min_length=1)]] | None = None


class WatchlistDelete(Model):
    op: Literal["delete"]
    watchlistId: Annotated[str, Field(min_length=1)]


class WatchlistMigrateWorkspace(Model):
    workspaceId: Annotated[str, Field(min_length=1)]
    name: Annotated[str | None, Field(max_length=120)] = None
    seeded: bool = False
    watchlists: list[m.WatchlistRecord] = Field(default_factory=list)


class WatchlistMigrate(Model):
    op: Literal["migrate"]
    workspaces: list[WatchlistMigrateWorkspace] = Field(default_factory=list)
    done: bool = False


class WriteWatchlist(Model):
    operation: WatchlistCreate | WatchlistUpdate | WatchlistDelete | WatchlistMigrate


class ReadScreen(Model):
    view: Literal["list", "one"] = "list"
    screenId: Annotated[str | None, Field(min_length=1)] = None
    cursor: str | None = None
    limit: Annotated[int | None, Field(ge=1, le=200)] = None


class ScreenScopeInput(Model):
    kind: Literal["market", "watchlist", "instruments"] | None = None
    market: str | None = None
    universe: str | None = None
    pool: str | None = None
    venue: str | None = None
    marketType: str | None = None
    includeInactive: bool = False
    watchlistId: Annotated[str | None, Field(min_length=1)] = None
    symbols: list[Symbol] | None = None
    instruments: list[m.Instrument] | None = None


class RunScreen(Page):
    """Run a screen using conditions, formula, or an isolated Python script.

    Supported fields across conditions, formula, columns, and sortBy:
    - Price & liquidity: open, high, low, close, volume, turnover, pct, turn_pct, vol_ratio.
    - Order flow (when bar series include trade-side volume): buyVolume, sellVolume, delta (and buy_volume/sell_volume aliases).
    - Valuation & financials: 37 canonical equity metrics (market_cap, pe_ttm, pb_mrq, ps_ttm, pcf_ttm, ev_ebitda, fcf_yield, dividend_yield, revenue_ttm, revenue_q, gross_profit_ttm, operating_income_ttm, ebitda_ttm, net_income_ttm, net_income_q, eps_ttm, ocf_ttm, fcf_ttm, rd_expense_ttm, dividends_paid_ttm, revenue_yoy, net_income_yoy, eps_yoy, total_assets_mrq, total_liabilities_mrq, book_value_mrq, cash_mrq, net_debt_mrq, roe_ttm, roa_ttm, gross_margin_ttm, net_margin_ttm, operating_margin_ttm, rd_to_revenue_ttm, debt_to_assets, debt_to_equity, current_ratio), live-quote-only pe/pb/dy, and CN margin (financing_balance, financing_net_buy).
    - Crypto derivatives & supply: funding_8h, funding_annual, oi (open_interest), market_cap, fdv, circulating_supply, total_supply.
    """
    limit: Annotated[int, Field(gt=0, le=1000)] = 100
    mode: Literal["conditions", "formula", "script"] = "formula"
    """conditions / formula run with read-only effects; script executes user Python in an isolated worker (read + code)."""
    screenId: Annotated[str | None, Field(min_length=1)] = None
    presetId: Annotated[str | None, Field(min_length=1)] = None
    scope: ScreenScopeInput | None = None
    timeframe: m.Timeframe = "1d"
    conditions: list[dict] | None = None
    """Structured filter predicates on supported fields (price/volume, order flow: buyVolume/sellVolume/delta, 37 canonical equity metrics, CN margin, crypto: market_cap/funding_8h/oi/fdv)."""
    formula: str | None = None
    """Vectorized expression supporting technical indicators (sma, ema, rsi, macd, atr, bbands, etc.) and fields: open, high, low, close, volume, turnover, pct, buyVolume, sellVolume, delta, market_cap, pe_ttm, pb_mrq, roe_ttm, revenue_ttm, fdv, financing_net_buy, funding_8h, oi."""
    script: Annotated[str | None, Field(min_length=1, max_length=500_000)] = None
    """Python script (mode='script'). Minimal signature: SCREEN = {"lookback_days": 60, "fields": ["close", "buyVolume", "sellVolume", "delta"], "adjusted": True}; def screen(m): return [s for s in m.instruments if len(s.close) and s.close[-1] > 10]"""
    asOf: Moment | None = None
    pitMode: Literal["strict", "statutory_lag"] | None = None
    """Optional financial PIT mode: historical asOf screens default to strict; live screens default to statutory_lag (fullest source)."""
    fill: Literal["none", "check", "auto"] = "none"
    format: Literal["rows", "file"] = "rows"
    columns: list[str] | None = None
    """Optional output columns (e.g. close, pct, volume, turnover, buyVolume, sellVolume, delta, market_cap, fdv, funding_8h, oi, financing_net_buy)."""
    sortBy: str | None = None
    """Field name to sort results by (e.g. pct, turnover, market_cap, fdv, funding_8h, oi, financing_net_buy, delta)."""
    sortDir: Literal["asc", "desc"] = "desc"
    groupBy: str | None = None
    timeoutSeconds: Annotated[float | None, Field(gt=0.1, le=120.0)] = None


class ReadEvents(Window, Page):
    limit: Annotated[int, Field(gt=0, le=500)] = 100
    symbol: Symbol | None = None
    instrumentId: Annotated[str | None, Field(min_length=1)] = None
    watchlistId: Annotated[str | None, Field(min_length=1)] = None
    kinds: list[Literal["actions", "earnings", "filings", "news", "macro", "central_bank"]] | None = None
    minImportance: Annotated[int, Field(ge=1, le=3)] = 1
    intradayMacroOnly: bool = False


class ReadEventBody(Model):
    eventId: Annotated[str, Field(min_length=1)]


class ScreenSave(Model):
    op: Literal["save"]
    screenId: Annotated[str | None, Field(min_length=1)] = None
    revision: int | None = None
    name: Annotated[str, Field(min_length=1, max_length=120)]
    mode: Literal["conditions", "formula", "draft"] = "formula"
    scope: ScreenScopeInput
    timeframe: m.Timeframe = "1d"
    conditions: list[dict] | None = None
    formula: str | None = None
    sortBy: Annotated[str | None, Field(min_length=1, max_length=64)] = None
    sortDir: Literal["asc", "desc"] | None = None
    groupBy: Annotated[str | None, Field(min_length=1, max_length=64)] = None
    columns: Annotated[list[Annotated[str, Field(min_length=1, max_length=64)]] | None, Field(max_length=50)] = None
    draftNote: str | None = None
    legacyConditions: list[str] | None = None


class ScreenSaveScript(Model):
    op: Literal["save_script"]
    screenId: Annotated[str | None, Field(min_length=1)] = None
    revision: int | None = None
    name: Annotated[str, Field(min_length=1, max_length=120)]
    scope: ScreenScopeInput
    timeframe: m.Timeframe = "1d"
    script: Annotated[str, Field(min_length=1, max_length=500_000)]
    sortBy: Annotated[str | None, Field(min_length=1, max_length=64)] = None
    sortDir: Literal["asc", "desc"] | None = None
    groupBy: Annotated[str | None, Field(min_length=1, max_length=64)] = None
    columns: Annotated[list[Annotated[str, Field(min_length=1, max_length=64)]] | None, Field(max_length=50)] = None


class ScreenMigrateRecord(Model):
    id: Annotated[str, Field(min_length=1)]
    name: Annotated[str, Field(min_length=1, max_length=120)]
    revision: Annotated[int, Field(ge=1)] = 1
    mode: Literal["conditions", "formula", "script", "draft"] = "formula"
    scope: dict
    timeframe: m.Timeframe = "1d"
    conditions: list[dict] | None = None
    formula: str | None = None
    script: str | None = None
    sortBy: Annotated[str | None, Field(min_length=1, max_length=64)] = None
    sortDir: Literal["asc", "desc"] | None = None
    groupBy: Annotated[str | None, Field(min_length=1, max_length=64)] = None
    columns: Annotated[list[Annotated[str, Field(min_length=1, max_length=64)]] | None, Field(max_length=50)] = None
    draftNote: str | None = None
    legacyConditions: list[str] | None = None
    updatedAt: int | None = None


class ScreenMigrateWorkspace(Model):
    workspaceId: Annotated[str, Field(min_length=1)]
    screens: list[ScreenMigrateRecord] = Field(default_factory=list)


class ScreenMigrate(Model):
    op: Literal["migrate"]
    workspaces: list[ScreenMigrateWorkspace] = Field(default_factory=list)


class ScreenDelete(Model):
    op: Literal["delete"]
    screenId: Annotated[str, Field(min_length=1)]


class ReadCryptoDerivativesAggregate(Model):
    coins: Annotated[list[Annotated[str, Field(min_length=1, max_length=32)]] | None, Field(max_length=100)] = None
    marginScope: Literal["all_perp", "linear_only", "inverse_only"] = "all_perp"
    sortBy: Literal["oi", "funding", "funding_spread", "liq_24h", "oi_turnover", "oi_change_24h"] = "oi"
    includeVenues: bool = False
    limit: Annotated[int, Field(ge=1, le=50)] = 50
    cursor: str | None = None


class ReadCryptoAggregateSeries(Model):
    coin: Annotated[str | None, Field(min_length=1, max_length=32)] = None
    instrumentId: Annotated[str | None, Field(min_length=1, max_length=128)] = None
    metric: Literal["open_interest", "liquidations", "funding_rate"]
    timeframe: m.Timeframe
    start: m.TimestampNs | None = None
    end: m.TimestampNs | None = None
    marginScope: Literal["all_perp", "linear_only", "inverse_only"] = "all_perp"
    fill: Literal["await", "none"] = "await"
    limit: Annotated[int | None, Field(ge=1, le=5000)] = None

    @model_validator(mode="after")
    def _require_coin_or_instrument(self) -> Self:
        if not self.coin and not self.instrumentId:
            raise ValueError(t("Specify coin or instrumentId"))
        return self


class CommunityImportInput(Model):
    itemId: Annotated[str, Field(min_length=1, max_length=64)]
    category: Annotated[str, Field(min_length=1, max_length=64)]
    title: Annotated[str, Field(min_length=1, max_length=200)]
    payload: dict = Field(default_factory=dict)
    files: dict[str, str] = Field(default_factory=dict)
    extraPackages: list[str] = Field(default_factory=list)
    conflictResolution: Literal["ask", "overwrite", "copy"] = "ask"
    openInWorkspace: bool = False


class WriteScreen(Model):
    operation: ScreenSave | ScreenSaveScript | ScreenMigrate | ScreenDelete

class MonitorQuery(Model):
    symbol: Annotated[str, Field(pattern=r"^[0-9]{6}\.(SZ|SH|BJ)$")]
    minutes: bool = False

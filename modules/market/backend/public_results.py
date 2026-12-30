"""Public Market results shared by callers."""

from typing import Any, Literal

from pydantic import Field
from talyx_sdk.declare import Model

from vocabulary.python.types import TableFile, TablePage

from . import models as m


class FundamentalStatement(Model):
    periodEnd: str
    periodLabel: str
    periodScope: Literal["cumulative"]
    reportedDate: str
    updatedDate: str | None
    availableAt: int
    source: str
    currency: Literal["CNY"]
    revenue: float | None
    revenueYoY: float | None
    netIncome: float | None
    netIncomeYoY: float | None
    coreIncome: float | None
    coreIncomeYoY: float | None
    comparisonPeriod: str | None
    priorRevenue: float | None
    priorNetIncome: float | None
    priorCoreIncome: float | None
    vendorRevenueYoY: float | None
    vendorNetIncomeYoY: float | None
    vendorCoreIncomeYoY: float | None
    operatingCashFlow: float | None
    assets: float | None
    liabilities: float | None
    equity: float | None
    debtRatio: float | None
    currentRatio: float | None
    grossMargin: float | None
    roe: float | None
    eps: float | None
    bookValuePerShare: float | None
    operatingCashFlowPerShare: float | None


class FundamentalsResult(Model):
    symbol: str
    asOf: str | None
    checkedAt: int | None
    status: Literal["ok", "partial", "stale", "missing", "historical"]
    issues: list[str]
    rows: list[FundamentalStatement]


class ViewMetric(Model):
    metric: str
    periodEnd: str
    periodKind: str
    value: str
    knownAt: str
    currency: str | None
    unit: str
    revision: int
    scope: Literal["standard", "extension"]


class FieldComparison(Model):
    metric: str
    extension: str
    delta: str
    result: Literal["equal", "native_precision", "within_tolerance", "conflict"]
    tolerance: str
    match: bool


class ViewValuation(Model):
    close: float
    closeTime: str
    asOf: str
    values: dict[str, float | None]


class FundamentalView(Model):
    symbol: str
    asOfNs: str
    pitMode: Literal["strict", "statutory_lag"]
    periodEnd: str | None
    recentPeriods: list[str]
    standardSource: str | None
    filingDateMode: str | None
    summaryStatus: str
    summarySource: str | None
    reportedDate: str | None
    updatedDate: str | None
    firstSeenMs: int | None
    standard: list[ViewMetric]
    extensions: list[ViewMetric]
    checks: list[FieldComparison]
    valuation: ViewValuation | None
    issues: list[str]


class FundamentalVersion(Model):
    symbol: str
    kind: Literal["fundamentals"]
    key: str
    availableAt: int
    row: FundamentalStatement


class FundamentalsArchivePage(Model):
    through: int
    nextCursor: int | None
    rows: list[FundamentalVersion]


class IncreaseDetail(Model):
    holder: str
    shares: float
    averagePrice: float | None = None
    amountBasis: Literal["reported", "average"] | None = None
    latestPrice: float | None = None
    quoteAt: int | None = None
    noticeDate: str | None = None
    relationship: str | None = None


class IntelligenceRow(Model):
    boardCode: str | None = None
    increase: IncreaseDetail | None = None
    provider: str | None = None
    title: str
    symbol: str | None = None
    detail: str | None = None
    url: str | None = None
    at: int | None = None
    availableAt: int | None = None
    amount: float | None = None
    five: float | None = None
    score: float | None = None
    percent: float | None = None
    up: float | None = None
    down: float | None = None


class IntelligencePageRow(Model):
    title: str
    at: int
    availableAt: int | None
    provider: str | None
    amount: float | None
    url: str | None


class IntelligencePageResult(Model):
    symbol: str
    kind: str
    asOf: str | None
    asAt: int | None
    source: str
    note: str | None
    rows: list[IntelligencePageRow]
    total: int
    nextCursor: str | None


class IntelligenceVersion(Model):
    symbol: str
    kind: str
    key: str
    availableAt: int
    row: IntelligenceRow


class IntelligenceArchivePage(Model):
    through: int
    nextCursor: int | None
    rows: list[IntelligenceVersion]


class IntelligenceSection(Model):
    kind: str
    source: str
    asAt: int | None
    note: str | None
    rows: list[IntelligenceRow]


class IntelligenceResult(Model):
    symbol: str | None
    asOf: str | None
    sections: list[IntelligenceSection]


class SearchResult(m.SearchResult):
    symbol: str
    instrumentId: str
    capabilities: list[str] | None = None
    hasLocalData: bool | None = None


class Search(Model):
    results: list[SearchResult]
    venues: list[m.CatalogState]
    nextCursor: str | None


class CodePeriod(Model):
    code: str
    name: str | None
    start: str | None
    end: str | None


class Match(Model):
    status: Literal["found", "redirect", "ambiguous", "not_found"]
    symbol: str
    instrument: m.Instrument | None = None
    previousId: str | None = None
    candidates: list[m.Instrument] | None = None
    codes: list[CodePeriod] | None = None
    externalIds: dict[str, str] | None = None
    conflicts: list[m.Conflict] | None = None


class Matches(Model):
    items: list[Match]
    nextCursor: str | None


class MarketTable(TablePage):
    meta: list[dict[str, Any]]


class InstrumentCoverageSummary(Model):
    """Structured per-instrument capability summary computed once by Market from real source coverage and local data."""

    supportsSubMinute: bool
    supportsQuotesHistory: bool
    supportsTradesHistory: bool
    supportsFootprint: bool
    barTimeframes: list[str]
    subMinuteTimeframes: list[str]


class CoverageResult(MarketTable):
    capabilities: dict[str, InstrumentCoverageSummary] | None = None


class SeriesMeta(Model):
    instrumentId: str
    symbol: str
    name: str | None
    source: str | None
    timeframe: str | None
    adjustment: str
    anchor: str | None
    priceBasis: str
    sessionScope: str
    timezone: str
    units: dict[str, str | None]
    first: str | None
    last: str | None
    gaps: list[dict[str, Any]]
    sourceReason: str | None = None


class MissingListing(Model):
    symbol: str
    reason: str


class DataPage(MarketTable):
    missing: list[MissingListing]
    meta: list[SeriesMeta]


class MarketFile(TableFile):
    """Per-symbol metadata is carried in the Parquet schema."""

    missing: list[MissingListing]


class TradingSession(m.StockSession):
    openAt: str
    closeAt: str


class StockExecutionMaterial(m.StockExecutionMaterial):
    sessions: list[TradingSession]
    acquiredAt: str | None = None


class InstrumentTerms(m.Item):
    symbol: str
    stock: StockExecutionMaterial | None = None


class Terms(Model):
    items: list[InstrumentTerms]
    asOf: str
    nextCursor: str | None


class Quote(Model):
    price: m.Decimal | None
    last: m.Decimal | None
    bid: m.Decimal | None
    ask: m.Decimal | None
    mark: m.Decimal | None
    index: m.Decimal | None
    change: m.Decimal | None
    changePct: m.Decimal | None = Field(json_schema_extra={"x-unit": "percent"})
    changeBasis: Literal["previous_session_close", "rolling_24h"] | None
    asOf: str | None
    fieldAsOf: dict[str, str | None]
    delayed: bool


class QuoteItem(Model):
    symbol: str
    instrumentId: str
    quote: Quote | None
    problem: dict[str, Any] | None


class Quotes(Model):
    receivedAt: str
    items: list[QuoteItem]
    nextCursor: str | None


class OptionRow(m.OptionRow):
    symbol: str
    instrumentId: str
    asOf: dict[str, str | None]


class OptionChain(Model):
    rows: list[OptionRow]
    expiries: list[str]
    underlyingPrice: str | None
    nextCursor: str | None
    environment: str
    asOf: str


class Research(MarketTable):
    data: str
    unmapped: int
    note: str | None


class ResearchFile(TableFile):
    """Full research selection as one Parquet file; per-instrument coverage metadata is stored in
    Parquet schema KV metadata under ``talyx.research.meta``."""

    data: str
    unmapped: int
    note: str | None = None


class SessionBreak(Model):
    start: str
    end: str


class TradingDay(Model):
    date: str
    open: str
    close: str
    breaks: list[SessionBreak]
    short: bool


class Sessions(m.CalendarSessionsOutput):
    sessions: list[TradingDay]
    nextCursor: str | None


class FetchEstimate(Model):
    estimatedBytes: int
    estimatedDownloadBytes: int | None = None
    freeBytes: int
    folder: str
    items: int
    unmappedMembers: int
    failures: list[m.Failure]
    estimatedSeconds: float | None = None
    estimatedCostUsd: float | None = None
    paidRequired: bool = False
    paidSources: list[str] | None = None
    conflicts: list[dict[str, Any]] | None = None
    remedy: m.Remedy | None = None


class LaunchSourceResult(Model):
    source: str
    launched: bool
    alreadyRunning: bool
    pid: int | None = None
    message: str


class InstallMt5BridgeResult(Model):
    installedPath: str
    protocolVersion: int
    alreadyUpToDate: bool


class FootprintLevel(Model):
    price: float
    buyVolume: float
    sellVolume: float
    totalVolume: float
    delta: float
    buyImbalance: bool
    sellImbalance: bool


class FootprintImbalanceRun(Model):
    fromPrice: float
    toPrice: float
    count: int


class FootprintBar(Model):
    time: str
    closeTime: str
    open: float
    high: float
    low: float
    close: float
    volume: float
    buyVolume: float
    sellVolume: float
    delta: float
    poc: float
    sideKind: Literal["exchange", "inferred"]
    buyImbalanceRuns: list[FootprintImbalanceRun]
    sellImbalanceRuns: list[FootprintImbalanceRun]
    levels: list[FootprintLevel]


class FootprintResult(Model):
    symbol: str
    instrumentId: str
    timeframe: str
    priceStep: float | None
    sideKind: Literal["exchange", "inferred"]
    bars: list[FootprintBar]
    total: int | None = None
    nextCursor: str | None = None


class DownloadState(Model):
    state: str


class Download(DownloadState):
    jobId: str
    createdAt: str
    request: dict[str, Any]
    done: int
    total: int
    rows: int
    bytes: int
    failed: int
    waitingFor: str | None
    waitingUntil: str | None
    interruption: str | None


class Downloads(Model):
    jobs: list[Download]
    nextCursor: str | None


class DownloadResumeInspection(Model):
    """Real remaining workload and live upstream cost estimate for resuming an interrupted download job."""

    jobId: str
    state: str
    billing: Literal["free", "paid"]
    done: int
    total: int
    remainingSeries: int
    remainingBytes: int
    remainingDownloadBytes: int | None = None
    freeBytes: int
    estimatedSeconds: float | None = None
    estimatedCostUsd: float | None = None
    paidSources: list[str]
    interruption: str | None = None
    maxCostUsd: float | None = None


# ── watchlists & saved screens ──────────────────────────────────────────────


class WatchlistSectionSummary(Model):
    id: str
    name: str
    members: int


class WatchlistSummary(Model):
    id: str
    name: str
    revision: int
    sections: list[WatchlistSectionSummary]
    memberCount: int


class WatchlistMemberQuote(Model):
    price: m.Decimal | None = None
    change: m.Decimal | None = None
    changePercent: m.Decimal | None = None
    changeBasis: str | None = None
    delayed: bool = False
    asOf: str | None = None


class WatchlistMemberRow(Model):
    symbol: str
    instrumentId: str
    section: str
    sectionId: str
    name: str | None = None
    instrument: m.Instrument
    quote: WatchlistMemberQuote | None = None


class WatchlistList(Model):
    view: Literal["list"]
    watchlists: list[WatchlistSummary]
    nextCursor: str | None = None


class WatchlistDetail(Model):
    view: Literal["one"]
    watchlist: WatchlistSummary
    members: list[WatchlistMemberRow]
    nextCursor: str | None = None


class WriteWatchlist(Model):
    watchlist: WatchlistSummary | None = None
    migrated: int | None = None
    skipped: int | None = None


class SavedScreenSummary(Model):
    id: str
    name: str
    revision: int
    mode: Literal["conditions", "formula", "script", "draft"]
    scope: dict[str, Any]
    timeframe: str
    formula: str | None = None
    sortBy: str | None = None
    sortDir: Literal["asc", "desc"] | None = None
    groupBy: str | None = None
    columns: list[str] | None = None
    scriptPath: str | None = None
    scriptMeta: dict[str, Any] | None = None
    draftNote: str | None = None
    migrationNote: str | None = None
    updatedAt: int | None = None


class CommunityPanelTarget(Model):
    module: str
    panelType: str
    objectId: str


class CommunityConflictInfo(Model):
    existingName: str
    hasUnsavedEdits: bool = False
    message: str


class CommunityNoticeInfo(Model):
    message: str
    actionLabel: str | None = None
    actionTarget: CommunityPanelTarget | None = None


class CommunityImportResult(Model):
    status: Literal["imported", "conflict"]
    conflict: CommunityConflictInfo | None = None
    importedName: str | None = None
    openTarget: CommunityPanelTarget | None = None
    missingPackages: list[str] = Field(default_factory=list)
    notice: CommunityNoticeInfo | None = None


class SavedScreenRecord(SavedScreenSummary):
    conditions: list[dict[str, Any]] | None = None
    script: str | None = None
    legacyConditions: list[str] | None = None


class ScreenList(Model):
    view: Literal["list"]
    screens: list[SavedScreenSummary]
    nextCursor: str | None = None


class ScreenDetail(Model):
    view: Literal["one"]
    screen: SavedScreenRecord


class WriteScreen(Model):
    screen: SavedScreenRecord | None = None
    migrated: int | None = None
    skipped: int | None = None


class ScreenMissingHistory(Model):
    needed: int
    have: int
    total: int
    lookbackDays: int
    estimatedBytes: int
    estimatedSeconds: float
    start: str
    end: str
    symbols: list[str]


class ScreenResult(TablePage):
    scanned: int
    elapsedMs: float
    conditionCounts: list[int] = Field(default_factory=list)
    groupBy: str | None = None
    missingHistory: ScreenMissingHistory | None = None
    warnings: list[str] | None = None


class ScreenFileResult(TableFile):
    scanned: int
    elapsedMs: float
    conditionCounts: list[int] = Field(default_factory=list)
    missingHistory: ScreenMissingHistory | None = None
    warnings: list[str] | None = None


class EventItem(Model):
    id: str
    kind: Literal["action", "earnings", "filing", "news", "macro", "central_bank"]
    mark: Literal["D", "S", "E", "F", "N", "M"]
    provider: str
    title: str
    summary: str
    time: str
    publishedAt: str | None = None
    importance: int
    instrumentId: str | None = None
    symbol: str | None = None
    coin: str | None = None
    url: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class EventsPage(Model):
    events: list[EventItem]
    total: int
    nextCursor: str | None = None


class EventBody(Model):
    eventId: str
    title: str
    url: str | None = None
    contentType: str
    body: str
    truncated: bool
    cached: bool

class WatchWindow(Model):
    start: str
    end: str
    prices: list[float]
    percent: float
    shares: int
    referenceDays: list[str]
    referenceShares: list[int]


class MonitorSnapshot(Model):
    symbol: str
    name: str | None
    tracked: bool
    asOf: int | None
    price: float | None
    prevClose: float | None
    source: str
    alertTimes: list[int]
    window: WatchWindow | None
    gaps: list[str]


class DerivedCatalogItem(Model):
    id: str
    provider: str
    sourceId: str
    sourceName: str
    key: str
    label: str
    unit: str | None = None
    description: str | None = None
    binding: Literal["instrument", "asset", "global"]
    defaultStyle: Literal["line", "histogram", "area"]
    periods: list[str]
    defaultTimeframe: str | None = None
    live: Literal["none", "realtime", "delayed"]
    assetClasses: list[str] | None = None
    assets: list[str] | None = None
    assetCode: str | None = None
    instrumentId: str | None = None
    storageInstrumentId: str | None = None
    series: m.SeriesId | None = None
    hasLocalData: bool = False


class DerivedCatalog(Model):
    instrumentId: str | None = None
    items: list[DerivedCatalogItem]
    total: int
    nextCursor: str | None = None


class CryptoAggregateVenueBreakdown(Model):
    venueId: str
    venueName: str
    instrumentId: str | None = None
    symbol: str | None = None
    oiUsd: float | None = None
    oiShare: float | None = None
    funding8h: float | None = None
    basisPct: float | None = None
    lsRatio: float | None = None
    liq24hUsd: float | None = None


class CryptoAggregateCoinRow(Model):
    coin: str
    refPrice: float
    change24hPct: float | None = None
    oiUsd: float
    oiCoin: float
    oiChange24hPct: float | None = None
    turnover24hUsd: float
    marketCapUsd: float | None = None
    oiToTurnover: float | None = None
    oiToMarketCap: float | None = None
    funding8h: float | None = None
    fundingAnnual: float | None = None
    fundingSpread8h: float | None = None
    liqLong24hUsd: float | None = None
    liqShort24hUsd: float | None = None
    liqTotal24hUsd: float | None = None
    liqCoveredVenues: list[str] = Field(default_factory=list)
    defaultInstrumentId: str | None = None
    venues: list[CryptoAggregateVenueBreakdown] | None = None


class CryptoAggregateCollision(Model):
    coin: str
    venueId: str
    unitPrice: float
    refPrice: float | None = None
    reason: Literal["ticker_collision", "ticker_collision_no_reference"]


class CryptoDerivativesAggregateOutput(Model):
    asOf: m.TimestampNs
    marginScope: Literal["all_perp", "linear_only", "inverse_only"]
    oiCoverage: dict[str, Literal["full", "top_n"]]
    nextCursor: str | None = None
    rows: list[CryptoAggregateCoinRow]
    collisions: list[CryptoAggregateCollision]


class CryptoAggregateSeriesOutput(m.CryptoAggregateSeriesPage):
    pass

"""Market calendar, action I/O, execution materials, watchlist, and footprint stream models."""

from __future__ import annotations

from datetime import date as date_aliased
from typing import Annotated, Any, Literal, Self

from pydantic import ConfigDict, Field, RootModel, model_validator
from talyx_sdk.declare import Model

from .core import (
    CatalogState,
    Decimal,
    FormerCode,
    Instrument,
    Problem,
    Remedy,
    SessionItem1,
    SessionItem2,
    SessionItem3,
    SessionItem4,
    Timeframe,
    TimeRange,
    TimestampNs,
)
from .materials import (
    Commission,
    CorporateAction,
    Fees,
    InstrumentDefinitionRow,
    Item1,
    ListInput,
    ListOutput,
    Material,
    OrderSize,
    ReadInput,
    Settlement,
    StockSession,
    Tax,
    UnavailableAdditionalProperty,
)
from .operations import (
    Add,
    Artifact,
    ReadSourceInput1,
    ReadSourceInput2,
    ReadSourceInput3,
    SelectionItem,
    Setting,
    Source,
    SourceCoverage,
    SourceScope,
    WouldUseItem,
    WriteSourceResult,
)
from .sources import (
    Candidate1,
    Candidate2,
    Candidate3,
    Coverage,
    InstrumentTermRow1,
    InstrumentTermRow2,
    InstrumentTermRow3,
    QuoteRow,
    SourceLiveItem1,
    SourceLiveItem2,
    SourceLiveItem3,
    SourceLiveItem4,
    SourceLiveItem5,
    SourceLiveItem6,
    SourceLiveItem7,
)


class CalendarSessionsInput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    calendarId: Annotated[str, Field(max_length=64, min_length=1)]
    startDate: date_aliased
    endDate: date_aliased


class Session(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    date: date_aliased
    open: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """
    close: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """
    breaks: list[TimeRange]
    short: bool


class CalendarSessionsOutput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    calendarId: str
    timezone: str | None
    dayStart: str | None = None
    mode: Literal["exchange", "continuous"]
    evidence: Literal["verified", "unknown"]
    coveredFrom: date_aliased | None
    coveredUntil: date_aliased | None
    sessions: Annotated[list[Session], Field(max_length=4000)]


class CalendarBarTimesInput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    calendarId: Annotated[str, Field(max_length=64, min_length=1)]
    timeframe: Annotated[str, Field(pattern="^[1-9][0-9]*(s|m|h|d|w|M|mo|y)$")]
    """
    s seconds, m minutes, h hours, d days, w weeks, M or mo calendar months, y calendar years; aligned UTC unless instrument calendar specifies otherwise
    """
    sessionScope: Literal["regular", "extended", "all", "continuous"]
    start: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """
    end: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """
    after: Annotated[str | None, Field(pattern="^(0|[1-9][0-9]*)$")] = None
    """
    Unix epoch nanoseconds as a decimal string
    """
    limit: Annotated[int | None, Field(ge=1, le=5000)] = 250


class CalendarBarTimesOutput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    timezone: str | None
    evidence: Literal["verified", "unknown"]
    coveredFrom: date_aliased | None
    coveredUntil: date_aliased | None
    open: list[TimestampNs]
    close: list[TimestampNs]
    next: TimestampNs | None
    reason: str | None


class ProfessionalListInput(RootModel[ListInput]):
    root: ListInput


class ProfessionalListOutput(RootModel[ListOutput]):
    root: ListOutput


class ProfessionalReadInput(RootModel[ReadInput]):
    root: ReadInput


class QuotesStreamParams(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    instruments: Annotated[list[Instrument], Field(max_length=500, min_length=1)]
    basis: Literal["rolling_24h", "last"] | None = "rolling_24h"
    environment: Literal["production", "testnet", "demo"] | None = "production"


class QuotesStreamItem(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    type: Literal["quotes"]
    items: list[Item1]


class SourceDescribeInput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    sourceId: str


class SourceDescribeOutput(RootModel[SourceCoverage]):
    root: SourceCoverage


class SourceSearchInput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    sourceId: str
    query: Annotated[str, Field(max_length=128)]
    scope: SourceScope | None = None
    limit: Annotated[int, Field(ge=1, le=200)]


class SourceSearchOutput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    candidates: list[Candidate1 | Candidate2 | Candidate3]


class SourceCatalogInput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    sourceId: str
    scope: SourceScope
    environment: Literal["production", "testnet", "demo"] | None = "production"
    cursor: str | None


class SourceCatalogOutput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    candidates: Annotated[list[Candidate1 | Candidate2 | Candidate3], Field(max_length=5000)]
    nextCursor: str | None


class SourceConfigureInput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    sourceId: str
    values: dict[str, str | int | bool | None]


class SourceConfigureOutput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    keyConfigured: bool


class SeriesId(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    seriesId: Annotated[str, Field(pattern="^vs1_[a-f0-9]{64}$")]
    identityVersion: Literal[1]
    instrumentId: str
    capability: Literal[
        "ohlcv",
        "reference",
        "ticker",
        "quotes",
        "trades",
        "order_book",
        "funding_rate",
        "open_interest",
        "liquidations",
        "option_metrics",
        "long_short_account_ratio",
        "top_trader_account_ratio",
        "top_trader_position_ratio",
        "taker_volume",
        "derived_value",
    ]
    timeframe: Timeframe | None
    priceBasis: Literal["last", "mark", "index", "premium", "settlement", "reference"]
    sessionScope: Literal["continuous", "regular", "extended", "all"]
    adjustment: Literal["not_applicable", "raw", "split", "split_dividend", "provider_adjusted"]
    """
    provider_adjusted only for imported datasets that arrived adjusted.
    """
    adjustmentAnchor: Literal["latest", "earliest"] | None = None
    """
    split and split_dividend only. latest (forward adjusted, newest price unchanged) is the default and is written as null, so it never enters the hash; earliest keeps the first price unchanged and enters the hash.
    """
    importId: Annotated[str | None, Field(max_length=64)] = None
    """
    An imported dataset; null for the source Market selects.
    """
    referenceKind: Literal["exchange_rate", "yield", "commodity_price"] | None = None
    valueUnit: str | None = None
    provider: Annotated[str | None, Field(max_length=256)] = None
    key: Annotated[str | None, Field(max_length=256)] = None


class Series(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    series: SeriesId
    label: str


class SearchResult(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    instrument: Instrument
    matched: Literal["code", "former_code", "name", "contract"]
    formerCode: FormerCode | None
    local: bool
    """
    Market already stores data for it.
    """
    series: Annotated[list[Series], Field(max_length=20)]
    """
    Only imported datasets and derived value series of this instrument; ordinary series are built by the caller.
    """


class ExportSelection1(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    instrument: Instrument
    series: SeriesId


class Mt5TerminalStatus(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    label: str
    folder: str | None = None
    path: str
    running: bool
    server: str | None = None
    account: str | None = None


class Mt5BridgeStatus(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    mode: Literal["native", "service"]
    installed: bool
    running: bool
    protocolVersion: int | None = None
    expectedProtocolVersion: int
    needsUpdate: bool
    servicePath: str | None = None


class Mt5StatusDetail(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    terminals: list[Mt5TerminalStatus]
    path: str | None = None
    selectedPath: str | None = None
    running: bool
    server: str | None = None
    account: str | None = None
    maxbars: int
    earliest1mMonth: str | None = None
    timezoneRule: str
    inferredTimezoneRule: str | None = None
    effectiveTimezoneRule: str | None = None
    timezoneInferred: bool
    timezoneLabel: str | None = None
    needsTimezoneSelection: bool
    observedAt: str | None = None
    bridge: Mt5BridgeStatus


class Details(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    coverage: SourceCoverage
    settings: dict[str, Any]
    lastTest: WriteSourceResult | None
    route: dict[str, Any]
    wouldUse: Annotated[list[WouldUseItem], Field(max_length=120)]
    """
    Market x kind pairs this source would rank first for if it were enabled with its key (from withKey); empty when it already ranks first or would not.
    """
    adds: Annotated[list[Add], Field(max_length=40)]
    """
    In words, what configuring the key adds over the current declaration (from withKey).
    """
    mt5: Mt5StatusDetail | None = None


class ReadSourceOutput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    sources: Annotated[list[Source], Field(max_length=40)]
    selection: Annotated[list[SelectionItem], Field(max_length=120)]
    details: Details | None
    nextCursor: str | None


class SourceDescriptor(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    name: str
    sourceIds: Annotated[list[str], Field(min_length=1)]
    kinds: Annotated[list[str], Field(min_length=1)]
    """
    bars, quotes, trades, order_book, crypto capabilities, research kinds, professional, derived_value.
    """
    assetClasses: list[str]
    credentials: Literal["none", "optional", "required"]
    paid: bool
    supports: Annotated[
        list[Literal["search", "catalog", "history", "bulk", "live", "quotes", "research", "configure"]],
        Field(min_length=1),
    ]
    localGateway: bool | None = False
    """
    Connects to a program on this computer (IB Gateway, Futu OpenD) instead of the internet.
    """
    usageBilled: bool = False
    """
    True when requests incur per-usage billing (always requires explicit billing='paid' confirmation; defaults to supplement role).
    """
    defaultRole: Literal["preferred", "supplement"] | None = None
    """
    Optional default single-source role for third-party data sources (defaults to supplement for usageBilled or unkeyed optional-paid sources, else preferred).
    """
    category: Literal["equities", "crypto", "fx_local", "paid", "reference"] | None = None
    """
    Optional declarative UX category grouping for the Sources settings view.
    """
    settings: Annotated[list[Setting] | None, Field(max_length=20)] = None
    """
    Fields shown in the Market panel; secret fields are entered only there. Usage-billed sources declare their scope here (e.g. which Databento datasets may be used).
    """
    attribution: Annotated[str | None, Field(max_length=200)] = None
    """
    Credit the source requires wherever its data is shown (Data provided by CoinGecko).
    """
    withKey: SourceCoverage | None = None
    """
    Declared statically: what the source gives once its key is configured on its usual plan. The Market panel shows it before any key exists and ranks with it to say what Market would then use the source for; after configure, describe() answers with the real plan.
    """


class ReadOutput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    material: Material
    rows: list[
        QuoteRow
        | InstrumentDefinitionRow
        | InstrumentTermRow1
        | InstrumentTermRow2
        | InstrumentTermRow3
    ]
    coverage: Coverage
    hasMore: bool
    nextAfter: str | None


class TickBand(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    upTo: Decimal | None = None
    increment: Decimal


class TickSchedulePhase(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    effectiveFrom: str | None = None
    effectiveUntil: str | None = None
    inclusiveUpper: bool
    bands: Annotated[list[TickBand], Field(min_length=1)]


class StockExecutionMaterial(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    version: str
    currency: str
    timezone: str | None = None
    dayStart: str | None = None
    spreadTable: str | None = None
    tickSchedule: list[TickSchedulePhase] | None = None
    orderSize: OrderSize
    settlement: Settlement
    commission: Commission
    taxes: list[Tax]
    limitations: list[str]
    sessions: list[StockSession]
    corporateActions: list[CorporateAction] | None = None
    series: SeriesId | None = None
    sourceVersion: str | None = None
    acquiredAt: Annotated[str | None, Field(pattern="^(0|[1-9][0-9]*)$")] = None
    """
    Unix epoch nanoseconds as a decimal string
    """
    materialVersion: str | None = None
    sourcePriceBasis: Literal["raw", "split"] | None = None


class InstrumentsSearchOutput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    results: list[SearchResult]
    venues: list[CatalogState]
    nextCursor: str | None
    file: Artifact | None = None


class CfdExecutionMaterial(Model):
    """Execution specification for a broker CFD / FX contract (contract sizing, margin, swaps)."""

    model_config = ConfigDict(
        extra="forbid",
    )
    contractSize: Decimal
    point: Decimal
    digits: Annotated[int, Field(ge=0)]
    tickSize: Decimal
    tickValue: Decimal | None = None
    tickValueCurrency: str | None = None
    volumeMin: Decimal
    volumeStep: Decimal
    volumeMax: Decimal
    currencyBase: str | None = None
    currencyProfit: str | None = None
    currencyMargin: str | None = None
    calcMode: int | str
    swapMode: int | str
    swapLong: Decimal
    swapShort: Decimal
    swapRollover3Days: Annotated[int, Field(ge=0, le=6)] = 3
    marginRate: Decimal | None = None
    marginRates: dict[str, Decimal] | None = None
    marginInitial: Decimal | None = None
    marginMaintenance: Decimal | None = None
    marginHedged: Decimal | None = None
    spread: Annotated[int | None, Field(ge=0)] = None
    spreadFloat: bool | None = None
    stopsLevel: Annotated[int | None, Field(ge=0)] = None
    chartMode: Literal["bid", "last"] | None = None
    tradeMode: int | str | None = None
    timezone: str | None = None
    dayStart: str | None = None
    observedAt: str | None = None


class FxExecutionMaterial(Model):
    """Default execution parameters for public spot FX & precious-metal listings."""

    model_config = ConfigDict(
        extra="forbid",
    )
    defaultHalfSpreadAbs: Decimal
    defaultLeverage: Decimal
    defaultMaintenanceMarginRate: Decimal
    assumption: str
    evidence: str


class Item(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    instrumentId: str
    timezone: str | None = None
    dayStart: str | None = None
    fees: Fees | None
    minQuantity: Decimal | None
    quantityIncrement: Decimal | None
    quantityUnit: Literal["base", "contracts", "shares", "lots"] | None
    contractMultiplier: Decimal | None
    priceIncrement: Decimal | None
    """
    Minimum price step. Crypto: the venue's tick. A-shares: 0.01. US and Hong Kong stocks: the step at the latest stored daily close, since it depends on the price (US $0.0001 below $1, else $0.01; HKEX's spread table); null with a reason in unavailable when no close is stored, and for Hong Kong exchange traded products.
    """
    unavailable: dict[str, UnavailableAdditionalProperty]
    stock: StockExecutionMaterial | None = None
    cfd: CfdExecutionMaterial | None = None
    fx: FxExecutionMaterial | None = None


class ProfessionalReadOutput(RootModel[ReadOutput]):
    root: ReadOutput


class SessionStreamParams(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    instrument: Instrument
    series: SeriesId
    warmup: Annotated[int | None, Field(ge=1, le=10000)] = 500
    """
    Closed rows in the first replace.
    """
    start: Annotated[str | None, Field(pattern="^(0|[1-9][0-9]*)$")] = None
    """
    Unix epoch nanoseconds as a decimal string
    """
    depth: Annotated[int | None, Field(ge=1, le=500)] = None
    """
    order_book only.
    """
    environment: Literal["production", "testnet", "demo"] | None = "production"


class WatchlistMember(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    instrument: Instrument


class WatchlistSection(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    id: Annotated[str, Field(min_length=1)]
    name: Annotated[str, Field(max_length=120)]
    members: list[WatchlistMember]


class WatchlistRecord(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    id: Annotated[str, Field(min_length=1)]
    name: Annotated[str, Field(min_length=1, max_length=120)]
    revision: Annotated[int, Field(ge=1)]
    sections: list[WatchlistSection]


class WatchlistsStreamParams(Model):
    model_config = ConfigDict(
        extra="forbid",
    )


class WatchlistsStreamItem1(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    type: Literal["snapshot"]
    watchlists: list[WatchlistRecord]


class WatchlistsStreamItem2(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    type: Literal["watchlist"]
    value: WatchlistRecord


class WatchlistsStreamItem3(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    type: Literal["watchlist_removed"]
    id: Annotated[str, Field(min_length=1)]


class FootprintSessionParams(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    instrument: Instrument
    timeframe: Timeframe = "1m"
    mode: Literal["auto", "trades"] = "auto"
    priceStep: Annotated[float | None, Field(gt=0)] = None
    imbalanceRatio: Annotated[float, Field(gt=1.0, le=100.0)] = 3.0
    minImbalanceRun: Annotated[int, Field(ge=1, le=20)] = 3
    environment: Literal["production", "testnet", "demo"] | None = "production"


class FootprintSessionItem1(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    type: Literal["snapshot"]
    bars: list[dict[str, Any]]
    sideKind: Literal["exchange", "inferred"]
    priceStep: float | None = None


class FootprintSessionItem2(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    type: Literal["bar"]
    bar: dict[str, Any]
    closed: bool
    priceStep: float | None = None


class FootprintSessionItem3(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    type: Literal["status"]
    state: Literal["subscribed", "reconnecting", "degraded", "closed"]
    problem: Problem | None


class CryptoAggregateColumns(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    time: list[TimestampNs]
    oiUsd: list[float | None] | None = None
    oiCoin: list[float | None] | None = None
    longUsd: list[float | None] | None = None
    shortUsd: list[float | None] | None = None
    rate8h: list[float | None] | None = None


class CryptoAggregateRow(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    time: TimestampNs
    oiUsd: float | None = None
    oiCoin: float | None = None
    longUsd: float | None = None
    shortUsd: float | None = None
    rate8h: float | None = None


class CryptoAggregateExcludedVenue(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    venueId: str
    venueName: str
    reason: str
    reasonLabel: str


class CryptoAggregateSeriesPage(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    coin: str
    metric: Literal["open_interest", "liquidations", "funding_rate"]
    timeframe: Timeframe
    mode: Literal["provider_aggregate", "local_sum"]
    source: str
    sourceLabel: str
    includedVenues: list[str]
    includedVenueNames: list[str]
    excludedVenues: list[CryptoAggregateExcludedVenue]
    warnings: list[str]
    statusText: str | None = None
    statusDetail: str | None = None
    remedy: Remedy | None = None
    coveredSpans: list[TimeRange]
    nextBefore: TimestampNs | None = None
    columns: CryptoAggregateColumns


class AggregateSessionParams(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    coin: Annotated[str | None, Field(min_length=1, max_length=32)] = None
    instrumentId: Annotated[str | None, Field(min_length=1, max_length=128)] = None
    metric: Literal["open_interest", "liquidations", "funding_rate"]
    timeframe: Timeframe
    marginScope: Literal["all_perp", "linear_only", "inverse_only"] = "all_perp"

    @model_validator(mode="after")
    def _require_coin_or_instrument(self) -> Self:
        if not self.coin and not self.instrumentId:
            raise ValueError("Specify coin or instrumentId")
        return self


class AggregateSessionItem1(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    type: Literal["replace"]
    page: CryptoAggregateSeriesPage


class AggregateSessionItem2(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    type: Literal["append"]
    columns: CryptoAggregateColumns
    revision: Annotated[int, Field(ge=0)] = 0


class AggregateSessionItem3(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    type: Literal["update"]
    row: CryptoAggregateRow
    receivedAt: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """


class AggregateSessionItem4(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    type: Literal["status"]
    state: Literal[
        "connecting", "live", "delayed", "history_only", "market_closed", "recovering", "failed"
    ]
    problem: Problem | None = None
    statusText: str | None = None
    statusDetail: str | None = None
    delayMinutes: int | None = None
    since: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """


AggregateSessionItem = (
    AggregateSessionItem1 | AggregateSessionItem2 | AggregateSessionItem3 | AggregateSessionItem4
)


FootprintSessionItem = FootprintSessionItem1 | FootprintSessionItem2 | FootprintSessionItem3


WatchlistsStreamItem = WatchlistsStreamItem1 | WatchlistsStreamItem2 | WatchlistsStreamItem3


SessionStreamItem = SessionItem1 | SessionItem2 | SessionItem3 | SessionItem4


ReadSourceInput = ReadSourceInput1 | ReadSourceInput2 | ReadSourceInput3


SourceLiveItem = (
    SourceLiveItem1
    | SourceLiveItem2
    | SourceLiveItem3
    | SourceLiveItem4
    | SourceLiveItem5
    | SourceLiveItem6
    | SourceLiveItem7
)

"""Core Market primitives, instruments, bars, coverage, quotes, and catalog models."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import ConfigDict, Field, RootModel
from talyx_sdk.columns import text_column
from talyx_sdk.declare import Model
from typing_extensions import TypeAliasType


class TaskState(RootModel[Literal["running", "completed", "failed", "cancelled", "interrupted"]]):
    root: Literal["running", "completed", "failed", "cancelled", "interrupted"]


Decimal = TypeAliasType("Decimal", Annotated[str, Field(description='Exact decimal, no exponent or binary floating point conversion', pattern="^-?(0|[1-9][0-9]*)(\\.[0-9]+)?$")])


TimestampNs = TypeAliasType("TimestampNs", Annotated[str, Field(description='Unix epoch nanoseconds as a decimal string', pattern="^(0|[1-9][0-9]*)$")])


class Instrument(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    instrumentId: Annotated[str, Field(pattern="^(vi1_[a-f0-9]{64}|vi2_[a-f0-9]{32})$")]
    identityVersion: Literal[1, 2]
    """
    1: venue contract; id = hash of the contract fields. The hash material keeps the key sourceId and fills both sourceId and venueId with the venue id, so existing crypto ids do not change. venueId: CCXT exchange id for crypto; ISO 10383 MIC of the listing exchange for futures and their options (XCME, XCBT, XNYM, XEUR, ...); fixed codes OPRA for US listed equity options and IDEALPRO for IB spot FX. The same contract from IB and Databento is one instrument. 2: listing assigned by Market (stocks, ETFs, funds, indices, warrants, bonds, source composites such as Yahoo FX or yields, CoinGecko coins); survives renames and code changes. A derived value series with scope single lives on a version-1 instrument with venueId = the data source id, symbol = the key, marketType unknown, assetClass unknown, calendarId 24_7.
    """
    venueId: Annotated[str, Field(max_length=64, min_length=1)]
    """
    Version 1: exchange id (binance). Version 2: listing market (US, CN, HK, FX, COIN).
    """
    symbol: Annotated[str, Field(max_length=128, min_length=1)]
    """
    Version 1: venue contract symbol. Version 2: the current code (AAPL, BRK.B, 600519.SH, 00700.HK).
    """
    displaySymbol: Annotated[str, Field(max_length=128, min_length=1)]
    """
    How the instrument is shown: TradingView-style (BTCUSDT, BTCUSDT.P, BTCUSDTZ2026; listings keep their code). Presentation only; identity is instrumentId.
    """
    marketType: Literal["spot", "swap", "future", "option", "cfd", "unknown"]
    assetClass: Literal[
        "crypto",
        "equity",
        "tokenized_equity",
        "fund",
        "index",
        "fixed_income",
        "warrant",
        "fx",
        "precious_metal",
        "commodity",
        "rate",
        "unknown",
    ]
    base: str | None = None
    quote: str | None = None
    settle: str | None = None
    contractOrientation: Literal["none", "linear", "inverse", "quanto", "unknown"]
    contractSize: Decimal | None = None
    expiry: TimestampNs | None = None
    strike: Decimal | None = None
    optionSide: Literal["call", "put"] | None = None
    underlyingSymbol: str | None = None
    retiredAt: TimestampNs | None = None
    """
    Version 1 only: UTC day of the last bar with real trades of an earlier contract whose symbol the venue later reused (Binance spot LUNA/USDT until 2022-05-13), not the last day in the venue's files: zero-volume bars with open = high = low = close after it are recorded as source_has_none, never as prices. Assigned once, stored in Market's identity table and never recomputed. Null for the current contract; hashed only when set, so current ids do not change.
    """
    calendarId: Annotated[str, Field(max_length=64, min_length=1)]
    adjustmentEligible: bool
    adapterId: Annotated[str | None, Field(max_length=64)] = None
    nativeId: Annotated[str | None, Field(max_length=256)] = None
    securityType: Annotated[str | None, Field(max_length=64)] = None
    shareClass: Annotated[str | None, Field(max_length=64)] = None
    name: Annotated[str | None, Field(max_length=512)] = None
    venueName: Annotated[str | None, Field(max_length=64)] = None
    """
    The exchange's display name (Binance, OKX, NASDAQ, HKEX). Presentation only.
    """
    countryCode: Annotated[str | None, Field(max_length=16)] = None
    currency: Annotated[str | None, Field(max_length=16)] = None
    mic: Annotated[str | None, Field(max_length=16)] = None
    """
    Version 2: current primary listing exchange; descriptive.
    """
    listedFrom: TimestampNs | None = None
    delistedAt: TimestampNs | None = None
    active: bool | None = None


Timeframe = TypeAliasType("Timeframe", Annotated[str, Field(description='s seconds, m minutes, h hours, d days, w weeks, M or mo calendar months, y calendar years; aligned UTC unless instrument calendar specifies otherwise', pattern="^[1-9][0-9]*(s|m|h|d|w|M|mo|y)$")])


class TimeRange(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    start: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """
    end: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """
    unit: Literal["ns"]
    bounds: Literal["[)"]


class Bar(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    seriesId: Annotated[str, Field(max_length=256, min_length=1)]
    time: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """
    timeUnit: Literal["ns"]
    open: Annotated[str, Field(pattern="^-?(0|[1-9][0-9]*)(\\.[0-9]+)?$")]
    """
    Exact decimal, no exponent or binary floating point conversion
    """
    high: Annotated[str, Field(pattern="^-?(0|[1-9][0-9]*)(\\.[0-9]+)?$")]
    """
    Exact decimal, no exponent or binary floating point conversion
    """
    low: Annotated[str, Field(pattern="^-?(0|[1-9][0-9]*)(\\.[0-9]+)?$")]
    """
    Exact decimal, no exponent or binary floating point conversion
    """
    close: Annotated[str, Field(pattern="^-?(0|[1-9][0-9]*)(\\.[0-9]+)?$")]
    """
    Exact decimal, no exponent or binary floating point conversion
    """
    volume: Annotated[str, Field(pattern="^-?(0|[1-9][0-9]*)(\\.[0-9]+)?$")]
    """
    Exact decimal, no exponent or binary floating point conversion
    """
    turnover: Decimal | None = None
    buyVolume: Decimal | None = None
    sellVolume: Decimal | None = None
    delta: Decimal | None = None
    poc: Decimal | None = None
    closed: bool


class BarColumns(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    # Market hands these over already encoded (talyx_sdk.columns); the contract says list[...].
    time: text_column(TimestampNs)
    """
    Period start; for 1d and longer on an exchange calendar, the trading date's local 00:00 as UTC.
    """
    closeTime: text_column(TimestampNs)
    open: text_column(Decimal)
    high: text_column(Decimal)
    low: text_column(Decimal)
    close: text_column(Decimal)
    volume: text_column(Decimal, nullable=True)
    turnover: text_column(Decimal, nullable=True) | None = None
    buyVolume: text_column(Decimal, nullable=True) | None = None
    sellVolume: text_column(Decimal, nullable=True) | None = None
    delta: text_column(Decimal, nullable=True) | None = None
    poc: text_column(Decimal, nullable=True) | None = None
    spread: text_column(Decimal, nullable=True) | None = None


class Marker(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    id: Annotated[str, Field(max_length=256, min_length=1)]
    seriesId: Annotated[str, Field(max_length=256, min_length=1)]
    eventTime: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """
    knownAt: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """
    timeUnit: Literal["ns"]
    value: Annotated[str | None, Field(pattern="^-?(0|[1-9][0-9]*)(\\.[0-9]+)?$")] = None
    """
    Exact decimal, no exponent or binary floating point conversion
    """
    text: str | None = None
    kind: Annotated[str, Field(max_length=256, min_length=1)]


class DrawingPoint(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    time: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """
    value: Annotated[str, Field(pattern="^-?(0|[1-9][0-9]*)(\\.[0-9]+)?$")]
    """
    Exact decimal, no exponent or binary floating point conversion
    """


class Drawing(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    id: Annotated[str, Field(max_length=256, min_length=1)]
    seriesId: Annotated[str, Field(max_length=256, min_length=1)]
    kind: Literal["trendline", "horizontal", "vertical", "rectangle", "polyline"]
    timeUnit: Literal["ns"]
    points: Annotated[list[DrawingPoint], Field(max_length=10000, min_length=1)]


MarketCode = TypeAliasType("MarketCode", Annotated[str, Field(description='Listing market of an assigned instrument: US, CN, HK, FX, COIN, ... (venueId of identityVersion 2).', pattern="^[A-Z]{2,8}$")])


class SourceRef(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    sourceId: str
    name: str


class Remedy(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    label: Annotated[str, Field(max_length=120)]
    action: Annotated[str, Field(max_length=120)]
    input: dict[str, Any] = Field(default_factory=dict)
    view: Annotated[str | None, Field(max_length=120)] = None
    props: dict[str, Any] | None = None


class Problem(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    code: Literal[
        "not_found",
        "no_data",
        "unsupported",
        "source_unavailable",
        "network_unreachable",
        "rate_limited",
        "unauthorized",
        "forbidden",
        "fill_too_large",
        "disk_full",
        "cancelled",
        "local_program_off",
        "payment_required",
        "cost_exceeded",
    ]
    message: Annotated[str, Field(max_length=300)]
    program: str | None = None
    sourceName: str | None = None
    sourceId: str | None
    status: int | None
    """
    Source HTTP status when there was one (e.g. 451).
    """
    retryAt: TimestampNs | None
    remedy: Remedy | None = None


class Gap(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    start: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """
    end: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """
    reason: Literal[
        "source_has_none",
        "before_listing",
        "after_delisting",
        "halted",
        "not_fetched",
        "unavailable",
        "unknown",
    ]
    retryAt: TimestampNs | None = None
    """
    unavailable only: when Market asks the source again (null: no layer of the source reaches this span, e.g. between its last file and its API's depth).
    """
    problem: Problem | None = None
    """
    unavailable only: why the source could not give it (its file is not out yet, it refused the request).
    """


class Fill(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    state: Literal["not_needed", "skipped", "filling", "done", "partial", "failed"]
    """
    filling: only on a session's replace: the rows Market holds are here, sent without waiting for the source, and Market is filling what the window misses; when the newest bars were missing a replace with them follows as soon as they are in (still filling when more is missing), and exactly one replace follows with the whole window and the fill's outcome (done, partial or failed with the problem).
    """
    problem: Problem | None


class SourceSegment(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    start: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """
    end: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """
    sourceId: str
    granularity: Literal["tick", "periodic"]
    sourceTimeframe: Timeframe | None = None


class SeriesPage(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    instrumentId: str
    """
    Survivor id when the requested instrument was merged.
    """
    seriesId: str
    columns: BarColumns | dict[str, list[Any]]
    """
    At most 10,000 rows, about 1 MB (10,000 one-minute bars measured 0.97 MB), within the 2 MB bridge and worker frame.
    """
    forming: dict[str, Any] | None
    """
    The current forming bar (including an open aggregate built from stored bars), or the newest live observation.
    """
    range: TimeRange | None
    gaps: Annotated[list[Gap], Field(max_length=500)]
    hasMoreBefore: bool
    nextBefore: TimestampNs | None
    source: SourceRef | None
    fill: Fill
    revision: Annotated[int, Field(ge=0)]
    """
    Changes whenever stored rows or adjustment factors of this series change.
    """
    coveredSpans: list[TimeRange] | None = None
    tickCoveredSpans: list[TimeRange] | None = None
    mixedSources: bool | None = None
    sourceSegments: list[SourceSegment] | None = None


class SessionItem1(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    type: Literal["replace"]
    page: SeriesPage


class SessionItem2(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    type: Literal["append"]
    columns: BarColumns | dict[str, list[Any]]
    revision: Annotated[int, Field(ge=0)]


class SessionItem3(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    type: Literal["update"]
    row: dict[str, Any]
    receivedAt: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """


class SessionItem4(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    type: Literal["status"]
    state: Literal[
        "connecting", "live", "delayed", "history_only", "market_closed", "recovering", "failed"
    ]
    problem: Problem | None
    delayMinutes: int | None = None
    since: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """


class RepairedItem(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    time: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """
    open: str
    high: str
    low: str
    close: str


class Local(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    range: TimeRange
    rows: Annotated[int, Field(ge=0)]
    bytes: Annotated[int, Field(ge=0)]
    gaps: Annotated[list[Gap], Field(max_length=200)]
    repaired: Annotated[list[RepairedItem], Field(max_length=200)]
    """
    Bars the source gave with high and low not containing open and close (still so when asked again): stored with open and close as given and high and low widened just enough; these are the source's original values.
    """


class Available(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    periods: list[Timeframe]
    earliest: TimestampNs | None
    live: Literal["realtime", "delayed", "none"]
    priceBases: list[str] | None = None


class CoverageItem(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    capability: str
    timeframe: Timeframe | None
    priceBasis: str | None = None
    source: SourceRef | None
    local: Local | None
    available: Available
    status: Literal["current", "behind", "updating", "failed", "delisted", "ended", "not_stored"]
    problem: Problem | None
    revision: Annotated[int, Field(ge=0)]
    publishDelay: str | None
    """
    ISO-8601 duration from a bar's close until the source publishes it as final; Market fetches and stores a bar only past it (publishedThrough).
    """
    publishedThrough: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    The series' publish cutoff now: bars that closed at or before this instant are final at the source (now minus publishDelay). Later bars are not fetched, stored or exported yet; the last such bar is the series' latest close.
    """


class Quote(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    price: Decimal | None
    last: Decimal | None
    bid: Decimal | None
    ask: Decimal | None
    mark: Decimal | None
    index: Decimal | None
    change: Decimal | None
    changePercent: Decimal | None
    """
    Percent: 1.25 means 1.25%.
    """
    changeBasis: Literal["previous_session_close", "rolling_24h"] | None
    asOf: TimestampNs | None
    fieldAsOf: dict[str, TimestampNs | None]
    delayed: bool


class FormerCode(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    code: str
    until: TimestampNs | None


class CatalogState(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    venue: str
    """
    Market code or crypto venue.
    """
    venueName: str
    """
    The venue or market as shown (OKX, China), as an instrument's venueName.
    """
    family: Literal["listings", "spot", "swap", "future", "option"]
    state: Literal["ready", "loading", "failed"]
    problem: Problem | None


class Code(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    code: str
    name: str | None
    from_: Annotated[TimestampNs | None, Field(alias="from")]
    until: TimestampNs | None


class Conflict(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    code: str
    from_: Annotated[TimestampNs | None, Field(alias="from")]
    until: TimestampNs | None
    otherInstrumentId: str
    claimedBy: str
    """
    Source whose code history says so (alpaca).
    """
    reason: Annotated[str, Field(max_length=300)]


class InstrumentDetail(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    instrument: Instrument
    codes: list[Code] | None = None
    externalIds: dict[str, str] | None = None
    """
    Permanent ids Market knows, e.g. compositeFigi, cik, permaticker.
    """
    conflicts: Annotated[list[Conflict] | None, Field(max_length=50)] = None
    """
    Code periods a lower-ranked source assigns differently from the catalog; not merged until a higher source or an import decides.
    """

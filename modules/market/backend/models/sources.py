"""Market source protocol, options, terms, and quote row models."""

from __future__ import annotations

from datetime import date as date_aliased
from typing import Annotated, Any, Literal

from pydantic import ConfigDict, Field
from talyx_sdk.declare import Model
from typing_extensions import TypeAliasType

from .core import Decimal, Instrument, Problem, Quote, Timeframe, TimeRange, TimestampNs
from .operations import Artifact, SourceScope


class Candidate1(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    type: Literal["listing"]
    market: str
    code: str
    name: str | None = None
    assetClass: str
    securityType: str | None = None
    currency: str | None = None
    mic: str | None = None
    calendarId: str | None = None
    listedFrom: TimestampNs | None = None
    delistedAt: TimestampNs | None = None
    codeFrom: TimestampNs | None = None
    codeUntil: TimestampNs | None = None
    sourceKey: str | None = None
    """
    The source's own permanent id (permaticker, asset id, conId).
    """
    externalIds: dict[str, str] | None = None


class Candidate2(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    type: Literal["contract"]
    instrument: dict[str, Any]
    """
    vocab Instrument fields without instrumentId; Market computes the id.
    """


class Candidate3(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    type: Literal["derived"]
    key: str
    name: str
    scope: Literal["single", "per_symbol"]
    unit: str | None = None
    description: str | None = None


class Code1(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    code: str
    from_: Annotated[TimestampNs | None, Field(alias="from")]
    until: TimestampNs | None


class SourceTarget(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    instrument: Instrument
    codes: list[Code1]
    """
    Codes the listing had inside the requested range.
    """
    sourceKey: str | None
    key: str | None = None
    """
    derived_value only.
    """
    environment: Literal["production", "testnet", "demo"] | None = "production"


class Archive1(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    unit: Literal["month", "day"]
    start: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """


class SourceHistoryInput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    sourceId: str
    target: SourceTarget
    kind: str
    timeframe: Timeframe | None
    priceBasis: Literal["last", "mark", "index", "premium"] | None = None
    start: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """
    end: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """
    archive: Archive1 | None = None
    """
    Answer from this one declared file (its month or day starting at start, in the archive's dayZone); absent: answer from the API.
    """


class SourceHistoryOutput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    columns: dict[str, list[Any]]
    next: TimestampNs | None
    """
    Continue from here inside the same window; null when the window is done.
    """
    emptyReason: Literal["before_listing", "after_delisting", "source_has_none", "missing"] | None
    """
    missing: the file asked for is not there (late, or never published); says nothing about the span, Market asks the next layer.
    """
    none: list[TimeRange] | None = None
    """
    Spans inside the answer the source confirms hold nothing (a venue's zero-trade filler rows, a hole in its own files).
    """


class SourceBulkInput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    sourceId: str
    kind: str
    timeframe: Timeframe | None
    scope: SourceScope | None = None
    codes: Annotated[list[str] | None, Field(max_length=10000)] = None
    start: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """
    end: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """


class SourceBulkOutput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    artifact: Artifact | None
    codeColumn: str
    next: TimestampNs | None


class SourceQuoteItem(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    instrumentId: str
    quote: Quote | None = None
    problem: Problem | None = None


class SourceQuotesInput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    sourceId: str
    targets: Annotated[list[SourceTarget], Field(min_length=1, max_length=200)]
    basis: Literal["rolling_24h", "last"] = "rolling_24h"


class SourceQuotesOutput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    items: list[SourceQuoteItem]


class SourceResearchInput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    sourceId: str
    target: SourceTarget
    kind: Literal[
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
        "weights",
    ]


class SourceResearchOutput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    rows: list[dict[str, Any]]


class SourceLiveParams(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    sourceId: str
    target: SourceTarget
    kind: Literal[
        "bars",
        "trades",
        "quotes",
        "ticker",
        "order_book",
        "funding_rate",
        "open_interest",
        "liquidations",
        "long_short_account_ratio",
        "top_trader_account_ratio",
        "top_trader_position_ratio",
        "taker_volume",
        "derived_value",
        "observations",
    ]
    timeframe: Timeframe | None = None
    depth: Annotated[int | None, Field(ge=1, le=500)] = None
    priceBasis: Literal["last", "mark", "index", "premium"] | None = "last"


class SourceLiveItem1(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    type: Literal["bar"]
    bar: dict[str, Any]
    closed: bool


class SourceLiveItem2(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    type: Literal["trade"]
    time: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """
    price: Annotated[str, Field(pattern="^-?(0|[1-9][0-9]*)(\\.[0-9]+)?$")]
    """
    Exact decimal, no exponent or binary floating point conversion
    """
    size: Annotated[str, Field(pattern="^-?(0|[1-9][0-9]*)(\\.[0-9]+)?$")]
    """
    Exact decimal, no exponent or binary floating point conversion
    """
    side: Literal["buy", "sell"] | None = None
    id: str | None = None


class SourceLiveItem3(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    type: Literal["quote"]
    quote: dict[str, Any]


class SourceLiveItem4(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    type: Literal["book"]
    time: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """
    bids: list[Any]
    asks: list[Any]


class SourceLiveItem5(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    type: Literal["observation"]
    row: dict[str, Any]
    closed: bool | None = None


class SourceLiveItem6(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    type: Literal["status"]
    state: Literal["subscribed", "reconnecting", "degraded", "closed"]
    problem: Problem | None


class SourceLiveItem7(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    type: Literal["liquidation"]
    time: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """
    price: Annotated[str, Field(pattern="^-?(0|[1-9][0-9]*)(\\.[0-9]+)?$")]
    """
    Exact decimal, no exponent or binary floating point conversion
    """
    size: Annotated[str, Field(pattern="^-?(0|[1-9][0-9]*)(\\.[0-9]+)?$")]
    """
    Exact decimal, no exponent or binary floating point conversion
    """
    notionalUsd: Annotated[str, Field(pattern="^-?(0|[1-9][0-9]*)(\\.[0-9]+)?$")]
    """
    Exact decimal, no exponent or binary floating point conversion
    """
    side: Literal["long", "short"]
    eventId: str | None = None


class AsOf(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    quote: TimestampNs | None
    mark: TimestampNs | None
    greeks: TimestampNs | None
    openInterest: TimestampNs | None
    iv: TimestampNs | None


class OptionRow(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    instrument: Instrument
    bid: Decimal | None
    ask: Decimal | None
    mark: Decimal | None
    impliedVolatility: Decimal | None
    delta: Decimal | None
    gamma: Decimal | None
    theta: Decimal | None
    vega: Decimal | None
    openInterest: Decimal | None
    asOf: AsOf


AdapterId = TypeAliasType("AdapterId", Annotated[str, Field(max_length=256, min_length=1)])


InstrumentId = TypeAliasType("InstrumentId", Annotated[str, Field(max_length=256, min_length=1)])


class TradeSearchConstraint(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    revision: Annotated[int, Field(ge=0)]
    environment: Literal["production", "testnet", "demo"]
    venueId: Annotated[str, Field(max_length=256, min_length=1)]
    adapterIds: list[AdapterId]
    products: list[Literal["spot", "swap", "future", "option"]]
    instrumentIds: list[InstrumentId]


class TimePoint1(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    precision: Literal["date"]
    value: date_aliased
    timezone: str | None


class TimePoint2(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    precision: Literal["instant"]
    value: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """


class Availability(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    publishedAt: TimePoint1 | TimePoint2 | None
    revisedAt: TimePoint1 | TimePoint2 | None
    revisionHistory: Literal["complete", "unknown"]
    reference: str | None


RequestedMember = TypeAliasType("RequestedMember", Annotated[str, Field(min_length=1)])


ReturnedMember = TypeAliasType("ReturnedMember", Annotated[str, Field(min_length=1)])


MissingMember = TypeAliasType("MissingMember", Annotated[str, Field(min_length=1)])


class TimeRange1(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    member: Annotated[str, Field(min_length=1)]
    start: TimePoint1 | TimePoint2 | None
    end: TimePoint1 | TimePoint2 | None


class Coverage(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    requestedMembers: list[RequestedMember]
    returnedMembers: list[ReturnedMember]
    missingMembers: list[MissingMember]
    completeness: Literal["complete", "partial", "unknown"]
    statement: Annotated[str, Field(min_length=1)]
    timeRanges: list[TimeRange1]


CouponRate = TypeAliasType("CouponRate", Annotated[str, Field(pattern="^-?(?:0|[1-9][0-9]*)(?:\\.[0-9]+)?$")])


class ScheduleRules(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    start: TimePoint1 | TimePoint2 | None
    end: TimePoint1 | TimePoint2 | None
    tenor: str
    rule: str
    terminationConvention: str
    endOfMonth: bool | None


class BondTerms(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    unitFaceValue: Annotated[str, Field(pattern="^-?(?:0|[1-9][0-9]*)(?:\\.[0-9]+)?$")]
    currency: Annotated[str, Field(min_length=1)]
    couponType: Literal["fixed", "floating", "zero"]
    couponRate: CouponRate | None
    floatingIndex: str | None
    paymentSchedule: list[TimePoint1 | TimePoint2 | None]
    resetSchedule: list[TimePoint1 | TimePoint2 | None]
    calendar: Annotated[str, Field(min_length=1)]
    dayCount: Annotated[str, Field(min_length=1)]
    businessDayConvention: Annotated[str, Field(min_length=1)]
    maturity: TimePoint1 | TimePoint2 | None
    issuer: str | None = None
    settlementDays: Annotated[int | None, Field(ge=0)] = None
    issueDate: TimePoint1 | TimePoint2 | None = None
    scheduleRules: ScheduleRules | None = None


class OptionTerms(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    underlying: dict[str, Any]
    strike: Annotated[str, Field(pattern="^-?(?:0|[1-9][0-9]*)(?:\\.[0-9]+)?$")]
    currency: Annotated[str, Field(min_length=1)]
    style: Literal["european", "american", "bermudan"]
    settlement: Annotated[str, Field(min_length=1)]
    deliverable: Annotated[str, Field(min_length=1)]
    multiplier: Annotated[str, Field(pattern="^-?(?:0|[1-9][0-9]*)(?:\\.[0-9]+)?$")]
    expiry: TimePoint1 | TimePoint2 | None
    optionType: Literal["call", "put"]
    payoffAtExpiry: bool | None = None


class FutureTerms(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    contractMonth: Annotated[str, Field(pattern="^[0-9]{4}-[0-9]{2}$")]
    multiplier: Annotated[str, Field(pattern="^-?(?:0|[1-9][0-9]*)(?:\\.[0-9]+)?$")]
    lastTradingDate: TimePoint1 | TimePoint2 | None
    deliveryDate: TimePoint1 | TimePoint2 | None
    contractFamily: Annotated[str, Field(min_length=1)]
    settlement: Annotated[str, Field(min_length=1)]
    currency: Annotated[str, Field(min_length=1)]


class InstrumentTermRow1(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    instrument: dict[str, Any]
    effectiveFrom: TimePoint1 | TimePoint2 | None
    effectiveUntil: TimePoint1 | TimePoint2 | None
    termType: Literal["bond"]
    terms: BondTerms


class InstrumentTermRow2(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    instrument: dict[str, Any]
    effectiveFrom: TimePoint1 | TimePoint2 | None
    effectiveUntil: TimePoint1 | TimePoint2 | None
    termType: Literal["option"]
    terms: OptionTerms


class InstrumentTermRow3(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    instrument: dict[str, Any]
    effectiveFrom: TimePoint1 | TimePoint2 | None
    effectiveUntil: TimePoint1 | TimePoint2 | None
    termType: Literal["future"]
    terms: FutureTerms


class QuoteSubject1(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    instrument: dict[str, Any]


class QuoteSubject2(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    namespace: Annotated[str, Field(min_length=1)]
    key: Annotated[str, Field(min_length=1)]


class Dimensions(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    tenor: Annotated[str | None, Field(min_length=1)] = None
    expiry: TimePoint1 | TimePoint2 | None = None
    strike: Annotated[str | None, Field(min_length=1)] = None
    side: Literal["call", "put", "bid", "ask", "mid"] | None = None
    volType: Annotated[str | None, Field(min_length=1)] = None
    dayCount: Annotated[str | None, Field(min_length=1)] = None
    calendar: Annotated[str | None, Field(min_length=1)] = None
    businessDayConvention: Annotated[str | None, Field(min_length=1)] = None
    index: Annotated[str | None, Field(min_length=1)] = None
    contractMonth: Annotated[str | None, Field(min_length=1)] = None
    priceBasis: Annotated[str | None, Field(min_length=1)] = None
    greekName: Literal["delta", "gamma", "theta", "vega", "rho"] | None = None
    unitSemantics: Annotated[str | None, Field(min_length=1)] = None
    sourceDocumentation: Annotated[str | None, Field(min_length=1)] = None
    sourceEventTimeNs: Annotated[str | None, Field(pattern="^[0-9]+$")] = None
    sourceReceivedTimeNs: Annotated[str | None, Field(pattern="^[0-9]+$")] = None
    sourceReferenceTimeNs: Annotated[str | None, Field(pattern="^[0-9]+$")] = None
    dataset: Annotated[str | None, Field(min_length=1)] = None
    schema_: Annotated[str | None, Field(alias="schema", min_length=1)] = None
    providerInstrumentId: Annotated[str | None, Field(min_length=1)] = None
    publisherId: Annotated[int | None, Field(ge=0)] = None
    sourceRawSymbol: Annotated[str | None, Field(min_length=1)] = None
    sequence: Annotated[int | None, Field(ge=0)] = None
    recordFlags: Annotated[int | None, Field(ge=0)] = None
    tradeSide: Annotated[str | None, Field(min_length=1)] = None
    statType: Annotated[int | None, Field(ge=0)] = None
    statFlags: Annotated[int | None, Field(ge=0)] = None
    updateAction: Annotated[int | None, Field(ge=0)] = None
    size: Annotated[str | None, Field(pattern="^-?(?:0|[1-9][0-9]*)(?:\\.[0-9]+)?$")] = None
    bidSize: Annotated[str | None, Field(pattern="^-?(?:0|[1-9][0-9]*)(?:\\.[0-9]+)?$")] = None
    askSize: Annotated[str | None, Field(pattern="^-?(?:0|[1-9][0-9]*)(?:\\.[0-9]+)?$")] = None
    sourceFields: dict[str, Any] | None = None
    """
    Original provider record fields; integers/decimals exceeding JSON numeric precision remain strings.
    """
    referenceDate: TimePoint1 | TimePoint2 | None = None


class QuoteRow(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    quoteId: Annotated[str, Field(min_length=1)]
    quoteType: Literal[
        "price",
        "bid",
        "ask",
        "yield",
        "rate",
        "discount_factor",
        "forward_points",
        "volatility",
        "settlement",
        "open_interest",
        "greek",
    ]
    subject: QuoteSubject1 | QuoteSubject2
    observedAt: TimePoint1 | TimePoint2 | None
    value: Annotated[str, Field(pattern="^-?(?:0|[1-9][0-9]*)(?:\\.[0-9]+)?$")]
    unit: Annotated[str, Field(min_length=1)]
    currency: str | None
    dimensions: Dimensions
    sourceKey: Annotated[str, Field(min_length=1)]

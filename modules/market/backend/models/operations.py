"""Market fetch, export, import, write, and source coverage models."""

from __future__ import annotations

from datetime import date as date_aliased
from typing import Annotated, Any, Literal

from pydantic import ConfigDict, Field
from talyx_sdk.declare import Model
from typing_extensions import TypeAliasType

from .core import Gap, Instrument, Problem, SourceRef, Timeframe, TimeRange

DerivedIdentifier = TypeAliasType(
    "DerivedIdentifier",
    Annotated[str, Field(pattern="^[a-z][a-z0-9_-]{0,63}$", min_length=1, max_length=64)],
)


class DataKindRef(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    kind: str
    """
    bars (any timeframe; Market picks the daily or intraday source by timeframe), a crypto capability (funding_rate, open_interest, liquidations, long_short_account_ratio, top_trader_account_ratio, top_trader_position_ratio, taker_volume, option_metrics), derived_value (with provider and key), a research kind, or professional.
    """
    timeframe: Annotated[str | None, Field(pattern="^[1-9][0-9]*(s|m|h|d|w|M|mo|y)$")] = None
    """
    s seconds, m minutes, h hours, d days, w weeks, M or mo calendar months, y calendar years; aligned UTC unless instrument calendar specifies otherwise
    """
    priceBasis: Literal["last", "mark", "index", "premium"] | None = None
    provider: DerivedIdentifier | None = None
    """
    derived_value only: data source provider id.
    """
    key: DerivedIdentifier | None = None
    """
    derived_value only: metric key within the provider.
    """
    request: dict[str, Any] | None = None
    """
    professional only: the source-specific acquisition request (IB contract fields, Databento symbols/schema, option chain underlying/expiry).
    """


class Target1(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    instrument: Instrument


class Target2(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    symbol: Annotated[str, Field(max_length=128, min_length=1)]


Index = TypeAliasType("Index", Annotated[str, Field(max_length=64, min_length=1)])


class Target3(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    index: Instrument | Index
    membersFrom: Annotated[str | None, Field(pattern="^(0|[1-9][0-9]*)$")] = None
    """
    Unix epoch nanoseconds as a decimal string
    """
    membersUntil: Annotated[str | None, Field(pattern="^(0|[1-9][0-9]*)$")] = None
    """
    Unix epoch nanoseconds as a decimal string
    """


class Failure(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    target: Annotated[str, Field(max_length=64)]
    instrumentId: str | None
    kind: str
    problem: Problem


FailureCountsAdditionalProperty = TypeAliasType(
    "FailureCountsAdditionalProperty", Annotated[int, Field(ge=0)]
)


class FetchResult(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    jobId: str
    instruments: Annotated[int, Field(ge=0)]
    completed: Annotated[int, Field(ge=0)]
    rows: Annotated[int, Field(ge=0)]
    bytes: Annotated[int, Field(ge=0)]
    failures: Annotated[list[Failure], Field(max_length=20)]
    failureCount: Annotated[int, Field(ge=0)]
    unmappedMembers: Annotated[int, Field(ge=0)]
    failureCounts: dict[str, FailureCountsAdditionalProperty]
    """
    Failures by error code.
    """
    state: Literal["completed", "interrupted", "cancelled"] | None = None


class ExportSelection2(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    research: Literal[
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
    ]
    instruments: Annotated[list[Instrument] | None, Field(max_length=5000)] = None
    index: Instrument | None = None


class ProfessionalMaterial(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    materialId: str
    version: str


class ExportSelection3(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    professionalMaterial: ProfessionalMaterial


class Destination(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    folder: Annotated[str, Field(max_length=1024, min_length=1)]


class Artifact(Model):
    """A file handed over by reference (``FileRef``): written once, named uniquely, kept 24 hours by Market.
    Hard-link it into your own directory to keep it longer."""

    model_config = ConfigDict(
        extra="forbid",
    )
    path: str
    sha256: Annotated[str, Field(pattern="^[0-9a-f]{64}$")]
    bytes: Annotated[int, Field(ge=0)]


class File(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    content: str
    """
    ohlcv:<timeframe>:<adjustment> (ohlcv:<timeframe>:<priceBasis>:<adjustment> for mark, index or premium prices), <capability>:<timeframe>,
    research:<kind> or professional:<materialId>@<version>; an imported series adds @<importId>. Two series of one instrument never share a file.
    """
    series: list[str]
    """
    The seriesId of each selected series whose rows are in this file (none for research rows and professional materials).
    """
    artifact: Artifact | None
    rows: Annotated[int, Field(ge=0)]
    instruments: Annotated[int, Field(ge=0)]
    columns: list[str]
    range: TimeRange | None
    sources: list[SourceRef]
    path: str | None
    """
    Set when the export went to a destination folder.
    """
    layout: Literal["canonical_long", "raw_partition"] = "canonical_long"
    """
    canonical_long: standard multi-instrument long table; raw_partition: single-instrument partition file with raw store columns.
    """
    instrumentId: str | None = None
    """
    Set on raw_partition files to identify the single instrument stored in the partition.
    """
    timeframe: str | None = None
    """
    Set on raw_partition bar files to identify the stored bar timeframe.
    """
    timeUnit: Literal["ns", "ms"] | None = None
    """
    Timestamp unit of the ``time`` column on raw_partition files (``ns`` for epoch nanoseconds).
    """


class Gap1(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    instrumentId: str
    seriesId: str | None
    gap: Gap


class Failure1(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    instrumentId: str
    seriesId: str
    """
    The series left out; the instrument's other series are still written.
    """
    problem: Problem


class ExportResult(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    files: list[File]
    gaps: Annotated[list[Gap1], Field(max_length=2000)]
    failures: Annotated[list[Failure1], Field(max_length=200)]


class ImportSpec(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    kind: Literal["bars"] | None = None
    """
    Price bars, the only kind Market imports.
    """
    name: Annotated[str | None, Field(max_length=128)] = None
    market: str | None = None
    """
    Market code or crypto venue of the codes in the file.
    """
    codeColumn: str | None = None
    symbol: str | None = None
    """
    When the file holds one instrument.
    """
    timeframe: Annotated[str | None, Field(pattern="^[1-9][0-9]*(s|m|h|d|w|M|mo|y)$")] = None
    """
    s seconds, m minutes, h hours, d days, w weeks, M or mo calendar months, y calendar years; aligned UTC unless instrument calendar specifies otherwise
    """
    timezone: str | None = None
    """
    IANA zone of date/time columns without offset.
    """
    columns: dict[str, str] | None = None
    """
    Market column name (time, open, high, low, close, volume) to file column name.
    """
    fileNameCode: Annotated[str | None, Field(max_length=256)] = None
    """
    Regular expression with one capture group that takes the code from each file name when the files have no code column (^([A-Z.]+)_ takes AAPL from AAPL_1min_2024.csv).
    """


UnmatchedItem = TypeAliasType("UnmatchedItem", Annotated[str, Field(max_length=32)])


class RejectedRow(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    line: int
    reason: Annotated[str, Field(max_length=200)]


class WriteDataResult(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    importId: str | None
    rows: Annotated[int, Field(ge=0)]
    instruments: Annotated[int, Field(ge=0)]
    matched: Annotated[int, Field(ge=0)]
    unmatched: Annotated[list[UnmatchedItem], Field(max_length=50)]
    rejectedRows: Annotated[list[RejectedRow], Field(max_length=20)]
    deletedBytes: Annotated[int, Field(ge=0)]
    rejectedCount: Annotated[int, Field(ge=0)]
    unmatchedCount: Annotated[int, Field(ge=0)]


class ReadSourceInput1(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    view: Literal["list"]
    cursor: str | None = None


class ReadSourceInput2(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    view: Literal["selection"]
    market: str | None = None


class ReadSourceInput3(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    view: Literal["details"]
    source: Annotated[str, Field(max_length=64, min_length=1)]


class Source(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    source: SourceRef
    state: Literal["working", "untested", "not_configured", "rate_limited", "failing", "unsubscribed", "off"]
    """
    untested: on and set up, but no test and no request has reached it since Market started.
    """
    problem: Problem | None
    keyConfigured: bool | None
    paid: bool
    enabled: bool
    role: Literal["preferred", "supplement", "disabled"] | None = None
    defaultRole: Literal["preferred", "supplement"] | None = None
    usageBilled: bool = False
    hasCompetingOverlap: bool = False
    category: Literal["equities", "crypto", "fx_local", "paid", "reference"] | None = None
    openTarget: str
    """
    objectId for the Market panel: source:<sourceId>.
    """


class SelectionItem(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    market: str
    kind: str
    source: SourceRef | None
    reason: Annotated[str, Field(max_length=200)]
    """
    Why this source ranks first, in words.
    """
    timeframes: Literal["daily", "intraday"] | None = None


class WouldUseItem(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    market: str
    kind: str
    reason: Annotated[str, Field(max_length=200)]


Add = TypeAliasType("Add", Annotated[str, Field(max_length=200)])


class FailedItem(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    check: Annotated[str, Field(max_length=64)]
    detail: Annotated[str, Field(max_length=300)]


class Test(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    source: str
    latencyMs: Annotated[int | None, Field(ge=0)]
    """
    Round trip of the source's sample request in milliseconds (median when several requests ran); null when the source was not reached.
    """
    unreachable: (
        Literal[
            "timeout",
            "http_error",
            "key_missing",
            "key_rejected",
            "local_program_off",
            "network_unreachable",
            "rate_limited",
        ]
        | None
    )
    """
    Why the sample request did not get through: timeout; http_error with httpStatus (451 and 403 are regional blocks); key_missing for a source that needs a key none is set for; key_rejected; local_program_off for IB Gateway or Futu OpenD not running; network_unreachable when no source answers; rate_limited.
    """
    httpStatus: int | None
    passed: Annotated[int, Field(ge=0)]
    failed: Annotated[list[FailedItem], Field(max_length=20)]


class WriteSourceResult(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    tests: Annotated[list[Test], Field(max_length=100)]
    changed: bool


class Setting(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    name: Annotated[str, Field(pattern="^[a-z][a-zA-Z0-9_]*$")]
    label: str
    type: Literal["string", "integer", "boolean", "choice"]
    choices: list[str] | None = None
    secret: bool
    required: bool
    multiline: bool = False
    default: str | int | bool | None = None


class SourceScope(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    markets: list[str] | None = None
    venues: list[str] | None = None
    assetClasses: list[str] | None = None
    marketTypes: list[str] | None = None


BasisRowsAdditionalProperty = TypeAliasType(
    "BasisRowsAdditionalProperty", Annotated[int, Field(ge=1)]
)


class Archive(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    unit: Literal["month", "day"]
    """
    One file holds one month or one day of this period.
    """
    from_: Annotated[date_aliased, Field(alias="from")]
    """
    First file's date in dayZone.
    """
    until: date_aliased | None
    """
    Date in dayZone the files stop at (exclusive); null while they continue.
    """
    publishDelay: str
    """
    ISO-8601 duration after the month or day ends before its file is out.
    """
    dayZone: Annotated[str, Field(pattern="^[+-][0-9]{2}:[0-9]{2}$")]
    """
    Where the source's files cut days and months (OKX: +08:00).
    """
    priceBases: Annotated[list[Literal["last", "mark", "index", "premium"]], Field(min_length=1)]


class Period(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    timeframe: Annotated[str, Field(pattern="^[1-9][0-9]*(s|m|h|d|w|M|mo|y)$")]
    """
    s seconds, m minutes, h hours, d days, w weeks, M or mo calendar months, y calendar years; aligned UTC unless instrument calendar specifies otherwise
    """
    depth: str
    """
    ISO-8601 duration back from now (P30D) or a fixed start date.
    """
    requestRows: Annotated[int | None, Field(ge=1)] = None
    """
    Rows one API request gives.
    """
    basisRows: dict[str, BasisRowsAdditionalProperty] | None = None
    """
    Rows one API request gives for a price basis that pages differently (OKX mark and index: 100).
    """
    archives: list[Archive] | None = None
    """
    Files the source keeps for this period. Market asks month files, then day files, then the API (depth and requestRows describe the API); history is then asked with archive naming one file.
    """
    synthesizedFrom: Literal["trades", "quotes"] | None = None
    """
    Optional: indicates this period is synthesized on-the-fly from a tick stream rather than natively served.
    """
    downloadBytesPerDay: Annotated[int | None, Field(ge=0)] = None
    """
    Optional: estimated upstream download traffic in bytes per day (used to separate traffic from disk size and estimate ETA).
    """
    diskBytesPerDay: Annotated[int | None, Field(ge=0)] = None
    """
    Optional: estimated on-disk Parquet storage size in bytes per day after aggregation/compression.
    """
    requestsPerDay: Annotated[int | None, Field(ge=1)] = None
    """
    Optional: estimated HTTP requests required per archived day (e.g. 24 hourly files/day for Dukascopy).
    """


class DerivedMetric(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    key: DerivedIdentifier
    """
    Unique metric key within this provider (^[a-z][a-z0-9_-]{0,63}$).
    """
    label: Annotated[str, Field(min_length=1, max_length=120)]
    """
    Human-readable metric label.
    """
    unit: Annotated[str | None, Field(max_length=32)] = None
    """
    Optional display unit (e.g. %, USD, score, count).
    """
    binding: Literal["instrument", "asset", "global"] = "instrument"
    """
    Attachment tier: exact instrument, normalized underlying asset (crypto default), or global.
    """
    assetClasses: list[str] | None = None
    """
    Eligible assetClasses for asset (or instrument) binding; FX is never matched for asset binding.
    """
    assets: list[str] | None = None
    """
    Supported normalized underlying asset codes (e.g. ['BTC', 'ETH']); null/empty matches any asset in assetClasses.
    """
    baseAliases: dict[str, str] | None = None
    """
    Optional source override mapping raw uppercase contract base (e.g. '1000SHIB', 'XBT') to normalized asset code.
    """
    defaultStyle: Literal["line", "histogram", "area"] = "line"
    """
    Suggested default plot style.
    """
    periods: list[Period | Timeframe] | None = None
    """
    Optional metric-specific periods; falls back to the enclosing coverage row's periods when omitted.
    """
    live: Literal["none", "realtime", "delayed"] | None = None
    """
    Optional metric-specific live mode; falls back to the enclosing coverage row's live mode when omitted.
    """
    description: Annotated[str | None, Field(max_length=300)] = None
    """
    Optional short description of what this metric measures.
    """


class Row(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    scope: SourceScope
    kind: str
    periods: list[Period] | None = None
    live: Literal["realtime", "delayed", "none"]
    liveLimit: int | None = None
    publishDelay: str | None = None
    """
    ISO-8601 duration after a period closes before it is published (Alpaca free: PT15M).
    """
    historyRole: Literal["bulk", "recent_only"] | None = "bulk"
    """
    recent_only: realtime, quotes and recent gap filling only (IB, Futu); never used for long history.
    """
    delisted: bool | None = False
    """
    Includes delisted instruments.
    """
    pointInTime: bool | None = False
    """
    Research kinds: publishes rows with their own publication times rather than only the current values.
    """
    statutoryLag: bool | None = False
    """
    Research kinds: source lacks reliable historical announcement timestamps and applies statutory filing deadlines.
    """
    completeness: Literal["full", "partial"] | None = None
    """
    Financials: whether the source supplies full 3-statement coverage or a partial subset.
    """
    livePeriods: list[Timeframe] | None = None
    """
    Base periods the live stream carries (default: every declared period). Market subscribes the finest one dividing the series period, so one instrument has one upstream whatever periods are open.
    """
    priceBases: list[Literal["last", "mark", "index", "premium"]] | None = None
    """
    Price bases supported by this coverage row (default: ["last"]).
    """
    metrics: list[DerivedMetric] | None = None
    """
    derived_value only: metrics offered by this provider under this coverage row.
    """
    granularity: Literal["tick", "periodic"] | None = None
    """
    Dual-granularity capabilities (e.g. liquidations): 'tick' for raw event streams/history, 'periodic' for bucketed history.
    """


class SourceCoverage(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    rows: list[Row]
    concurrency: Annotated[int, Field(ge=1)]
    requestsPerMinute: int | None
    plan: str | None
    """
    What the configured key gives, in words (Free, Basic, ...).
    """
    requestsPerDay: int | None
    subscriptionsPerConnection: int | None
    """
    Live subscriptions one upstream connection carries.
    """

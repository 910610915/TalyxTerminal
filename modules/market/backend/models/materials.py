"""Market professional materials, stock terms, and read/research output models."""

from __future__ import annotations

from datetime import date as date_aliased
from typing import Annotated, Any, Literal

from pydantic import ConfigDict, Field, RootModel
from talyx_sdk.declare import Model
from typing_extensions import TypeAliasType

from .core import (
    CoverageItem,
    Decimal,
    Instrument,
    Problem,
    Quote,
    SeriesPage,
    SourceRef,
    TimestampNs,
)
from .operations import (
    DataKindRef,
    ExportResult,
    FetchResult,
    ImportSpec,
    WriteDataResult,
    WriteSourceResult,
)
from .sources import Availability, Coverage, OptionRow, TimePoint1, TimePoint2


class Descriptor(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    name: Annotated[str, Field(min_length=1)]
    kind: Literal["instrument_terms", "quote_set", "instrument_definitions"]
    sourceId: Annotated[str, Field(min_length=1)]
    sourceVersion: Annotated[str, Field(min_length=1)]
    availability: Availability
    formatVersion: Literal["talyx.market.professional.v1"]
    coverage: Coverage


class File2(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    role: Literal["source", "rows", "source_response"]
    filename: Annotated[str, Field(min_length=1)]
    sha256: Annotated[str, Field(pattern="^[0-9a-f]{64}$")]
    byteSize: Annotated[int, Field(ge=0)]
    rowCount: Annotated[int, Field(ge=0)]
    format: Literal["json", "csv"]


class Material(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    materialId: Annotated[str, Field(min_length=1)]
    version: Annotated[str, Field(pattern="^[0-9a-f]{64}$")]
    name: Annotated[str, Field(min_length=1)]
    kind: Literal["instrument_terms", "quote_set", "instrument_definitions"]
    sourceId: Annotated[str, Field(min_length=1)]
    sourceVersion: Annotated[str, Field(min_length=1)]
    acquiredAt: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """
    availability: Availability
    formatVersion: Literal["talyx.market.professional.v1"]
    files: list[File2]
    coverage: Coverage


class ListInput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    kind: Literal["instrument_terms", "quote_set", "instrument_definitions"] | None = None
    sourceId: Annotated[str | None, Field(min_length=1)] = None
    instrument: dict[str, Any] | None = None
    limit: Annotated[int | None, Field(ge=1, le=200)] = None
    after: str | None = None


class ListOutput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    materials: list[Material]
    hasMore: bool
    nextAfter: str | None


class ReadInput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    materialId: Annotated[str, Field(min_length=1)]
    version: Annotated[str, Field(pattern="^[0-9a-f]{64}$")]
    instrument: dict[str, Any] | None = None
    quoteType: Annotated[str | None, Field(min_length=1)] = None
    limit: Annotated[int | None, Field(ge=1, le=200)] = None
    after: str | None = None


UnresolvedTerm = TypeAliasType("UnresolvedTerm", Annotated[str, Field(min_length=1)])


class InstrumentDefinitionRow(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    definitionId: Annotated[str, Field(min_length=1)]
    instrument: dict[str, Any]
    effectiveFrom: TimePoint1 | TimePoint2 | None
    effectiveUntil: TimePoint1 | TimePoint2 | None
    sourceExpiry: TimePoint1 | TimePoint2 | None = None
    sourceFields: dict[str, Any]
    unresolvedTerms: list[UnresolvedTerm]


class StockPriceMap(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    scale: str
    offset: str
    maxError: str


class StockSession(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    sessionDate: date_aliased
    openAt: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """
    closeAt: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """
    priceMap: StockPriceMap
    rawOHLC: list[str]
    adjustedOHLC: list[str]
    rawReference: str | None
    rawLower: str | None
    rawUpper: str | None
    lower: str | None
    upper: str | None
    priceIncrement: str
    priceLimitEvidence: str
    rawVolume: str
    adjustedVolume: str
    rawPriceIncrement: str
    sourceOHLC: list[str]
    rawRestorationFactor: str


class OrderSize(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    minimum: float
    increment: float
    oddLotSellOnly: bool
    oddLotSellAll: bool
    effectiveFrom: str
    evidence: str


class Settlement(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    sellAfterTradingDays: int
    calendarId: str
    evidence: str


class Commission(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    rate: str
    perShare: str
    minimum: str
    maximumRate: str | None
    assumption: str
    evidence: str


class Tax(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    effectiveFrom: str
    effectiveUntil: str | None
    buyRate: str
    sellRate: str
    roundUpTo: str | None
    taxCurrency: str
    evidence: str


class CorporateAction(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    factId: str
    rowVersion: str
    assetId: str
    effectiveTime: str
    actionType: Literal["split", "dividend"]
    ratio: float | None = None
    amount: float | None = None
    currency: str | None
    exDate: str
    recordDate: str | None
    paymentDate: str | None
    listingDate: str | None
    publishedAt: str | None
    sourceRecord: dict[str, str]


class ProfessionalMaterials(RootModel[Any]):
    root: Any


class StockTerms(RootModel[Any]):
    root: Any


class FetchOutput(RootModel[FetchResult]):
    root: FetchResult


class ExportOutput(RootModel[ExportResult]):
    root: ExportResult


Path = TypeAliasType("Path", Annotated[str, Field(max_length=1024, min_length=1)])


class Operation(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    op: Literal["import"]
    spec: ImportSpec | None = None
    paths: Annotated[list[Path], Field(max_length=200, min_length=1)]
    """
    Absolute or workspace-relative CSV or Parquet files; one import spec for all of them.
    """


class Operation1(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    op: Literal["delete"]
    environment: Literal["production", "testnet", "demo"] = "production"
    """Environment of stored source series to delete."""
    symbols: Annotated[list[str] | None, Field(max_length=5000)] = None
    kinds: Annotated[list[DataKindRef] | None, Field(max_length=20)] = None
    importId: str | None = None
    sourceId: str | None = None
    """
    Delete everything stored from this source (e.g. after unsubscribing).
    """


class ImportFolder(Model):
    op: Literal["import"]
    folder: Path
    spec: ImportSpec | None = None


class WriteDataInput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    operation: Operation | ImportFolder | Operation1


class WriteDataOutput(RootModel[WriteDataResult]):
    root: WriteDataResult


class Operation2(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    op: Literal["enable"]
    source: str


class Operation3(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    op: Literal["disable"]
    source: str


class Operation4(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    op: Literal["configure"]
    source: str
    settings: dict[str, str | int | bool | None]


class Operation5(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    op: Literal["test"]
    sources: Annotated[list[str], Field(max_length=30, min_length=1)]
    sample: str | None = None


class Operation6(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    op: Literal["reconnect"]
    source: str


class Operation7(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    op: Literal["test_all"]


class Operation8(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    op: Literal["set_role"]
    source: str
    role: Literal["preferred", "supplement", "disabled"]


class WriteSourceInput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    operation: Operation2 | Operation3 | Operation4 | Operation5 | Operation6 | Operation7 | Operation8


class WriteSourceOutput(RootModel[WriteSourceResult]):
    root: WriteSourceResult


Venue = TypeAliasType("Venue", Annotated[str, Field(max_length=64, min_length=1)])


AssetClass = TypeAliasType("AssetClass", Annotated[str, Field(max_length=32, min_length=1)])


InstrumentId1 = TypeAliasType("InstrumentId1", Annotated[str, Field(max_length=80, min_length=1)])


class Redirect(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    from_: Annotated[str, Field(alias="from")]
    to: str


class MissingItem(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    instrumentId: str
    candidates: Annotated[list[Instrument], Field(max_length=10)]


class Fees(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    maker: Annotated[str, Field(pattern="^-?(0|[1-9][0-9]*)(\\.[0-9]+)?$")]
    """
    Exact decimal, no exponent or binary floating point conversion
    """
    taker: Annotated[str, Field(pattern="^-?(0|[1-9][0-9]*)(\\.[0-9]+)?$")]
    """
    Exact decimal, no exponent or binary floating point conversion
    """
    basis: Literal["venue_metadata", "market_fee_table"]


UnavailableAdditionalProperty = TypeAliasType(
    "UnavailableAdditionalProperty", Annotated[str, Field(max_length=300)]
)


class DataReadOutput(RootModel[SeriesPage]):
    root: SeriesPage


Capability = TypeAliasType("Capability", Annotated[str, Field(max_length=64, min_length=1)])


class DataCoverageOutput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    instrumentId: str
    items: list[CoverageItem]


class Item1(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    instrumentId: str
    quote: Quote | None
    problem: Problem | None


class QuotesCurrentOutput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    receivedAt: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """
    items: list[Item1]


class QuotesOptionChainOutput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    rows: list[OptionRow]
    expiries: list[TimestampNs]
    underlyingPrice: Decimal | None
    nextCursor: str | None
    environment: Literal["production", "testnet", "demo"]
    asOf: Annotated[str, Field(pattern="^(0|[1-9][0-9]*)$")]
    """
    Unix epoch nanoseconds as a decimal string
    """


Metric = TypeAliasType("Metric", Annotated[str, Field(max_length=256)])


class CoverageItem1(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    instrumentId: str
    start: TimestampNs | None
    end: TimestampNs | None
    source: SourceRef | None
    problem: Problem | None
    revision: Annotated[int, Field(ge=0)] = 0
    identityRevision: Annotated[int, Field(ge=0)] = 0


class ResearchReadOutput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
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
    ]
    columns: dict[str, list[Any]]
    coverage: list[CoverageItem1]
    unmapped: Annotated[int, Field(ge=0)]
    note: str | None
    """
    Source limitation in words, e.g. a member list with survivorship bias.
    """
    nextCursor: str | None


class Kind(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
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
    ]
    source: SourceRef | None
    instruments: Annotated[int, Field(ge=0)]
    start: TimestampNs | None
    end: TimestampNs | None


class Indice(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    index: Instrument
    source: SourceRef
    start: TimestampNs | None
    end: TimestampNs | None
    pointInTime: bool
    survivorshipBias: bool
    note: str | None


class ResearchDescribeOutput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    kinds: list[Kind]
    indices: list[Indice]

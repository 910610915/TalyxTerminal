"""Platform external signal channel and trigger-stream declarations."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated, Literal

from pydantic import Field
from talyx_sdk.declare import Model

from .. import services as s
from ._common import Empty, Json, module

# ── external signals ─────────────────────────────────────────────────────────

SignalChannelKind = Literal["webhook", "websocket", "sse"]
SignalAuthMode = Literal["none", "bearer", "header", "hmac_sha256", "body_secret", "query_token"]
SignalDedupMode = Literal["header_only", "payload_id"]
SignalChannelState = Literal["listening", "connecting", "connected", "reconnecting", "disabled", "error"]
SignalListenerState = Literal["listening", "port_conflict", "stopped"]
SignalAuditOutcome = Literal["accepted", "duplicate", "rejected", "connected", "disconnected", "reconnecting", "error", "info"]


class SignalListenerStatus(Model):
    configuredPort: int
    boundPort: int | None = None
    state: SignalListenerState
    problem: str | None = None
    hasEnabledWebhooks: bool = False


class SignalChannel(Model):
    channelId: str
    name: str
    kind: SignalChannelKind
    enabled: bool
    state: SignalChannelState
    problem: str | None = None
    lastReceivedAt: int | None = None
    configured: bool
    hasSecret: bool = False
    webhookUrl: str | None = None
    authMode: SignalAuthMode
    headerName: str | None = None
    secretField: str | None = None
    dedupMode: SignalDedupMode = "header_only"
    rateLimitPerMin: int | None = None
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    subscribeMessage: str | None = None
    lastEventId: str | None = None
    createdAt: str
    updatedAt: str
    revision: int


class SignalConfigureInput(Model):
    operation: Literal["create", "update", "delete", "rotate_secret", "clear_records"]
    channelId: Annotated[str, Field(min_length=1, max_length=80)] | None = None
    name: Annotated[str, Field(min_length=1, max_length=80)] | None = None
    kind: SignalChannelKind | None = None
    enabled: bool | None = None
    authMode: SignalAuthMode | None = None
    headerName: Annotated[str, Field(min_length=1, max_length=100)] | None = None
    secretField: Annotated[str, Field(min_length=1, max_length=64)] | None = None
    dedupMode: SignalDedupMode | None = None
    rateLimitPerMin: Annotated[int, Field(ge=1, le=600)] | None = None
    url: Annotated[str, Field(min_length=1, max_length=2000)] | None = None
    headers: dict[str, str] | None = None
    subscribeMessage: Annotated[str, Field(max_length=8192)] | None = None
    secret: Annotated[str, Field(max_length=2500)] | None = None
    clearSecret: bool = False


class SignalConfigureResult(Model):
    channel: SignalChannel | None = None
    channels: list[SignalChannel]
    secret: str | None = None
    """Returned once on inbound webhook create or rotate_secret; null in all other responses."""
    clearedCount: int | None = None


class SignalChannelRef(Model):
    channelId: Annotated[str, Field(min_length=1, max_length=80)]


class SignalSimulateInput(Model):
    channelId: Annotated[str, Field(min_length=1, max_length=80)]
    payload: Json
    contentType: Literal["json", "text"] = "json"


class SignalSimulateResult(Model):
    ok: bool
    channelId: str
    accepted: int
    duplicates: int
    ids: list[str]
    seqs: list[int]
    message: str


class SignalTestResult(Model):
    ok: bool
    channelId: str
    kind: SignalChannelKind
    latencyMs: int | None = None
    status: int | None = None
    signalId: str | None = None
    seq: int | None = None
    message: str


class SignalRecord(Model):
    seq: int
    signalId: str
    channelId: str
    channelName: str
    dedupKey: str | None = None
    receivedAt: int
    eventTime: int
    expiresAt: int | None = None
    contentType: Literal["json", "text"]
    payload: Json
    payloadTruncated: bool = False
    payloadOffset: int | None = None
    totalPayloadChars: int | None = None
    nextPayloadOffset: int | None = None


class SignalReadInput(Model):
    channelId: Annotated[str, Field(min_length=1, max_length=80)] | None = Field(
        None,
        description="Optional signal channel ID filter; omit to read across all channels.",
    )
    since: int | None = Field(None, description="Inclusive start eventTime in UTC milliseconds.")
    until: int | None = Field(None, description="Inclusive end eventTime in UTC milliseconds.")
    afterSeq: Annotated[int, Field(ge=0)] | None = Field(
        None,
        description="Return records strictly after this sequence number (for ascending pagination).",
    )
    beforeSeq: Annotated[int, Field(ge=1)] | None = Field(
        None,
        description="Return records strictly before this sequence number (for descending pagination with order='desc').",
    )
    seq: Annotated[int, Field(ge=1)] | None = Field(
        None,
        description="Fetch a single signal record by exact sequence number. Combine with payloadOffset to read payloads larger than 14,000 characters in lossless slices.",
    )
    order: Literal["asc", "desc"] = Field(
        "asc",
        description="Sort order by sequence number: 'asc' (oldest first) or 'desc' (newest first).",
    )
    payloadOffset: Annotated[int, Field(ge=0)] = Field(
        0,
        description="Character offset when reading a single large payload with seq (returns up to 14,000 characters plus totalPayloadChars and nextPayloadOffset).",
    )
    cursor: Annotated[str, Field(min_length=1, max_length=40)] | None = Field(
        None,
        description="Continuation cursor from a previous response's nextCursor.",
    )
    limit: Annotated[int, Field(ge=1, le=500)] = Field(
        100,
        description="Maximum number of records to return per page (1-500).",
    )


class SignalReadOutput(Model):
    items: list[SignalRecord]
    nextCursor: str | None = None
    truncated: bool = False


class SignalLogInput(Model):
    channelId: Annotated[str, Field(min_length=1, max_length=80)] | None = None
    outcome: SignalAuditOutcome | None = None
    beforeId: Annotated[int, Field(ge=1)] | None = None
    cursor: Annotated[str, Field(min_length=1, max_length=40)] | None = None
    limit: Annotated[int, Field(ge=1, le=200)] = 50


class SignalAuditEntry(Model):
    id: int
    timestamp: int
    channelId: str | None
    channelName: str | None
    direction: Literal["inbound", "outbound", "system"]
    outcome: SignalAuditOutcome
    code: str
    detail: str
    statusCode: int | None = None


class SignalLogOutput(Model):
    entries: list[SignalAuditEntry]
    nextCursor: str | None = None


class SignalEventsParams(Model):
    channelId: Annotated[str, Field(min_length=1, max_length=80)] | None = Field(
        None,
        description="Optional signal channel ID to subscribe to; omit to receive signals from all enabled channels.",
    )


class SignalChannelChange(Model):
    kind: Literal["created", "updated", "deleted", "state"]
    channelId: str
    channel: SignalChannel | None = None


@module.action("signals.status", effects=["read"], examples=[{}])
async def signals_status(input: Empty, call) -> SignalListenerStatus:
    """Inspect the dedicated loopback webhook listener port and status."""
    return await s.HOST.signals.status()


@module.action("signals.channels", effects=["read"], examples=[{}])
async def signals_channels(input: Empty, call) -> list[SignalChannel]:
    """List configured external signal channels and their live connection state without exposing secrets."""
    return await s.HOST.signals.channels(is_ai=call.caller.get("origin") == "ai")


@module.action(
    "signals.configure",
    effects={
        "path": "operation",
        "branches": {
            "create": {"effects": ["write"]},
            "update": {"effects": ["write"], "target": "channelId"},
            "rotate_secret": {"effects": ["write"], "target": "channelId"},
            "clear_records": {"effects": ["delete"], "target": "channelId"},
            "delete": {"effects": ["delete"], "target": "channelId"},
        },
    },
    callers=["user"],
)
async def signals_configure(input: SignalConfigureInput, call) -> SignalConfigureResult:
    """Create, update, rotate credentials for, clear stored records of, or delete an external signal channel (user only)."""
    return await s.HOST.signals.configure(input.model_dump(exclude_unset=True))


@module.action("signals.test", effects=["external"], examples=[{"channelId": "sig_12345678"}])
async def signals_test(input: SignalChannelRef, call) -> SignalTestResult:
    """Dry-run probe of an inbound webhook (verifies listener, secret, and auth without storing or broadcasting a signal) or remote handshake probe of an outbound WS/SSE channel."""
    return await s.HOST.signals.test(input.channelId)


@module.action(
    "signals.simulate",
    effects=["write"],
    callers=["user"],
    examples=[{"channelId": "sig_12345678", "payload": {"event": "ping"}, "contentType": "json"}],
)
async def signals_simulate(input: SignalSimulateInput, call) -> SignalSimulateResult:
    """Inject a user-authored simulated signal into a channel, storing it and triggering subscribed charts and active bots (user only)."""
    return await s.HOST.signals.simulate(
        channel_id=input.channelId,
        payload=input.payload,
        content_type=input.contentType,
    )


@module.action("signals.read", effects=["read"], examples=[{"channelId": "sig_12345678", "order": "desc", "limit": 20}])
async def signals_read(input: SignalReadInput, call) -> SignalReadOutput:
    """Read stored external signals with ascending/descending order, time/sequence filters, and single-record character slicing via seq + payloadOffset for payloads larger than 14,000 characters."""
    return await s.HOST.signals.read(
        channel_id=input.channelId,
        since=input.since,
        until=input.until,
        after_seq=input.afterSeq,
        before_seq=input.beforeSeq,
        seq=input.seq,
        order=input.order,
        payload_offset=input.payloadOffset,
        cursor=input.cursor,
        limit=input.limit,
        is_ai=call.caller.get("origin") == "ai",
    )


@module.action("signals.log", effects=["read"], examples=[{"limit": 50}])
async def signals_log(input: SignalLogInput, call) -> SignalLogOutput:
    """Read redacted external signal ingestion and connection audit logs."""
    return await s.HOST.signals.log(
        channel_id=input.channelId,
        outcome=input.outcome,
        before_id=input.beforeId,
        cursor=input.cursor,
        limit=input.limit,
        is_ai=call.caller.get("origin") == "ai",
    )


@module.stream("signals.events", cursor=True, trigger=True)
async def signals_events(params: SignalEventsParams, call, cursor=None) -> AsyncIterator[SignalRecord]:
    """External signal stream. Without a cursor, emits only new signals arriving from now on; with a cursor, catches up by sequence number."""
    async for record, next_cursor in s.HOST.signals.events(params.channelId, cursor):
        yield record, next_cursor


@module.stream("signals.changes")
async def signals_changes(params: Empty, call) -> AsyncIterator[SignalChannelChange]:
    """Channel creation, update, deletion, and outbound connection state changes."""
    async for change in s.HOST.signals.changes():
        yield change

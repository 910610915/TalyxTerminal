"""Platform notification channel and toast/banner declarations."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated, Literal

from pydantic import Field
from talyx_sdk.declare import Model

from .. import services as s
from ._common import Empty, Json, module

# ── notifications ────────────────────────────────────────────────────────────

ChannelKind = Literal["telegram", "feishu", "discord", "dingtalk", "webhook"]
ClearableCredential = Literal["secret", "headers"]


class ChannelSettings(Model):
    chatId: Annotated[str, Field(min_length=1)] | None = None
    """Telegram only: the chat the bot writes to."""
    keyword: Annotated[str, Field(max_length=200)] | None = None
    """DingTalk only: optional security keyword included in sent messages."""
    template: Annotated[str, Field(max_length=16_384)] | None = None
    """Custom webhook only: optional JSON object template using {{title}}, {{body}}, {{text}}, {{producer}}, {{timestamp}}."""


class ChannelCredentials(Model):
    token: Annotated[str, Field(min_length=1)] | None = None
    webhook: Annotated[str, Field(min_length=1)] | None = None
    secret: Annotated[str, Field(min_length=1)] | None = None
    headers: dict[str, str] | None = None
    """Custom webhook only: optional HTTP request headers stored in the system credential store."""


class LastDelivery(Model):
    producer: str
    notificationId: str
    status: str
    error: str | None
    updatedAt: str


class Channel(Model):
    id: str
    kind: ChannelKind
    name: str
    enabled: bool
    revision: int
    configured: bool
    """Whether its credentials are stored (they are never read back)."""
    configuredCredentials: list[str] = Field(default_factory=list)
    """Names of stored credential fields for this channel (never their values)."""
    settings: dict[str, str]
    credentialMask: str | None
    lastDelivery: LastDelivery | None


class ChannelSave(Model):
    operation: Literal["save"]
    channelId: str | None
    """None for a new channel."""
    expectedRevision: int | None
    kind: ChannelKind
    name: Annotated[str, Field(min_length=1)]
    enabled: bool
    settings: ChannelSettings
    credentials: ChannelCredentials | None = None
    """Left out to keep stored credentials; when editing the same kind, supplied fields merge onto stored ones."""
    clearCredentials: list[ClearableCredential] | None = None
    """Optional credential fields to remove when editing (secret or headers)."""


class ChannelDelete(Model):
    operation: Literal["delete"]
    channelId: str
    expectedRevision: int


class ChannelId(Model):
    channelId: Annotated[str, Field(min_length=1)]


class Navigation(Model):
    workspaceId: Annotated[str, Field(min_length=1)]
    panel: Annotated[str, Field(min_length=1)]
    """A panel type of the sender (``module.panel``)."""
    state: dict[str, Json]


class NotificationSend(Model):
    notificationId: Annotated[str, Field(min_length=1)]
    """Chosen by the sender; sending the same id and content again is answered with the first delivery."""
    channelIds: Annotated[list[Annotated[str, Field(min_length=1)]], Field(min_length=1)]
    title: Annotated[str, Field(min_length=1, max_length=200)]
    body: Annotated[str, Field(max_length=20_000)]
    navigation: Navigation | None = None


class ChannelDelivery(Model):
    channelId: str
    status: Literal["pending", "sending", "sent", "failed", "unknown", "cancelled"]
    attempts: int
    createdAt: str
    updatedAt: str
    error: str | None
    truncated: bool


class Delivery(Model):
    producer: str
    notificationId: str
    deliveries: list[ChannelDelivery]


class NotificationId(Model):
    notificationId: Annotated[str, Field(min_length=1)]


class Toast(Model):
    title: Annotated[str, Field(min_length=1, max_length=200)]
    message: Annotated[str, Field(max_length=4000)]
    navigation: Navigation | None = None
    """Where clicking it leads (notifications.activated reports the click)."""
    silent: bool = False
    """Suppress the system's default notification sound."""


class Activated(Model):
    id: str
    navigation: Navigation


class InAppBanner(Model):
    id: str
    module: str
    moduleName: str
    workspaceId: str | None = None
    title: str
    message: str
    createdAt: str
    navigation: Navigation | None = None


@module.action("notifications.channels", effects=["read"], examples=[{}])
async def notifications_channels(input: Empty, call) -> list[Channel]:
    """The user's notification channels (Telegram, Feishu, Discord, DingTalk, Custom Webhook); credentials are never returned."""
    return await s.HOST.notifications.channels()


@module.action("notifications.configure", effects=["write"], callers=["user"])
async def notifications_configure(input: ChannelSave | ChannelDelete, call) -> list[Channel]:
    """Add, change or delete a notification channel (the user only)."""
    return await s.HOST.notifications.configure(channel_args(input))


def channel_args(input: ChannelSave | ChannelDelete) -> dict:
    """The service's arguments: settings and credentials hold only the fields given (a Telegram save has no webhook, a
    Discord one no chat ID), and credentials left out keep the stored ones."""
    args = input.model_dump()
    if isinstance(input, ChannelSave):
        args["settings"] = input.settings.model_dump(exclude_none=True)
        if input.credentials is None:
            args.pop("credentials")
        else:
            args["credentials"] = input.credentials.model_dump(exclude_none=True)
        if input.clearCredentials is None:
            args.pop("clearCredentials")
    return args


@module.action("notifications.test", effects=["external"], callers=["user", "ai"], examples=[{"channelId": "my-channel"}])
async def notifications_test(input: ChannelId, call) -> Delivery:
    """Send a test message on one channel and wait (up to 25 s) for its receipt."""
    return await s.HOST.notifications.test(input.channelId)


@module.action("notifications.send", effects=["external"], examples=[{"notificationId": "daily-report", "channelIds": ["my-channel"], "title": "Daily report", "body": "Your report is ready."}])  # i18n: ignore (AI contract)
async def notifications_send(input: NotificationSend, call) -> Delivery:
    """Send a notification on configured channels. Delivery is durable and retried; read_delivery reports it."""
    return await s.HOST.send_notification(call.caller, input.model_dump(exclude_none=True))


@module.action("notifications.read_delivery", effects=["read"], examples=[{"notificationId": "daily-report"}])
async def notifications_read_delivery(input: NotificationId, call) -> Delivery:
    """How a notification this module sent was delivered, per channel."""
    return await s.HOST.notifications.read_delivery(s.HOST.calling_module(call.caller), input.notificationId)


@module.action("notifications.toast", effects=["write"], examples=[{"title": "Daily report", "message": "Your report is ready."}])  # i18n: ignore (AI contract)
async def notifications_toast(input: Toast, call) -> Empty:
    """Show a desktop notification and, when enabled, an in-app notification banner."""
    await s.HOST.toast(call.caller, input.model_dump(exclude_none=True))
    return {}


@module.stream("notifications.activated")
async def notifications_activated(params: Empty, call) -> AsyncIterator[Activated]:
    """The user clicked a toast that leads somewhere."""
    async for event in s.HOST.toast_clicks():
        yield event


@module.stream("notifications.banners")
async def notifications_banners(params: Empty, call) -> AsyncIterator[InAppBanner]:
    """In-app notification banners broadcast for enabled workspaces and modules."""
    async for banner in s.HOST.banner_events():
        yield banner

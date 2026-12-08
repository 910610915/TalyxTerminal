"""Notifications: outbound push channels with durable, idempotent deliveries, and Windows desktop toasts."""

from __future__ import annotations

from talyx_sdk.network import await_network_route

from .adapters import (
    ADAPTERS,
    FORBIDDEN_HEADERS,
    NOTE,
    ChannelAdapter,
    DingTalkAdapter,
    DiscordAdapter,
    FeishuAdapter,
    OutboundMessage,
    PreparedRequest,
    TelegramAdapter,
    WebhookAdapter,
    clipped,
    encoded,
    get_adapter,
    parse_webhook_template,
    prepare_request,
    request_body,
    response_status,
    truncate_json_utf8,
    validate_channel,
    validate_webhook_headers,
)
from .aumid import (
    APP_DISPLAY_NAME,
    APP_USER_MODEL_ID,
    DEFAULT_ICON_PATH,
    ICON_BACKGROUND_COLOR,
    aumid_registry_subkey,
    ensure_aumid_registered,
    unregister_aumid,
)
from .service import TERMINAL, ChannelSecrets, NotificationService, delivery_error, now, send_http
from .toast import Toasts

__all__ = [
    "ADAPTERS",
    "APP_DISPLAY_NAME",
    "APP_USER_MODEL_ID",
    "DEFAULT_ICON_PATH",
    "FORBIDDEN_HEADERS",
    "ICON_BACKGROUND_COLOR",
    "NOTE",
    "TERMINAL",
    "ChannelAdapter",
    "ChannelSecrets",
    "DingTalkAdapter",
    "DiscordAdapter",
    "FeishuAdapter",
    "NotificationService",
    "OutboundMessage",
    "PreparedRequest",
    "TelegramAdapter",
    "Toasts",
    "WebhookAdapter",
    "aumid_registry_subkey",
    "await_network_route",
    "clipped",
    "delivery_error",
    "encoded",
    "ensure_aumid_registered",
    "get_adapter",
    "now",
    "parse_webhook_template",
    "prepare_request",
    "request_body",
    "response_status",
    "send_http",
    "truncate_json_utf8",
    "unregister_aumid",
    "validate_channel",
    "validate_webhook_headers",
]

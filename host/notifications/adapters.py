"""Protocol adapters for outbound notification channels (Telegram, Feishu, Discord, DingTalk, Custom Webhook)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import SplitResult, parse_qsl, quote_plus, urlsplit

from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t

NOTE = "\n\n[Full result in TALYX]"
MAX_JSON_PAYLOAD_BYTES = 20_000
MAX_KEYWORD_BYTES = 200
MAX_TEMPLATE_CHARS = 16_384

HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+$")
FORBIDDEN_HEADERS = frozenset({
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "keep-alive",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailer",
    "upgrade",
    "expect",
})
SIGNED_HEADERS = frozenset({"x-talyx-timestamp", "x-talyx-signature"})
TEMPLATE_PLACEHOLDER_RE = re.compile(r"\{\{(title|body|text|producer|timestamp)\}\}")

__all__ = [
    "ADAPTERS",
    "FORBIDDEN_HEADERS",
    "HEADER_NAME_RE",
    "MAX_JSON_PAYLOAD_BYTES",
    "MAX_KEYWORD_BYTES",
    "MAX_TEMPLATE_CHARS",
    "NOTE",
    "ChannelAdapter",
    "DingTalkAdapter",
    "DiscordAdapter",
    "FeishuAdapter",
    "OutboundMessage",
    "PreparedRequest",
    "TelegramAdapter",
    "WebhookAdapter",
    "clipped",
    "encoded",
    "get_adapter",
    "parse_webhook_template",
    "prepare_request",
    "request_body",
    "response_status",
    "truncate_json_utf8",
    "validate_channel",
    "validate_webhook_headers",
]


@dataclass(frozen=True)
class OutboundMessage:
    producer: str
    notification_id: str
    title: str
    body: str
    timestamp: str


@dataclass(frozen=True)
class PreparedRequest:
    url: str
    body: bytes | dict[str, Any]
    headers: dict[str, str]
    truncated: bool


def encoded(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def clipped(text: str, limit: int) -> tuple[str, bool]:
    return (text, False) if len(text) <= limit else (text[:limit - len(NOTE)] + NOTE, True)


def truncate_json_utf8(
    build_payload: Callable[[str], dict[str, Any]],
    text: str,
    max_bytes: int = MAX_JSON_PAYLOAD_BYTES,
) -> tuple[dict[str, Any], bool]:
    payload = build_payload(text)
    if len(encoded(payload).encode("utf-8")) <= max_bytes:
        return payload, False
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        candidate = build_payload(text[:middle] + NOTE)
        if len(encoded(candidate).encode("utf-8")) <= max_bytes:
            low = middle
        else:
            high = middle - 1
    return build_payload(text[:low] + NOTE), True


def _reject_non_finite(token: str) -> Any:
    raise ValueError(f"Non-finite JSON number: {token}")


def parse_webhook_template(template: str) -> dict[str, Any]:
    if not isinstance(template, str):
        raise ContractError("invalid_input", t("JSON template must be a valid JSON object"))
    if len(template) > MAX_TEMPLATE_CHARS:
        raise ContractError("invalid_input", t("JSON template is at most {limit} characters", limit=MAX_TEMPLATE_CHARS))
    try:
        parsed = json.loads(template, parse_constant=_reject_non_finite)
    except ValueError as exc:
        raise ContractError("invalid_input", t("JSON template must be a valid JSON object")) from exc
    if not isinstance(parsed, dict):
        raise ContractError("invalid_input", t("JSON template must be a valid JSON object"))
    try:
        encoded(parsed)
    except ValueError as exc:
        raise ContractError("invalid_input", t("JSON template must be a valid JSON object")) from exc
    return parsed


def _render_template_node(node: Any, values: dict[str, str]) -> Any:
    if isinstance(node, str):
        return TEMPLATE_PLACEHOLDER_RE.sub(lambda match: values[match.group(1)], node)
    if isinstance(node, list):
        return [_render_template_node(item, values) for item in node]
    if isinstance(node, dict):
        return {key: _render_template_node(value, values) for key, value in node.items()}
    return node


def _split_url(raw_url: str) -> SplitResult | None:
    try:
        return urlsplit(raw_url)
    except ValueError:
        return None


def validate_webhook_headers(headers: Any) -> None:
    if not isinstance(headers, dict):
        raise ContractError("invalid_input", t("Custom headers must be key-value text pairs"))
    seen: set[str] = set()
    for name, value in headers.items():
        if not isinstance(name, str) or not isinstance(value, str):
            raise ContractError("invalid_input", t("Custom headers must be key-value text pairs"))
        if "\r" in name or "\n" in name or "\r" in value or "\n" in value:
            raise ContractError("invalid_input", t("Custom headers cannot contain line breaks"))
        if not HEADER_NAME_RE.fullmatch(name):
            raise ContractError("invalid_input", t("Invalid header name: {name}", name=name))
        lower = name.lower()
        if lower in FORBIDDEN_HEADERS:
            raise ContractError("invalid_input", t("Header {name} is not allowed", name=name))
        if lower in seen:
            raise ContractError("invalid_input", t("Duplicate header name: {name}", name=name))
        seen.add(lower)


class ChannelAdapter:
    kind: str = ""
    optional_credentials: frozenset[str] = frozenset()

    def normalize_settings(self, settings: dict[str, Any]) -> dict[str, Any]:
        return dict(settings)

    def validate(self, settings: dict[str, Any], credentials: dict[str, Any]) -> None:
        raise NotImplementedError

    def prepare(self, settings: dict[str, Any], credentials: dict[str, Any], message: OutboundMessage) -> PreparedRequest:
        raise NotImplementedError

    def parse_response(self, status: int, result: Any) -> tuple[str, str | None]:
        raise NotImplementedError


class TelegramAdapter(ChannelAdapter):
    kind = "telegram"

    def validate(self, settings: dict[str, Any], credentials: dict[str, Any]) -> None:
        token = credentials.get("token")
        if set(credentials) != {"token"} or not isinstance(token, str) or not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
            raise ContractError("invalid_input", t("Enter a Telegram bot token"))
        chat_id = settings.get("chatId")
        if set(settings) != {"chatId"} or not isinstance(chat_id, str) or not chat_id.strip():
            raise ContractError("invalid_input", t("Telegram requires a chat ID"))

    def prepare(self, settings: dict[str, Any], credentials: dict[str, Any], message: OutboundMessage) -> PreparedRequest:
        text, truncated = clipped(message.title + "\n\n" + message.body, 4096)
        url = "https://api.telegram.org/bot" + credentials["token"] + "/sendMessage"
        return PreparedRequest(url=url, body={"chat_id": settings["chatId"], "text": text}, headers={}, truncated=truncated)

    def parse_response(self, status: int, result: Any) -> tuple[str, str | None]:
        if status == 429:
            return "retry", "refused"
        if not 200 <= status < 300:
            return ("unknown" if status >= 500 else "failed"), ("unconfirmed" if status >= 500 else "refused")
        if not isinstance(result, dict):
            return "unknown", "unconfirmed"
        if result.get("ok") is True and isinstance(result.get("result"), dict) and "message_id" in result["result"]:
            return "sent", None
        code = result.get("error_code")
        if type(code) is not int:
            return "unknown", "unconfirmed"
        return ("retry" if code == 429 else "failed"), "refused"


class FeishuAdapter(ChannelAdapter):
    kind = "feishu"
    optional_credentials = frozenset({"secret"})

    def validate(self, settings: dict[str, Any], credentials: dict[str, Any]) -> None:
        if settings:
            raise ContractError("invalid_input", t("Unsupported notification channel or settings"))
        if set(credentials) - {"webhook", "secret"} or "webhook" not in credentials or not isinstance(credentials["webhook"], str):
            raise ContractError("invalid_input", t("Enter the channel webhook"))
        if "secret" in credentials and (not isinstance(credentials["secret"], str) or not credentials["secret"]):
            raise ContractError("invalid_input", t("Enter a valid signing secret"))
        url = _split_url(credentials["webhook"])
        valid = (
            url is not None
            and url.scheme == "https"
            and not url.username
            and not url.password
            and not url.query
            and not url.fragment
            and url.netloc == "open.feishu.cn"
            and re.fullmatch(r"/open-apis/bot/v2/hook/[A-Za-z0-9-]+", url.path) is not None
        )
        if not valid:
            raise ContractError("invalid_input", t("Use the official channel webhook URL without query parameters"))

    def prepare(self, settings: dict[str, Any], credentials: dict[str, Any], message: OutboundMessage) -> PreparedRequest:
        text = message.title + "\n\n" + message.body
        extra: dict[str, Any] = {}
        secret = credentials.get("secret")
        if secret:
            timestamp = str(int(time.time()))
            signature = hmac.new((timestamp + "\n" + secret).encode("utf-8"), b"", hashlib.sha256).digest()
            extra = {"timestamp": timestamp, "sign": base64.b64encode(signature).decode("ascii")}
        payload, truncated = truncate_json_utf8(
            lambda content: {"msg_type": "text", "content": {"text": content}, **extra},
            text,
        )
        return PreparedRequest(url=credentials["webhook"], body=payload, headers={}, truncated=truncated)

    def parse_response(self, status: int, result: Any) -> tuple[str, str | None]:
        if status == 429:
            return "retry", "refused"
        if not 200 <= status < 300:
            return ("unknown" if status >= 500 else "failed"), ("unconfirmed" if status >= 500 else "refused")
        if not isinstance(result, dict):
            return "unknown", "unconfirmed"
        code = result.get("code")
        if type(code) is not int:
            return "unknown", "unconfirmed"
        if code == 0:
            return "sent", None
        return ("retry" if code == 11232 else "failed"), "refused"


class DiscordAdapter(ChannelAdapter):
    kind = "discord"

    def validate(self, settings: dict[str, Any], credentials: dict[str, Any]) -> None:
        if settings:
            raise ContractError("invalid_input", t("Unsupported notification channel or settings"))
        if set(credentials) != {"webhook"} or not isinstance(credentials["webhook"], str):
            raise ContractError("invalid_input", t("Enter the channel webhook"))
        url = _split_url(credentials["webhook"])
        valid = (
            url is not None
            and url.scheme == "https"
            and not url.username
            and not url.password
            and not url.query
            and not url.fragment
            and url.netloc == "discord.com"
            and re.fullmatch(r"/api(?:/v[0-9]+)?/webhooks/[0-9]+/[A-Za-z0-9_.-]+", url.path) is not None
        )
        if not valid:
            raise ContractError("invalid_input", t("Use the official channel webhook URL without query parameters"))

    def prepare(self, settings: dict[str, Any], credentials: dict[str, Any], message: OutboundMessage) -> PreparedRequest:
        text, truncated = clipped(message.title + "\n\n" + message.body, 2000)
        return PreparedRequest(
            url=credentials["webhook"] + "?wait=true",
            body={"content": text, "allowed_mentions": {"parse": []}},
            headers={},
            truncated=truncated,
        )

    def parse_response(self, status: int, result: Any) -> tuple[str, str | None]:
        if status == 429:
            return "retry", "refused"
        if not 200 <= status < 300:
            return ("unknown" if status >= 500 else "failed"), ("unconfirmed" if status >= 500 else "refused")
        if not isinstance(result, dict):
            return "unknown", "unconfirmed"
        if isinstance(result.get("id"), str):
            return "sent", None
        return "unknown", "unconfirmed"


class DingTalkAdapter(ChannelAdapter):
    kind = "dingtalk"
    optional_credentials = frozenset({"secret"})

    def normalize_settings(self, settings: dict[str, Any]) -> dict[str, Any]:
        normalized = dict(settings)
        if "keyword" in normalized and isinstance(normalized["keyword"], str):
            trimmed = normalized["keyword"].strip()
            if trimmed:
                normalized["keyword"] = trimmed
            else:
                normalized.pop("keyword")
        return normalized

    def validate(self, settings: dict[str, Any], credentials: dict[str, Any]) -> None:
        if set(settings) - {"keyword"}:
            raise ContractError("invalid_input", t("Unsupported notification channel or settings"))
        if "keyword" in settings:
            keyword = settings["keyword"]
            if not isinstance(keyword, str) or not keyword.strip():
                raise ContractError("invalid_input", t("Unsupported notification channel or settings"))
            if len(keyword.encode("utf-8")) > MAX_KEYWORD_BYTES:
                raise ContractError(
                    "invalid_input",
                    t("DingTalk keyword must be at most {limit} bytes", limit=MAX_KEYWORD_BYTES),
                )
        if set(credentials) - {"webhook", "secret"} or "webhook" not in credentials or not isinstance(credentials["webhook"], str):
            raise ContractError("invalid_input", t("Enter the channel webhook"))
        if "secret" in credentials and (not isinstance(credentials["secret"], str) or not credentials["secret"]):
            raise ContractError("invalid_input", t("Enter a valid signing secret"))
        url = _split_url(credentials["webhook"])
        if url is None:
            valid = False
        else:
            query = parse_qsl(url.query, keep_blank_values=True)
            valid_query = (
                len(query) == 1
                and query[0][0] == "access_token"
                and re.fullmatch(r"[A-Za-z0-9_-]{8,256}", query[0][1]) is not None
                and url.query == f"access_token={query[0][1]}"
            )
            valid = (
                url.scheme == "https"
                and url.netloc == "oapi.dingtalk.com"
                and url.path == "/robot/send"
                and not url.username
                and not url.password
                and not url.fragment
                and valid_query
            )
        if not valid:
            raise ContractError(
                "invalid_input",
                t("Use the official DingTalk webhook URL with a single access_token parameter"),
            )

    def prepare(self, settings: dict[str, Any], credentials: dict[str, Any], message: OutboundMessage) -> PreparedRequest:
        text = message.title + "\n\n" + message.body
        keyword = settings.get("keyword", "").strip()
        if keyword and keyword not in text:
            text = f"[{keyword}] {text}"
        def build(content: str) -> dict[str, Any]:
            return {"msgtype": "text", "text": {"content": content}}
        payload, truncated = truncate_json_utf8(build, text)
        if keyword and keyword not in payload["text"]["content"]:
            payload, _ = truncate_json_utf8(build, f"[{keyword}] {text}")
            truncated = True
        url = credentials["webhook"]
        secret = credentials.get("secret")
        if secret:
            ts_ms = str(int(time.time() * 1000))
            digest = hmac.new(
                secret.encode("utf-8"),
                f"{ts_ms}\n{secret}".encode(),
                hashlib.sha256,
            ).digest()
            sign = quote_plus(base64.b64encode(digest).decode("ascii"))
            url = f"{url}&timestamp={ts_ms}&sign={sign}"
        return PreparedRequest(url=url, body=payload, headers={}, truncated=truncated)

    def parse_response(self, status: int, result: Any) -> tuple[str, str | None]:
        if status == 429:
            return "retry", "refused"
        if status >= 500:
            return "unknown", "unconfirmed"
        if status != 200:
            return ("unknown", "unconfirmed") if 200 < status < 300 else ("failed", "refused")
        if not isinstance(result, dict):
            return "unknown", "unconfirmed"
        code = result.get("errcode")
        if type(code) is not int:
            return "unknown", "unconfirmed"
        return ("sent", None) if code == 0 else ("failed", "refused")


class WebhookAdapter(ChannelAdapter):
    kind = "webhook"
    optional_credentials = frozenset({"secret", "headers"})

    def normalize_settings(self, settings: dict[str, Any]) -> dict[str, Any]:
        normalized = dict(settings)
        if "template" in normalized and isinstance(normalized["template"], str):
            trimmed = normalized["template"].strip()
            if trimmed:
                normalized["template"] = trimmed
            else:
                normalized.pop("template")
        return normalized

    def validate(self, settings: dict[str, Any], credentials: dict[str, Any]) -> None:
        if set(settings) - {"template"}:
            raise ContractError("invalid_input", t("Unsupported notification channel or settings"))
        if "template" in settings:
            parse_webhook_template(settings["template"])
        if (
            set(credentials) - {"webhook", "secret", "headers"}
            or "webhook" not in credentials
            or not isinstance(credentials["webhook"], str)
        ):
            raise ContractError("invalid_input", t("Enter the channel webhook"))
        raw_url = credentials["webhook"]
        valid = bool(raw_url) and not any(ch.isspace() or ord(ch) < 0x20 for ch in raw_url)
        if valid:
            url = _split_url(raw_url)
            valid = (
                url is not None
                and url.scheme in ("http", "https")
                and bool(url.hostname)
                and url.username is None
                and url.password is None
            )
            if valid and url is not None:
                try:
                    port = url.port
                except ValueError:
                    valid = False
                else:
                    valid = port is None or 1 <= port <= 65535
        if not valid:
            raise ContractError(
                "invalid_input",
                t("Enter a valid http:// or https:// webhook URL without embedded credentials"),
            )
        if "secret" in credentials and (not isinstance(credentials["secret"], str) or not credentials["secret"]):
            raise ContractError("invalid_input", t("Enter a valid signing secret"))
        if "headers" in credentials:
            validate_webhook_headers(credentials["headers"])

    def prepare(self, settings: dict[str, Any], credentials: dict[str, Any], message: OutboundMessage) -> PreparedRequest:
        template = settings.get("template")
        if template:
            parsed = parse_webhook_template(template)
            values = {
                "title": message.title,
                "body": message.body,
                "text": f"{message.title}\n\n{message.body}",
                "producer": message.producer,
                "timestamp": message.timestamp,
            }
            payload: Any = _render_template_node(parsed, values)
        else:
            payload = {
                "event": "notification",
                "producer": message.producer,
                "notificationId": message.notification_id,
                "title": message.title,
                "body": message.body,
                "timestamp": message.timestamp,
            }
        body_bytes = encoded(payload).encode("utf-8")
        headers = dict(credentials.get("headers") or {})
        secret = credentials.get("secret")
        if secret:
            headers = {name: value for name, value in headers.items() if name.lower() not in SIGNED_HEADERS}
            ts = str(int(time.time()))
            signature = hmac.new(
                secret.encode("utf-8"),
                f"{ts}.".encode() + body_bytes,
                hashlib.sha256,
            ).hexdigest()
            headers["X-TALYX-Timestamp"] = ts
            headers["X-TALYX-Signature"] = f"sha256={signature}"
        return PreparedRequest(url=credentials["webhook"], body=body_bytes, headers=headers, truncated=False)

    def parse_response(self, status: int, result: Any) -> tuple[str, str | None]:
        if 200 <= status < 300:
            return "sent", None
        if status == 429:
            return "retry", "refused"
        if 300 <= status < 500:
            return "failed", "refused"
        return "unknown", "unconfirmed"


ADAPTERS: dict[str, ChannelAdapter] = {
    adapter.kind: adapter
    for adapter in (
        TelegramAdapter(),
        FeishuAdapter(),
        DiscordAdapter(),
        DingTalkAdapter(),
        WebhookAdapter(),
    )
}


def get_adapter(kind: str) -> ChannelAdapter:
    adapter = ADAPTERS.get(kind)
    if adapter is None:
        raise ContractError("invalid_input", t("Unsupported notification channel or settings"))
    return adapter


def validate_channel(kind: str, settings: dict[str, Any], credentials: dict[str, Any]) -> None:
    adapter = get_adapter(kind)
    adapter.validate(adapter.normalize_settings(settings), credentials)


def prepare_request(
    kind: str,
    settings: dict[str, Any],
    credentials: dict[str, Any],
    message: OutboundMessage,
) -> PreparedRequest:
    return get_adapter(kind).prepare(settings, credentials, message)


def request_body(
    kind: str,
    settings: dict[str, Any],
    credentials: dict[str, Any],
    title: str,
    body: str,
    *,
    producer: str = "platform",
    notification_id: str = "",
    timestamp: str | None = None,
) -> tuple[str, bytes | dict[str, Any], bool]:
    ts = timestamp if timestamp is not None else datetime.now(UTC).isoformat()
    req = prepare_request(
        kind,
        settings,
        credentials,
        OutboundMessage(
            producer=producer,
            notification_id=notification_id,
            title=title,
            body=body,
            timestamp=ts,
        ),
    )
    return req.url, req.body, req.truncated


def response_status(kind: str, status: int, result: Any) -> tuple[str, str | None]:
    return get_adapter(kind).parse_response(status, result)

/* Channel form schemas, validators, and two-layer banner resolution helpers shared by NotificationSettings. */
import { intlLocale, type Platform } from "@talyx/sdk";
import { t } from "./i18n";

export type Channel = Platform.Channel;
export type ChannelKind = Channel["kind"];
export type DeliveryStatus = Platform.ChannelDelivery["status"];

const HEADER_NAME_RE = /^[A-Za-z0-9!#$%&'*+.^_`|~-]+$/;
const FORBIDDEN_HEADERS = new Set([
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
]);

export const MAX_TEMPLATE_CHARS = 16_384;
export const MAX_KEYWORD_BYTES = 200;

export interface ChannelSchema {
  name: string;
  help: string;
  primaryCredential: "token" | "webhook";
  webhookPlaceholder?: string;
  supportsSecret?: boolean;
  supportsHeaders?: boolean;
  supportsChatId?: boolean;
  supportsKeyword?: boolean;
  supportsTemplate?: boolean;
}

export const channelSchemas = (): Record<ChannelKind, ChannelSchema> => ({
  telegram: {
    name: "Telegram",
    help: t("Create a bot with @BotFather and send it any message. The chat ID is your own Telegram user ID or a group's ID."),
    primaryCredential: "token",
    supportsChatId: true,
  },
  feishu: {
    name: t("Feishu"),
    help: t("Add a custom bot to a Feishu group and copy its webhook. Fill in the signing secret if the bot has one."),
    primaryCredential: "webhook",
    supportsSecret: true,
  },
  dingtalk: {
    name: t("DingTalk"),
    help: t("Add a custom bot to a DingTalk group and copy its webhook URL. Set a signing secret or security keyword if the bot requires one."),
    primaryCredential: "webhook",
    // i18n-ignore
    webhookPlaceholder: "https://oapi.dingtalk.com/robot/send?access_token=...",
    supportsSecret: true,
    supportsKeyword: true,
  },
  discord: {
    name: "Discord",
    help: t("In a channel's settings, open Integrations › Webhooks and copy the webhook URL."),
    primaryCredential: "webhook",
  },
  webhook: {
    name: t("Custom webhook"),
    help: t("Send a JSON POST to any HTTP or HTTPS endpoint. Optional signing adds X-TALYX-Timestamp and X-TALYX-Signature headers."),
    primaryCredential: "webhook",
    // i18n-ignore
    webhookPlaceholder: "https://example.com/webhook",
    supportsSecret: true,
    supportsHeaders: true,
    supportsTemplate: true,
  },
});

const statusLabels = (): Record<DeliveryStatus, string> => ({
  pending: t("Waiting to send"),
  sending: t("Sending"),
  sent: t("Sent"),
  failed: t("Failed"),
  unknown: t("Not confirmed"),
  cancelled: t("Cancelled"),
});

/** Parse multi-line `Name: Value` custom webhook headers and validate names against the blocklist and duplicates. */
export function parseCustomHeadersText(text: string): { headers: Record<string, string>; error: string | null } {
  const headers: Record<string, string> = {};
  const seen = new Set<string>();
  const lines = text.split(/\r?\n/);
  for (const rawLine of lines) {
    const trimmed = rawLine.trim();
    if (!trimmed) continue;
    const colon = rawLine.indexOf(":");
    if (colon <= 0) {
      return { headers: {}, error: t("Each header must use the Name: Value format.") };
    }
    const name = rawLine.slice(0, colon).trim();
    const value = rawLine.slice(colon + 1).trim();
    if (!name) {
      return { headers: {}, error: t("Each header must use the Name: Value format.") };
    }
    if (!HEADER_NAME_RE.test(name)) {
      return { headers: {}, error: t("Invalid header name: {name}", { name }) };
    }
    const lower = name.toLowerCase();
    if (FORBIDDEN_HEADERS.has(lower)) {
      return { headers: {}, error: t("Header {name} is not allowed", { name }) };
    }
    if (seen.has(lower)) {
      return { headers: {}, error: t("Duplicate header name: {name}", { name }) };
    }
    seen.add(lower);
    headers[name] = value;
  }
  return { headers, error: null };
}

/** Validate an optional custom webhook JSON object template (empty means use the default JSON body). */
export function validateJsonTemplateText(text: string): string | null {
  const trimmed = text.trim();
  if (!trimmed) return null;
  if (trimmed.length > MAX_TEMPLATE_CHARS) {
    return t("JSON template is at most {limit} characters", { limit: MAX_TEMPLATE_CHARS });
  }
  try {
    const parsed: unknown = JSON.parse(trimmed);
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
      return t("JSON template must be a valid JSON object");
    }
  } catch {
    return t("JSON template must be a valid JSON object");
  }
  return null;
}

/** Resolve whether a module's in-app banner is enabled and which layer determines it (workspace -> global -> default ON). */
export function resolveEffectiveModuleBanner(
  globalMap: Record<string, boolean>,
  workspaceMap: Record<string, boolean> | null,
  moduleId: string,
): { enabled: boolean; source: "default" | "global" | "workspace" } {
  if (workspaceMap !== null && Object.prototype.hasOwnProperty.call(workspaceMap, moduleId)) {
    return { enabled: workspaceMap[moduleId] !== false, source: "workspace" };
  }
  if (Object.prototype.hasOwnProperty.call(globalMap, moduleId)) {
    return { enabled: globalMap[moduleId] !== false, source: "global" };
  }
  return { enabled: true, source: "default" };
}

export function asBoolMap(value: unknown): Record<string, boolean> {
  if (!value || typeof value !== "object" || Array.isArray(value)) return {};
  const result: Record<string, boolean> = {};
  for (const [key, item] of Object.entries(value)) {
    if (typeof item === "boolean") result[key] = item;
  }
  return result;
}

export function errorText(reason: unknown): string {
  return reason instanceof Error ? reason.message : String(reason);
}

function since(iso: string): string {
  const seconds = (Date.now() - Date.parse(iso)) / 1000;
  if (seconds < 60) return t("just now");
  if (seconds < 3600) return t("{minutes} min ago", { minutes: Math.floor(seconds / 60) });
  if (seconds < 86400) return t("{hours} h ago", { hours: Math.floor(seconds / 3600) });
  return new Date(iso).toLocaleDateString(intlLocale(), { month: "short", day: "numeric" });
}

export function channelDetail(channel: Channel): string {
  const schema = channelSchemas()[channel.kind];
  const parts = channel.name === schema.name ? [] : [schema.name];
  if (channel.settings.chatId) parts.push(t("chat {chatId}", { chatId: channel.settings.chatId }));
  if (channel.settings.keyword) parts.push(t("keyword {keyword}", { keyword: channel.settings.keyword }));
  if (channel.credentialMask) {
    parts.push(
      channel.kind === "telegram"
        ? t("token {credentialMask}", { credentialMask: channel.credentialMask })
        : t("webhook {credentialMask}", { credentialMask: channel.credentialMask }),
    );
  }
  const last = channel.lastDelivery;
  if (last) {
    parts.push(t("last: {status} {time}", {
      status: (statusLabels()[last.status as DeliveryStatus] ?? last.status).toLowerCase(),
      time: since(last.updatedAt),
    }));
  }
  return parts.join(" · ");
}

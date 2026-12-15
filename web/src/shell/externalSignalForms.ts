/* Pure form schemas, validators, snippet builders, and stream merge helpers for External Signals settings. */
import { intlLocale, type Json, type Platform } from "@talyx/sdk";
import { t } from "./i18n";

export type SignalChannel = Platform.SignalChannel;
export type SignalChannelKind = SignalChannel["kind"];
export type SignalAuthMode = SignalChannel["authMode"];
export type SignalDedupMode = NonNullable<SignalChannel["dedupMode"]>;
export type SignalChannelState = SignalChannel["state"];
export type SignalListenerStatus = Platform.SignalListenerStatus;
export type SignalConfigureInput = Platform.SignalConfigureInput;
export type SignalConfigureResult = Platform.SignalConfigureResult;
export type SignalTestResult = Platform.SignalTestResult;
export type SignalSimulateInput = Platform.SignalSimulateInput;
export type SignalSimulateResult = Platform.SignalSimulateResult;
export type SignalAuditEntry = Platform.SignalAuditEntry;
export type SignalAuditOutcome = SignalAuditEntry["outcome"];
export type SignalAuditDirection = SignalAuditEntry["direction"];
export type SignalChannelChange = Platform.SignalChannelChange;
export type WebhookExampleFormat = "powershell" | "python" | "curl";

export const DEFAULT_WEBHOOK_PORT = 8752;
export const MIN_WEBHOOK_PORT = 1024;
export const MAX_WEBHOOK_PORT = 65535;
export const DEFAULT_HEADER_NAME = "X-Talyx-Secret";
export const DEFAULT_HMAC_HEADER_NAME = "X-Talyx-Signature-256";
export const DEFAULT_SECRET_FIELD = "secret";
export const DEFAULT_RATE_LIMIT_PER_MIN = 60;
export const MIN_RATE_LIMIT_PER_MIN = 1;
export const MAX_RATE_LIMIT_PER_MIN = 600;
export const MAX_CUSTOM_HEADERS = 32;
export const MAX_HEADER_VALUE_LENGTH = 2000;
export const MAX_SUBSCRIBE_MESSAGE_BYTES = 8 * 1024;
export const SAMPLE_SIGNAL_PAYLOAD = '{"event":"ping","source":"external","value":1}';
export const DEFAULT_SIMULATE_PAYLOAD = '{\n  "event": "ping",\n  "source": "simulated",\n  "value": 1\n}';

export const WEBHOOK_AUTH_MODES: readonly SignalAuthMode[] = [
  "body_secret",
  "header",
  "bearer",
  "hmac_sha256",
  "query_token",
];
export const OUTBOUND_AUTH_MODES: readonly SignalAuthMode[] = ["none", "bearer", "header"];

const HEADER_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$/;
const SECRET_FIELD_RE = /^[A-Za-z_][A-Za-z0-9_.-]{0,63}$/;
const FORBIDDEN_OUTBOUND_HEADERS = new Set([
  "host",
  "content-length",
  "transfer-encoding",
  "connection",
  "upgrade",
  "sec-websocket-key",
  "sec-websocket-version",
  "sec-websocket-extensions",
]);

export interface HeaderEntry {
  id: string;
  name: string;
  value: string;
}

export interface SignalFormState {
  kind: SignalChannelKind;
  name: string;
  authMode: SignalAuthMode;
  headerName: string;
  secretField: string;
  dedupMode: SignalDedupMode;
  rateLimitPerMin: string;
  url: string;
  subscribeMessage: string;
  secret: string;
  headers: HeaderEntry[];
}

export function signalKindLabel(kind: SignalChannelKind): string {
  if (kind === "webhook") return t("Inbound Webhook");
  if (kind === "websocket") return t("Outbound WebSocket");
  return t("Outbound SSE");
}

export function signalAuthModeLabel(mode: SignalAuthMode): string {
  switch (mode) {
    case "body_secret": return t("JSON body field (Recommended)");
    case "header": return t("Custom HTTP header");
    case "bearer": return t("Authorization: Bearer");
    case "hmac_sha256": return t("HMAC-SHA256 signature");
    case "query_token": return t("URL query token (?token=)");
    case "none": return t("None");
  }
}

export function signalAuthModeHint(kind: SignalChannelKind, mode: SignalAuthMode): string {
  if (kind === "webhook") {
    switch (mode) {
      case "body_secret":
        return t("Recommended for JSON webhook senders that cannot set custom HTTP headers. TALYX verifies the field and strips it before storing.");
      case "header":
        return t("Sends the secret in a custom HTTP header (default X-Talyx-Secret); best for scripts and services.");
      case "bearer":
        return t("Uses the standard Authorization: Bearer header for scripts and API clients.");
      case "hmac_sha256":
        return t("Signs the raw request body with HMAC-SHA256 in X-Talyx-Signature-256.");
      case "query_token":
        return t("Plain-text fallback only when headers and JSON body cannot be used. Never share or leak this URL.");
      default:
        return "";
    }
  }
  switch (mode) {
    case "none":
      return t("Connects without authentication headers.");
    case "bearer":
      return t("Sends Authorization: Bearer with the secret during connection handshake.");
    case "header":
      return t("Sends the secret in a custom HTTP header during connection handshake.");
    default:
      return "";
  }
}

export function signalDedupModeLabel(mode: SignalDedupMode): string {
  return mode === "payload_id"
    ? t("Also deduplicate by JSON top-level id")
    : t("Header / SSE ID only");
}

export function signalStateLabel(state: SignalChannelState): string {
  switch (state) {
    case "listening": return t("Listening");
    case "connecting": return t("Connecting");
    case "connected": return t("Connected");
    case "reconnecting": return t("Reconnecting");
    case "disabled": return t("Disabled");
    case "error": return t("Error");
  }
}

export function isQuietSignalState(state: SignalChannelState): boolean {
  return state === "listening" || state === "connected";
}

export function signalStateTone(state: SignalChannelState): "fix" | "watch" | "ok" | "muted" {
  switch (state) {
    case "listening":
    case "connected":
      return "ok";
    case "connecting":
    case "reconnecting":
      return "watch";
    case "error":
      return "fix";
    case "disabled":
      return "muted";
  }
}

export function auditDirectionLabel(direction: SignalAuditDirection): string {
  if (direction === "inbound") return t("Inbound");
  if (direction === "outbound") return t("Outbound");
  return t("System");
}

export function auditOutcomeLabel(outcome: SignalAuditOutcome): string {
  switch (outcome) {
    case "accepted": return t("Accepted");
    case "duplicate": return t.c("signal_audit", "Duplicate");
    case "rejected": return t("Rejected");
    case "connected": return t("Connected");
    case "disconnected": return t("Disconnected");
    case "reconnecting": return t("Reconnecting");
    case "error": return t("Error");
    case "info": return t("Info");
  }
}

export function auditOutcomeTone(outcome: SignalAuditOutcome): "fix" | "watch" | "ok" | "muted" {
  switch (outcome) {
    case "accepted":
    case "connected":
      return "ok";
    case "duplicate":
    case "disconnected":
    case "reconnecting":
      return "watch";
    case "rejected":
    case "error":
      return "fix";
    case "info":
      return "muted";
  }
}

export function defaultHeaderForAuth(kind: SignalChannelKind, authMode: SignalAuthMode): string {
  if (kind === "webhook") {
    if (authMode === "hmac_sha256") return DEFAULT_HMAC_HEADER_NAME;
    if (authMode === "bearer") return "Authorization";
    return DEFAULT_HEADER_NAME;
  }
  return authMode === "header" ? DEFAULT_HEADER_NAME : "Authorization";
}

export function createInitialFormState(channel: SignalChannel | null, defaultKind: SignalChannelKind = "webhook"): SignalFormState {
  if (!channel) {
    const authMode: SignalAuthMode = defaultKind === "webhook" ? "body_secret" : "none";
    return {
      kind: defaultKind,
      name: "",
      authMode,
      headerName: defaultHeaderForAuth(defaultKind, authMode),
      secretField: DEFAULT_SECRET_FIELD,
      dedupMode: "header_only",
      rateLimitPerMin: String(DEFAULT_RATE_LIMIT_PER_MIN),
      url: "",
      subscribeMessage: "",
      secret: "",
      headers: [],
    };
  }
  const headerEntries: HeaderEntry[] = Object.entries(channel.headers ?? {}).map(([name, value], index) => ({
    id: `hdr-${index}-${name}`,
    name,
    value,
  }));
  return {
    kind: channel.kind,
    name: channel.name,
    authMode: channel.authMode,
    headerName: channel.headerName ?? defaultHeaderForAuth(channel.kind, channel.authMode),
    secretField: channel.secretField ?? DEFAULT_SECRET_FIELD,
    dedupMode: channel.dedupMode ?? "header_only",
    rateLimitPerMin: String(channel.rateLimitPerMin ?? DEFAULT_RATE_LIMIT_PER_MIN),
    url: channel.url ?? "",
    subscribeMessage: channel.subscribeMessage ?? "",
    secret: "",
    headers: headerEntries,
  };
}

export function isSignalFormDirty(form: SignalFormState, existing: SignalChannel | null): boolean {
  if (!existing) return false;
  const initial = createInitialFormState(existing);
  if (
    form.name !== initial.name
    || form.authMode !== initial.authMode
    || form.dedupMode !== initial.dedupMode
    || form.secret !== ""
  ) {
    return true;
  }
  if (form.kind === "webhook") {
    if (form.rateLimitPerMin !== initial.rateLimitPerMin) return true;
    if ((form.authMode === "header" || form.authMode === "hmac_sha256") && form.headerName !== initial.headerName) return true;
    if (form.authMode === "body_secret" && form.secretField !== initial.secretField) return true;
    return false;
  }
  if (form.url !== initial.url) return true;
  if (form.kind === "websocket" && form.subscribeMessage !== initial.subscribeMessage) return true;
  if (form.authMode === "header" && form.headerName !== initial.headerName) return true;
  if (form.headers.length !== initial.headers.length) return true;
  return form.headers.some((entry, idx) => (
    entry.name !== initial.headers[idx].name || entry.value !== initial.headers[idx].value
  ));
}

export function validateWebhookPort(raw: string): { value: number | null; error: string | null } {
  const trimmed = raw.trim();
  if (!trimmed || !/^\d+$/.test(trimmed)) {
    return {
      value: null,
      error: t("Port must be a number between {low} and {high}", { low: MIN_WEBHOOK_PORT, high: MAX_WEBHOOK_PORT }),
    };
  }
  const num = Number(trimmed);
  if (!Number.isInteger(num) || num < MIN_WEBHOOK_PORT || num > MAX_WEBHOOK_PORT) {
    return {
      value: null,
      error: t("Port must be a number between {low} and {high}", { low: MIN_WEBHOOK_PORT, high: MAX_WEBHOOK_PORT }),
    };
  }
  return { value: num, error: null };
}

export function validateSignalHeaderName(name: string): string | null {
  const clean = name.trim();
  if (!clean || !HEADER_NAME_RE.test(clean)) {
    return t("Invalid header name: {name}", { name: clean || "(empty)" });
  }
  return null;
}

export function validateSecretField(name: string): string | null {
  const clean = name.trim();
  if (!clean || !SECRET_FIELD_RE.test(clean)) {
    return t("Invalid JSON secret field name");
  }
  return null;
}

export function validateSubscribeMessage(raw: string): string | null {
  if (!raw.trim()) return null;
  const bytes = new TextEncoder().encode(raw).length;
  if (bytes > MAX_SUBSCRIBE_MESSAGE_BYTES) {
    return t("Initial subscribe message exceeds the 8 KB limit");
  }
  return null;
}

export function validateSignalUrl(kind: SignalChannelKind, raw: string): string | null {
  if (kind === "webhook") return null;
  const clean = raw.trim();
  if (!clean || clean.length > 2000 || /\s/.test(clean)) {
    return t("Enter a valid endpoint URL");
  }
  let parsed: URL;
  try {
    parsed = new URL(clean);
  } catch {
    return t("Enter a valid endpoint URL");
  }
  if (parsed.username || parsed.password) {
    return t("Endpoint URL cannot contain embedded credentials");
  }
  const scheme = parsed.protocol.replace(/:$/, "").toLowerCase();
  const allowed = kind === "websocket" ? ["ws", "wss"] : ["http", "https"];
  if (!allowed.includes(scheme) || !parsed.hostname) {
    return t("URL scheme must be {schemes}", { schemes: allowed.map(item => `${item}://`).join(" or ") });
  }
  if (parsed.port) {
    const portNum = Number(parsed.port);
    if (!Number.isInteger(portNum) || portNum < 1 || portNum > 65535) {
      return t("Endpoint URL port is invalid");
    }
  }
  return null;
}

export function validateRateLimit(raw: string): { value: number | null; error: string | null } {
  const trimmed = raw.trim();
  if (!trimmed || !/^\d+$/.test(trimmed)) {
    return {
      value: null,
      error: t("Rate limit must be between {low} and {high} requests per minute", {
        low: MIN_RATE_LIMIT_PER_MIN,
        high: MAX_RATE_LIMIT_PER_MIN,
      }),
    };
  }
  const num = Number(trimmed);
  if (!Number.isInteger(num) || num < MIN_RATE_LIMIT_PER_MIN || num > MAX_RATE_LIMIT_PER_MIN) {
    return {
      value: null,
      error: t("Rate limit must be between {low} and {high} requests per minute", {
        low: MIN_RATE_LIMIT_PER_MIN,
        high: MAX_RATE_LIMIT_PER_MIN,
      }),
    };
  }
  return { value: num, error: null };
}

export function validateOutboundHeaderEntries(entries: HeaderEntry[]): { headers: Record<string, string>; error: string | null } {
  const headers: Record<string, string> = {};
  const seen = new Set<string>();
  for (const entry of entries) {
    const rawName = entry.name.trim();
    const rawValue = entry.value;
    if (!rawName && !rawValue.trim()) continue;
    if (!rawName) {
      return { headers: {}, error: t("Header name is required when a value is provided") };
    }
    if (!HEADER_NAME_RE.test(rawName)) {
      return { headers: {}, error: t("Invalid header name: {name}", { name: rawName }) };
    }
    const lower = rawName.toLowerCase();
    if (FORBIDDEN_OUTBOUND_HEADERS.has(lower)) {
      return { headers: {}, error: t("Header {name} cannot be overridden", { name: rawName }) };
    }
    if (seen.has(lower)) {
      return { headers: {}, error: t("Duplicate header name: {name}", { name: rawName }) };
    }
    if (/[\r\n\0]/.test(rawValue)) {
      return { headers: {}, error: t("Header value for {name} contains invalid control characters", { name: rawName }) };
    }
    if (rawValue.length > MAX_HEADER_VALUE_LENGTH) {
      return { headers: {}, error: t("Header value for {name} is too long", { name: rawName }) };
    }
    seen.add(lower);
    headers[rawName] = rawValue.trim();
  }
  if (Object.keys(headers).length > MAX_CUSTOM_HEADERS) {
    return { headers: {}, error: t("At most 32 custom headers are allowed") };
  }
  return { headers, error: null };
}

export function validateSimulatePayload(raw: string): { payload: Json | null; error: string | null } {
  const trimmed = raw.trim();
  if (!trimmed) {
    return { payload: null, error: t("Enter a JSON payload to simulate") };
  }
  try {
    const parsed = JSON.parse(trimmed) as Json;
    if (parsed === null) {
      return { payload: null, error: t("Payload cannot be null") };
    }
    if (Array.isArray(parsed) && parsed.length === 0) {
      return { payload: null, error: t("Batch array cannot be empty") };
    }
    return { payload: parsed, error: null };
  } catch {
    return { payload: null, error: t("Enter valid JSON") };
  }
}

export interface SignalFormValidation {
  nameError?: string;
  urlError?: string;
  headerNameError?: string;
  secretFieldError?: string;
  rateLimitError?: string;
  secretError?: string;
  headersError?: string;
  subscribeMessageError?: string;
  parsedRateLimit: number | null;
  parsedHeaders: Record<string, string>;
  valid: boolean;
}

export function validateSignalForm(form: SignalFormState, existing: SignalChannel | null): SignalFormValidation {
  const name = form.name.trim();
  const nameError = !name || name.length > 80 ? t("Channel name must be 1 to 80 characters") : undefined;

  if (form.kind === "webhook") {
    const needsHeader = form.authMode === "header" || form.authMode === "hmac_sha256";
    const headerNameError = needsHeader ? (validateSignalHeaderName(form.headerName) ?? undefined) : undefined;
    const secretFieldError = form.authMode === "body_secret" ? (validateSecretField(form.secretField) ?? undefined) : undefined;
    const rate = validateRateLimit(form.rateLimitPerMin);
    const rateLimitError = rate.error ?? undefined;
    return {
      nameError,
      headerNameError,
      secretFieldError,
      rateLimitError,
      parsedRateLimit: rate.value,
      parsedHeaders: {},
      valid: !nameError && !headerNameError && !secretFieldError && !rateLimitError,
    };
  }

  const urlError = validateSignalUrl(form.kind, form.url) ?? undefined;
  const headerNameError = form.authMode === "header" ? (validateSignalHeaderName(form.headerName) ?? undefined) : undefined;
  const hasExistingSecret = Boolean(existing?.hasSecret);
  const secretError = form.authMode !== "none" && !form.secret.trim() && !hasExistingSecret
    ? t("Authentication secret is required for this mode")
    : undefined;
  const parsedHeaders = validateOutboundHeaderEntries(form.headers);
  const headersError = parsedHeaders.error ?? undefined;
  const subscribeMessageError = form.kind === "websocket"
    ? (validateSubscribeMessage(form.subscribeMessage) ?? undefined)
    : undefined;

  return {
    nameError,
    urlError,
    headerNameError,
    secretError,
    headersError,
    subscribeMessageError,
    parsedRateLimit: null,
    parsedHeaders: parsedHeaders.headers,
    valid: !nameError && !urlError && !headerNameError && !secretError && !headersError && !subscribeMessageError,
  };
}

export function buildConfigurePayload(
  form: SignalFormState,
  existing: SignalChannel | null,
  validation: SignalFormValidation,
): SignalConfigureInput {
  const editing = existing !== null;
  const base: SignalConfigureInput = editing
    ? {
      operation: "update",
      channelId: existing.channelId,
      name: form.name.trim(),
      enabled: existing.enabled,
      authMode: form.authMode,
      dedupMode: form.dedupMode,
    }
    : {
      operation: "create",
      name: form.name.trim(),
      kind: form.kind,
      enabled: true,
      authMode: form.authMode,
      dedupMode: form.dedupMode,
    };

  if (form.kind === "webhook") {
    if (form.authMode === "bearer") {
      base.headerName = "Authorization";
    } else if (form.authMode === "header" || form.authMode === "hmac_sha256") {
      base.headerName = form.headerName.trim();
    } else if (form.authMode === "body_secret") {
      base.secretField = form.secretField.trim() || DEFAULT_SECRET_FIELD;
    }
    base.rateLimitPerMin = validation.parsedRateLimit ?? DEFAULT_RATE_LIMIT_PER_MIN;
    if (form.secret.trim()) {
      base.secret = form.secret.trim();
    }
    return base;
  }

  base.url = form.url.trim();
  base.headers = validation.parsedHeaders;
  if (form.kind === "websocket") {
    base.subscribeMessage = form.subscribeMessage.trim() ? form.subscribeMessage : null;
  }
  if (form.authMode === "header") {
    base.headerName = form.headerName.trim();
  }
  if (form.authMode !== "none" && form.secret.trim()) {
    base.secret = form.secret.trim();
  }
  if (editing && form.authMode === "none") {
    base.clearSecret = true;
  }
  return base;
}

export function stripQueryToken(url: string): string {
  const qIndex = url.indexOf("?");
  return qIndex === -1 ? url : url.slice(0, qIndex);
}

/** Construct the one-time full URL for query_token channels (or return the base webhook URL for other modes). */
export function resolveRevealWebhookUrl(webhookUrl: string, authMode: SignalAuthMode, secret: string): string {
  if (authMode !== "query_token") return webhookUrl;
  const base = stripQueryToken(webhookUrl);
  const encoded = secret === "<secret>" ? "<secret>" : encodeURIComponent(secret);
  return `${base}?token=${encoded}`;
}

function escapePowerShellSingleQuoted(value: string): string {
  return value.replace(/'/g, "''");
}

function escapeCurlDoubleQuoted(value: string): string {
  return value.replace(/[\\"$`]/g, "\\$&");
}

function escapeCurlSingleQuoted(value: string): string {
  return value.replace(/'/g, "'\\''");
}

function sampleBodyObject(authMode: SignalAuthMode, secretField: string, secret: string): Record<string, unknown> {
  if (authMode === "body_secret") {
    return { [secretField]: secret, event: "ping", source: "external", value: 1 };
  }
  return { event: "ping", source: "external", value: 1 };
}

/** Build an executable PowerShell / Python / cURL request snippet for an inbound webhook channel. */
export function buildWebhookExample(
  channel: Pick<SignalChannel, "webhookUrl" | "authMode" | "headerName" | "secretField">,
  secret: string,
  format: WebhookExampleFormat = "powershell",
): string {
  const rawUrl = channel.webhookUrl ?? `http://127.0.0.1:${DEFAULT_WEBHOOK_PORT}/hooks/signals/<channel_id>`;
  const targetUrl = resolveRevealWebhookUrl(rawUrl, channel.authMode, secret);
  const headerName = channel.headerName || defaultHeaderForAuth("webhook", channel.authMode);
  const secretField = channel.secretField || DEFAULT_SECRET_FIELD;
  const payloadObj = sampleBodyObject(channel.authMode, secretField, secret);
  const payloadJson = JSON.stringify(payloadObj);

  if (format === "powershell") {
    const psUrl = escapePowerShellSingleQuoted(targetUrl);
    const psBody = escapePowerShellSingleQuoted(payloadJson);
    const psHeaderName = escapePowerShellSingleQuoted(headerName);
    const psSecret = escapePowerShellSingleQuoted(secret);
    if (channel.authMode === "body_secret" || channel.authMode === "query_token") {
      return [
        `$body = '${psBody}'`,
        `Invoke-RestMethod -Method Post -Uri '${psUrl}' -ContentType 'application/json; charset=utf-8' -Body $body`,
      ].join("\n");
    }
    if (channel.authMode === "bearer") {
      return [
        `$headers = @{ 'Authorization' = 'Bearer ${psSecret}' }`,
        `$body = '${psBody}'`,
        `Invoke-RestMethod -Method Post -Uri '${psUrl}' -Headers $headers -ContentType 'application/json; charset=utf-8' -Body $body`,
      ].join("\n");
    }
    if (channel.authMode === "hmac_sha256") {
      return [
        `$secret = '${psSecret}'`,
        `$body = '${psBody}'`,
        `$hmac = [System.Security.Cryptography.HMACSHA256]::new([Text.Encoding]::UTF8.GetBytes($secret))`,
        `$sig = -join ($hmac.ComputeHash([Text.Encoding]::UTF8.GetBytes($body)) | ForEach-Object { $_.ToString('x2') })`,
        `$headers = @{ '${psHeaderName}' = "sha256=$sig" }`,
        `Invoke-RestMethod -Method Post -Uri '${psUrl}' -Headers $headers -ContentType 'application/json; charset=utf-8' -Body $body`,
      ].join("\n");
    }
    return [
      `$headers = @{ '${psHeaderName}' = '${psSecret}' }`,
      `$body = '${psBody}'`,
      `Invoke-RestMethod -Method Post -Uri '${psUrl}' -Headers $headers -ContentType 'application/json; charset=utf-8' -Body $body`,
    ].join("\n");
  }

  if (format === "python") {
    const pyUrl = JSON.stringify(targetUrl);
    const pyBody = JSON.stringify(payloadObj);
    if (channel.authMode === "hmac_sha256") {
      return [
        "import hashlib, hmac, json, urllib.request",
        "",
        `secret = ${JSON.stringify(secret)}`,
        `payload = json.dumps(${pyBody}).encode("utf-8")`,
        'sig = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()',
        "req = urllib.request.Request(",
        `    ${pyUrl},`,
        "    data=payload,",
        `    headers={"Content-Type": "application/json", ${JSON.stringify(headerName)}: f"sha256={sig}"},`,
        '    method="POST",',
        ")",
        "with urllib.request.urlopen(req) as resp:",
        '    print(resp.status, resp.read().decode("utf-8"))',
      ].join("\n");
    }
    const pyHeaders: Record<string, string> = { "Content-Type": "application/json" };
    if (channel.authMode === "bearer") {
      pyHeaders.Authorization = `Bearer ${secret}`;
    } else if (channel.authMode === "header") {
      pyHeaders[headerName] = secret;
    }
    return [
      "import json, urllib.request",
      "",
      `payload = json.dumps(${pyBody}).encode("utf-8")`,
      "req = urllib.request.Request(",
      `    ${pyUrl},`,
      "    data=payload,",
      `    headers=${JSON.stringify(pyHeaders)},`,
      '    method="POST",',
      ")",
      "with urllib.request.urlopen(req) as resp:",
      '    print(resp.status, resp.read().decode("utf-8"))',
    ].join("\n");
  }

  const curlUrl = escapeCurlDoubleQuoted(targetUrl);
  const curlHeaderName = escapeCurlDoubleQuoted(headerName);
  const curlSecret = escapeCurlDoubleQuoted(secret);
  const curlBody = escapeCurlSingleQuoted(payloadJson);
  if (channel.authMode === "body_secret" || channel.authMode === "query_token") {
    return [
      `curl -X POST "${curlUrl}" \\`,
      '  -H "Content-Type: application/json" \\',
      `  -d '${curlBody}'`,
    ].join("\n");
  }
  if (channel.authMode === "bearer") {
    return [
      `curl -X POST "${curlUrl}" \\`,
      '  -H "Content-Type: application/json" \\',
      `  -H "Authorization: Bearer ${curlSecret}" \\`,
      `  -d '${curlBody}'`,
    ].join("\n");
  }
  if (channel.authMode === "hmac_sha256") {
    return [
      `BODY='${curlBody}'`,
      `SIG=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "${curlSecret}" -hex | awk '{print $2}')`,
      `curl -X POST "${curlUrl}" \\`,
      '  -H "Content-Type: application/json" \\',
      `  -H "${curlHeaderName}: sha256=$SIG" \\`,
      '  -d "$BODY"',
    ].join("\n");
  }
  return [
    `curl -X POST "${curlUrl}" \\`,
    '  -H "Content-Type: application/json" \\',
    `  -H "${curlHeaderName}: ${curlSecret}" \\`,
    `  -d '${curlBody}'`,
  ].join("\n");
}

/** Merge a live `platform.signals.changes` stream event into the current channel list. */
export function applySignalChannelChange(channels: SignalChannel[], change: SignalChannelChange): SignalChannel[] {
  if (change.kind === "deleted") {
    return channels.filter(item => item.channelId !== change.channelId);
  }
  if (!change.channel) return channels;
  const next = change.channel;
  const index = channels.findIndex(item => item.channelId === change.channelId);
  if (index === -1) {
    return [...channels, next];
  }
  const updated = [...channels];
  updated[index] = next;
  return updated;
}

export function formatRelativeTimestamp(epochMs: number, nowMs = Date.now()): string {
  const seconds = Math.max(0, (nowMs - epochMs) / 1000);
  if (seconds < 60) return t("just now");
  if (seconds < 3600) return t("{minutes} min ago", { minutes: Math.floor(seconds / 60) });
  if (seconds < 86400) return t("{hours} h ago", { hours: Math.floor(seconds / 3600) });
  return new Date(epochMs).toLocaleDateString(intlLocale(), { month: "short", day: "numeric" });
}

export function formatAuditTimestamp(epochMs: number): string {
  const date = new Date(epochMs);
  return date.toLocaleString(intlLocale(), {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

export function formatSignalTestResult(result: SignalTestResult): { tone: "muted" | "error"; text: string } {
  if (result.ok) {
    if (result.seq != null && result.latencyMs != null) {
      return { tone: "muted", text: t("Test signal recorded (seq {seq}, {ms} ms)", { seq: result.seq, ms: result.latencyMs }) };
    }
    if (result.seq != null) {
      return { tone: "muted", text: t("Test signal recorded (seq {seq})", { seq: result.seq }) };
    }
    if (result.kind === "webhook") {
      if (result.message && result.message !== "ok") {
        return { tone: "muted", text: result.message };
      }
      if (result.latencyMs != null) {
        return { tone: "muted", text: t("Webhook endpoint and credentials verified ({ms} ms)", { ms: result.latencyMs }) };
      }
      return { tone: "muted", text: t("Webhook endpoint and credentials verified") };
    }
    if (result.latencyMs != null) {
      return { tone: "muted", text: t("Connected ({ms} ms)", { ms: result.latencyMs }) };
    }
    return { tone: "muted", text: result.message };
  }
  const statusSuffix = result.status != null && !result.message.includes(String(result.status))
    ? ` (HTTP ${result.status})`
    : "";
  return { tone: "error", text: `${result.message}${statusSuffix}` };
}

const DIAGNOSTIC_AUDIT_CODES = new Set([
  "payload_too_large",
  "rate_limited",
  "invalid_payload",
  "invalid_content_type",
  "listener_unavailable",
  "http_error",
  "redirect_blocked",
  "timeout",
  "connection_error",
  "channel_error",
  "disconnected",
]);

function auditCodeLabel(code: string): string | null {
  switch (code) {
    case "probe_ok": return t("Dry-run probe passed");
    case "simulate": return t("Simulated signal sent");
    case "records_cleared": return t("Signal history cleared");
    case "test": return t("Test signal recorded");
    case "accepted": return t("Signal received");
    case "duplicate": return t("Duplicate signal ignored");
    case "timestamp_fallback": return t("Normalized out-of-range timestamp");
    case "channel_created": return t("Channel created");
    case "channel_updated": return t("Channel updated");
    case "channel_deleted": return t("Channel deleted");
    case "secret_rotated": return t("Webhook secret rotated");
    case "invalid_secret":
    case "missing_secret":
    case "invalid_signature":
      return t("Authentication rejected");
    case "rate_limited": return t("Rate limit exceeded");
    case "payload_too_large": return t("Payload exceeded size limit");
    case "channel_disabled": return t("Channel disabled");
    case "channel_not_found": return t("Unknown channel");
    case "invalid_payload": return t("Invalid payload");
    case "secret_missing": return t("Missing channel secret");
    case "listener_unavailable": return t("Webhook listener unavailable");
    case "invalid_content_type": return t("Unexpected content type");
    case "http_error": return t("Remote HTTP error");
    case "redirect_blocked": return t("Redirect blocked");
    case "timeout": return t("Connection timed out");
    case "connection_error": return t("Connection error");
    case "channel_error": return t("Channel error");
    case "connected": return t("Connected");
    case "disconnected": return t("Disconnected");
    case "reconnecting": return t("Reconnecting");
    default:
      return null;
  }
}

export function formatAuditDetail(entry: SignalAuditEntry): string {
  const rawDetail = (entry.detail ?? "").trim();
  if (entry.code === "simulate") {
    const match = rawDetail.match(/^Sent\s+(\d+)\s+simulated\s+signal/i);
    if (match) return t("Sent {count} simulated signal(s)", { count: Number(match[1]) });
    return t("Simulated signal sent");
  }
  if (entry.code === "records_cleared") {
    const match = rawDetail.match(/^Cleared\s+(\d+)\s+stored\s+signal/i);
    if (match) return t("Cleared {count} stored signal(s)", { count: Number(match[1]) });
    return t("Signal history cleared");
  }
  const label = auditCodeLabel(entry.code);
  if (!label) {
    return rawDetail || auditOutcomeLabel(entry.outcome);
  }
  const showDetail = rawDetail
    && rawDetail.toLowerCase() !== label.toLowerCase()
    && (DIAGNOSTIC_AUDIT_CODES.has(entry.code) || entry.outcome === "error" || entry.outcome === "rejected");
  if (!showDetail) {
    return label;
  }
  return `${label} — ${rawDetail}`;
}

export function formatAuditHover(entry: SignalAuditEntry): string {
  const parts = [auditDirectionLabel(entry.direction), entry.code];
  if (entry.statusCode != null) parts.push(`HTTP ${entry.statusCode}`);
  if (entry.detail) parts.push(entry.detail);
  return parts.join(" · ");
}

export function signalErrorText(reason: unknown): string {
  return reason instanceof Error ? reason.message : String(reason);
}

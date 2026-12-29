import { describe, expect, it } from "vitest";
import {
  applySignalChannelChange,
  buildConfigurePayload,
  buildWebhookExample,
  createInitialFormState,
  DEFAULT_WEBHOOK_PORT,
  defaultHeaderForAuth,
  formatAuditDetail,
  formatSignalTestResult,
  isSignalFormDirty,
  resolveRevealWebhookUrl,
  SAMPLE_SIGNAL_PAYLOAD,
  validateOutboundHeaderEntries,
  validateRateLimit,
  validateSecretField,
  validateSignalForm,
  validateSignalUrl,
  validateSimulatePayload,
  validateSubscribeMessage,
  validateWebhookPort,
  type SignalAuditEntry,
  type SignalChannel,
} from "./externalSignalForms";

function makeChannel(overrides: Partial<SignalChannel> = {}): SignalChannel {
  return {
    channelId: "sig_01020304",
    name: "Primary hook",
    kind: "webhook",
    enabled: true,
    state: "listening",
    problem: null,
    lastReceivedAt: null,
    configured: true,
    hasSecret: true,
    webhookUrl: "http://127.0.0.1:8752/hooks/signals/sig_01020304",
    authMode: "body_secret",
    headerName: null,
    secretField: "secret",
    dedupMode: "header_only",
    rateLimitPerMin: 60,
    url: null,
    headers: {},
    subscribeMessage: null,
    lastEventId: null,
    createdAt: "2026-12-14T00:00:00Z",
    updatedAt: "2026-12-14T00:00:00Z",
    revision: 1,
    ...overrides,
  };
}

function makeAudit(overrides: Partial<SignalAuditEntry>): SignalAuditEntry {
  return {
    id: 1,
    timestamp: 1_765_000_000_000,
    channelId: "sig_01020304",
    channelName: "Primary hook",
    direction: "inbound",
    outcome: "info",
    code: "probe_ok",
    detail: "",
    statusCode: 200,
    ...overrides,
  };
}

describe("externalSignalForms validation and payload builders", () => {
  it("reserves the upstream webhook port for the other desktop", () => {
    expect(DEFAULT_WEBHOOK_PORT).toBe(8754);
  });

  it("validates webhook listener port bounds (1024 to 65535)", () => {
    expect(validateWebhookPort("8752")).toEqual({ value: 8752, error: null });
    expect(validateWebhookPort("1024")).toEqual({ value: 1024, error: null });
    expect(validateWebhookPort("65535")).toEqual({ value: 65535, error: null });
    expect(validateWebhookPort("1023").error).toBeTruthy();
    expect(validateWebhookPort("65536").error).toBeTruthy();
    expect(validateWebhookPort("abc").error).toBeTruthy();
    expect(validateWebhookPort("").error).toBeTruthy();
  });

  it("validates outbound URLs by channel kind and rejects embedded credentials", () => {
    expect(validateSignalUrl("webhook", "")).toBeNull();
    expect(validateSignalUrl("websocket", "wss://feed.example.com/ws")).toBeNull();
    expect(validateSignalUrl("websocket", "ws://127.0.0.1:9000/stream")).toBeNull();
    expect(validateSignalUrl("websocket", "wss://user:pass@feed.example.com/ws")).toContain("credentials");
    expect(validateSignalUrl("websocket", "https://feed.example.com/ws")).toContain("ws://");
    expect(validateSignalUrl("sse", "https://feed.example.com/events")).toBeNull();
    expect(validateSignalUrl("sse", "http://127.0.0.1:9000/events")).toBeNull();
    expect(validateSignalUrl("sse", "https://token@feed.example.com/events")).toContain("credentials");
    expect(validateSignalUrl("sse", "wss://feed.example.com/events")).toContain("http://");
    expect(validateSignalUrl("sse", "not a url")).toBeTruthy();
  });

  it("validates secretField, subscribeMessage 8 KB UTF-8 limit, rate limit, and simulate JSON", () => {
    expect(validateSecretField("secret")).toBeNull();
    expect(validateSecretField("auth_token.v1")).toBeNull();
    expect(validateSecretField("1bad")).toBeTruthy();
    expect(validateSecretField("bad space")).toBeTruthy();

    expect(validateSubscribeMessage("")).toBeNull();
    expect(validateSubscribeMessage('{"op":"subscribe"}')).toBeNull();
    expect(validateSubscribeMessage("a".repeat(8192))).toBeNull();
    expect(validateSubscribeMessage("a".repeat(8193))).toContain("8 KB");
    expect(validateSubscribeMessage("中".repeat(2731))).toContain("8 KB");

    expect(validateRateLimit("1")).toEqual({ value: 1, error: null });
    expect(validateRateLimit("60")).toEqual({ value: 60, error: null });
    expect(validateRateLimit("600")).toEqual({ value: 600, error: null });
    expect(validateRateLimit("0").error).toBeTruthy();
    expect(validateRateLimit("601").error).toBeTruthy();
    expect(validateRateLimit("12.5").error).toBeTruthy();
    expect(validateRateLimit("").error).toBeTruthy();

    expect(validateSimulatePayload('{"event":"ping"}')).toEqual({ payload: { event: "ping" }, error: null });
    expect(validateSimulatePayload("null")).toEqual({ payload: null, error: "Payload cannot be null" });
    expect(validateSimulatePayload("[]").error).toBeTruthy();
    expect(validateSimulatePayload("{bad json").error).toBeTruthy();
    expect(validateSimulatePayload("   ").error).toBeTruthy();
  });

  it("validates outbound key-value headers against syntax, duplicates, control chars, and blocklist", () => {
    const ok = validateOutboundHeaderEntries([
      { id: "1", name: "X-Client", value: "demo" },
      { id: "2", name: "", value: "" },
      { id: "3", name: "X-Region", value: "eu-west" },
    ]);
    expect(ok).toEqual({ headers: { "X-Client": "demo", "X-Region": "eu-west" }, error: null });

    expect(validateOutboundHeaderEntries([{ id: "1", name: "", value: "orphan" }]).error).toBeTruthy();
    expect(validateOutboundHeaderEntries([{ id: "1", name: "Bad Header", value: "1" }]).error).toBeTruthy();
    expect(validateOutboundHeaderEntries([{ id: "1", name: "Host", value: "evil.example" }]).error).toBeTruthy();
    expect(validateOutboundHeaderEntries([{ id: "1", name: "Sec-WebSocket-Key", value: "abc" }]).error).toBeTruthy();
    expect(validateOutboundHeaderEntries([
      { id: "1", name: "X-Dup", value: "a" },
      { id: "2", name: "x-dup", value: "b" },
    ]).error).toContain("Duplicate");
    expect(validateOutboundHeaderEntries([{ id: "1", name: "X-Bad", value: "line1\nline2" }]).error).toBeTruthy();
  });

  it("builds create and edit payloads for body_secret, query_token, hmac_sha256, and outbound WS/SSE", () => {
    const bodySecretForm = {
      ...createInitialFormState(null, "webhook"),
      name: "TradingView Alerts",
      authMode: "body_secret" as const,
      secretField: "passphrase",
      dedupMode: "payload_id" as const,
      rateLimitPerMin: "90",
    };
    const bodyValidation = validateSignalForm(bodySecretForm, null);
    expect(bodyValidation.valid).toBe(true);
    expect(buildConfigurePayload(bodySecretForm, null, bodyValidation)).toEqual({
      operation: "create",
      name: "TradingView Alerts",
      kind: "webhook",
      enabled: true,
      authMode: "body_secret",
      secretField: "passphrase",
      dedupMode: "payload_id",
      rateLimitPerMin: 90,
    });

    const queryTokenForm = {
      ...createInitialFormState(null, "webhook"),
      name: "Plain Fallback",
      authMode: "query_token" as const,
      rateLimitPerMin: "30",
    };
    const queryValidation = validateSignalForm(queryTokenForm, null);
    expect(queryValidation.valid).toBe(true);
    expect(buildConfigurePayload(queryTokenForm, null, queryValidation)).toEqual({
      operation: "create",
      name: "Plain Fallback",
      kind: "webhook",
      enabled: true,
      authMode: "query_token",
      dedupMode: "header_only",
      rateLimitPerMin: 30,
    });

    const hmacForm = {
      ...createInitialFormState(null, "webhook"),
      name: "My Webhook",
      authMode: "hmac_sha256" as const,
      headerName: defaultHeaderForAuth("webhook", "hmac_sha256"),
      rateLimitPerMin: "120",
      secret: "custom-secret-123",
    };
    const hmacValidation = validateSignalForm(hmacForm, null);
    expect(hmacValidation.valid).toBe(true);
    expect(buildConfigurePayload(hmacForm, null, hmacValidation)).toEqual({
      operation: "create",
      name: "My Webhook",
      kind: "webhook",
      enabled: true,
      authMode: "hmac_sha256",
      headerName: "X-Talyx-Signature-256",
      dedupMode: "header_only",
      rateLimitPerMin: 120,
      secret: "custom-secret-123",
    });

    const existingWs = makeChannel({
      channelId: "sig_ws1",
      name: "Stream WS",
      kind: "websocket",
      state: "connected",
      webhookUrl: null,
      url: "wss://stream.example.com/live",
      authMode: "bearer",
      headerName: "Authorization",
      hasSecret: true,
      headers: { "X-Client": "v1" },
      subscribeMessage: '{"op":"subscribe"}',
    });
    const editWsForm = {
      ...createInitialFormState(existingWs),
      authMode: "none" as const,
      headers: [{ id: "h1", name: "X-Client", value: "v2" }],
      subscribeMessage: '{"op":"sub","topic":"alpha"}',
    };
    expect(isSignalFormDirty(createInitialFormState(existingWs), existingWs)).toBe(false);
    expect(isSignalFormDirty(editWsForm, existingWs)).toBe(true);
    const editWsValidation = validateSignalForm(editWsForm, existingWs);
    expect(editWsValidation.valid).toBe(true);
    expect(buildConfigurePayload(editWsForm, existingWs, editWsValidation)).toEqual({
      operation: "update",
      channelId: "sig_ws1",
      name: "Stream WS",
      enabled: true,
      authMode: "none",
      dedupMode: "header_only",
      url: "wss://stream.example.com/live",
      headers: { "X-Client": "v2" },
      subscribeMessage: '{"op":"sub","topic":"alpha"}',
      clearSecret: true,
    });

    // Editing a migrated outbound channel with missing secret rejects until a secret is provided or switched to none.
    const migratedSse = makeChannel({
      channelId: "sig_mig1",
      name: "Migrated SSE",
      kind: "sse",
      webhookUrl: null,
      url: "https://stream.example.com/events",
      authMode: "bearer",
      hasSecret: false,
      configured: false,
    });
    const migratedForm = createInitialFormState(migratedSse);
    expect(validateSignalForm(migratedForm, migratedSse).valid).toBe(false);
    expect(validateSignalForm({ ...migratedForm, secret: "restored-secret" }, migratedSse).valid).toBe(true);
  });

  it("constructs one-time query_token URLs safely without mutating other modes", () => {
    expect(resolveRevealWebhookUrl("http://127.0.0.1:8752/hooks/signals/sig_1?token=<secret>", "query_token", "a+b/c=d"))
      .toBe("http://127.0.0.1:8752/hooks/signals/sig_1?token=a%2Bb%2Fc%3Dd");
    expect(resolveRevealWebhookUrl("http://127.0.0.1:8752/hooks/signals/sig_1", "query_token", "<secret>"))
      .toBe("http://127.0.0.1:8752/hooks/signals/sig_1?token=<secret>");
    expect(resolveRevealWebhookUrl("http://127.0.0.1:8752/hooks/signals/sig_1", "body_secret", "sec-1"))
      .toBe("http://127.0.0.1:8752/hooks/signals/sig_1");
  });

  it("generates executable PowerShell, Python, and cURL examples across all 5 webhook auth modes", () => {
    const url = "http://127.0.0.1:8752/hooks/signals/sig_aaaa1111";

    // 1. body_secret
    const psBody = buildWebhookExample({ webhookUrl: url, authMode: "body_secret", headerName: null, secretField: "pass" }, "sec'1", "powershell");
    expect(psBody).toContain("Invoke-RestMethod -Method Post");
    expect(psBody).toContain('"pass":"sec\'\'1"');
    const pyBody = buildWebhookExample({ webhookUrl: url, authMode: "body_secret", headerName: null, secretField: "pass" }, "sec-1", "python");
    expect(pyBody).toContain("urllib.request.urlopen");
    expect(pyBody).toContain('"pass":"sec-1"');
    const curlBody = buildWebhookExample({ webhookUrl: url, authMode: "body_secret", headerName: null, secretField: "secret" }, "sec-1", "curl");
    expect(curlBody).toContain('"secret":"sec-1"');
    expect(curlBody).not.toContain("X-Talyx-Secret");

    // 2. query_token
    const psQuery = buildWebhookExample({ webhookUrl: `${url}?token=<secret>`, authMode: "query_token", headerName: null, secretField: null }, "tok+1", "powershell");
    expect(psQuery).toContain(`${url}?token=tok%2B1`);
    expect(psQuery).toContain(SAMPLE_SIGNAL_PAYLOAD);
    const pyQuery = buildWebhookExample({ webhookUrl: `${url}?token=<secret>`, authMode: "query_token", headerName: null, secretField: null }, "tok+1", "python");
    expect(pyQuery).toContain(`${url}?token=tok%2B1`);
    const curlQuery = buildWebhookExample({ webhookUrl: `${url}?token=<secret>`, authMode: "query_token", headerName: null, secretField: null }, "tok+1", "curl");
    expect(curlQuery).toContain(`"${url}?token=tok%2B1"`);

    // 3. header
    const psHeader = buildWebhookExample({ webhookUrl: url, authMode: "header", headerName: "X-Talyx-Secret", secretField: null }, "sec-1", "powershell");
    expect(psHeader).toContain("'X-Talyx-Secret' = 'sec-1'");
    const pyHeader = buildWebhookExample({ webhookUrl: url, authMode: "header", headerName: "X-Talyx-Secret", secretField: null }, "sec-1", "python");
    expect(pyHeader).toContain('"X-Talyx-Secret":"sec-1"');
    const curlHeader = buildWebhookExample({ webhookUrl: url, authMode: "header", headerName: "X-Talyx-Secret", secretField: null }, 'a"b$c\\d', "curl");
    expect(curlHeader).toContain(`-H "X-Talyx-Secret: a\\"b\\$c\\\\d"`);

    // 4. bearer
    const psBearer = buildWebhookExample({ webhookUrl: url, authMode: "bearer", headerName: "Authorization", secretField: null }, "tok-2", "powershell");
    expect(psBearer).toContain("'Authorization' = 'Bearer tok-2'");
    const pyBearer = buildWebhookExample({ webhookUrl: url, authMode: "bearer", headerName: "Authorization", secretField: null }, "tok-2", "python");
    expect(pyBearer).toContain('"Authorization":"Bearer tok-2"');
    const curlBearer = buildWebhookExample({ webhookUrl: url, authMode: "bearer", headerName: "Authorization", secretField: null }, "tok-2", "curl");
    expect(curlBearer).toContain(`-H "Authorization: Bearer tok-2"`);

    // 5. hmac_sha256
    const psHmac = buildWebhookExample({ webhookUrl: url, authMode: "hmac_sha256", headerName: "X-Talyx-Signature-256", secretField: null }, "key-3", "powershell");
    expect(psHmac).toContain("System.Security.Cryptography.HMACSHA256");
    expect(psHmac).toContain(`'X-Talyx-Signature-256' = "sha256=$sig"`);
    const pyHmac = buildWebhookExample({ webhookUrl: url, authMode: "hmac_sha256", headerName: "X-Talyx-Signature-256", secretField: null }, "key-3", "python");
    expect(pyHmac).toContain("hmac.new(secret.encode");
    expect(pyHmac).toContain('"X-Talyx-Signature-256": f"sha256={sig}"');
    const curlHmac = buildWebhookExample({ webhookUrl: url, authMode: "hmac_sha256", headerName: "X-Talyx-Signature-256", secretField: null }, "key-3", "curl");
    expect(curlHmac).toContain("openssl dgst -sha256 -hmac");
    expect(curlHmac).toContain(`-H "X-Talyx-Signature-256: sha256=$SIG"`);
  });

  it("merges live platform.signals.changes events cleanly", () => {
    const ch1 = makeChannel({ channelId: "sig_1", name: "One" });
    const ch2 = makeChannel({ channelId: "sig_2", name: "Two", kind: "sse", state: "connecting" });

    let list = applySignalChannelChange([ch1], { kind: "created", channelId: "sig_2", channel: ch2 });
    expect(list.map(item => item.channelId)).toEqual(["sig_1", "sig_2"]);

    list = applySignalChannelChange(list, {
      kind: "state",
      channelId: "sig_2",
      channel: { ...ch2, state: "error", problem: "Connection timed out" },
    });
    expect(list[1].state).toBe("error");
    expect(list[1].problem).toBe("Connection timed out");

    list = applySignalChannelChange(list, { kind: "deleted", channelId: "sig_1", channel: null });
    expect(list.map(item => item.channelId)).toEqual(["sig_2"]);
  });

  it("formats inline test results for dry-run webhook probes, outbound handshakes, and errors", () => {
    expect(formatSignalTestResult({
      ok: true,
      channelId: "sig_1",
      kind: "webhook",
      latencyMs: 3,
      status: 200,
      signalId: null,
      seq: null,
      message: "Webhook endpoint and credentials verified (3 ms)",
    })).toEqual({ tone: "muted", text: "Webhook endpoint and credentials verified (3 ms)" });

    expect(formatSignalTestResult({
      ok: true,
      channelId: "sig_2",
      kind: "websocket",
      latencyMs: 42,
      status: 101,
      signalId: null,
      seq: null,
      message: "ok",
    })).toEqual({ tone: "muted", text: "Connected (42 ms)" });

    expect(formatSignalTestResult({
      ok: false,
      channelId: "sig_2",
      kind: "sse",
      latencyMs: 120,
      status: 401,
      signalId: null,
      seq: null,
      message: "Unauthorized",
    })).toEqual({ tone: "error", text: "Unauthorized (HTTP 401)" });
  });

  it("formats distinct human audit labels while preserving diagnostic detail summaries", () => {
    expect(formatAuditDetail(makeAudit({ code: "probe_ok", outcome: "info", detail: "Webhook endpoint and credentials verified" })))
      .toBe("Dry-run probe passed");
    expect(formatAuditDetail(makeAudit({ code: "simulate", outcome: "accepted", detail: "Sent 1 simulated signal(s)" })))
      .toBe("Sent 1 simulated signal(s)");
    expect(formatAuditDetail(makeAudit({ code: "records_cleared", direction: "system", outcome: "info", detail: "Cleared 14 stored signal(s)" })))
      .toBe("Cleared 14 stored signal(s)");
    expect(formatAuditDetail(makeAudit({
      code: "invalid_content_type",
      direction: "outbound",
      outcome: "error",
      detail: "Remote endpoint did not return text/event-stream (got text/html)",
    }))).toBe("Unexpected content type — Remote endpoint did not return text/event-stream (got text/html)");
    expect(formatAuditDetail(makeAudit({
      code: "listener_unavailable",
      outcome: "error",
      detail: "Could not bind signal webhook port 8752: address in use",
    }))).toBe("Webhook listener unavailable — Could not bind signal webhook port 8752: address in use");
    expect(formatAuditDetail(makeAudit({
      code: "channel_error",
      direction: "outbound",
      outcome: "error",
      detail: "Malformed redirect Location header",
    }))).toBe("Channel error — Malformed redirect Location header");
    expect(formatAuditDetail(makeAudit({
      code: "http_error",
      direction: "outbound",
      outcome: "error",
      detail: "Remote endpoint returned HTTP 401",
      statusCode: 401,
    }))).toBe("Remote HTTP error — Remote endpoint returned HTTP 401");
  });
});

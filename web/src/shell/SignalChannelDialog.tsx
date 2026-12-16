import { useEffect, useRef, useState } from "react";
import {
  TxAlert, TxButton, TxDetails, TxDialog, TxField, TxIcon, TxIconButton, TxInput, TxSegmented, TxSelect, TxTextarea,
} from "@talyx/sdk";
import type { PlatformClient } from "../kernel/runtime";
import { copyTextToClipboard } from "./clipboard";
import { t } from "./i18n";
import {
  buildConfigurePayload,
  buildWebhookExample,
  createInitialFormState,
  defaultHeaderForAuth,
  DEFAULT_HEADER_NAME,
  DEFAULT_HMAC_HEADER_NAME,
  DEFAULT_SECRET_FIELD,
  DEFAULT_WEBHOOK_PORT,
  isSignalFormDirty,
  MAX_CUSTOM_HEADERS,
  MAX_RATE_LIMIT_PER_MIN,
  MIN_RATE_LIMIT_PER_MIN,
  OUTBOUND_AUTH_MODES,
  signalAuthModeHint,
  signalAuthModeLabel,
  signalDedupModeLabel,
  signalErrorText,
  signalKindLabel,
  validateSignalForm,
  WEBHOOK_AUTH_MODES,
  type HeaderEntry,
  type SignalAuthMode,
  type SignalChannel,
  type SignalChannelKind,
  type SignalDedupMode,
  type SignalFormState,
  type WebhookExampleFormat,
} from "./externalSignalForms";

export interface RevealedSecret {
  channelId: string;
  channelName: string;
  webhookUrl: string;
  authMode: SignalAuthMode;
  headerName: string | null;
  secretField: string | null;
  secret: string;
  rotated: boolean;
}

/** Shared Windows PowerShell / Python / cURL request snippet tabs for inbound webhooks. */
export function WebhookExampleTabs({
  webhookUrl,
  authMode,
  headerName,
  secretField,
  secret,
  codeDataAttr,
}: {
  webhookUrl: string | null | undefined;
  authMode: SignalAuthMode;
  headerName: string | null | undefined;
  secretField: string | null | undefined;
  secret: string;
  codeDataAttr?: string;
}) {
  const [format, setFormat] = useState<WebhookExampleFormat>("powershell");
  const [copied, setCopied] = useState(false);
  const timerRef = useRef<number | null>(null);
  const liveRef = useRef(true);

  useEffect(() => {
    liveRef.current = true;
    return () => {
      liveRef.current = false;
      if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    };
  }, []);

  const snippet = buildWebhookExample(
    { webhookUrl: webhookUrl ?? null, authMode, headerName: headerName ?? null, secretField: secretField ?? null },
    secret,
    format,
  );

  const handleCopy = async () => {
    const ok = await copyTextToClipboard(snippet);
    if (!liveRef.current || !ok) return;
    setCopied(true);
    if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    timerRef.current = window.setTimeout(() => { if (liveRef.current) setCopied(false); }, 1500);
  };

  return <div className="talyx-signal-snippet-box">
    <div className="talyx-signal-snippet-head">
      <TxSegmented
        label={t("Snippet format")}
        size="sm"
        value={format}
        onChange={next => { setFormat(next); setCopied(false); }}
        options={[
          { value: "powershell", label: "PowerShell" }, // i18n-ignore
          { value: "python", label: "Python" }, // i18n-ignore
          { value: "curl", label: "cURL" }, // i18n-ignore
        ]}
      />
      <TxButton size="sm" variant="quiet" onClick={() => void handleCopy()}>
        {copied ? t("Copied") : t("Copy")}
      </TxButton>
    </div>
    <div className="talyx-signal-snippet-inline">
      <pre
        className="talyx-extai-code"
        {...(codeDataAttr ? { [codeDataAttr]: "" } : {})}
      ><code>{snippet}</code></pre>
    </div>
  </div>;
}

export function SignalChannelDialog({ channel, platform, webhookPort, onClose, onSaved, onRecordsCleared }: {
  channel: SignalChannel | null;
  platform: PlatformClient;
  webhookPort?: number;
  onClose: () => void;
  onSaved: (channels: SignalChannel[], revealed: RevealedSecret | null) => void;
  onRecordsCleared?: (channels: SignalChannel[], clearedCount: number) => void;
}) {
  const editing = channel !== null;
  const [form, setForm] = useState<SignalFormState>(() => createInitialFormState(channel));
  const [saving, setSaving] = useState(false);
  const [rotating, setRotating] = useState(false);
  const [clearing, setClearing] = useState(false);
  const [confirmRotate, setConfirmRotate] = useState(false);
  const [confirmClear, setConfirmClear] = useState(false);
  const [copiedKey, setCopiedKey] = useState<"url" | "id" | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const nextHeaderIdRef = useRef(form.headers.length + 1);
  const copyTimerRef = useRef<number | null>(null);

  useEffect(() => () => {
    if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
  }, []);

  const validation = validateSignalForm(form, channel);
  const dirty = isSignalFormDirty(form, channel);
  const busy = saving || rotating || clearing;

  const handleKindChange = (nextKind: SignalChannelKind) => {
    if (editing || nextKind === form.kind) return;
    const nextAuth: SignalAuthMode = nextKind === "webhook" ? "body_secret" : "none";
    setForm(current => ({
      ...current,
      kind: nextKind,
      authMode: nextAuth,
      headerName: defaultHeaderForAuth(nextKind, nextAuth),
      secretField: DEFAULT_SECRET_FIELD,
      secret: "",
    }));
    setError(null);
  };

  const handleAuthModeChange = (nextAuth: SignalAuthMode) => {
    setForm(current => {
      const prevDefault = defaultHeaderForAuth(current.kind, current.authMode);
      const isDefaultHeader = !current.headerName.trim()
        || current.headerName === prevDefault
        || current.headerName === DEFAULT_HEADER_NAME
        || current.headerName === DEFAULT_HMAC_HEADER_NAME
        || current.headerName === "Authorization";
      return {
        ...current,
        authMode: nextAuth,
        headerName: isDefaultHeader ? defaultHeaderForAuth(current.kind, nextAuth) : current.headerName,
        ...(nextAuth === "none" ? { secret: "" } : {}),
      };
    });
    setError(null);
  };

  const addHeaderRow = () => {
    if (form.headers.length >= MAX_CUSTOM_HEADERS) return;
    const id = `hdr-new-${nextHeaderIdRef.current++}`;
    setForm(current => ({ ...current, headers: [...current.headers, { id, name: "", value: "" }] }));
  };

  const updateHeaderRow = (id: string, patch: Partial<Pick<HeaderEntry, "name" | "value">>) => {
    setForm(current => ({
      ...current,
      headers: current.headers.map(entry => entry.id === id ? { ...entry, ...patch } : entry),
    }));
  };

  const removeHeaderRow = (id: string) => {
    setForm(current => ({
      ...current,
      headers: current.headers.filter(entry => entry.id !== id),
    }));
  };

  const copyField = async (key: "url" | "id", value: string) => {
    const ok = await copyTextToClipboard(value);
    if (ok) {
      setCopiedKey(key);
      if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
      copyTimerRef.current = window.setTimeout(() => setCopiedKey(null), 1500);
    }
  };

  const fallbackWebhookUrl = (target: SignalChannel) =>
    target.webhookUrl || `http://127.0.0.1:${webhookPort ?? DEFAULT_WEBHOOK_PORT}/hooks/signals/${target.channelId}`;

  const handleSave = async () => {
    if (!validation.valid || busy) return;
    setSaving(true);
    setError(null);
    setNotice(null);
    try {
      const payload = buildConfigurePayload(form, channel, validation);
      const result = await platform["signals.configure"](payload);
      const savedChannel = result.channel;
      const revealedSecret: RevealedSecret | null = result.secret && savedChannel
        ? {
          channelId: savedChannel.channelId,
          channelName: savedChannel.name,
          webhookUrl: fallbackWebhookUrl(savedChannel),
          authMode: savedChannel.authMode,
          headerName: savedChannel.headerName ?? null,
          secretField: savedChannel.secretField ?? null,
          secret: result.secret,
          rotated: false,
        }
        : null;
      onSaved(result.channels, revealedSecret);
    } catch (reason) {
      setError(signalErrorText(reason));
    } finally {
      setSaving(false);
    }
  };

  const executeRotateSecret = async () => {
    if (!channel || channel.kind !== "webhook" || busy) return;
    setRotating(true);
    setError(null);
    setNotice(null);
    try {
      const result = await platform["signals.configure"]({
        operation: "rotate_secret",
        channelId: channel.channelId,
      });
      const updated = result.channel ?? channel;
      const revealedSecret: RevealedSecret | null = result.secret
        ? {
          channelId: updated.channelId,
          channelName: updated.name,
          webhookUrl: fallbackWebhookUrl(updated),
          authMode: updated.authMode,
          headerName: updated.headerName ?? null,
          secretField: updated.secretField ?? null,
          secret: result.secret,
          rotated: true,
        }
        : null;
      setConfirmRotate(false);
      onSaved(result.channels, revealedSecret);
    } catch (reason) {
      setError(signalErrorText(reason));
      setConfirmRotate(false);
    } finally {
      setRotating(false);
    }
  };

  const executeClearRecords = async () => {
    if (!channel || busy) return;
    setClearing(true);
    setError(null);
    setNotice(null);
    try {
      const result = await platform["signals.configure"]({
        operation: "clear_records",
        channelId: channel.channelId,
      });
      const count = result.clearedCount ?? 0;
      setConfirmClear(false);
      setNotice(t("Cleared {count} stored signal records.", { count }));
      onRecordsCleared?.(result.channels, count);
    } catch (reason) {
      setError(signalErrorText(reason));
      setConfirmClear(false);
    } finally {
      setClearing(false);
    }
  };

  const hasStoredSecret = Boolean(channel?.hasSecret);
  const authModes = form.kind === "webhook" ? WEBHOOK_AUTH_MODES : OUTBOUND_AUTH_MODES;
  const isQueryToken = form.kind === "webhook" && form.authMode === "query_token";
  const showCopyableWebhookUrl = form.kind === "webhook" && editing && Boolean(channel.webhookUrl) && channel.authMode !== "query_token" && !isQueryToken;
  const exampleUrl = editing ? fallbackWebhookUrl(channel) : `http://127.0.0.1:${webhookPort ?? DEFAULT_WEBHOOK_PORT}/hooks/signals/<channel_id>`;

  return <>
    <TxDialog
      open
      onOpenChange={open => { if (!open && !busy) onClose(); }}
      title={editing ? t("Edit {name}", { name: channel.name }) : t("Add signal channel")}
      size="standard"
      footer={<>
        <TxButton variant="quiet" disabled={busy} onClick={onClose}>{t("Cancel")}</TxButton>
        <TxButton variant="primary" loading={saving} disabled={!validation.valid || busy} onClick={() => void handleSave()}>
          {saving ? t("Saving…") : t("Save")}
        </TxButton>
      </>}
    >
      <div className="talyx-settings-form">
        <TxField label={t("Channel type")}>
          {editing ? (
            <div className="talyx-signal-readonly" data-signal-kind-readonly="">{signalKindLabel(form.kind)}</div>
          ) : (
            <TxSegmented
              label={t("Channel type")}
              size="sm"
              value={form.kind}
              onChange={handleKindChange}
              options={[
                { value: "webhook", label: signalKindLabel("webhook") },
                { value: "websocket", label: signalKindLabel("websocket") },
                { value: "sse", label: signalKindLabel("sse") },
              ]}
            />
          )}
        </TxField>

        {editing && (
          <TxField
            label={t("Channel ID")}
            hint={t("Use this ID in subscribed modules or external tools.")}
          >
            <div className="talyx-secret-field-row">
              <TxInput readOnly value={channel.channelId} className="talyx-signal-mono" data-signal-channel-id="" />
              <TxButton size="sm" onClick={() => void copyField("id", channel.channelId)}>
                {copiedKey === "id" ? t("Copied") : t("Copy ID")}
              </TxButton>
            </div>
          </TxField>
        )}

        <TxField label={t("Name")} error={form.name.length > 0 ? validation.nameError : undefined}>
          <TxInput
            value={form.name}
            maxLength={80}
            placeholder={t("e.g. Primary signal feed")}
            onChange={event => setForm(current => ({ ...current, name: event.target.value }))}
          />
        </TxField>

        {showCopyableWebhookUrl && channel?.webhookUrl && (
          <TxField label={t("Webhook URL")}>
            <div className="talyx-secret-field-row">
              <TxInput readOnly value={channel.webhookUrl} className="talyx-signal-mono" />
              <TxButton size="sm" onClick={() => void copyField("url", channel.webhookUrl!)}>
                {copiedKey === "url" ? t("Copied") : t("Copy URL")}
              </TxButton>
            </div>
          </TxField>
        )}

        {form.kind === "webhook" && editing && (channel.authMode === "query_token" || isQueryToken) && (
          <TxField label={t("Webhook URL")}>
            <p className="talyx-settings-form-help">
              {t("Full URL with ?token= is only shown once after creation or secret rotation. Rotate secret to view it again.")}
            </p>
          </TxField>
        )}

        {form.kind !== "webhook" && (
          <TxField
            label={t("Endpoint URL")}
            error={form.url.length > 0 ? validation.urlError : undefined}
          >
            <TxInput
              value={form.url}
              spellCheck={false}
              // i18n-ignore
              placeholder={form.kind === "websocket" ? "wss://example.com/stream" : "https://example.com/events"}
              onChange={event => setForm(current => ({ ...current, url: event.target.value }))}
            />
          </TxField>
        )}

        <TxField
          label={t("Authentication")}
          hint={signalAuthModeHint(form.kind, form.authMode)}
        >
          <TxSelect
            aria-label={t("Authentication")}
            value={form.authMode}
            onChange={event => handleAuthModeChange(event.target.value as SignalAuthMode)}
          >
            {authModes.map(mode => (
              <option key={mode} value={mode}>{signalAuthModeLabel(mode)}</option>
            ))}
          </TxSelect>
        </TxField>

        {isQueryToken && (
          <TxAlert tone="watch" title={t("Treat the query-token URL like a password")}>
            {t("URL tokens can appear in external logs or browser history. Use JSON body field or HTTP headers whenever possible, and never share or commit the full URL.")}
          </TxAlert>
        )}

        {form.kind === "webhook" && form.authMode === "body_secret" && (
          <TxField
            label={t("JSON secret field")}
            hint={t("Top-level JSON key carrying the secret (default: secret). Removed automatically before storing.")}
            error={validation.secretFieldError}
          >
            <TxInput
              value={form.secretField}
              spellCheck={false}
              // i18n-ignore
              placeholder={DEFAULT_SECRET_FIELD}
              onChange={event => setForm(current => ({ ...current, secretField: event.target.value }))}
            />
          </TxField>
        )}

        {((form.kind === "webhook" && (form.authMode === "header" || form.authMode === "hmac_sha256"))
          || (form.kind !== "webhook" && form.authMode === "header")) && (
          <TxField label={t("Header name")} error={validation.headerNameError}>
            <TxInput
              value={form.headerName}
              spellCheck={false}
              // i18n-ignore
              placeholder={form.authMode === "hmac_sha256" ? DEFAULT_HMAC_HEADER_NAME : DEFAULT_HEADER_NAME}
              onChange={event => setForm(current => ({ ...current, headerName: event.target.value }))}
            />
          </TxField>
        )}

        <TxField
          label={t("Deduplication")}
          hint={t("Duplicate keys are ignored for 90 days. Keep Header / SSE ID only unless your sender assigns a unique top-level id to each signal.")}
        >
          <TxSelect
            aria-label={t("Deduplication")}
            value={form.dedupMode}
            onChange={event => setForm(current => ({ ...current, dedupMode: event.target.value as SignalDedupMode }))}
          >
            <option value="header_only">{signalDedupModeLabel("header_only")}</option>
            <option value="payload_id">{signalDedupModeLabel("payload_id")}</option>
          </TxSelect>
        </TxField>

        {form.kind === "webhook" && (
          <TxField
            label={t("Rate limit (requests / min)")}
            hint={t("Between {low} and {high} requests per minute.", { low: MIN_RATE_LIMIT_PER_MIN, high: MAX_RATE_LIMIT_PER_MIN })}
            error={validation.rateLimitError}
          >
            <TxInput
              numeric
              type="number"
              min={MIN_RATE_LIMIT_PER_MIN}
              max={MAX_RATE_LIMIT_PER_MIN}
              value={form.rateLimitPerMin}
              onChange={event => setForm(current => ({ ...current, rateLimitPerMin: event.target.value }))}
            />
          </TxField>
        )}

        {form.kind === "webhook" && (
          <TxField
            label={editing ? t("Secret") : t("Custom secret (optional)")}
            hint={editing
              ? t("Enter a new secret to replace it on Save, or rotate to generate one immediately.")
              : t("Leave empty to generate a random 256-bit secret automatically.")}
          >
            <div className="talyx-secret-field-row">
              <TxInput
                type="password"
                autoComplete="off"
                value={form.secret}
                placeholder={editing && channel.hasSecret ? t("•••••••• (set)") : t("Auto-generated if left empty")}
                onChange={event => setForm(current => ({ ...current, secret: event.target.value }))}
              />
              {editing && (
                <TxButton size="sm" loading={rotating} disabled={busy} onClick={() => setConfirmRotate(true)}>
                  {t("Rotate secret")}
                </TxButton>
              )}
            </div>
          </TxField>
        )}

        {form.kind !== "webhook" && form.authMode !== "none" && (
          <TxField
            label={t("Secret")}
            hint={!editing && !form.secret.trim()
              ? t("Authentication secret is required for this mode")
              : t("Switch Authentication to None and save to remove a stored secret.")}
            error={editing && !hasStoredSecret && !form.secret.trim() ? validation.secretError : undefined}
          >
            <TxInput
              type="password"
              autoComplete="off"
              value={form.secret}
              placeholder={hasStoredSecret ? t("•••••••• (set)") : t("Enter authentication secret")}
              onChange={event => setForm(current => ({ ...current, secret: event.target.value }))}
            />
          </TxField>
        )}

        {form.kind === "websocket" && (
          <TxField
            label={t("Initial subscribe message (optional)")}
            hint={t("Sent once after each WebSocket connection opens (max 8 KB). Standard WebSocket ping/pong is supported automatically; custom JSON heartbeats are not yet supported.")}
            error={validation.subscribeMessageError}
          >
            <TxTextarea
              rows={3}
              spellCheck={false}
              className="talyx-code-textarea"
              // i18n-ignore
              placeholder='{"op":"subscribe","channel":"signals"}'
              value={form.subscribeMessage}
              onChange={event => setForm(current => ({ ...current, subscribeMessage: event.target.value }))}
            />
          </TxField>
        )}

        {form.kind !== "webhook" && (
          <TxField
            label={t("Custom headers (optional)")}
            hint={t("Non-secret headers sent with the connection request (exported with configuration backups).")}
            error={validation.headersError}
          >
            <div className="talyx-signal-headers-editor">
              {form.headers.map(entry => (
                <div key={entry.id} className="talyx-signal-header-row">
                  <TxInput
                    aria-label={t("Header name")}
                    spellCheck={false}
                    // i18n-ignore
                    placeholder="X-Client-Name"
                    value={entry.name}
                    onChange={event => updateHeaderRow(entry.id, { name: event.target.value })}
                  />
                  <TxInput
                    aria-label={t("Header value")}
                    spellCheck={false}
                    placeholder={t("Value")}
                    value={entry.value}
                    onChange={event => updateHeaderRow(entry.id, { value: event.target.value })}
                  />
                  <TxIconButton
                    size="sm"
                    icon="close"
                    label={t("Remove header")}
                    onClick={() => removeHeaderRow(entry.id)}
                  />
                </div>
              ))}
              <div>
                <TxButton
                  size="sm"
                  variant="quiet"
                  disabled={form.headers.length >= MAX_CUSTOM_HEADERS}
                  onClick={addHeaderRow}
                >
                  <TxIcon name="plus" />{t("Add header")}
                </TxButton>
              </div>
            </div>
          </TxField>
        )}

        {editing && form.kind === "webhook" && (
          <TxDetails label={t("Example request")}>
            <WebhookExampleTabs
              webhookUrl={exampleUrl}
              authMode={form.authMode}
              headerName={form.headerName}
              secretField={form.secretField}
              secret="<secret>"
            />
          </TxDetails>
        )}

        {editing && (
          <div className="talyx-signal-dialog-foot-actions">
            <span className="talyx-settings-form-help">
              {t("Clear stored signal records without changing this channel's configuration or secret.")}
            </span>
            <TxButton size="sm" variant="quiet" loading={clearing} disabled={busy} onClick={() => setConfirmClear(true)}>
              {t("Clear signal history")}
            </TxButton>
          </div>
        )}

        {notice && <p className="talyx-settings-form-help" role="status">{notice}</p>}
        {error && <p className="tx-error" role="alert">{error}</p>}
      </div>
    </TxDialog>

    {confirmRotate && channel && (
      <TxDialog
        open
        size="compact"
        title={t("Rotate secret for {name}?", { name: channel.name })}
        onOpenChange={open => { if (!open && !rotating) setConfirmRotate(false); }}
        footer={<>
          <TxButton variant="quiet" disabled={rotating} onClick={() => setConfirmRotate(false)}>{t("Cancel")}</TxButton>
          <TxButton variant="primary" loading={rotating} onClick={() => void executeRotateSecret()}>
            {t("Rotate secret")}
          </TxButton>
        </>}
      >
        <div className="talyx-settings-form">
          <p className="talyx-settings-form-help">
            {t("This immediately invalidates the current webhook secret and generates a new secret shown once.")}
          </p>
          {dirty && (
            <TxAlert tone="watch" title={t("Unsaved edits will be discarded")}>
              {t("Save your edits in the channel dialog first if you want to keep them before rotating the secret.")}
            </TxAlert>
          )}
        </div>
      </TxDialog>
    )}

    {confirmClear && channel && (
      <TxDialog
        open
        size="compact"
        title={t("Clear signal history for {name}?", { name: channel.name })}
        onOpenChange={open => { if (!open && !clearing) setConfirmClear(false); }}
        footer={<>
          <TxButton variant="quiet" disabled={clearing} onClick={() => setConfirmClear(false)}>{t("Cancel")}</TxButton>
          <TxButton variant="primary" loading={clearing} onClick={() => void executeClearRecords()}>
            {t("Clear history")}
          </TxButton>
        </>}
      >
        <p className="talyx-settings-form-help">
          {t("Removes all stored signal records and resets deduplication for this channel. Its URL, secret, and subscriptions stay intact.")}
        </p>
      </TxDialog>
    )}
  </>;
}

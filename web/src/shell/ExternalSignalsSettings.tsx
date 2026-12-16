import { useCallback, useEffect, useRef, useState } from "react";
import {
  TxAlert, TxButton, TxDetails, TxDialog, TxEmpty, TxField, TxIcon, TxIconButton, TxInput, TxMenu, TxRow,
  TxSettingsGroup, TxSettingsNote, TxSettingsPage, TxStateWord, TxSwitch, TxTextarea, TxTooltip, type TxMenuItem,
} from "@talyx/sdk";
import { platformRuntime } from "../kernel/runtime";
import { copyTextToClipboard } from "./clipboard";
import { t } from "./i18n";
import {
  applySignalChannelChange,
  DEFAULT_SIMULATE_PAYLOAD,
  DEFAULT_WEBHOOK_PORT,
  formatRelativeTimestamp,
  formatSignalTestResult,
  isQuietSignalState,
  MAX_WEBHOOK_PORT,
  MIN_WEBHOOK_PORT,
  resolveRevealWebhookUrl,
  signalErrorText,
  signalKindLabel,
  signalStateLabel,
  signalStateTone,
  validateSimulatePayload,
  validateWebhookPort,
  type SignalAuditEntry,
  type SignalAuditOutcome,
  type SignalChannel,
  type SignalChannelChange,
  type SignalListenerStatus,
} from "./externalSignalForms";
import { SignalAuditLogSection } from "./SignalAuditLogSection";
import { SignalChannelDialog, WebhookExampleTabs, type RevealedSecret } from "./SignalChannelDialog";

const AUDIT_PAGE_SIZE = 30;

function SecretRevealBox({ revealed, onDismiss }: { revealed: RevealedSecret; onDismiss: () => void }) {
  const [copied, setCopied] = useState<string | null>(null);
  const [copyError, setCopyError] = useState<string | null>(null);
  const timerRef = useRef<number | null>(null);
  const liveRef = useRef(true);

  useEffect(() => {
    liveRef.current = true;
    return () => {
      liveRef.current = false;
      if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    };
  }, []);

  const copy = async (key: string, value: string) => {
    const ok = await copyTextToClipboard(value);
    if (!liveRef.current) return;
    if (ok) {
      setCopyError(null);
      setCopied(key);
      if (timerRef.current !== null) window.clearTimeout(timerRef.current);
      timerRef.current = window.setTimeout(() => { if (liveRef.current) setCopied(null); }, 1500);
    } else {
      setCopyError(t("Couldn't copy to clipboard"));
    }
  };

  const displayUrl = resolveRevealWebhookUrl(revealed.webhookUrl, revealed.authMode, revealed.secret);

  return <TxSettingsGroup
    className="talyx-signal-reveal"
    data-signal-secret-reveal=""
    title={revealed.rotated
      ? t("New webhook secret for {name}", { name: revealed.channelName })
      : t("Webhook secret for {name}", { name: revealed.channelName })}
    detail={t("Shown once. Copy this secret now — it will not be shown again.")}
    action={<TxButton size="sm" variant="primary" onClick={onDismiss}>{t("Done")}</TxButton>}
  >
    {copyError && <TxSettingsNote tone="error">{copyError}</TxSettingsNote>}
    {revealed.authMode === "query_token" && (
      <TxSettingsNote>
        {t("The URL below includes your secret token. Treat it like a password and never share or leak it.")}
      </TxSettingsNote>
    )}
    <div className="talyx-signal-reveal-row">
      <span className="talyx-signal-reveal-label">{t("Webhook URL")}</span>
      <code className="talyx-signal-reveal-value" data-signal-reveal-url="">{displayUrl}</code>
      <TxButton size="sm" variant="quiet" onClick={() => void copy("url", displayUrl)}>
        {copied === "url" ? t("Copied") : t("Copy URL")}
      </TxButton>
    </div>
    <div className="talyx-signal-reveal-row">
      <span className="talyx-signal-reveal-label">{t("Secret")}</span>
      <code className="talyx-signal-reveal-value" data-signal-reveal-secret="">{revealed.secret}</code>
      <TxButton size="sm" variant="quiet" onClick={() => void copy("secret", revealed.secret)}>
        {copied === "secret" ? t("Copied") : t("Copy Secret")}
      </TxButton>
    </div>
    <div className="talyx-signal-reveal-example">
      <TxDetails label={t("Example request")}>
        <WebhookExampleTabs
          webhookUrl={revealed.webhookUrl}
          authMode={revealed.authMode}
          headerName={revealed.headerName}
          secretField={revealed.secretField}
          secret={revealed.secret}
          codeDataAttr="data-signal-reveal-example"
        />
      </TxDetails>
    </div>
  </TxSettingsGroup>;
}

function SimulateSignalDialog({
  channel,
  busy,
  onClose,
  onSubmit,
}: {
  channel: SignalChannel;
  busy: boolean;
  onClose: () => void;
  onSubmit: (payload: string) => Promise<void>;
}) {
  const [rawJson, setRawJson] = useState(DEFAULT_SIMULATE_PAYLOAD);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const validation = validateSimulatePayload(rawJson);

  const handleSend = async () => {
    if (busy || validation.error) return;
    setSubmitError(null);
    try {
      await onSubmit(rawJson);
    } catch (reason) {
      setSubmitError(signalErrorText(reason));
    }
  };

  return <TxDialog
    open
    size="standard"
    title={t("Simulate signal on {name}", { name: channel.name })}
    onOpenChange={open => { if (!open && !busy) onClose(); }}
    footer={<>
      <TxButton variant="quiet" disabled={busy} onClick={onClose}>{t("Cancel")}</TxButton>
      <TxButton
        variant="primary"
        loading={busy}
        disabled={Boolean(validation.error) || busy}
        onClick={() => void handleSend()}
      >
        {busy ? t("Sending…") : t("Send simulated signal")}
      </TxButton>
    </>}
  >
    <div className="talyx-settings-form">
      <TxAlert tone="watch" title={t("Live delivery warning")}>
        {t("Stores a signal in this channel and triggers subscribed charts and active bots.")}
      </TxAlert>
      <TxField
        label={t("Signal payload (JSON)")}
        error={validation.error ?? undefined}
      >
        <TxTextarea
          rows={6}
          spellCheck={false}
          className="talyx-code-textarea"
          value={rawJson}
          onChange={event => {
            setRawJson(event.target.value);
            if (submitError) setSubmitError(null);
          }}
        />
      </TxField>
      {submitError && <p className="tx-error" role="alert">{submitError}</p>}
    </div>
  </TxDialog>;
}

/** Settings › External Signals: dedicated webhook port, inbound webhook & outbound WS/SSE channel manager + audit log. */
export function ExternalSignalsSection({ workspaceId = "global", onSwitchToGlobal }: {
  workspaceId?: string;
  onSwitchToGlobal?: () => void;
}) {
  const runtime = platformRuntime();
  const platform = runtime.platform;
  const isGlobal = workspaceId === "global";

  const [listenerStatus, setListenerStatus] = useState<SignalListenerStatus | null>(null);
  const [configuredPort, setConfiguredPort] = useState<number>(DEFAULT_WEBHOOK_PORT);
  const [portInput, setPortInput] = useState<string>(String(DEFAULT_WEBHOOK_PORT));
  const [savingPort, setSavingPort] = useState(false);
  const [portNote, setPortNote] = useState<{ tone: "muted" | "error"; text: string } | null>(null);

  const [channels, setChannels] = useState<SignalChannel[] | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [dialog, setDialog] = useState<{ open: boolean; channel: SignalChannel | null }>({ open: false, channel: null });
  const [simulateChannel, setSimulateChannel] = useState<SignalChannel | null>(null);
  const [simulating, setSimulating] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState<SignalChannel | null>(null);
  const [confirmClear, setConfirmClear] = useState<SignalChannel | null>(null);
  const [revealed, setRevealed] = useState<RevealedSecret | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [testingId, setTestingId] = useState<string | null>(null);
  const [testNotes, setTestNotes] = useState<Record<string, { tone: "muted" | "error"; text: string }>>({});

  // Redacted audit log state (collapsed by default to keep settings calm).
  const [auditOpen, setAuditOpen] = useState<boolean>(false);
  const [filterChannelId, setFilterChannelId] = useState<string>("");
  const [filterOutcome, setFilterOutcome] = useState<string>("");
  const [auditEntries, setAuditEntries] = useState<SignalAuditEntry[]>([]);
  const [auditCursor, setAuditCursor] = useState<string | null>(null);
  const [auditLoading, setAuditLoading] = useState<boolean>(false);
  const [auditLoadingMore, setAuditLoadingMore] = useState<boolean>(false);
  const [auditError, setAuditError] = useState<string | null>(null);

  const mountedRef = useRef(true);
  const copyTimerRef = useRef<number | null>(null);
  const channelsReqRef = useRef(0);
  const statusReqRef = useRef(0);
  const auditReqRef = useRef(0);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
    };
  }, []);

  const refreshStatus = useCallback(async (syncInput = false) => {
    if (!isGlobal) return;
    const reqId = ++statusReqRef.current;
    try {
      const statusResult = await platform["signals.status"]({});
      if (!mountedRef.current || reqId !== statusReqRef.current) return;
      setListenerStatus(statusResult);
      const nextPort = Number.isInteger(statusResult.configuredPort) && statusResult.configuredPort > 0
        ? statusResult.configuredPort
        : DEFAULT_WEBHOOK_PORT;
      setConfiguredPort(nextPort);
      if (syncInput) setPortInput(String(nextPort));
    } catch {
      // Keep previous listener state if status is transiently unavailable.
    }
  }, [platform, isGlobal]);

  const refreshChannels = useCallback(async () => {
    if (!isGlobal) return;
    const reqId = ++channelsReqRef.current;
    try {
      const next = await platform["signals.channels"]({});
      if (!mountedRef.current || reqId !== channelsReqRef.current) return;
      setChannels(next);
      setLoadError(null);
    } catch (reason) {
      if (!mountedRef.current || reqId !== channelsReqRef.current) return;
      setLoadError(signalErrorText(reason));
    }
  }, [platform, isGlobal]);

  const loadAudit = useCallback(async (cursor: string | null) => {
    if (!isGlobal) return;
    const reqId = ++auditReqRef.current;
    if (cursor) setAuditLoadingMore(true);
    else setAuditLoading(true);
    try {
      const response = await platform["signals.log"]({
        ...(filterChannelId ? { channelId: filterChannelId } : {}),
        ...(filterOutcome ? { outcome: filterOutcome as SignalAuditOutcome } : {}),
        ...(cursor ? { cursor } : {}),
        limit: AUDIT_PAGE_SIZE,
      });
      if (!mountedRef.current || reqId !== auditReqRef.current) return;
      setAuditEntries(current => {
        if (!cursor) return response.entries;
        const existingIds = new Set(current.map(item => item.id));
        const appended = response.entries.filter(item => !existingIds.has(item.id));
        return [...current, ...appended];
      });
      setAuditCursor(response.nextCursor ?? null);
      setAuditError(null);
    } catch (reason) {
      if (!mountedRef.current || reqId !== auditReqRef.current) return;
      setAuditError(signalErrorText(reason));
    } finally {
      if (mountedRef.current && reqId === auditReqRef.current) {
        setAuditLoading(false);
        setAuditLoadingMore(false);
      }
    }
  }, [platform, isGlobal, filterChannelId, filterOutcome]);

  useEffect(() => {
    if (!isGlobal) return;
    void refreshStatus(true);
    void refreshChannels();
    let closed = false;
    let closeSub: (() => Promise<void>) | null = null;
    void runtime.bridge.subscribe("platform.signals.changes", {}, item => {
      if (!mountedRef.current) return;
      const change = item as unknown as SignalChannelChange;
      setChannels(current => current ? applySignalChannelChange(current, change) : current);
      if (change.kind === "deleted") {
        setFilterChannelId(current => current === change.channelId ? "" : current);
        setRevealed(current => current?.channelId === change.channelId ? null : current);
      }
    }).then(
      sub => {
        if (closed) void sub.close();
        else closeSub = sub.close;
      },
      () => undefined,
    );
    return () => {
      closed = true;
      void closeSub?.();
    };
  }, [runtime, isGlobal, refreshStatus, refreshChannels]);

  useEffect(() => {
    if (!isGlobal || !auditOpen) return;
    void loadAudit(null);
  }, [isGlobal, auditOpen, loadAudit]);

  const setTestNote = (channelId: string, value: { tone: "muted" | "error"; text: string } | null) => {
    setTestNotes(current => {
      const next = { ...current };
      if (value) next[channelId] = value;
      else delete next[channelId];
      return next;
    });
  };

  const portValidation = validateWebhookPort(portInput);
  const portDirty = portValidation.value !== null && portValidation.value !== configuredPort;

  const saveWebhookPort = async () => {
    if (savingPort || portValidation.value === null) return;
    setSavingPort(true);
    setPortNote(null);
    try {
      await platform["settings.write"]({
        module: "platform",
        workspaceId: "global",
        values: { signalWebhookPort: portValidation.value },
      });
      if (!mountedRef.current) return;
      const [nextStatus] = await Promise.all([
        platform["signals.status"]({}),
        refreshChannels(),
      ]);
      if (!mountedRef.current) return;
      setListenerStatus(nextStatus);
      setConfiguredPort(portValidation.value);
      setPortInput(String(portValidation.value));
      if (nextStatus.state === "listening" && nextStatus.boundPort) {
        setPortNote({ tone: "muted", text: t("Listening on 127.0.0.1:{port}", { port: nextStatus.boundPort }) });
      }
    } catch (reason) {
      if (!mountedRef.current) return;
      setPortNote({ tone: "error", text: signalErrorText(reason) });
    } finally {
      if (mountedRef.current) setSavingPort(false);
    }
  };

  const copyRowValue = async (channel: SignalChannel, label: string, value: string) => {
    const ok = await copyTextToClipboard(value);
    if (!mountedRef.current) return;
    if (!ok) {
      setTestNote(channel.channelId, { tone: "error", text: t("Couldn't copy to clipboard") });
      return;
    }
    setTestNote(channel.channelId, { tone: "muted", text: label });
    if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
    copyTimerRef.current = window.setTimeout(() => {
      if (mountedRef.current) setTestNote(channel.channelId, null);
    }, 1800);
  };

  const executeClearRecords = async (channel: SignalChannel) => {
    setBusyId(channel.channelId);
    setTestNote(channel.channelId, null);
    try {
      const result = await platform["signals.configure"]({
        operation: "clear_records",
        channelId: channel.channelId,
      });
      if (!mountedRef.current) return;
      setChannels(result.channels);
      setConfirmClear(null);
      setTestNote(channel.channelId, {
        tone: "muted",
        text: t("Cleared {count} stored signal records.", { count: result.clearedCount ?? 0 }),
      });
      if (auditOpen) void loadAudit(null);
    } catch (reason) {
      if (!mountedRef.current) return;
      setTestNote(channel.channelId, { tone: "error", text: signalErrorText(reason) });
      setConfirmClear(null);
    } finally {
      if (mountedRef.current) setBusyId(null);
    }
  };

  const toggleEnabled = async (channel: SignalChannel, enabled: boolean) => {
    setBusyId(channel.channelId);
    setTestNote(channel.channelId, null);
    try {
      const result = await platform["signals.configure"]({
        operation: "update",
        channelId: channel.channelId,
        enabled,
      });
      if (!mountedRef.current) return;
      setChannels(result.channels);
      void refreshStatus(false);
      if (auditOpen) void loadAudit(null);
    } catch (reason) {
      if (!mountedRef.current) return;
      setTestNote(channel.channelId, { tone: "error", text: signalErrorText(reason) });
      void refreshChannels();
    } finally {
      if (mountedRef.current) setBusyId(null);
    }
  };

  const runTest = async (channel: SignalChannel) => {
    setBusyId(channel.channelId);
    setTestingId(channel.channelId);
    setTestNote(channel.channelId, null);
    try {
      const result = await platform["signals.test"]({ channelId: channel.channelId });
      if (!mountedRef.current) return;
      setTestNote(channel.channelId, formatSignalTestResult(result));
      void refreshChannels();
      if (auditOpen) void loadAudit(null);
    } catch (reason) {
      if (!mountedRef.current) return;
      setTestNote(channel.channelId, { tone: "error", text: signalErrorText(reason) });
    } finally {
      if (mountedRef.current) {
        setBusyId(null);
        setTestingId(null);
      }
    }
  };

  const runSimulate = async (channel: SignalChannel, rawJson: string) => {
    const parsed = validateSimulatePayload(rawJson);
    if (parsed.error || parsed.payload === null) return;
    setSimulating(true);
    setTestNote(channel.channelId, null);
    try {
      const result = await platform["signals.simulate"]({
        channelId: channel.channelId,
        payload: parsed.payload,
        contentType: "json",
      });
      if (!mountedRef.current) return;
      setSimulateChannel(null);
      setTestNote(channel.channelId, { tone: "muted", text: result.message });
      void refreshChannels();
      if (auditOpen) void loadAudit(null);
    } finally {
      if (mountedRef.current) setSimulating(false);
    }
  };

  const executeDelete = async (channel: SignalChannel) => {
    setBusyId(channel.channelId);
    try {
      const result = await platform["signals.configure"]({
        operation: "delete",
        channelId: channel.channelId,
      });
      if (!mountedRef.current) return;
      setChannels(result.channels);
      setConfirmDelete(null);
      setTestNote(channel.channelId, null);
      if (revealed?.channelId === channel.channelId) setRevealed(null);
      if (filterChannelId === channel.channelId) setFilterChannelId("");
      void refreshStatus(false);
      if (auditOpen) void loadAudit(null);
    } catch (reason) {
      if (!mountedRef.current) return;
      setTestNote(channel.channelId, { tone: "error", text: signalErrorText(reason) });
      setConfirmDelete(null);
    } finally {
      if (mountedRef.current) setBusyId(null);
    }
  };

  if (!isGlobal) {
    return <TxSettingsPage>
      <TxSettingsGroup
        title={t("Global only")}
        action={onSwitchToGlobal && (
          <TxButton size="sm" onClick={onSwitchToGlobal}>{t("Switch to Global")}</TxButton>
        )}
      >
        <TxSettingsNote>
          {t("External signal channels are shared across all workspaces. Switch to Global to add or manage channels.")}
        </TxSettingsNote>
      </TxSettingsGroup>
    </TxSettingsPage>;
  }

  const listenerDetail = listenerStatus?.state === "listening" && listenerStatus.boundPort
    ? t("Listening on 127.0.0.1:{port}", { port: listenerStatus.boundPort })
    : "127.0.0.1";
  const showSavePort = portDirty || savingPort || listenerStatus?.state === "port_conflict";
  const portTitle = <TxTooltip
    label={t("Listens only on 127.0.0.1 (isolated from the main TALYX port). If exposing via a public tunnel, forward only this port.")}
  >
    <span className="talyx-tip-target" tabIndex={0}>{t("Webhook port")}</span>
  </TxTooltip>;

  return <TxSettingsPage>
    {revealed && <SecretRevealBox revealed={revealed} onDismiss={() => setRevealed(null)} />}

    <TxSettingsGroup title={t("Webhook listener")} data-signal-listener="">
      {listenerStatus?.state === "port_conflict" && (
        <TxAlert
          tone="failed"
          title={t("Webhook port {port} is unavailable", { port: listenerStatus.configuredPort })}
        >
          {listenerStatus.problem || t("Choose another local port (1024–65535) and save to rebind the webhook listener.")}
        </TxAlert>
      )}
      <TxRow
        tone={listenerStatus?.state === "port_conflict" ? "failed" : "default"}
        title={portTitle}
        detail={listenerDetail}
      >
        <div className="talyx-signal-port-controls">
          <TxInput
            numeric
            type="number"
            min={MIN_WEBHOOK_PORT}
            max={MAX_WEBHOOK_PORT}
            aria-label={t("Webhook port")}
            className="talyx-signal-port-input"
            value={portInput}
            onChange={event => {
              setPortInput(event.target.value);
              if (portNote) setPortNote(null);
            }}
            onKeyDown={event => {
              if (event.key === "Enter" && portDirty && !savingPort && portValidation.value !== null) {
                void saveWebhookPort();
              }
            }}
          />
          {showSavePort && (
            <TxButton
              variant="primary"
              loading={savingPort}
              disabled={savingPort || portValidation.value === null}
              onClick={() => void saveWebhookPort()}
            >
              {savingPort ? t("Saving…") : t("Save")}
            </TxButton>
          )}
        </div>
      </TxRow>
      {portValidation.error && <TxSettingsNote tone="error">{portValidation.error}</TxSettingsNote>}
      {portNote && <TxSettingsNote tone={portNote.tone}>{portNote.text}</TxSettingsNote>}
    </TxSettingsGroup>

    <TxSettingsGroup
      title={t("Signal channels")}
      action={
        <TxButton size="sm" onClick={() => setDialog({ open: true, channel: null })}>
          <TxIcon name="plus" />{t.c("external_signals", "Add channel")}
        </TxButton>
      }
    >
      {loadError && <TxSettingsNote tone="error">{t("Couldn't read signal channels.")} {loadError}</TxSettingsNote>}
      {!loadError && channels === null && <TxSettingsNote>{t("Loading…")}</TxSettingsNote>}
      {channels && channels.length === 0 && (
        <TxEmpty
          title={t("No external signal channels")}
          text={t("Add an inbound webhook or outbound subscription to start receiving signals.")}
        />
      )}
      {channels && channels.map(channel => {
        const isQueryToken = channel.kind === "webhook" && channel.authMode === "query_token";
        const canCopyUrl = channel.kind === "webhook" && !isQueryToken && Boolean(channel.webhookUrl);
        const endpoint = channel.kind === "webhook"
          ? (isQueryToken ? null : channel.webhookUrl)
          : channel.url;
        const lastText = channel.lastReceivedAt != null
          ? t("Last received {time}", { time: formatRelativeTimestamp(channel.lastReceivedAt) })
          : t("No signals received yet");
        const summaryLine = `${signalKindLabel(channel.kind)} · ${lastText}`;
        const testNote = testNotes[channel.channelId];
        const missingSecret = !channel.configured;
        const testDisabled = busyId !== null || (channel.kind === "webhook" && !channel.enabled);
        const simulateDisabled = busyId !== null || !channel.enabled;
        const showState = !isQuietSignalState(channel.state);
        const missingSecretDetail = missingSecret && !channel.problem
          ? (channel.kind === "webhook"
            ? t("Channel secret is missing; rotate it in settings")
            : t("Channel secret is missing; update it in settings"))
          : null;

        const menuItems: TxMenuItem[] = [
          ...(canCopyUrl
            ? [{
              id: "copy-url",
              label: t("Copy URL"),
              icon: "copy" as const,
              onSelect: () => void copyRowValue(channel, t("Webhook URL copied"), channel.webhookUrl!),
            }]
            : []),
          {
            id: "copy-id",
            label: t("Copy ID"),
            icon: "copy",
            onSelect: () => void copyRowValue(channel, t("Channel ID copied"), channel.channelId),
          },
          {
            id: "simulate",
            label: t("Simulate signal…"),
            icon: "play",
            disabled: simulateDisabled,
            onSelect: () => setSimulateChannel(channel),
          },
          {
            id: "edit",
            label: t("Edit…"),
            icon: "edit",
            separated: true,
            onSelect: () => setDialog({ open: true, channel }),
          },
          {
            id: "clear",
            label: t("Clear signal history…"),
            icon: "history",
            onSelect: () => setConfirmClear(channel),
          },
          {
            id: "delete",
            label: t("Delete channel"),
            icon: "trash",
            tone: "danger",
            separated: true,
            onSelect: () => setConfirmDelete(channel),
          },
        ];

        return <div key={channel.channelId} data-signal-channel={channel.channelId}>
          <TxRow
            tone={!channel.enabled ? "off" : (channel.state === "error" || missingSecret) ? "failed" : "default"}
            title={
              <span className="talyx-signal-row-title">
                <span>{channel.name}</span>
                {missingSecret && (
                  <TxStateWord tone="fix" data-signal-missing-secret="">
                    {t("Missing secret")}
                  </TxStateWord>
                )}
                {showState && !(missingSecret && channel.state === "error") && (
                  <TxStateWord
                    tone={signalStateTone(channel.state)}
                    title={channel.problem ?? undefined}
                  >
                    {signalStateLabel(channel.state)}
                  </TxStateWord>
                )}
              </span>
            }
            detail={
              <span className="talyx-signal-row-detail">
                <span className="talyx-signal-row-meta">{summaryLine}</span>
                {endpoint && (
                  <span className="talyx-signal-row-endpoint" title={endpoint}>{endpoint}</span>
                )}
                {!endpoint && isQueryToken && (
                  <span className="talyx-signal-row-meta">{t("Rotate secret to view full URL")}</span>
                )}
                {channel.problem && channel.enabled && (
                  <span className="tx-error" data-signal-problem="">{channel.problem}</span>
                )}
                {missingSecretDetail && (
                  <span className="tx-error" data-signal-problem="">{missingSecretDetail}</span>
                )}
                {testNote && (
                  <span className={testNote.tone === "error" ? "tx-error" : "tx-muted"} data-signal-test-result="">
                    {testNote.text}
                  </span>
                )}
              </span>
            }
          >
            <div className="tx-row tx-nowrap talyx-signal-row-actions">
              <TxButton
                size="sm"
                loading={testingId === channel.channelId}
                disabled={testDisabled}
                onClick={() => void runTest(channel)}
              >
                {testingId === channel.channelId ? t("Testing…") : t("Test")}
              </TxButton>
              <TxSwitch
                hideLabel
                label={t("{name} on", { name: channel.name })}
                checked={channel.enabled}
                disabled={busyId !== null}
                onCheckedChange={next => void toggleEnabled(channel, next)}
              />
              <TxMenu
                label={t("{name} actions", { name: channel.name })}
                align="end"
                trigger={
                  <TxIconButton
                    size="sm"
                    icon="more"
                    label={t("{name} actions", { name: channel.name })}
                    disabled={busyId !== null}
                  />
                }
                items={menuItems}
              />
            </div>
          </TxRow>
        </div>;
      })}
    </TxSettingsGroup>

    <SignalAuditLogSection
      open={auditOpen}
      onToggle={() => setAuditOpen(current => !current)}
      channels={channels}
      filterChannelId={filterChannelId}
      filterOutcome={filterOutcome}
      entries={auditEntries}
      cursor={auditCursor}
      loading={auditLoading}
      loadingMore={auditLoadingMore}
      error={auditError}
      onFilterChannelChange={setFilterChannelId}
      onFilterOutcomeChange={setFilterOutcome}
      onRefresh={() => void loadAudit(null)}
      onLoadMore={cursor => void loadAudit(cursor)}
    />

    {dialog.open && (
      <SignalChannelDialog
        channel={dialog.channel}
        platform={platform}
        webhookPort={listenerStatus?.boundPort ?? configuredPort}
        onClose={() => setDialog({ open: false, channel: null })}
        onSaved={(nextChannels, secretInfo) => {
          setChannels(nextChannels);
          setDialog({ open: false, channel: null });
          if (secretInfo) setRevealed(secretInfo);
          void refreshStatus(false);
          if (auditOpen) void loadAudit(null);
        }}
        onRecordsCleared={nextChannels => {
          setChannels(nextChannels);
          if (auditOpen) void loadAudit(null);
        }}
      />
    )}

    {simulateChannel && (
      <SimulateSignalDialog
        channel={simulateChannel}
        busy={simulating}
        onClose={() => setSimulateChannel(null)}
        onSubmit={rawJson => runSimulate(simulateChannel, rawJson)}
      />
    )}

    {confirmClear && (
      <TxDialog
        open
        size="compact"
        title={t("Clear signal history for {name}?", { name: confirmClear.name })}
        onOpenChange={open => { if (!open && busyId === null) setConfirmClear(null); }}
        footer={<>
          <TxButton variant="quiet" disabled={busyId !== null} onClick={() => setConfirmClear(null)}>{t("Cancel")}</TxButton>
          <TxButton variant="primary" loading={busyId === confirmClear.channelId} onClick={() => void executeClearRecords(confirmClear)}>
            {t("Clear history")}
          </TxButton>
        </>}
      >
        <p className="talyx-settings-form-help">
          {t("Removes all stored signal records and resets deduplication for this channel. Its URL, secret, and subscriptions stay intact.")}
        </p>
      </TxDialog>
    )}

    {confirmDelete && (
      <TxDialog
        open
        size="compact"
        title={t("Delete {value}?", { value: confirmDelete.name })}
        onOpenChange={open => { if (!open && busyId === null) setConfirmDelete(null); }}
        footer={<>
          <TxButton variant="quiet" disabled={busyId !== null} onClick={() => setConfirmDelete(null)}>{t("Cancel")}</TxButton>
          <TxButton variant="primary" loading={busyId === confirmDelete.channelId} onClick={() => void executeDelete(confirmDelete)}>
            {t("Delete")}
          </TxButton>
        </>}
      >
        <p className="talyx-settings-form-help">
          {t("Deleting this channel stops signal ingestion and removes its stored signal records.")}
        </p>
      </TxDialog>
    )}
  </TxSettingsPage>;
}

import { intlLocale, translator } from "@talyx/sdk";
import { t } from "./i18n";
import { useCallback, useEffect, useRef, useState } from "react";
import {
  ModuleView, TxButton, TxDialog, TxEmpty, TxField, TxIcon, TxIconButton, TxInput, TxMenu, TxRow,
  TxSettingsGroup, TxSettingsNote, TxSettingsPage, TxSwitch, TxTextarea, TxTooltip, type Json,
} from "@talyx/sdk";
import type { Platform } from "@talyx/sdk";
import { platformRuntime, type PlatformClient } from "../kernel/runtime";
import {
  asBoolMap,
  channelDetail,
  channelSchemas,
  errorText,
  MAX_KEYWORD_BYTES,
  parseCustomHeadersText,
  resolveEffectiveModuleBanner,
  validateJsonTemplateText,
  type Channel,
  type ChannelKind,
} from "./notificationChannelForms";

export { parseCustomHeadersText, resolveEffectiveModuleBanner, validateJsonTemplateText } from "./notificationChannelForms";

type ChannelCredentials = Platform.ChannelCredentials;
type ChannelSave = Platform.ChannelSave;
type ChannelSettings = Platform.ChannelSettings;
type PlatformTypes = Platform.ContractTypes;

/** Two-layer in-app notification banner controls (master switch + dynamic enabled module list). */
function InAppNotificationSettings({ workspaceId }: { workspaceId: string }) {
  const runtime = platformRuntime(), kernel = runtime.kernel, platform = runtime.platform;
  const inWorkspace = workspaceId !== "global";
  const [, redraw] = useState(0);
  useEffect(() => kernel.change.watch(redraw), [kernel]);

  const [master, setMaster] = useState<{ value: boolean; source: "default" | "global" | "workspace" } | null>(null);
  const [globalModules, setGlobalModules] = useState<Record<string, boolean>>({});
  const [workspaceModules, setWorkspaceModules] = useState<Record<string, boolean> | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const reqIdRef = useRef(0);
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);

  const load = useCallback(async () => {
    const reqId = ++reqIdRef.current;
    try {
      const globalRead = await platform["settings.read"]({
        module: "platform",
        workspaceId: "global",
        keys: ["inAppNotifications", "inAppModules"],
      });
      const scopedRead = inWorkspace
        ? await platform["settings.read"]({
          module: "platform",
          workspaceId,
          keys: ["inAppNotifications", "inAppModules"],
        })
        : globalRead;
      if (!mountedRef.current || reqId !== reqIdRef.current) return;
      const masterEntry = scopedRead.values.inAppNotifications;
      setMaster({ value: masterEntry?.value === true, source: masterEntry?.source ?? "default" });
      setGlobalModules(asBoolMap(globalRead.values.inAppModules?.value));
      const localEntry = scopedRead.values.inAppModules;
      setWorkspaceModules(inWorkspace && localEntry?.source === "workspace" ? asBoolMap(localEntry.value) : null);
      setError(null);
    } catch (reason) {
      if (!mountedRef.current || reqId !== reqIdRef.current) return;
      setError(errorText(reason));
    }
  }, [platform, workspaceId, inWorkspace]);

  useEffect(() => {
    reqIdRef.current += 1;
    setMaster(null);
    setError(null);
    void load();
    let closed = false, close: (() => Promise<void>) | null = null;
    void runtime.bridge.subscribe("platform.settings.changes", {}, item => {
      const change = item as { module: string; workspaceId: string; keys?: string[] };
      if (
        change.module === "platform"
        && (change.workspaceId === "global" || change.workspaceId === workspaceId)
        && (change.keys ?? []).some(k => k === "inAppNotifications" || k === "inAppModules")
      ) {
        void load();
      }
    }).then(sub => { if (closed) void sub.close(); else close = sub.close; }, () => undefined);
    return () => { closed = true; void close?.(); };
  }, [runtime, workspaceId, load]);

  const setMasterEnabled = async (next: boolean) => {
    setBusy(true); setError(null);
    setMaster({ value: next, source: inWorkspace ? "workspace" : "global" });
    try {
      await platform["settings.write"]({
        module: "platform",
        workspaceId,
        values: { inAppNotifications: next },
      });
    } catch (reason) { setError(errorText(reason)); }
    finally { setBusy(false); await load(); }
  };

  const resetMaster = async () => {
    setBusy(true); setError(null);
    try {
      await platform["settings.reset"]({
        module: "platform",
        workspaceId,
        keys: ["inAppNotifications"],
      });
    } catch (reason) { setError(errorText(reason)); }
    finally { setBusy(false); await load(); }
  };

  const setModuleEnabled = async (moduleId: string, next: boolean) => {
    setBusy(true); setError(null);
    try {
      if (inWorkspace) {
        const nextMap = { ...(workspaceModules ?? {}), [moduleId]: next };
        setWorkspaceModules(nextMap);
        await platform["settings.write"]({
          module: "platform",
          workspaceId,
          values: { inAppModules: nextMap },
        });
      } else {
        const nextMap = { ...globalModules };
        if (next) delete nextMap[moduleId];
        else nextMap[moduleId] = false;
        setGlobalModules(nextMap);
        await platform["settings.write"]({
          module: "platform",
          workspaceId: "global",
          values: { inAppModules: nextMap },
        });
      }
    } catch (reason) { setError(errorText(reason)); }
    finally { setBusy(false); await load(); }
  };

  const resetModule = async (moduleId: string) => {
    setBusy(true); setError(null);
    try {
      const nextMap = { ...(workspaceModules ?? {}) };
      delete nextMap[moduleId];
      if (Object.keys(nextMap).length === 0) {
        setWorkspaceModules(null);
        await platform["settings.reset"]({
          module: "platform",
          workspaceId,
          keys: ["inAppModules"],
        });
      } else {
        setWorkspaceModules(nextMap);
        await platform["settings.write"]({
          module: "platform",
          workspaceId,
          values: { inAppModules: nextMap },
        });
      }
    } catch (reason) { setError(errorText(reason)); }
    finally { setBusy(false); await load(); }
  };

  const modules = [...kernel.definitions.values()]
    .filter(item => item.id !== "platform" && item.enabled)
    .map(item => ({ id: item.id, name: translator(item.id)(item.name) }))
    .sort((a, b) => a.name.localeCompare(b.name, intlLocale()));

  const masterEnabled = master?.value === true;
  const masterOwn = inWorkspace && master?.source === "workspace";
  const masterLabel = <TxTooltip label={t("Show module alerts and notifications as floating banners in the top-right corner of TALYX.")}>
    <span className="talyx-tip-target" tabIndex={0}>{t("In-app notification banner")}</span>
  </TxTooltip>;

  return <TxSettingsGroup title={t("In-app notifications")}>
    {error && <TxSettingsNote tone="error">{error}</TxSettingsNote>}
    {!master ? <TxSettingsNote>{t("Loading…")}</TxSettingsNote> : <>
      <TxRow
        title={masterLabel}
        detail={inWorkspace ? (masterOwn ? undefined : t("Following global")) : undefined}
      >
        <div className="tx-row tx-nowrap talyx-setting-control" data-setting="inAppNotifications" data-source={master.source}>
          {masterOwn && (
            <TxButton size="sm" variant="quiet" disabled={busy} onClick={() => void resetMaster()}>
              {t("Reset to global")}
            </TxButton>
          )}
          <TxSwitch
            hideLabel
            label={t("In-app notification banner")}
            checked={masterEnabled}
            disabled={busy}
            onCheckedChange={next => void setMasterEnabled(next)}
          />
        </div>
      </TxRow>
      {modules.map(mod => {
        const effective = resolveEffectiveModuleBanner(globalModules, inWorkspace ? workspaceModules : null, mod.id);
        const own = inWorkspace && effective.source === "workspace";
        return <TxRow
          key={mod.id}
          title={mod.name}
          tone={!masterEnabled || !effective.enabled ? "off" : "default"}
          detail={inWorkspace ? (own ? undefined : t("Following global")) : undefined}
        >
          <div className="tx-row tx-nowrap talyx-setting-control" data-setting={`inAppModule:${mod.id}`} data-source={effective.source}>
            {own && (
              <TxButton size="sm" variant="quiet" disabled={busy} onClick={() => void resetModule(mod.id)}>
                {t("Reset to global")}
              </TxButton>
            )}
            <TxSwitch
              hideLabel
              label={t("{name} in-app banners", { name: mod.name })}
              checked={effective.enabled}
              disabled={!masterEnabled || busy}
              onCheckedChange={next => void setModuleEnabled(mod.id, next)}
            />
          </div>
        </TxRow>;
      })}
    </>}
  </TxSettingsGroup>;
}

/** Settings › Notifications: global outbound channels + two-layer in-app notification banner controls. */
export function NotificationsSection({ workspaceId }: { workspaceId: string }) {
  const runtime = platformRuntime(), kernel = runtime.kernel, platform = runtime.platform;
  const isGlobal = workspaceId === "global";
  const [channels, setChannels] = useState<Channel[] | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [editing, setEditing] = useState<{ kind: ChannelKind; channel: Channel | null } | null>(null);
  const [busy, setBusy] = useState<string | null>(null), [testing, setTesting] = useState<string | null>(null);
  const [notes, setNotes] = useState<Record<string, { tone: "muted" | "error"; text: string }>>({});

  const refresh = useCallback(async () => {
    if (!isGlobal) return;
    try { setChannels(await platform["notifications.channels"]({})); setLoadError(null); }
    catch (reason) { setLoadError(errorText(reason)); }
  }, [platform, isGlobal]);
  useEffect(() => { void refresh(); }, [refresh]);

  const note = (id: string, value: { tone: "muted" | "error"; text: string } | null) =>
    setNotes(current => { const next = { ...current }; if (value) next[id] = value; else delete next[id]; return next; });

  const save = async (channel: Channel, enabled: boolean) => {
    setBusy(channel.id); note(channel.id, null);
    try {
      setChannels(await platform["notifications.configure"]({
        operation: "save",
        channelId: channel.id,
        expectedRevision: channel.revision,
        kind: channel.kind,
        name: channel.name,
        enabled,
        settings: channel.settings,
      }));
    } catch (reason) { note(channel.id, { tone: "error", text: errorText(reason) }); await refresh(); }
    finally { setBusy(null); }
  };

  const remove = async (channel: Channel) => {
    setBusy(channel.id); note(channel.id, null);
    try {
      setChannels(await platform["notifications.configure"]({
        operation: "delete",
        channelId: channel.id,
        expectedRevision: channel.revision,
      }));
    } catch (reason) { note(channel.id, { tone: "error", text: errorText(reason) }); await refresh(); }
    finally { setBusy(null); }
  };

  const test = async (channel: Channel) => {
    setBusy(channel.id); setTesting(channel.id); note(channel.id, null);
    try {
      const result = await platform["notifications.test"]({ channelId: channel.id });
      const delivery = result.deliveries[0];
      note(
        channel.id,
        delivery.status === "sent"
          ? { tone: "muted", text: t("Test sent.") }
          : delivery.error ? { tone: "error", text: delivery.error } : null,
      );
      await refresh();
    } catch (reason) { note(channel.id, { tone: "error", text: errorText(reason) }); }
    finally { setBusy(null); setTesting(null); }
  };

  const schemas = channelSchemas();
  const sections = isGlobal
    ? kernel.contributions<PlatformTypes["point:notification_section"]>("platform.notification_section")
      .map(item => ({ moduleId: item.moduleId, key: `${item.moduleId}.${item.id}`, view: `${item.moduleId}.${item.descriptor.view}` }))
    : [];

  return <TxSettingsPage>
    {isGlobal && (
      <TxSettingsGroup
        title={t("Notification channels")}
        action={
          <TxMenu
            label={t("Add a channel")}
            align="end"
            trigger={<TxButton size="sm"><TxIcon name="plus" />{t("Add channel")}</TxButton>}
            items={(Object.keys(schemas) as ChannelKind[]).map(kind => ({
              id: kind,
              label: schemas[kind].name,
              onSelect: () => setEditing({ kind, channel: null }),
            }))}
          />
        }
      >
        {loadError && <TxSettingsNote tone="error">{t("Couldn't read channels.")} {loadError}</TxSettingsNote>}
        {!loadError && !channels && <TxSettingsNote>{t("Loading…")}</TxSettingsNote>}
        {channels?.length === 0 && <TxEmpty title={t("No notification channels")} />}
        {channels?.map(channel => <div key={channel.id}>
          <TxRow
            title={channel.name}
            tone={channel.enabled ? "default" : "off"}
            detail={
              notes[channel.id]
                ? <span className={notes[channel.id].tone === "error" ? "tx-error" : "tx-muted"}>{notes[channel.id].text}</span>
                : channel.lastDelivery?.error
                  ? <span className="tx-error">{channel.lastDelivery.error}</span>
                  : channelDetail(channel)
            }
          >
            <div className="tx-row tx-nowrap">
              <TxButton size="sm" disabled={busy !== null || !channel.enabled} onClick={() => void test(channel)}>
                {testing === channel.id ? t("Sending…") : t("Send test")}
              </TxButton>
              <TxSwitch
                hideLabel
                label={t("{name} on", { name: channel.name })}
                checked={channel.enabled}
                disabled={busy !== null}
                onCheckedChange={next => void save(channel, next)}
              />
              <TxMenu
                label={t("{name} actions", { name: channel.name })}
                align="end"
                trigger={<TxIconButton size="sm" label={t("{name} actions", { name: channel.name })} icon="more" disabled={busy !== null} />}
                items={[
                  { id: "edit", label: t("Edit…"), onSelect: () => setEditing({ kind: channel.kind, channel }) },
                  { id: "remove", label: t("Remove channel"), tone: "danger", onSelect: () => void remove(channel) },
                ]}
              />
            </div>
          </TxRow>
        </div>)}
      </TxSettingsGroup>
    )}
    <InAppNotificationSettings workspaceId={workspaceId} />
    {sections.map(section => {
      const ctx = kernel.modules.get(section.moduleId)?.ctx;
      return ctx && <ModuleView key={section.key} id={section.view} props={{} as Json} context={ctx} />;
    })}
    {editing && (
      <ChannelDialog
        kind={editing.kind}
        channel={editing.channel}
        platform={platform}
        onClose={() => setEditing(null)}
        onSaved={next => { setChannels(next); setEditing(null); }}
      />
    )}
  </TxSettingsPage>;
}

function ChannelDialog({ kind, channel, platform, onClose, onSaved }: {
  kind: ChannelKind;
  channel: Channel | null;
  platform: PlatformClient;
  onClose: () => void;
  onSaved: (channels: Channel[]) => void;
}) {
  const schema = channelSchemas()[kind];
  const editing = channel !== null;
  const storedCredentials = new Set(channel?.configuredCredentials ?? []);
  const hasStoredSecret = storedCredentials.has("secret");
  const hasStoredHeaders = storedCredentials.has("headers");

  const [name, setName] = useState(channel?.name ?? schema.name);
  const [chatId, setChatId] = useState(channel?.settings.chatId ?? "");
  const [keyword, setKeyword] = useState(channel?.settings.keyword ?? "");
  const [template, setTemplate] = useState(channel?.settings.template ?? "");
  const [token, setToken] = useState("");
  const [webhook, setWebhook] = useState("");
  const [secret, setSecret] = useState("");
  const [clearSecret, setClearSecret] = useState(false);
  const [headersText, setHeadersText] = useState("");
  const [clearHeaders, setClearHeaders] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const keywordBytes = new TextEncoder().encode(keyword.trim()).length;
  const keywordError = schema.supportsKeyword && keywordBytes > MAX_KEYWORD_BYTES
    ? t("DingTalk keyword must be at most {limit} bytes", { limit: MAX_KEYWORD_BYTES })
    : undefined;
  const parsedHeaders = schema.supportsHeaders && headersText.trim() ? parseCustomHeadersText(headersText) : { headers: {}, error: null };
  const headersError = parsedHeaders.error ?? undefined;
  const templateError = schema.supportsTemplate ? (validateJsonTemplateText(template) ?? undefined) : undefined;

  const primaryValue = schema.primaryCredential === "token" ? token.trim() : webhook.trim();
  const ready = name.trim() !== ""
    && (!schema.supportsChatId || chatId.trim() !== "")
    && (editing || primaryValue !== "")
    && !keywordError
    && !headersError
    && !templateError;

  const kept = channel?.credentialMask ? t("Saved, ending {credentialMask}", { credentialMask: channel.credentialMask }) : undefined;

  const save = async () => {
    setSaving(true); setError(null);
    const settings: ChannelSettings = {};
    if (schema.supportsChatId) settings.chatId = chatId.trim();
    if (schema.supportsKeyword && keyword.trim()) settings.keyword = keyword.trim();
    if (schema.supportsTemplate && template.trim()) settings.template = template.trim();

    const credentials: ChannelCredentials = {};
    if (schema.primaryCredential === "token" && token.trim()) credentials.token = token.trim();
    if (schema.primaryCredential === "webhook" && webhook.trim()) credentials.webhook = webhook.trim();
    if (schema.supportsSecret && secret.trim()) credentials.secret = secret.trim();
    if (schema.supportsHeaders && Object.keys(parsedHeaders.headers).length > 0) credentials.headers = parsedHeaders.headers;

    const clearList: ("secret" | "headers")[] = [];
    if (schema.supportsSecret && clearSecret && !secret.trim()) clearList.push("secret");
    if (schema.supportsHeaders && clearHeaders && !headersText.trim()) clearList.push("headers");

    const payload: ChannelSave = {
      operation: "save",
      channelId: channel?.id ?? null,
      expectedRevision: channel?.revision ?? null,
      kind,
      name: name.trim(),
      enabled: channel?.enabled ?? true,
      settings,
      ...(Object.keys(credentials).length > 0 ? { credentials } : {}),
      ...(clearList.length > 0 ? { clearCredentials: clearList } : {}),
    };

    try {
      onSaved(await platform["notifications.configure"](payload));
    } catch (reason) {
      setError(errorText(reason));
    } finally {
      setSaving(false);
    }
  };

  return <TxDialog
    open
    onOpenChange={open => { if (!open) onClose(); }}
    title={editing ? t("Edit {name}", { name: channel.name }) : t("Add {value}", { value: schema.name })}
    size="standard"
    footer={<>
      <TxButton variant="quiet" onClick={onClose}>{t("Cancel")}</TxButton>
      <TxButton variant="primary" disabled={!ready || saving} onClick={() => void save()}>
        {saving ? t("Saving…") : t("Save")}
      </TxButton>
    </>}
  >
    <div className="talyx-settings-form">
      <TxTooltip label={schema.help}>
        <span className="talyx-form-guide" tabIndex={0}><TxIcon name="info" />{t("Where to find these")}</span>
      </TxTooltip>
      <TxField label={t("Name")}>
        <TxInput value={name} onChange={event => setName(event.target.value)} />
      </TxField>
      {schema.primaryCredential === "token" && (
        <TxField label={t("Bot token")}>
          <TxInput type="password" autoComplete="off" value={token} placeholder={kept} onChange={event => setToken(event.target.value)} />
        </TxField>
      )}
      {schema.supportsChatId && (
        <TxField label={t("Chat ID")}>
          <TxInput inputMode="numeric" value={chatId} placeholder="123456789" onChange={event => setChatId(event.target.value)} />
        </TxField>
      )}
      {schema.primaryCredential === "webhook" && (
        <TxField label={t("Webhook URL")}>
          <TxInput
            type="password"
            autoComplete="off"
            value={webhook}
            placeholder={kept ?? schema.webhookPlaceholder}
            onChange={event => setWebhook(event.target.value)}
          />
        </TxField>
      )}
      {schema.supportsSecret && (
        <TxField label={t("Signing secret (optional)")}>
          <div className="talyx-secret-field-row">
            <TxInput
              type="password"
              autoComplete="off"
              value={secret}
              placeholder={hasStoredSecret && !clearSecret ? t("•••••••• (set)") : undefined}
              onChange={event => { setSecret(event.target.value); setClearSecret(false); }}
            />
            {editing && hasStoredSecret && !clearSecret && (
              <TxButton size="sm" variant="quiet" onClick={() => { setSecret(""); setClearSecret(true); }}>
                {t("Clear")}
              </TxButton>
            )}
          </div>
        </TxField>
      )}
      {schema.supportsKeyword && (
        <TxField label={t("Security keyword (optional)")} error={keywordError}>
          <TxInput
            value={keyword}
            placeholder={t("Prepended automatically if missing")}
            onChange={event => setKeyword(event.target.value)}
          />
        </TxField>
      )}
      {schema.supportsHeaders && (
        <TxField
          label={t("Custom headers (optional)")}
          hint={t("One header per line in Name: Value format.")}
          error={headersError}
        >
          <div className="talyx-secret-field-row talyx-secret-field-row-top">
            <TxTextarea
              className="talyx-code-textarea"
              rows={3}
              spellCheck={false}
              value={headersText}
              // i18n-ignore
              placeholder={hasStoredHeaders && !clearHeaders ? t("•••••••• (set)") : "Authorization: Bearer ..."}
              onChange={event => { setHeadersText(event.target.value); setClearHeaders(false); }}
            />
            {editing && hasStoredHeaders && !clearHeaders && (
              <TxButton size="sm" variant="quiet" onClick={() => { setHeadersText(""); setClearHeaders(true); }}>
                {t("Clear")}
              </TxButton>
            )}
          </div>
        </TxField>
      )}
      {schema.supportsTemplate && (
        <TxField
          label={t("JSON template (optional)")}
          hint={t("Leave empty for default JSON. Placeholders: {{title}}, {{body}} (message only), {{text}} (title and message), {{producer}}, {{timestamp}}.")}
          error={templateError}
        >
          <TxTextarea
            className="talyx-code-textarea"
            rows={4}
            spellCheck={false}
            value={template}
            // i18n-ignore
            placeholder='{"msgtype":"text","text":{"content":"{{text}}"}}'
            onChange={event => setTemplate(event.target.value)}
          />
        </TxField>
      )}
      {error && <p className="tx-error" role="alert">{error}</p>}
    </div>
  </TxDialog>;
}

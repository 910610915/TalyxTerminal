/* A newer TALYX: a quiet mark in the top bar while one is published, its notes and getting it; the version and
   "Check now" in Settings, General. The Host asks GitHub and downloads (host/updates.py). Depending on the release's
   `installMode`: `"in_app"` downloads, verifies SHA-256, then quits, installs, and reopens TALYX via the Electron
   desktop helper; `"command"` displays a verified terminal command with Copy & Release page actions; `"manual"` opens
   the release download page. After a new version is installed, its notes are shown once. */
import { useCallback, useEffect, useRef, useState } from "react";
import MarkdownIt from "markdown-it";
import { TxButton, TxDialog, TxIcon, TxProgress, TxRow, TxSettingsGroup, TxTooltip, type Platform } from "@talyx/sdk";
import { platformRuntime } from "../kernel/runtime";
import { copyTextToClipboard } from "./clipboard";
import { t } from "./i18n";
import { useDesktop } from "./shellChrome";

type UpdateState = Platform.UpdateState;

/** The update state, kept current as checks and downloads go. */
export function useUpdateState(): UpdateState | null {
  const [state, setState] = useState<UpdateState | null>(null);
  useEffect(() => {
    let closed = false, close: (() => Promise<void>) | null = null;
    void platformRuntime().bridge.subscribe("platform.updates.changes", {}, item => setState(item as unknown as UpdateState))
      .then(subscription => { if (closed) void subscription.close(); else close = subscription.close; }, () => undefined);
    return () => { closed = true; void close?.(); };
  }, []);
  return state;
}

const reason = (failure: unknown) => failure instanceof Error ? failure.message : String(failure);
/** Release notes are Markdown; raw HTML in them shows as text. */
const markdown = new MarkdownIt({ html: false });

function Notes({ text }: { text: string }) {
  return <div className="talyx-update-notes" dangerouslySetInnerHTML={{ __html: markdown.render(text) }} />;
}

const percent = (download: NonNullable<UpdateState["download"]>) => download.total ? download.received / download.total * 100 : null;
/** What updating downloads, in whole megabytes as File Explorer counts them. */
const megabytes = (bytes: number) => Math.max(1, Math.round(bytes / 1024 ** 2));

function ReleaseDialog({ state, open, onOpenChange }: { state: UpdateState; open: boolean; onOpenChange: (open: boolean) => void }) {
  const desktop = useDesktop();
  const [error, setError] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const copyTimer = useRef<number | null>(null);
  const latest = state.latest!;
  const download = state.download?.version === latest.version ? state.download : null;
  const effectiveMode = latest.installMode ?? (latest.installer ? "in_app" : "manual");
  // In the desktop app with a checked installer: one press downloads, checks and installs (going on while this dialog is open).
  const inApp = Boolean(desktop && effectiveMode === "in_app" && latest.installer);
  const commandMode = !inApp && effectiveMode === "command" && Boolean(latest.installCommand);
  const asked = useRef(false);
  useEffect(() => () => {
    if (copyTimer.current !== null) window.clearTimeout(copyTimer.current);
  }, []);
  useEffect(() => {
    if (!open) setCopied(false);
  }, [open]);
  const install = useCallback(async () => {
    try { await desktop!.installUpdate(); onOpenChange(false); }
    catch (failure) { setError(reason(failure)); }
  }, [desktop, onOpenChange]);
  useEffect(() => {
    if (open && asked.current && download?.state === "ready") { asked.current = false; void install(); }
  }, [open, download?.state, install]);
  const page = async () => {
    setError(null);
    try {
      if (desktop?.openExternal && latest.url) {
        await desktop.openExternal(latest.url);
      } else {
        await platformRuntime().platform["updates.open"]({});
      }
      onOpenChange(false);
    } catch (failure) {
      setError(reason(failure));
    }
  };
  const copyCommand = async () => {
    if (!latest.installCommand) return;
    setError(null);
    const ok = await copyTextToClipboard(latest.installCommand);
    if (!ok) {
      setError(t("Could not copy the update command. Select and copy it manually."));
      return;
    }
    setCopied(true);
    if (copyTimer.current !== null) window.clearTimeout(copyTimer.current);
    copyTimer.current = window.setTimeout(() => {
      setCopied(false);
      copyTimer.current = null;
    }, 2000);
  };
  const update = async () => {
    setError(null);
    if (download?.state === "ready") { await install(); return; }
    asked.current = true;
    try { await platformRuntime().platform["updates.download"]({}); }
    catch (failure) { asked.current = false; setError(reason(failure)); }
  };
  const busy = download?.state === "downloading";
  const leadText = inApp
    ? t("You have {current}. Updating keeps your workspaces, data and settings; TALYX closes to install and opens again.", { current: state.current })
    : commandMode
      ? t("You have {current}. Run this command in Terminal to download, verify, and install TALYX {version} while keeping your workspaces, data and settings.", { current: state.current, version: latest.version })
      : t("You have {current}. Run the new installer: it upgrades TALYX in place and keeps your workspaces, data and settings.", { current: state.current });
  return <TxDialog open={open} onOpenChange={onOpenChange} title={t("TALYX {version} is out", { version: latest.version }).replace("TALYX", "TALYX-Fork")}
    footer={<>
      <TxButton size="sm" variant="quiet" onClick={() => onOpenChange(false)}>{t("Later")}</TxButton>
      {inApp && download?.state === "failed" && <TxButton size="sm" onClick={() => void page()}>{t("Release page")}</TxButton>}
      {commandMode && <TxButton size="sm" onClick={() => void page()}>{t("Open release page")}</TxButton>}
      {inApp
        ? <TxButton size="sm" variant="primary" disabled={busy} aria-busy={busy || undefined} onClick={() => void update()}>
          {download?.state === "ready" ? t("Restart and install") : download?.state === "failed" ? t("Try again")
            : latest.size ? t("Update (about {size} MB)", { size: megabytes(latest.size) }) : t("Update")}</TxButton>
        : commandMode
          ? <TxButton size="sm" variant="primary" onClick={() => void copyCommand()}>
            {copied ? t("Copied") : t("Copy command")}</TxButton>
          : <TxButton size="sm" variant="primary" onClick={() => void page()}>{t("Open download page")}</TxButton>}
    </>}>
    <p className="talyx-update-lead">{leadText.replace("TALYX", "TALYX-Fork")}</p>
    {commandMode && latest.installCommand && <div className="talyx-update-command">
      <pre className="talyx-update-command-code" aria-label={t("Update command")}><code>{latest.installCommand}</code></pre>
    </div>}
    {latest.notes && <Notes text={latest.notes} />}
    {inApp && busy && <TxProgress className="talyx-update-progress" value={percent(download!)} label={t("Downloading {version}", { version: latest.version })} />}
    {download?.state === "failed" && download.problem && <p className="tx-error" role="alert">{download.problem}</p>}
    {!download && state.problem && <p className="tx-error" role="alert">{state.problem}</p>}
    {error && <p className="tx-error" role="alert">{error}</p>}
  </TxDialog>;
}

/** The first start of a new version: its notes, once. */
function WhatsNew({ notes }: { notes: NonNullable<UpdateState["notes"]> }) {
  const [open, setOpen] = useState(true);
  const seen = () => { setOpen(false); void platformRuntime().platform["updates.notes_seen"]({}).catch(() => undefined); };
  return <TxDialog open={open} onOpenChange={next => { if (!next) seen(); }} title={t("What's new in TALYX {version}", { version: notes.version }).replace("TALYX", "TALYX-Fork")}
    footer={<TxButton size="sm" variant="primary" onClick={seen}>{t("OK")}</TxButton>}>
    <Notes text={notes.notes} />
  </TxDialog>;
}

function ProblemDialog({ problem, open, onOpenChange }: { problem: string; open: boolean; onOpenChange: (open: boolean) => void }) {
  const [checking, setChecking] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const recheck = async () => {
    setChecking(true); setError(null);
    try { await platformRuntime().platform["updates.check"]({}); }
    catch (failure) { setError(reason(failure)); }
    finally { setChecking(false); }
  };
  return <TxDialog open={open} onOpenChange={onOpenChange} title={t("Update failed")}
    footer={<>
      <TxButton size="sm" variant="quiet" onClick={() => onOpenChange(false)}>{t("Close")}</TxButton>
      <TxButton size="sm" variant="primary" disabled={checking} aria-busy={checking || undefined} onClick={() => void recheck()}>
        {checking ? t("Checking…") : t("Check now")}
      </TxButton>
    </>}>
    <p className="tx-error" role="alert">{problem}</p>
    {error && <p className="tx-error" role="alert">{error}</p>}
  </TxDialog>;
}

/** Pure view of the top-bar update notice (separated from `useUpdateState` for direct testing). */
export function UpdateNoticeView({ state }: { state: UpdateState }) {
  const [open, setOpen] = useState(false);
  const download = state.latest && state.download?.version === state.latest.version ? state.download : null;
  const failed = Boolean(
    download?.state === "failed"
    || (state.problem && download?.state !== "downloading" && download?.state !== "ready"),
  );
  // Surface an install failure left by install.json immediately (checkedAt === null) even when checkForUpdates is off;
  // a failed background GitHub check alone (checkedAt != null, latest === null) stays in Settings → Version.
  const showProblemOnly = !state.latest && Boolean(state.problem && state.checkedAt === null);
  const tooltip = failed ? t("Last update failed. Click to see why.") : t("A new version of TALYX is out");
  const label = download?.state === "downloading" ? t("Downloading {percent}%", { percent: Math.round(percent(download) ?? 0) })
    : download?.state === "ready" ? t("Restart to update")
      : failed ? t("Update failed")
        : state.latest?.size ? t("Update {version} (about {size} MB)", { version: state.latest.version, size: megabytes(state.latest.size) })
          : state.latest ? t("Update {version}", { version: state.latest.version })
            : "";
  return <>
    {state.notes && <WhatsNew notes={state.notes} />}
    {(state.latest || showProblemOnly) && <>
      <TxTooltip label={tooltip}>
        <button type="button" className="talyx-update-mark" data-problem={failed ? "true" : undefined} onClick={() => setOpen(true)}>
          <TxIcon name={failed ? "alert" : "arrow-up-right"} />
          {label}
        </button>
      </TxTooltip>
      {state.latest
        ? <ReleaseDialog state={state} open={open} onOpenChange={setOpen} />
        : <ProblemDialog problem={state.problem!} open={open} onOpenChange={setOpen} />}
    </>}
  </>;
}

/** In the top bar, beside Settings: while a newer version is published, and this version's notes once. */
export function UpdateNotice() {
  const state = useUpdateState();
  return state ? <UpdateNoticeView state={state} /> : null;
}

/** Settings, General: this version, what the last check found, and checking now. */
export function VersionGroup() {
  const state = useUpdateState();
  const [checking, setChecking] = useState(false);
  const [open, setOpen] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const check = useCallback(async () => {
    setChecking(true); setError(null);
    try { await platformRuntime().platform["updates.check"]({}); }
    catch (failure) { setError(reason(failure)); }
    finally { setChecking(false); }
  }, []);
  if (!state) return null;
  const detail = error ?? state.problem
    ?? (state.latest ? t("{version} is out", { version: state.latest.version })
      : state.checkedAt ? t("Up to date") : t("Not checked yet"));
  return <TxSettingsGroup title={t("Version")}>
    <TxRow title={"TALYX-Fork " + state.current} tone={error ?? state.problem ? "failed" : "default"} detail={detail}>
      <div className="tx-row tx-nowrap">
        {state.latest && <TxButton size="sm" variant="primary" onClick={() => setOpen(true)}>{t("See what's new")}</TxButton>}
        <TxButton size="sm" disabled={checking} aria-busy={checking || undefined} onClick={() => void check()}>{checking ? t("Checking…") : t("Check now")}</TxButton>
      </div>
    </TxRow>
    {state.latest && <ReleaseDialog state={state} open={open} onOpenChange={setOpen} />}
    <TxRow title="TALYX-Fork · 非官方衍生版" detail="基于 TalyxTerminal · Copyright 2026 the TalyxTerminal authors · Apache 2.0" />
    <TxRow title="本版本免费分享" detail="请尊重原作者的辛勤付出，严禁买卖或变相收费。" />
  </TxSettingsGroup>;
}

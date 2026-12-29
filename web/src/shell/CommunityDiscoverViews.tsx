import { Fragment, useEffect, useMemo, useState, type ReactNode } from "react";
import { TxAlert, TxButton, TxDialog, TxIcon, TxPopover, TxSearch, useTxToast, type Platform } from "@talyx/sdk";
import { platformRuntime } from "../kernel/runtime";
import { copyTextToClipboard } from "./clipboard";
import {
  COMMUNITY_3M_LEAD_URL,
  COMMUNITY_DEV_GUIDE_URL,
  COMMUNITY_DISCORD_URL,
  COMMUNITY_ISSUES_URL,
  COMMUNITY_REPO_URL,
  parseSafeMarkdown,
  tokenizeCodeLine,
  type CommunityConflict,
  type DiscoverGuideSection,
  type SafeInlineNode,
  type WorkspaceChoice,
} from "./communityDiscoverModel";
import { t } from "./i18n";
import { savedWhen } from "./workspaceSummary";
import type { OpenWorkspace } from "./workspaceWindows";

/* ── Safe Markdown Renderer (strictly no raw HTML, no remote <img>, https:// only) ── */

function renderInlines(nodes: readonly SafeInlineNode[]): ReactNode {
  return nodes.map((node, idx) => {
    if (node.kind === "text") return <Fragment key={idx}>{node.text}</Fragment>;
    if (node.kind === "code") return <code key={idx} className="cm-md-code">{node.text}</code>;
    if (node.kind === "strong") return <strong key={idx}>{node.text}</strong>;
    if (node.kind === "em") return <em key={idx}>{node.text}</em>;
    return (
      <a key={idx} className="cm-link" href={node.href} target="_blank" rel="noreferrer">
        {node.text}
      </a>
    );
  });
}

export function SafeMarkdown({ markdown }: { markdown: string }) {
  const blocks = useMemo(() => parseSafeMarkdown(markdown), [markdown]);
  if (blocks.length === 0) return null;
  return (
    <div className="cm-doc cm-md">
      {blocks.map((block, idx) => {
        if (block.kind === "heading") {
          const Tag = block.level <= 2 ? "h3" : "h4";
          return <Tag key={idx}>{renderInlines(block.inlines)}</Tag>;
        }
        if (block.kind === "paragraph") {
          return <p key={idx}>{renderInlines(block.inlines)}</p>;
        }
        if (block.kind === "ul") {
          return (
            <ul key={idx}>
              {block.items.map((item, li) => <li key={li}>{renderInlines(item)}</li>)}
            </ul>
          );
        }
        if (block.kind === "ol") {
          return (
            <ol key={idx}>
              {block.items.map((item, li) => <li key={li}>{renderInlines(item)}</li>)}
            </ol>
          );
        }
        if (block.kind === "table") {
          return (
            <div key={idx} className="cm-md-table-wrap">
              <table className="cm-param-table cm-md-table">
                <thead>
                  <tr>
                    {block.headers.map((cell, ci) => <th key={ci}>{renderInlines(cell)}</th>)}
                  </tr>
                </thead>
                <tbody>
                  {block.rows.map((row, ri) => (
                    <tr key={ri}>
                      {row.map((cell, ci) => <td key={ci}>{renderInlines(cell)}</td>)}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          );
        }
        return (
          <pre key={idx} className="cm-code">
            <code>{block.text}</code>
          </pre>
        );
      })}
    </div>
  );
}

/* ── Read-Only Multi-File Source Code Viewer ─────────────────────────────── */

export function CodeViewer({
  files,
  loading,
  offlineUncached,
  onRetry,
}: {
  files: readonly Platform.CommunitySourceFile[];
  loading: boolean;
  offlineUncached: boolean;
  onRetry: () => void;
}) {
  const toast = useTxToast();
  const [selectedPath, setSelectedPath] = useState<string | null>(null);
  const [copiedPath, setCopiedPath] = useState<string | null>(null);

  const activeFile = useMemo(() => {
    if (!files.length) return null;
    if (selectedPath) {
      const found = files.find(file => file.path === selectedPath);
      if (found) return found;
    }
    return files[0];
  }, [files, selectedPath]);

  const lines = useMemo(() => (activeFile ? activeFile.content.replace(/\r\n?/g, "\n").split("\n") : []), [activeFile]);

  const handleCopy = async () => {
    if (!activeFile) return;
    const ok = await copyTextToClipboard(activeFile.content);
    if (ok) {
      setCopiedPath(activeFile.path);
      toast({ title: t("Copied {file}", { file: activeFile.path }) });
      window.setTimeout(() => setCopiedPath(cur => (cur === activeFile.path ? null : cur)), 1800);
    } else {
      toast({ title: t("Couldn't copy source code"), tone: "failed" });
    }
  };

  return (
    <div className="cm-code-panel">
      <div className="cm-code-head">
        <div className="cm-code-tabs" role="tablist" aria-label={t("Source files")}>
          {files.map(file => (
            <button
              key={file.path}
              type="button"
              role="tab"
              className="cm-code-tab"
              aria-selected={activeFile?.path === file.path}
              onClick={() => setSelectedPath(file.path)}
            >
              {file.path}
            </button>
          ))}
        </div>
        {activeFile && !offlineUncached && (
          <TxButton size="sm" variant="quiet" onClick={() => void handleCopy()}>
            <TxIcon name={copiedPath === activeFile.path ? "check" : "copy"} />
            <span>{copiedPath === activeFile.path ? t("Copied") : t("Copy")}</span>
          </TxButton>
        )}
      </div>
      <div className="cm-code-body">
        {loading ? (
          <div className="cm-code-empty">{t("Loading source files…")}</div>
        ) : offlineUncached ? (
          <div className="cm-code-empty">
            <span>{t("You are offline and this item's source files are not cached locally.")}</span>
            <TxButton size="sm" variant="quiet" onClick={onRetry}>
              <TxIcon name="refresh" />
              <span>{t("Retry")}</span>
            </TxButton>
          </div>
        ) : !activeFile ? (
          <div className="cm-code-empty">{t("No source files included.")}</div>
        ) : (
          lines.map((line, index) => (
            <div key={index} className="cm-code-line">
              <span className="cm-code-ln">{index + 1}</span>
              <span className="cm-code-txt">
                {line.length === 0 ? " " : tokenizeCodeLine(line).map((tok, ti) => (
                  tok.kind === "plain"
                    ? <Fragment key={ti}>{tok.text}</Fragment>
                    : <span key={ti} className={`tok-${tok.kind}`}>{tok.text}</span>
                ))}
              </span>
            </div>
          ))
        )}
      </div>
    </div>
  );
}

/* ── Workspace Picker Popover ────────────────────────────────────────────── */

export function WorkspacePickerButton({
  label,
  primary,
  disabled,
  loading,
  title,
  onPick,
}: {
  label: string;
  primary: boolean;
  disabled: boolean;
  loading?: boolean;
  title?: string;
  onPick: (choice: WorkspaceChoice) => void;
}) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [openList, setOpenList] = useState<OpenWorkspace[]>([]);
  const [savedList, setSavedList] = useState<Platform.SavedInfo[]>([]);
  const [fetching, setFetching] = useState(false);

  useEffect(() => {
    if (!open) return;
    let live = true;
    setFetching(true);
    setQuery("");
    const platform = platformRuntime().platform;
    Promise.all([
      platform["workspace.list_open"]({}).catch(() => [] as OpenWorkspace[]),
      platform["workspace.list"]({}).then(res => res.saved).catch(() => [] as Platform.SavedInfo[]),
    ]).then(([opened, saved]) => {
      if (!live) return;
      setOpenList(opened as OpenWorkspace[]);
      setSavedList(saved);
      setFetching(false);
    });
    return () => { live = false; };
  }, [open]);

  const openSnapshots = useMemo(
    () => new Set(openList.map(item => item.snapshotId).filter((id): id is string => Boolean(id))),
    [openList],
  );
  const needle = query.trim().toLowerCase();
  const filteredOpen = useMemo(
    () => openList.filter(ws => !needle || (ws.name ?? t("Untitled")).toLowerCase().includes(needle)),
    [openList, needle],
  );
  const filteredSaved = useMemo(
    () => savedList.filter(ws => !openSnapshots.has(ws.snapshotId) && (!needle || ws.name.toLowerCase().includes(needle))),
    [savedList, openSnapshots, needle],
  );

  const choose = (choice: WorkspaceChoice) => {
    setOpen(false);
    onPick(choice);
  };

  return (
    <TxPopover
      open={open && !disabled}
      onOpenChange={next => { if (!disabled) setOpen(next); }}
      align="end"
      flush
      label={t("Choose workspace")}
      className="cm-ws-popover"
      trigger={
        <TxButton
          variant={primary ? "primary" : "default"}
          disabled={disabled}
          loading={loading}
          title={title}
        >
          <span>{label}</span>
          <TxIcon name="chevron-down" />
        </TxButton>
      }
    >
      <div className="cm-ws-popover-inner">
        <div className="cm-ws-popover-search">
          <TxSearch
            value={query}
            onValueChange={setQuery}
            placeholder={t("Search workspaces…")}
            aria-label={t("Search workspaces")}
            autoFocus
          />
        </div>
        <div className="cm-ws-popover-list" role="menu">
          {!needle && (
            <button
              type="button"
              role="menuitem"
              className="cm-dropdown-item"
              onClick={() => choose({ kind: "new" })}
            >
              <span className="cm-dropdown-name">+ {t("New workspace")}</span>
              <span className="cm-dropdown-hint">{t("Open automatically")}</span>
            </button>
          )}
          {filteredOpen.length > 0 && (
            <>
              {!needle && <div className="cm-popover-sep" />}
              <div className="cm-dropdown-group">{t("Open ({count})", { count: filteredOpen.length })}</div>
              {filteredOpen.map(ws => {
                const wsName = ws.name ?? t("Untitled");
                return (
                  <button
                    key={ws.workspaceId}
                    type="button"
                    role="menuitem"
                    className="cm-dropdown-item"
                    title={wsName}
                    onClick={() => choose({ kind: "open", workspaceId: ws.workspaceId, name: wsName })}
                  >
                    <span className="cm-dropdown-name">{wsName}</span>
                    <span className="cm-dropdown-hint">{t("Open")}</span>
                  </button>
                );
              })}
            </>
          )}
          {filteredSaved.length > 0 && (
            <>
              <div className="cm-popover-sep" />
              <div className="cm-dropdown-group">{t("Saved ({count})", { count: filteredSaved.length })}</div>
              {filteredSaved.map(ws => {
                const when = savedWhen(ws.savedAt);
                return (
                  <button
                    key={ws.snapshotId}
                    type="button"
                    role="menuitem"
                    className="cm-dropdown-item"
                    title={ws.name}
                    onClick={() => choose({ kind: "saved", snapshotId: ws.snapshotId, name: ws.name })}
                  >
                    <span className="cm-dropdown-name">{ws.name}</span>
                    <span className="cm-dropdown-hint" title={when.full}>{when.label}</span>
                  </button>
                );
              })}
            </>
          )}
          {!fetching && needle && filteredOpen.length === 0 && filteredSaved.length === 0 && (
            <div className="cm-ws-popover-empty">{t("No matching workspaces")}</div>
          )}
        </div>
      </div>
    </TxPopover>
  );
}

/* ── Conflict Resolution Dialog ──────────────────────────────────────────── */

export function DiscoverConflictDialog({
  conflict,
  busy,
  onCancel,
  onResolve,
}: {
  conflict: CommunityConflict | null;
  busy: boolean;
  onCancel: () => void;
  onResolve: (resolution: "overwrite" | "copy") => void;
}) {
  const hasUnsaved = Boolean(conflict?.hasUnsavedEdits);
  return (
    <TxDialog
      open={conflict !== null}
      onOpenChange={open => { if (!open && !busy) onCancel(); }}
      title={t("An item with this name already exists")}
      footer={
        <>
          <TxButton disabled={busy} onClick={onCancel}>{t("Cancel")}</TxButton>
          <TxButton disabled={busy} loading={busy} onClick={() => onResolve("copy")}>
            {t("Save as copy")}
          </TxButton>
          <TxButton
            variant="primary"
            disabled={busy || hasUnsaved}
            loading={busy}
            title={hasUnsaved ? t("Cannot overwrite while unsaved edits are open") : undefined}
            onClick={() => onResolve("overwrite")}
          >
            {t("Overwrite")}
          </TxButton>
        </>
      }
    >
      {conflict && (
        <div className="cm-conflict-body">
          <p>
            {conflict.message || t("A local item named “{name}” already exists. Choose whether to overwrite it or save this import as a separate copy.", { name: conflict.existingName })}
          </p>
          {hasUnsaved && (
            <TxAlert title={t("Unsaved edits detected")}>
              {t("“{name}” currently has unsaved changes in the editor and cannot be overwritten. Save as a copy or save/close your edits first.", { name: conflict.existingName })}
            </TxAlert>
          )}
        </div>
      )}
    </TxDialog>
  );
}

/* ── Editorial Guide Pages (3m, Submit, Forum) ─────────────────────────────
   Eyebrow kicker strictly uses neutral gray --tx-text-3 (never orange). */

export function DiscoverGuidePage({
  section,
  onGoSubmit,
  onGoInstalled,
}: {
  section: DiscoverGuideSection;
  onGoSubmit: () => void;
  onGoInstalled: () => void;
}) {
  if (section === "3m") {
    return (
      <div className="cm-editorial">
        <header className="cm-editorial-hero">
          <div className="cm-editorial-kicker">{t("Store not yet open · Calling for first open-source modules")}</div>
          <h1>{t("Third-party modules")}</h1>
          <p className="cm-editorial-lead">
            {t("Third-party modules extend TALYX with new workspace panels, data sources, or standalone analysis tools. The public module store is not open yet — publish your module to your own public repository and submit a lead so it can be reviewed when the store opens.")}
          </p>
          <div className="cm-editorial-actions">
            <TxButton variant="primary" onClick={onGoSubmit}>
              <TxIcon name="arrow-right" />
              <span>{t("Submission guide")}</span>
            </TxButton>
            <TxButton onClick={onGoInstalled}>
              <TxIcon name="download-box" />
              <span>{t("Install a module from Installed")}</span>
            </TxButton>
          </div>
        </header>
        <section className="cm-editorial-section">
          <h2>{t("Installing third-party modules today")}</h2>
          <p className="cm-editorial-sub">
            {t("If you have a module archive, local project folder, or public GitHub Release URL from a trusted author, use “Install…” in the top-right corner of the Installed tab to install, enable, reload, inspect logs, and check for updates.")}
          </p>
        </section>
      </div>
    );
  }

  if (section === "submit") {
    return (
      <div className="cm-editorial cm-editorial-wide">
        <header className="cm-editorial-hero">
          <div className="cm-editorial-kicker">{t("Open collaboration · Unified submission")}</div>
          <h1>{t("Submit work to Community")}</h1>
          <p className="cm-editorial-lead">
            {t("Lightweight works (indicators, strategies, signals, allocations, and screeners) are submitted via Pull Request to the official community repository. Third-party modules are published in the author's own repository and submitted via lead template.")}
          </p>
        </header>
        <div className="cm-submit-grid">
          <section className="cm-submit-card cm-surface-panel">
            <div className="cm-submit-kicker">{t("Lightweight work · TalyxTerminal/tt-community")}</div>
            <h2>{t("Scripts · Models · Signals · Allocations · Filters")}</h2>
            <p className="cm-submit-desc">
              {t("All lightweight open-source works live in the community repository. Once automated schema checks pass and maintainers merge your PR, users can inspect source code and import in one click.")}
            </p>
            <ol className="cm-steps">
              <li>
                <span className="cm-step-num">01</span>
                <div>
                  <strong>{t("Prepare plain-text source and metadata")}</strong>
                  <p>{t("Exclude private lists or local paths, and declare your open-source license, target asset classes, and data requirements.")}</p>
                </div>
              </li>
              <li>
                <span className="cm-step-num">02</span>
                <div>
                  <strong>{t("Add a 16:9 screenshot and methodology")}</strong>
                  <p>{t("Include one 16:9 screenshot for visual works (dual dark/light images are optional), and document reproducible evaluation settings.")}</p>
                </div>
              </li>
              <li>
                <span className="cm-step-num">03</span>
                <div>
                  <strong>{t("Open a Pull Request on tt-community")}</strong>
                  <p>{t("Automated validation verifies files and checksums before review.")}</p>
                </div>
              </li>
            </ol>
            <div className="cm-submit-actions">
              <a className="tx-btn" data-variant="primary" href={COMMUNITY_REPO_URL} target="_blank" rel="noreferrer">
                <TxIcon name="arrow-up-right" />
                <span>{t("Submit PR on tt-community")}</span>
              </a>
            </div>
          </section>

          <section className="cm-submit-card cm-surface-panel">
            <div className="cm-submit-kicker">{t("Full extension · Third-party modules")}</div>
            <h2>{t("Workspace panels · Data sources · Standalone tools")}</h2>
            <p className="cm-submit-desc">
              {t("For full modules that require an independent backend process, custom workspace panels, or external integrations, publish a release in your own repository and submit a review lead.")}
            </p>
            <ol className="cm-steps">
              <li>
                <span className="cm-step-num">01</span>
                <div>
                  <strong>{t("Build and test locally")}</strong>
                  <p>{t("Follow the Module Authoring Guide to declare your manifest and dependencies, package a .zip archive, and test enable/reload locally.")}</p>
                </div>
              </li>
              <li>
                <span className="cm-step-num">02</span>
                <div>
                  <strong>{t("Publish a public GitHub Release")}</strong>
                  <p>{t("Publish source in your public repository, tag a semantic version (e.g. v1.0.0), and attach the archive and 16:9 preview image.")}</p>
                </div>
              </li>
              <li>
                <span className="cm-step-num">03</span>
                <div>
                  <strong>{t("Submit a third-party module lead")}</strong>
                  <p>{t("Provide repository URL, compatible TALYX version, network access, and extra dependencies for review.")}</p>
                </div>
              </li>
            </ol>
            <div className="cm-submit-actions">
              <a className="tx-btn" data-variant="primary" href={COMMUNITY_3M_LEAD_URL} target="_blank" rel="noreferrer">
                <TxIcon name="arrow-up-right" />
                <span>{t("Submit third-party module lead")}</span>
              </a>
              <a className="tx-btn" href={COMMUNITY_DEV_GUIDE_URL} target="_blank" rel="noreferrer">
                <TxIcon name="book" />
                <span>{t("Module authoring guide")}</span>
              </a>
            </div>
          </section>
        </div>
      </div>
    );
  }

  return (
    <div className="cm-editorial">
      <header className="cm-editorial-hero">
        <div className="cm-editorial-kicker">{t("Open-source community · Feedback and discussion")}</div>
        <h1>{t("Discussions")}</h1>
        <p className="cm-editorial-lead">
          {t("Discuss scripts, research workflows, data sources, and product ideas with module authors and users.")}
        </p>
        <div className="cm-editorial-actions">
          <a className="tx-btn" data-variant="primary" href={COMMUNITY_DISCORD_URL} target="_blank" rel="noreferrer">
            <TxIcon name="arrow-up-right" />
            <span>{t("Join official Discord")}</span>
          </a>
          <a className="tx-btn" href={COMMUNITY_ISSUES_URL} target="_blank" rel="noreferrer">
            <TxIcon name="arrow-up-right" />
            <span>{t("GitHub Issues")}</span>
          </a>
        </div>
      </header>
      <section className="cm-editorial-section">
        <h2>{t("Channels")}</h2>
        <dl className="cm-facts cm-facts-wide">
          <div>
            <dt>{t("Official Discord")}</dt>
            <dd>
              <a className="cm-link" href={COMMUNITY_DISCORD_URL} target="_blank" rel="noreferrer">
                {"discord.gg/7GZ87RJ8CU" /* i18n-ignore */}
              </a>
              <span>{t("Channels for data analysis, research workflows, custom scripts, and desktop support")}</span>
            </dd>
          </div>
          <div>
            <dt>{t("GitHub Issues")}</dt>
            <dd>
              <a className="cm-link" href={COMMUNITY_ISSUES_URL} target="_blank" rel="noreferrer">
                {"github.com/TalyxTerminal/TalyxTerminal/issues" /* i18n-ignore */}
              </a>
              <span>{t("Bug reports, feature requests, and feedback")}</span>
            </dd>
          </div>
        </dl>
      </section>
    </div>
  );
}

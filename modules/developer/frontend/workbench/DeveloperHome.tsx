import { useCallback, useEffect, useRef, useState, type CSSProperties } from "react";
import {
  Platform,
  TxAlert,
  TxButton,
  TxDetails,
  TxIcon,
  TxRow,
  TxSegmented,
  TxSheet,
  TxStateWord,
  translator,
  txIconNames,
  useTxToast,
  type IconName,
  type ModuleContext,
} from "@talyx/sdk";
import {
  createClient,
  type PortalData,
  type PortalEntry,
  type PortalLocalProject,
  type PortalTemplate,
} from "../../public/ts/types";
import { privateRequest } from "../api";
import { documents, type DocumentSource } from "../documents/service";
import { t } from "../i18n";
import { openInVsCode, reloadLocalModule } from "./api";
import { ReferenceDocReader } from "./DocMarkdown";
import { message } from "./errors";
import { ModuleLogsDialog } from "./ModuleLogsDialog";
import {
  buildReferenceDocGroups,
  loadDocumentSource,
  loadModuleGuide,
  type HelpSupport,
  type LoadedReferenceDoc,
  type ReferenceDocItem,
} from "./referenceDocs";

const iconSet = new Set<string>(txIconNames);
function resolveIcon(name: string | null | undefined, fallback: IconName): IconName {
  return name && iconSet.has(name) ? (name as IconName) : fallback;
}

function isUnsupportedError(reason: unknown): boolean {
  return Boolean(reason && typeof reason === "object" && (reason as { code?: unknown }).code === "unsupported");
}

function runtimeDisplay(runtime: { enabled: boolean; state: string } | null | undefined): {
  label: string;
  tone: "fix" | "watch" | "muted";
} | null {
  if (!runtime) return { label: t("Not in TALYX"), tone: "muted" };
  if (!runtime.enabled) return { label: t("Disabled"), tone: "muted" };
  if (runtime.state === "ready") return null; // Normal running state stays silent per UI rules.
  if (runtime.state === "starting") return { label: t("Starting"), tone: "watch" };
  if (runtime.state === "failed") return { label: t("Couldn't start"), tone: "fix" };
  return { label: t("Stopped"), tone: "muted" };
}

export function DeveloperHome({
  ctx,
  hasEditorContent,
  onEnterEditor,
  onSelectTemplate,
  onOpenFolderDialog,
  onOpenLocalTarget,
}: {
  ctx: ModuleContext;
  hasEditorContent: boolean;
  onEnterEditor(): void;
  onSelectTemplate(template: PortalTemplate, allTemplates: PortalTemplate[]): void;
  onOpenFolderDialog(): void;
  onOpenLocalTarget(objectId: string): Promise<void>;
}) {
  const toast = useTxToast();
  const [portal, setPortal] = useState<PortalData | null>(null);
  const [supports, setSupports] = useState<HelpSupport[]>([]);
  const [definitions, setDefinitions] = useState<Platform.ModuleDefinition[]>([]);
  const [aiModules, setAiModules] = useState<Platform.CatalogModule[]>([]);
  const [loading, setLoading] = useState(true);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [logsTarget, setLogsTarget] = useState<{ id: string; name: string } | null>(null);
  const [docsOpen, setDocsOpen] = useState(false);
  const [docsTab, setDocsTab] = useState<"docs" | "api">("docs");
  const [projectTab, setProjectTab] = useState<"local" | "external">("local");
  const [activeDoc, setActiveDoc] = useState<LoadedReferenceDoc | null>(null);
  const [docError, setDocError] = useState<string | null>(null);
  const docReqRef = useRef(0);

  const loadAll = useCallback(async () => {
    setError(null);
    const devClient = createClient(ctx);
    const platClient = Platform.createClient(ctx);
    try {
      const [portalRes, helpRes, defsRes, aiRes] = await Promise.all([
        devClient["portal.read"]({}),
        privateRequest<{ supports: HelpSupport[] }>(ctx, "/help").catch(() => ({ supports: [] })),
        platClient["modules.definitions"]({}).catch(() => [] as Platform.ModuleDefinition[]),
        platClient["ai.catalog"]({}).catch(() => null),
      ]);
      setPortal(portalRes);
      setSupports(helpRes.supports ?? []);
      setDefinitions((defsRes ?? []).filter(item => item.enabled));
      if (aiRes && "modules" in aiRes && Array.isArray(aiRes.modules)) {
        setAiModules(aiRes.modules);
      }
    } catch (reason) {
      setError(message(reason));
    } finally {
      setLoading(false);
    }
  }, [ctx]);

  useEffect(() => {
    void loadAll();
    const modSub = ctx.streams.subscribe("platform.modules.changes", {}, () => { void loadAll(); });
    const projSub = ctx.events.subscribe("developer.projects_changed", () => { void loadAll(); });
    return () => {
      void modSub.then(sub => sub.close()).catch(() => undefined);
      void projSub.then(sub => sub.close()).catch(() => undefined);
    };
  }, [ctx, loadAll]);

  const runAction = async (key: string, work: () => Promise<void>) => {
    setBusyKey(key);
    setError(null);
    try {
      await work();
    } catch (reason) {
      setError(message(reason));
    } finally {
      setBusyKey(null);
    }
  };

  const openExistingFolder = () => void runAction("open-folder", async () => {
    try {
      const picked = await ctx.platform.files.pickPath({ mode: "folder", title: t("Open folder") });
      if (!picked) return;
      const project = await documents.openProject(picked);
      documents.activateProject(project.projectId);
      onEnterEditor();
    } catch (reason) {
      if (isUnsupportedError(reason)) {
        onOpenFolderDialog();
        return;
      }
      throw reason;
    }
  });

  const handleOpenEntry = (entry: PortalEntry) => void runAction(`entry:${entry.provider}:${entry.entryId}`, async () => {
    const res = await createClient(ctx)["entries.open"]({
      moduleId: entry.moduleId,
      supportId: entry.supportId,
      entryId: entry.entryId,
    });
    if (res.openTarget) {
      if (res.openTarget.module === "developer") {
        await onOpenLocalTarget(res.openTarget.objectId);
      } else {
        await ctx.platform.panels.openTarget(res.openTarget);
      }
    } else if (res.documentSource) {
      await documents.open(res.documentSource);
      onEnterEditor();
    }
  });

  const ensureProjectId = async (item: PortalLocalProject): Promise<string> => {
    if (item.projectId) return item.projectId;
    const opened = await documents.openProject(item.root);
    return opened.projectId;
  };

  const editProject = (item: PortalLocalProject) => void runAction(`edit:${item.root}`, async () => {
    const projectId = await ensureProjectId(item);
    documents.activateProject(projectId);
    onEnterEditor();
  });

  const openProjectInVsCode = (item: PortalLocalProject) => void runAction(`vscode:${item.root}`, async () => {
    const projectId = await ensureProjectId(item);
    await openInVsCode(ctx, projectId);
  });

  const saveProjectDirtyFiles = async (projectId: string) => {
    for (const entry of documents.dirty().filter(doc => doc.context.projectId === projectId)) {
      await documents.save(entry.documentId);
    }
  };

  const useOrReloadModule = (item: PortalLocalProject) => void runAction(`mod:${item.root}`, async () => {
    if (!item.moduleId) return;
    if (item.projectId) await saveProjectDirtyFiles(item.projectId);
    const plat = Platform.createClient(ctx);
    if (!item.runtime) {
      const next = await plat["modules.install"]({ path: item.root, sourceKind: "local" });
      if (next.state !== "failed") {
        toast({ title: t("{name} enabled in TALYX", { name: item.moduleName || item.name }), tone: "done" });
      }
    } else if (item.runtime.enabled) {
      const next = await reloadLocalModule(ctx, {
        moduleId: item.moduleId,
        directory: item.root,
        installedInModulesDir: item.installedInModulesDir,
        runtimeSource: item.runtime.source,
      });
      if (next.state !== "failed") {
        toast({ title: t("{name} reloaded", { name: item.moduleName || item.name }), tone: "done" });
      }
    } else {
      const next = await plat["modules.enable"]({ id: item.moduleId });
      if (next.state !== "failed") {
        toast({ title: t("{name} enabled in TALYX", { name: item.moduleName || item.name }), tone: "done" });
      }
    }
    await loadAll();
  });

  const packageProject = (item: PortalLocalProject) => void runAction(`pkg:${item.root}`, async () => {
    const projectId = await ensureProjectId(item);
    await saveProjectDirtyFiles(projectId);
    let outputPath: string | undefined;
    try {
      const version = item.moduleVersion || "0.1.0";
      const defaultName = `${item.moduleId || "module"}-${version}.zip`;
      const picked = await ctx.platform.files.pickPath({
        mode: "save_file",
        title: t("Package module ZIP"),
        defaultName,
        defaultExtension: "zip",
        filters: [{ name: t("ZIP archive"), extensions: ["zip"] }],
      });
      if (picked === null) return;
      outputPath = picked;
    } catch (reason) {
      if (!isUnsupportedError(reason)) throw reason;
    }
    const packaged = await createClient(ctx)["projects.package_module"]({
      projectId,
      ...(outputPath ? { outputPath } : {}),
    });
    toast({
      title: t("Packaged {name} ({count} files)", { name: packaged.name, count: packaged.filesCount }),
      detail: packaged.file.path,
      tone: "done",
    });
  });

  const openSourceInEditor = (source: DocumentSource) => void runAction(`doc-edit:${JSON.stringify(source)}`, async () => {
    docReqRef.current += 1;
    setDocsOpen(false);
    setActiveDoc(null);
    await documents.open(source);
    onEnterEditor();
  });

  const openReferenceItem = (item: ReferenceDocItem) => void runAction(`doc:${item.key}`, async () => {
    const seq = ++docReqRef.current;
    setDocError(null);
    try {
      const loaded = item.kind === "source"
        ? await loadDocumentSource(ctx, item.source, item.title)
        : await loadModuleGuide(ctx, item.moduleId, item.title, item.topic);
      if (docReqRef.current === seq) setActiveDoc(loaded);
    } catch (reason) {
      if (docReqRef.current === seq) setDocError(message(reason));
    }
  });

  const openModuleGuide = (modId: string, title: string, topic?: string) => void runAction(`guide:${modId}:${topic ?? ""}`, async () => {
    const seq = ++docReqRef.current;
    setDocError(null);
    try {
      const loaded = await loadModuleGuide(ctx, modId, title, topic);
      if (docReqRef.current === seq) setActiveDoc(loaded);
    } catch (reason) {
      if (docReqRef.current === seq) setDocError(message(reason));
    }
  });

  const aiByModule = new Map(aiModules.map(item => [item.module, item]));
  const docGroups = buildReferenceDocGroups(supports, definitions, aiModules);
  const defById = new Map(definitions.map(item => [item.id, item]));
  const templates = portal?.templates ?? [];
  const entries = portal?.entries ?? [];
  const projects = portal?.projects ?? [];
  const externalModules = portal?.externalModules ?? [];
  const activeProjectTab = externalModules.length > 0 ? projectTab : "local";

  return (
    <div className="developer-home">
      <header className="developer-workspace-toolbar tx-glass">
        <span className="developer-home-title">{t("Developer")}</span>
        <span className="tx-spacer" />
        {templates.length > 0 && (
          <TxButton
            variant="primary"
            disabled={busyKey !== null}
            onClick={() => onSelectTemplate(templates[0], templates)}
          >
            <TxIcon name="plus" />
            <span>{t("New TALYX module")}</span>
          </TxButton>
        )}
        <TxButton disabled={busyKey !== null} onClick={openExistingFolder}>
          <TxIcon name="folder" />
          <span>{t("Open folder")}</span>
        </TxButton>
        <TxButton variant="quiet" onClick={() => setDocsOpen(true)}>
          <TxIcon name="book" />
          <span>{t("Reference")}</span>
        </TxButton>
        {hasEditorContent && (
          <TxButton variant="quiet" onClick={onEnterEditor}>
            <span>{t("Editor")}</span>
            <TxIcon name="arrow-right" />
          </TxButton>
        )}
      </header>

      <div className="developer-home-scroll">
        <div className="developer-home-inner">
          {error && (
            <TxAlert
              title={t("Developer needs attention")}
              actions={<TxButton size="sm" onClick={() => setError(null)}>{t("Dismiss")}</TxButton>}
            >
              {error}
            </TxAlert>
          )}

          {/* Primary Obsidian-Ember Liquid Glass Action Cards */}
          <div className={entries.length > 0 ? "developer-glass-grid" : "developer-glass-grid developer-glass-grid-single"}>
            <section className="developer-glass-card developer-glass-card-accent">
              <header className="developer-glass-card-head">
                <span className="developer-glass-badge developer-glass-badge-ember" aria-hidden="true">
                  <TxIcon name="blocks" />
                </span>
                <h2>{t("Build a TALYX module")}</h2>
              </header>
              <div className="developer-glass-list">
                {templates.map(item => {
                  const tr = translator(item.moduleId);
                  return (
                    <TxButton
                      key={`${item.provider}:${item.templateId}`}
                      variant="quiet"
                      className="developer-glass-item"
                      title={tr(item.help)}
                      disabled={busyKey !== null}
                      onClick={() => onSelectTemplate(item, templates)}
                    >
                      <span className="developer-glass-item-icon" aria-hidden="true">
                        <TxIcon name={resolveIcon(item.icon, "blocks")} />
                      </span>
                      <span className="developer-glass-item-title">{tr(item.title)}</span>
                      <span className="developer-glass-item-arrow" aria-hidden="true">
                        <TxIcon name="chevron" />
                      </span>
                    </TxButton>
                  );
                })}
              </div>
            </section>

            {entries.length > 0 && (
              <section className="developer-glass-card">
                <header className="developer-glass-card-head">
                  <span className="developer-glass-badge" aria-hidden="true">
                    <TxIcon name="code" />
                  </span>
                  <h2>{t("Scripts & extensions")}</h2>
                </header>
                <div className="developer-glass-list">
                  {entries.map(item => {
                    const tr = translator(item.moduleId);
                    const ownerDef = defById.get(item.moduleId);
                    const ownerLabel = ownerDef ? translator(ownerDef.id)(ownerDef.name) : "";
                    return (
                      <TxButton
                        key={`${item.provider}:${item.entryId}`}
                        variant="quiet"
                        className="developer-glass-item"
                        title={tr(item.help)}
                        disabled={busyKey !== null}
                        onClick={() => handleOpenEntry(item)}
                      >
                        <span className="developer-glass-item-icon" aria-hidden="true">
                          <TxIcon name={resolveIcon(item.icon, "code")} />
                        </span>
                        <span className="developer-glass-item-title">{tr(item.title)}</span>
                        {ownerLabel && <span className="developer-glass-item-owner">{ownerLabel}</span>}
                        <span className="developer-glass-item-arrow" aria-hidden="true">
                          <TxIcon name="chevron" />
                        </span>
                      </TxButton>
                    );
                  })}
                </div>
              </section>
            )}
          </div>

          {/* Solid Projects Surface */}
          <section className="developer-projects-surface">
            <header className="developer-projects-head">
              <div className="developer-projects-title-wrap">
                <h2>{t("My development projects")}</h2>
                {projects.length > 0 && activeProjectTab === "local" && (
                  <span className="developer-projects-count">{projects.length}</span>
                )}
              </div>
              {externalModules.length > 0 && (
                <TxSegmented
                  label={t("My development projects")}
                  size="sm"
                  value={activeProjectTab}
                  onChange={setProjectTab}
                  options={[
                    { value: "local", label: t("Local ({count})", { count: projects.length }) },
                    { value: "external", label: t("Installed ({count})", { count: externalModules.length }) },
                  ]}
                />
              )}
            </header>

            {activeProjectTab === "local" ? (
              loading && !portal ? (
                <div className="developer-projects-empty">{t("Loading projects…")}</div>
              ) : projects.length === 0 ? (
                <div className="developer-projects-empty">
                  <span>{t("No local projects yet.")}</span>
                  <TxButton size="sm" variant="quiet" disabled={busyKey !== null} onClick={openExistingFolder}>
                    <TxIcon name="folder" />
                    <span>{t("Open folder")}</span>
                  </TxButton>
                </div>
              ) : (
                <div className="developer-project-list">
                  {projects.map(item => {
                    const busy = busyKey !== null;
                    const status = item.moduleId
                      ? runtimeDisplay(item.runtime)
                      : item.status === "available"
                        ? null
                        : { label: t("Unavailable"), tone: "fix" as const };
                    return (
                      <div key={item.projectId ?? item.root} className="developer-project-row" title={item.root}>
                        <div className="developer-project-main">
                          <span className="developer-project-name">{item.name}</span>
                          {item.moduleId && (
                            <span className="developer-meta-mono">
                              {item.moduleId}{item.moduleVersion ? ` ${item.moduleVersion}` : ""}
                            </span>
                          )}
                          {status && (
                            <TxStateWord tone={status.tone} title={item.runtime?.problem ?? undefined}>
                              {status.label}
                            </TxStateWord>
                          )}
                        </div>
                        <div className="developer-project-actions">
                          <TxButton size="sm" disabled={busy || item.status !== "available"} onClick={() => editProject(item)}>
                            {t("Edit")}
                          </TxButton>
                          <TxButton size="sm" variant="quiet" disabled={busy || item.status !== "available"} onClick={() => openProjectInVsCode(item)}>
                            {t("VS Code")}
                          </TxButton>
                          {item.moduleId && (
                            <>
                              <TxButton size="sm" variant="quiet" disabled={busy || item.status !== "available"} onClick={() => useOrReloadModule(item)}>
                                {!item.runtime ? t("Use in TALYX") : item.runtime.enabled ? t("Reload") : t("Enable")}
                              </TxButton>
                              {item.runtime && (
                                <TxButton size="sm" variant="quiet" disabled={busy} onClick={() => setLogsTarget({ id: item.moduleId!, name: item.moduleName || item.name })}>
                                  {t("Logs")}
                                </TxButton>
                              )}
                              <TxButton size="sm" variant="quiet" disabled={busy || item.status !== "available"} onClick={() => packageProject(item)}>
                                {t("Package ZIP")}
                              </TxButton>
                            </>
                          )}
                        </div>
                      </div>
                    );
                  })}
                </div>
              )
            ) : (
              <div className="developer-project-list">
                {externalModules.map(mod => {
                  const status = runtimeDisplay(mod);
                  return (
                    <div key={mod.moduleId} className="developer-project-row" title={mod.repo ?? undefined}>
                      <div className="developer-project-main">
                        <span className="developer-project-name">{mod.name}</span>
                        <span className="developer-meta-mono">{mod.moduleId} {mod.version}</span>
                        {status && (
                          <TxStateWord tone={status.tone} title={mod.problem ?? undefined}>
                            {status.label}
                          </TxStateWord>
                        )}
                      </div>
                      <div className="developer-project-actions">
                        <TxButton size="sm" variant="quiet" onClick={() => setLogsTarget({ id: mod.moduleId, name: mod.name })}>
                          {t("View logs")}
                        </TxButton>
                        <TxButton size="sm" variant="quiet" onClick={() => ctx.platform.community.open(mod.moduleId)}>
                          {t("Manage in Community")}
                        </TxButton>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </section>
        </div>
      </div>

      {/* Panel-scoped Reference & Capabilities Slide-Over Sheet */}
      <TxSheet
        open={docsOpen}
        onOpenChange={open => {
          setDocsOpen(open);
          if (!open) {
            docReqRef.current += 1;
            setActiveDoc(null);
            setDocError(null);
          }
        }}
        title={activeDoc ? activeDoc.title : t("Reference")}
        style={{ "--tx-sheet-w": activeDoc ? "560px" : "460px" } as CSSProperties}
      >
        {activeDoc ? (
          <ReferenceDocReader
            doc={activeDoc}
            busy={busyKey !== null}
            onBack={() => { docReqRef.current += 1; setActiveDoc(null); setDocError(null); }}
            onOpenInEditor={openSourceInEditor}
          />
        ) : (
          <div className="developer-ref-sheet">
            <TxSegmented
              label={t("Reference")}
              size="sm"
              value={docsTab}
              onChange={setDocsTab}
              options={[
                { value: "docs", label: t("Documentation") },
                { value: "api", label: t("Module API") },
              ]}
            />

            {docError && (
              <TxAlert
                title={t("Reference could not be opened")}
                actions={<TxButton size="sm" variant="quiet" onClick={() => setDocError(null)}>{t("Dismiss")}</TxButton>}
              >
                {docError}
              </TxAlert>
            )}

            {docsTab === "docs" ? (
              <div className="developer-ref-body">
                {docGroups.map(group => (
                  <div key={group.key} className="developer-ref-group">
                    <h3>{group.title}</h3>
                    <div className="developer-doc-list">
                      {group.items.map(item => (
                        <TxRow key={item.key} title={item.title}>
                          <TxButton size="sm" variant="quiet" disabled={busyKey !== null} onClick={() => openReferenceItem(item)}>
                            {t("Open")}
                          </TxButton>
                        </TxRow>
                      ))}
                    </div>
                  </div>
                ))}
              </div>
            ) : (
              <div className="developer-ref-body">
                <div className="developer-capabilities-list">
                  {definitions.map(def => {
                    const aiMod = aiByModule.get(def.id);
                    const contract = (def.contract ?? {}) as {
                      actions?: Record<string, { description?: string }>;
                      extensionPoints?: Record<string, { description?: string }>;
                    };
                    const extPoints = Object.entries(contract.extensionPoints ?? {});
                    const actions = Object.entries(contract.actions ?? {});
                    const modTitle = translator(def.id)(def.name);
                    return (
                      <TxDetails key={def.id} label={`${modTitle} (${def.id} ${def.version})`}>
                        <div className="developer-cap-detail">
                          {def.description && <p className="developer-muted">{translator(def.id)(def.description)}</p>}
                          {(aiMod?.guide || (aiMod?.docs && aiMod.docs.length > 0)) && (
                            <div className="developer-cap-links">
                              {aiMod?.guide && (
                                <TxButton size="sm" variant="quiet" disabled={busyKey !== null} onClick={() => openModuleGuide(def.id, `${modTitle} · ${t("Guide")}`)}>
                                  {t("Read guide")}
                                </TxButton>
                              )}
                              {(aiMod?.docs ?? []).map(doc => {
                                const docLabel = translator(def.id)(doc.title?.trim() || doc.topic);
                                return (
                                  <TxButton
                                    key={doc.topic}
                                    size="sm"
                                    variant="quiet"
                                    disabled={busyKey !== null}
                                    onClick={() => openModuleGuide(def.id, `${modTitle} · ${docLabel}`, doc.topic)}
                                  >
                                    {docLabel}
                                  </TxButton>
                                );
                              })}
                            </div>
                          )}
                          {extPoints.length > 0 && (
                            <div className="developer-cap-group">
                              <span className="developer-cap-label">{t("Extension points")}</span>
                              <ul className="developer-cap-items">
                                {extPoints.map(([name, info]) => (
                                  <li key={name}>
                                    <code>{def.id}.{name}</code>
                                    {info?.description && <span className="developer-muted"> — {info.description.slice(0, 140)}</span>}
                                  </li>
                                ))}
                              </ul>
                            </div>
                          )}
                          {actions.length > 0 && (
                            <div className="developer-cap-group">
                              <span className="developer-cap-label">{t("Public actions ({count})", { count: actions.length })}</span>
                              <div className="developer-cap-action-list">
                                {actions.slice(0, 24).map(([name]) => (
                                  <code key={name}>{def.id}.{name}</code>
                                ))}
                                {actions.length > 24 && (
                                  <span className="developer-muted">{t("+{count} more", { count: actions.length - 24 })}</span>
                                )}
                              </div>
                            </div>
                          )}
                        </div>
                      </TxDetails>
                    );
                  })}
                </div>
              </div>
            )}
          </div>
        )}
      </TxSheet>

      {logsTarget && (
        <ModuleLogsDialog
          ctx={ctx}
          moduleId={logsTarget.id}
          moduleName={logsTarget.name}
          onClose={() => setLogsTarget(null)}
        />
      )}
    </div>
  );
}

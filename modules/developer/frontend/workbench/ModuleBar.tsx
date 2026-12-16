import { t } from "../i18n";
/* A TALYX module's life in the running app, from its project: use it in TALYX, reload it after a change (only it
   restarts; its contract is generated again), disable or enable it, uninstall it, inspect logs, package ZIP, and debug its backend in VS Code. */
import { useEffect, useState } from "react";
import { Platform, TxButton, TxDialog, TxIconButton, TxMenu, TxStatus, TxToolbarDivider, useTxToast, type ModuleContext, type TxMenuItem } from "@talyx/sdk";
import { createClient } from "../../public/ts/types";
import { documents } from "../documents/service";
import { debugInVsCode, reloadLocalModule, type ProjectModule } from "./api";
import { message } from "./errors";
import { ModuleLogsDialog } from "./ModuleLogsDialog";

/** What the platform's modules.* actions say of a module; the fields this bar reads. */
type ModuleState = Platform.ModuleState;

const states: Record<string, [string, "done" | "busy" | "off" | "failed"]> = {
  ready: [t("Running in TALYX"), "done"], starting: [t("Starting"), "busy"], stopped: [t("Stopped"), "off"], failed: [t("Couldn't start"), "failed"],
};

export function ModuleBar({ ctx, projectId, module, onError, onProblem, onUninstalled }: { ctx: ModuleContext; projectId: string; module: ProjectModule; onError(message: string): void; onProblem(problem: string | null): void; onUninstalled?(): Promise<void> }) {
  const toast = useTxToast();
  const plat = Platform.createClient(ctx);
  const [state, setState] = useState<ModuleState | null | undefined>(undefined);
  const [busy, setBusy] = useState(false), [uninstalling, setUninstalling] = useState(false), [logsOpen, setLogsOpen] = useState(false);
  useEffect(() => {
    let alive = true;
    const read = () => void plat["modules.list"]({}).then(list => { if (alive) setState(list.find(item => item.id === module.id) ?? null); }, error => onError(message(error)));
    read();
    const subscription = ctx.streams.subscribe("platform.modules.changes", {}, read);
    return () => { alive = false; void subscription.then(value => value.close()); };
  }, [ctx, module.id]);
  const run = (work: () => Promise<unknown>) => { setBusy(true); void work().catch(error => onError(message(error))).finally(() => setBusy(false)); };
  /** What runs is what is on disk: the project's unsaved files are saved first. */
  const saveProject = async () => {
    for (const item of documents.dirty().filter(entry => entry.context.projectId === projectId)) await documents.save(item.documentId);
  };
  const use = () => run(async () => { await saveProject(); setState(await plat["modules.install"]({ path: module.directory, sourceKind: "local" })); });
  const reload = () => run(async () => {
    await saveProject();
    const next = await reloadLocalModule(ctx, {
      moduleId: module.id,
      directory: module.directory,
      installedInModulesDir: module.installed,
      runtimeSource: state?.source ?? "installed",
    });
    setState(next);
    if (next.state !== "failed") toast({ title: t("{name} reloaded", { name: module.name }), tone: "done" });
  });
  const enable = () => run(async () => setState(await plat["modules.enable"]({ id: module.id })));
  const disable = () => run(async () => setState(await plat["modules.disable"]({ id: module.id })));
  const uninstall = () => run(async () => { await plat["modules.uninstall"]({ id: module.id }); setUninstalling(false); setState(null); await onUninstalled?.(); });
  const packageZip = () => run(async () => {
    await saveProject();
    let outputPath: string | undefined;
    try {
      const picked = await ctx.platform.files.pickPath({
        mode: "save_file",
        title: t("Package module ZIP"),
        defaultName: `${module.id}-${state?.version || "0.1.0"}.zip`,
        defaultExtension: "zip",
        filters: [{ name: t("ZIP archive"), extensions: ["zip"] }],
      });
      if (picked === null) return;
      outputPath = picked;
    } catch (reason) {
      if (!(reason && typeof reason === "object" && (reason as { code?: unknown }).code === "unsupported")) throw reason;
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
  useEffect(() => onProblem(state?.state === "failed" ? state.problem ?? t("It exited.") : null), [state?.state, state?.problem]);
  if (state === undefined) return null;
  const [label, tone] = state === null ? [t("Not in TALYX"), "off" as const] : !state.enabled ? [t("Disabled"), "off" as const] : states[state.state] ?? [state.state, "off" as const];
  /** The next step stays a button; the rest waits in a menu so the toolbar fits a narrow panel. */
  const actions: TxMenuItem[] = [
    ...(state ? [{ id: "logs", label: t("View logs"), onSelect: () => setLogsOpen(true) }] : []),
    { id: "package", label: t("Package ZIP…"), onSelect: packageZip },
    ...(state && state.enabled ? [{ id: "disable", label: t("Disable"), separated: true, onSelect: disable }] : []),
    ...(state && state.source === "installed" ? [{ id: "uninstall", label: t("Uninstall…"), tone: "danger" as const, onSelect: () => setUninstalling(true) }] : []),
    { id: "debug", label: t("Debug in VS Code"), disabled: state?.pid == null, separated: true, onSelect: () => run(() => debugInVsCode(ctx, projectId)) },
  ];
  return <>
    <TxToolbarDivider />
    <span title={state?.problem ?? undefined}><TxStatus tone={tone} label={label} /></span>
    {state === null && <TxButton variant="primary" loading={busy} onClick={use}>{t("Use in TALYX")}</TxButton>}
    {state && state.enabled && <TxButton variant="primary" loading={busy} onClick={reload}>{t("Reload")}</TxButton>}
    {state && !state.enabled && <TxButton variant="primary" loading={busy} onClick={enable}>{t("Enable")}</TxButton>}
    <TxMenu label={t("Module actions")} align="end" trigger={<TxIconButton label={t("Module actions")} icon="more" disabled={busy} />} items={actions} />
    {logsOpen && <ModuleLogsDialog ctx={ctx} moduleId={module.id} moduleName={module.name} onClose={() => setLogsOpen(false)} />}
    <TxDialog open={uninstalling} onOpenChange={open => { if (!open && !busy) setUninstalling(false); }} title={t("Uninstall {name}", { name: module.name })} footer={<>
      <TxButton disabled={busy} onClick={() => setUninstalling(false)}>{t("Cancel")}</TxButton>
      <TxButton variant="primary" loading={busy} onClick={uninstall}>{t("Uninstall")}</TxButton></>}>
      <p>{module.installed ? t("This deletes {name} and its module folder from TALYX.", { name: module.name }) : t("TALYX removes its copy of {name}; this project's folder stays.", { name: module.name })}</p>
    </TxDialog>
  </>;
}

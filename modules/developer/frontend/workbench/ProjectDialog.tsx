import { t } from "../i18n";
import { useEffect, useState } from "react";
import { TxAlert, TxButton, TxDialog, TxDisclosure, TxField, TxInput, TxSelect, translator, type ModuleContext } from "@talyx/sdk";
import { createClient, type PortalTemplate } from "../../public/ts/types";
import { documents } from "../documents/service";
import { message } from "./errors";

/** The id a module gets from its name (as the backend makes it): lowercase letters, digits and underscores. */
export const moduleIdentifier = (name: string) => name.toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "").replace(/^[^a-z]+/, "").slice(0, 64);

function templateValue(item: Pick<PortalTemplate, "provider" | "templateId">): string {
  return `${item.provider}::${item.templateId}`;
}

/** New TALYX module (template, name, optional author and id under Advanced) or Open folder (native picker + path). */
export function ProjectDialog({
  ctx,
  mode,
  initialTemplate,
  templates: providedTemplates,
  onClose,
  onCreated,
}: {
  ctx: ModuleContext;
  mode: "open" | "new";
  initialTemplate?: PortalTemplate | null;
  templates?: PortalTemplate[];
  onClose(): void;
  onCreated(projectId: string, file?: string): Promise<void>;
}) {
  const [directory, setDirectory] = useState("");
  const [name, setName] = useState("");
  const [author, setAuthor] = useState("");
  const [identifier, setIdentifier] = useState<string | null>(null);
  const [templates, setTemplates] = useState<PortalTemplate[]>(providedTemplates ?? []);
  const [selectedTemplate, setSelectedTemplate] = useState<string>(
    initialTemplate ? templateValue(initialTemplate) : "developer::panel_module",
  );
  const [pickerSupported, setPickerSupported] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [working, setWorking] = useState(false);

  useEffect(() => {
    if (mode !== "new" || (providedTemplates && providedTemplates.length > 0)) return;
    let alive = true;
    void createClient(ctx)["portal.read"]({}).then(
      data => { if (alive) setTemplates(data.templates); },
      () => undefined,
    );
    return () => { alive = false; };
  }, [ctx, mode, providedTemplates]);

  const moduleId = identifier ?? moduleIdentifier(name);
  const invalidId = mode === "new" && !!name.trim() && !/^[a-z][a-z0-9_]{0,63}$/.test(moduleId);

  const browseFolder = async () => {
    setError(null);
    try {
      const picked = await ctx.platform.files.pickPath({ mode: "folder", title: t("Open folder") });
      if (picked) setDirectory(picked);
    } catch (reason) {
      if (reason && typeof reason === "object" && (reason as { code?: unknown }).code === "unsupported") {
        setPickerSupported(false);
        return;
      }
      setError(message(reason));
    }
  };

  const submit = async () => {
    setWorking(true); setError(null);
    try {
      if (mode === "new") {
        const [templateProvider, templateId] = selectedTemplate.split("::");
        const made = await createClient(ctx)["projects.create_module"]({
          name: name.trim(),
          moduleId,
          ...(templateProvider ? { templateProvider } : {}),
          ...(templateId ? { templateId } : {}),
          ...(author.trim() ? { author: author.trim() } : {}),
        });
        const openFile = made.openFile || "backend/entry.py";
        await onCreated(made.projectId, `${made.rootUri}/${openFile}`);
      } else {
        await onCreated((await documents.openProject(directory.trim())).projectId);
      }
      onClose();
    } catch (reason) { setError(message(reason)); }
    finally { setWorking(false); }
  };

  const templateOptions = templates.map(item => ({
    value: templateValue(item),
    label: translator(item.moduleId)(item.title),
  }));
  const currentTemplate = templates.find(item => templateValue(item) === selectedTemplate);
  const ready = mode === "new" ? !!name.trim() && !invalidId : !!directory.trim();

  return <TxDialog open onOpenChange={open => { if (!open && !working) onClose(); }} title={mode === "new" ? t("New TALYX module") : t("Open folder")} footer={<>
    <TxButton disabled={working} onClick={onClose}>{t("Cancel")}</TxButton>
    <TxButton variant="primary" loading={working} disabled={!ready} onClick={() => void submit()}>{mode === "new" ? t("Create module") : t("Open")}</TxButton>
  </>}>
    {error && <TxAlert title={t("Unable to continue")}>{error}</TxAlert>}
    {mode === "new" && templateOptions.length > 0 && (
      <TxField label={t("Template")} hint={currentTemplate ? translator(currentTemplate.moduleId)(currentTemplate.help) : undefined}>
        <TxSelect value={selectedTemplate} disabled={working} onChange={event => setSelectedTemplate(event.target.value)}>
          {templateOptions.map(opt => <option key={opt.value} value={opt.value}>{opt.label}</option>)}
        </TxSelect>
      </TxField>
    )}
    {mode === "new" && <TxField label={t("Name")}><TxInput autoFocus value={name} disabled={working} onChange={event => setName(event.target.value)} /></TxField>}
    {mode === "new" && <TxDisclosure label={t("Advanced")} open={invalidId || undefined}>
      <TxField label={t("Module id")} error={invalidId ? t("Use lowercase letters, numbers and underscores; start with a letter.") : undefined}>
        <TxInput value={moduleId} disabled={working} onChange={event => setIdentifier(event.target.value)} />
      </TxField>
      <TxField label={t("Author")}>
        <TxInput value={author} disabled={working} placeholder={t("Optional")} onChange={event => setAuthor(event.target.value)} />
      </TxField>
    </TxDisclosure>}
    {mode === "open" && (
      <TxField label={t("Location")}>
        <div className="developer-path-input-row">
          <TxInput aria-label={t("Location")} autoFocus placeholder={t("D:\\Projects\\folder")} value={directory} disabled={working} onChange={event => setDirectory(event.target.value)} />
          {pickerSupported && (
            <TxButton disabled={working} onClick={() => void browseFolder()}>{t("Browse…")}</TxButton>
          )}
        </div>
      </TxField>
    )}
  </TxDialog>;
}

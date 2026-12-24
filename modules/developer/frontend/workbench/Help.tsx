import { useEffect, useRef, useState } from "react";
import { Platform, TxAlert, TxButton, TxRow, type ModuleContext } from "@talyx/sdk";
import { privateRequest } from "../api";
import { documents, type DocumentSource } from "../documents/service";
import { t } from "../i18n";
import { ReferenceDocReader } from "./DocMarkdown";
import { message } from "./errors";
import {
  buildReferenceDocGroups,
  loadDocumentSource,
  loadModuleGuide,
  type HelpSupport,
  type LoadedReferenceDoc,
  type ReferenceDocItem,
} from "./referenceDocs";

const greetAction = "greet", backendEntry = "backend/entry.py", frontendEntry = "frontend/module.js";

export function DeveloperHelp({ ctx, onOpened }: { ctx: ModuleContext; onOpened(): void }) {
  const [error, setError] = useState<string | null>(null);
  const [working, setWorking] = useState(false);
  const [supports, setSupports] = useState<HelpSupport[]>([]);
  const [definitions, setDefinitions] = useState<Platform.ModuleDefinition[]>([]);
  const [aiModules, setAiModules] = useState<Platform.CatalogModule[]>([]);
  const [activeDoc, setActiveDoc] = useState<LoadedReferenceDoc | null>(null);
  const docReqRef = useRef(0);

  useEffect(() => {
    const plat = Platform.createClient(ctx);
    void Promise.all([
      privateRequest<{ supports: HelpSupport[] }>(ctx, "/help"),
      plat["modules.definitions"]({}).catch(() => [] as Platform.ModuleDefinition[]),
      plat["ai.catalog"]({}).catch(() => null),
    ]).then(([helpRes, defsRes, aiRes]) => {
      setSupports(helpRes.supports ?? []);
      setDefinitions((defsRes ?? []).filter(item => item.enabled));
      if (aiRes && "modules" in aiRes && Array.isArray(aiRes.modules)) {
        setAiModules(aiRes.modules);
      }
    }, reason => setError(message(reason)));
    return () => { docReqRef.current += 1; };
  }, [ctx]);

  const openInEditor = async (source: DocumentSource) => {
    setWorking(true);
    setError(null);
    try {
      await documents.open(source);
      onOpened();
    } catch (reason) {
      setError(message(reason));
    } finally {
      setWorking(false);
    }
  };

  const openItem = async (item: ReferenceDocItem) => {
    const seq = ++docReqRef.current;
    setWorking(true);
    setError(null);
    try {
      const loaded = item.kind === "source"
        ? await loadDocumentSource(ctx, item.source, item.title)
        : await loadModuleGuide(ctx, item.moduleId, item.title, item.topic);
      if (docReqRef.current === seq) setActiveDoc(loaded);
    } catch (reason) {
      if (docReqRef.current === seq) setError(message(reason));
    } finally {
      if (docReqRef.current === seq) setWorking(false);
    }
  };

  if (activeDoc) {
    return (
      <ReferenceDocReader
        doc={activeDoc}
        showTitle
        error={error}
        busy={working}
        onBack={() => { docReqRef.current += 1; setActiveDoc(null); setError(null); }}
        onOpenInEditor={source => void openInEditor(source)}
      />
    );
  }

  const docGroups = buildReferenceDocGroups(supports, definitions, aiModules);

  return <div className="developer-sheet-body">
    {error && <TxAlert title={t("Reference could not be opened")}>{error}</TxAlert>}
    <ol className="developer-form-options">
      <li><strong>{t("Create a module.")}</strong> {t.rich("New TALYX module asks only for a name. It starts with one action, {action}, and a panel that calls it.", { action: <code>{greetAction}</code> })}</li>
      <li><strong>{t("Use it in TALYX.")}</strong> {t("Use in TALYX starts it like any installed module: its panel is in the add-panel list, its actions are among AI's tools.")}</li>
      <li><strong>{t("Change it.")}</strong> {t.rich("Declare actions in {backend}; the panel is {frontend}. Reload saves your files, regenerates the contract and restarts only this module.", { backend: <code>{backendEntry}</code>, frontend: <code>{frontendEntry}</code> })}</li>
      <li><strong>{t("Debug it.")}</strong> {t("Debug in VS Code writes an attach configuration into the project and opens it in VS Code. Start it from Run and Debug to attach to the running module. After a module restart, click Debug in VS Code again to update the process ID.")}</li>
      <li><strong>{t("Stop using it.")}</strong> {t("Disable keeps it installed; Uninstall removes it from TALYX.")}</li>
    </ol>
    {docGroups.map(group => <section key={group.key}>
      <h3>{group.title}</h3>
      {group.items.map(item => (
        <TxRow key={item.key} title={item.title}>
          <TxButton size="sm" variant="quiet" disabled={working} onClick={() => void openItem(item)}>{t("Open")}</TxButton>
        </TxRow>
      ))}
    </section>)}
  </div>;
}

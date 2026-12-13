import { PropertySelect, PropertyInput } from "./PropertyField";
import { useContext, useEffect, useMemo, useState } from "react";
import { ModuleContextProvider, TxButton, TxCheckbox, TxDialog, TxTextarea } from "@talyx/sdk";
import { t } from "../i18n";
import { libraryApi } from "../library/api";
import type { Parameter, ParamValue, Scalar } from "../objects";
import { NumberBox } from "./SettingRows";

export function parseRows(text: string, columns: string[]): Record<string, Scalar>[] {
  const rows: unknown = JSON.parse(text);
  if (!Array.isArray(rows) || rows.some(row => !row || typeof row !== "object" || Array.isArray(row)
    || Object.keys(row).length !== columns.length || columns.some(key =>
      !Object.hasOwn(row, key) || !(typeof row[key] === "boolean" || typeof row[key] === "string" || Number.isFinite(row[key]))))) {
    throw new Error(t("Expected rows with columns {columns}.", {columns: columns.join(", ")}));
  }
  return rows;
}

function TableSetting({item, value, change}: Props) {
  const [text, setText] = useState<string | null>(null);
  const [error, setError] = useState("");
  return <>
    <TxButton size="sm" onClick={() => {setError(""); setText(JSON.stringify(value, null, 2));}}>
      {t("{count} rows", {count: Array.isArray(value) ? value.length : 0})}
    </TxButton>
    <TxDialog open={text !== null} onOpenChange={value => {if (!value) setText(null);}} title={item.label}
      footer={<><TxButton onClick={() => setText(null)}>{t("Cancel")}</TxButton>
        <TxButton variant="primary" onClick={() => {
          try { change(parseRows(text!, item.columns!)); setText(null); }
          catch (reason) {setError(reason instanceof Error ? reason.message : String(reason));}
        }}>{t("Apply")}</TxButton></>}>
      <p>{item.columns!.join(" · ")}</p>
      <TxTextarea rows={10} aria-label={item.label} value={text ?? ""} onChange={event => setText(event.target.value)}/>
      {error && <p role="alert">{error}</p>}
    </TxDialog>
  </>;
}

function VersionSetting({item, value, change}: Props) {
  const ctx = useContext(ModuleContextProvider)!;
  const api = useMemo(() => libraryApi(ctx), [ctx]);
  const [versions, setVersions] = useState<{versionId: string; label: string}[]>([]);
  const [error, setError] = useState("");
  const kinds = item.kinds;
  useEffect(() => {
    let live = true;
    const read = async () => {
      const {items} = await api.list();
      const choices = [];
      for (const row of items) {
        if (!live) return;
        if (kinds && !kinds.includes(row.kind)) continue;
        const found = await api.item(row.itemId);
        for (const version of found.versions) {
          choices.push({versionId: version.versionId, label: row.name + " v" + version.version});
        }
      }
      if (live) setVersions(choices);
    };
    void read().catch(reason => {if (live) setError(reason.message);});
    return () => {live = false;};
  }, [api, kinds]);
  if (error) return <span role="alert">{error}</span>;
  const rows = Array.isArray(value) ? value : value && typeof value === "object" ? [value] : [];
  const selected = new Set(rows.map(row => row.versionId));
  return <div>
    <PropertySelect aria-label={item.label} value={item.multiple ? "" : String(rows[0]?.versionId ?? "")}
      onChange={event => {
        const versionId = event.target.value;
        if (versionId) change(item.multiple ? [...rows, {versionId}] : {versionId});
      }}>
      <option value="" disabled>{t("Choose a version")}</option>
      {versions.map(v => <option key={v.versionId} value={v.versionId}
        disabled={item.multiple && selected.has(v.versionId)}>{v.label}</option>)}
    </PropertySelect>
    {item.multiple && rows.map((row, i) => <TxButton key={String(row.versionId)} size="sm"
      onClick={() => change(rows.filter((_, j) => j !== i))}>
      {versions.find(v => v.versionId === row.versionId)?.label ?? String(row.versionId)} ×
    </TxButton>)}
  </div>;
}

interface Props {item: Parameter; value: ParamValue; change(next: ParamValue): void}

export function CodeSetting(props: Props) {
  const {item, value, change} = props;
  switch (item.type) {
    case "pick": return <VersionSetting {...props}/>;
    case "table": return <TableSetting {...props}/>;
    case "choice": return <PropertySelect aria-label={item.label} value={JSON.stringify(value)}
      onChange={event => change(JSON.parse(event.target.value))}>
      {item.options!.map(option => <option key={JSON.stringify(option.value)} value={JSON.stringify(option.value)}>{option.label}</option>)}
    </PropertySelect>;
    case "bool": return <TxCheckbox label={item.label} checked={Boolean(value)} onCheckedChange={change}/>;
    case "int": case "float": return <NumberBox label={item.label} value={Number(value)} integer={item.type === "int"}
      min={item.min ?? undefined} max={item.max ?? undefined} unit={item.unit ?? undefined}
      onValue={v => {if (v !== null) change(v);}}/>;
    default: return <PropertyInput aria-label={item.label} value={String(value ?? "")} onChange={event => change(event.target.value)}/>;
  }
}

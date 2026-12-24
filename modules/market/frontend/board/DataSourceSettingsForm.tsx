/* Market Data panel · Sources tab · Credentials and plain settings form with draft stability
   across 4s polls and strict untouched-secret preservation. */
import { useEffect, useState } from "react";
import { TxButton, TxInput, TxSelect, TxSwitch, TxTextarea } from "@talyx/sdk";
import { t } from "../i18n";
import type { LiveSourceRow } from "./dataPanelShared";
import {
  buildSourceConfigurePayload,
  isSecretFieldConfigured,
  sourceSettingsResetKey,
  terminalStatusOf,
  visibleSourceSettings,
} from "./dataSourcesModel";

export interface DataSourceSettingsFormProps {
  source: LiveSourceRow;
  busy: boolean;
  onSave: (settings: Record<string, string | number | boolean | null>) => Promise<boolean>;
  onClearSecret: (fieldName: string) => Promise<void>;
}

export function DataSourceSettingsForm({
  source,
  busy,
  onSave,
  onClearSecret,
}: DataSourceSettingsFormProps) {
  const fields = visibleSourceSettings(source.settings.schema, Boolean(terminalStatusOf(source)));
  const secrets = fields.filter(item => item.secret);
  const plain = fields.filter(item => !item.secret);
  const [draft, setDraft] = useState<Record<string, string | boolean>>({});
  const [validationErr, setValidationErr] = useState<string | null>(null);
  const resetKey = sourceSettingsResetKey(source);

  useEffect(() => {
    setDraft({});
    setValidationErr(null);
  }, [resetKey]);

  if (fields.length === 0) return null;

  const includeRequiredDefaults = source.state === "not_configured" && plain.some(item => item.required);
  const preview = buildSourceConfigurePayload(fields, source.settings.values, draft, { includeRequiredDefaults });
  const canSave = !preview.error && Object.keys(preview.values).length > 0;

  const submit = () => {
    const built = buildSourceConfigurePayload(fields, source.settings.values, draft, { includeRequiredDefaults });
    if (built.error) {
      setValidationErr(built.error);
      return;
    }
    if (Object.keys(built.values).length === 0) return;
    setValidationErr(null);
    void onSave(built.values).then(ok => {
      if (ok) setDraft({});
    });
  };
  const shownErr = validationErr ?? (Object.keys(draft).length > 0 ? preview.error : null);

  const title = secrets.length > 0 && plain.length === 0
    ? t("Key")
    : secrets.length === 0
      ? t("Settings")
      : t("Configuration");

  const headerMeta = source.credentials !== "none"
    ? (source.keyConfigured ? t("Set") : t("Not set"))
    : null;

  return <div className="mkb-f-sec">
    <h3>
      {title}
      {headerMeta && <span>{headerMeta}</span>}
    </h3>
    <div className="mkb-dp-cfg">
      {secrets.map(item => {
        const configured = isSecretFieldConfigured(
          item.name,
          source.settings.configuredSecrets,
          source.keyConfigured,
          secrets.length,
        );
        const val = typeof draft[item.name] === "string" ? String(draft[item.name]) : "";
        return <div key={item.name} className="mkb-dp-cfg-field">
          <div className="mkb-dp-cfg-head">
            <label className="mkb-dp-cfg-label" htmlFor={`src-${source.source.sourceId}-${item.name}`}>
              {t(item.label)}
            </label>
            {configured && <span className="mkb-dp-cfg-meta">
              <span>{t("Set")}</span>
              <TxButton
                size="sm"
                variant="quiet"
                disabled={busy}
                aria-label={t("Clear {label}", { label: t(item.label) })}
                onClick={() => void onClearSecret(item.name)}
              >
                <span>{t("Clear")}</span>
              </TxButton>
            </span>}
          </div>
          {item.multiline ? (
            <TxTextarea
              id={`src-${source.source.sourceId}-${item.name}`}
              aria-label={t(item.label)}
              className="mkb-dp-secret-area"
              rows={4}
              value={val}
              placeholder={configured ? t("Stored — paste to replace") : t("Paste PEM private key")}
              onChange={e => { setValidationErr(null); setDraft(prev => ({ ...prev, [item.name]: e.target.value })); }}
            />
          ) : (
            <TxInput
              id={`src-${source.source.sourceId}-${item.name}`}
              type="password"
              autoComplete="new-password"
              aria-label={t(item.label)}
              value={val}
              placeholder={configured ? "••••••••••••••••" : t("Paste {label}", { label: t(item.label) })}
              onChange={e => { setValidationErr(null); setDraft(prev => ({ ...prev, [item.name]: e.target.value })); }}
            />
          )}
        </div>;
      })}

      {plain.map(item => {
        const baseVal = source.settings.values[item.name] ?? item.default ?? "";
        if (item.type === "boolean") {
          const checked = Object.prototype.hasOwnProperty.call(draft, item.name)
            ? Boolean(draft[item.name])
            : Boolean(baseVal);
          return <div key={item.name} className="mkb-dp-cfg-row">
            <span className="mkb-dp-cfg-label">{t(item.label)}</span>
            <TxSwitch
              hideLabel
              label={t(item.label)}
              checked={checked}
              disabled={busy}
              onCheckedChange={next => { setValidationErr(null); setDraft(prev => ({ ...prev, [item.name]: next })); }}
            />
          </div>;
        }
        const curVal = Object.prototype.hasOwnProperty.call(draft, item.name)
          ? String(draft[item.name] ?? "")
          : (baseVal !== null && baseVal !== undefined ? String(baseVal) : "");
        return <div key={item.name} className="mkb-dp-cfg-field">
          <div className="mkb-dp-cfg-head">
            <label className="mkb-dp-cfg-label" htmlFor={`src-${source.source.sourceId}-${item.name}`}>
              {t(item.label)}
            </label>
          </div>
          {item.type === "choice" && item.choices ? (
            <TxSelect
              id={`src-${source.source.sourceId}-${item.name}`}
              aria-label={t(item.label)}
              value={curVal || (item.choices[0] ?? "")}
              onChange={e => { setValidationErr(null); setDraft(prev => ({ ...prev, [item.name]: e.target.value })); }}
            >
              {item.choices.map(choice => <option key={choice} value={choice}>{choice}</option>)}
            </TxSelect>
          ) : (
            <TxInput
              id={`src-${source.source.sourceId}-${item.name}`}
              aria-label={t(item.label)}
              type={item.type === "integer" ? "number" : "text"}
              numeric={item.type === "integer"}
              value={curVal}
              placeholder={item.name === "contactEmail" ? "name@example.com" : undefined /* i18n-ignore */}
              onChange={e => { setValidationErr(null); setDraft(prev => ({ ...prev, [item.name]: e.target.value })); }}
            />
          )}
        </div>;
      })}

      {shownErr && <span className="mkb-fixing">{shownErr}</span>}
      <div className="mkb-dp-acts">
        <TxButton size="sm" variant="primary" disabled={busy || !canSave} onClick={submit}>
          <span>{t("Save")}</span>
        </TxButton>
      </div>
    </div>
  </div>;
}

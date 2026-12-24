/* Market Data panel · Sources tab · Per-source network proxy routing section. */
import { useContext, useEffect, useState } from "react";
import { ModuleContextProvider, TxButton, TxInput, TxSegmented, TxTooltip } from "@talyx/sdk";
import { t } from "../i18n";
import { errorText, panelCall } from "../panel/data";
import type { SourceNetworkConfig } from "./dataPanelShared";

export interface DataSourceNetworkSectionProps {
  sourceId: string;
  network: SourceNetworkConfig;
  busy: boolean;
  onSaved: () => void;
}

export function DataSourceNetworkSection({
  sourceId,
  network,
  busy,
  onSaved,
}: DataSourceNetworkSectionProps) {
  const ctx = useContext(ModuleContextProvider)!;
  const [mode, setMode] = useState<"global" | "direct" | "custom">(network.mode);
  const [protocol, setProtocol] = useState<"http" | "socks5">(network.protocol);
  const [host, setHost] = useState(network.host || "127.0.0.1");
  const [port, setPort] = useState(String(network.port || 7890));
  const [username, setUsername] = useState(network.username || "");
  const [password, setPassword] = useState("");
  const [clearPassword, setClearPassword] = useState(false);
  const [saving, setSaving] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => {
    setMode(network.mode);
    setProtocol(network.protocol);
    setHost(network.host || "127.0.0.1");
    setPort(String(network.port || 7890));
    setUsername(network.username || "");
    setPassword("");
    setClearPassword(false);
    setErr(null);
  }, [sourceId, network.mode, network.protocol, network.host, network.port, network.username, network.passwordConfigured]);

  const parsedPort = (): number | null => {
    const n = Number(port.trim());
    return Number.isInteger(n) && n >= 1 && n <= 65535 ? n : null;
  };

  const dirty = mode !== network.mode || (mode === "custom" && (
    protocol !== network.protocol
    || host.trim() !== network.host
    || parsedPort() !== network.port
    || username.trim() !== network.username
    || password.length > 0
    || clearPassword
  ));

  const save = async (nextMode: "global" | "direct" | "custom", rollbackMode?: "global" | "direct" | "custom") => {
    setErr(null);
    if (nextMode === "custom") {
      const p = parsedPort();
      if (!host.trim()) { setErr(t("Enter a proxy host address, such as 127.0.0.1.")); return; }
      if (p === null) { setErr(t("Port must be an integer between 1 and 65535.")); return; }
      setSaving(true);
      try {
        await panelCall(ctx, "configure_network", {
          source: sourceId,
          mode: "custom",
          protocol,
          host: host.trim(),
          port: p,
          username: username.trim(),
          clearPassword,
          ...(password ? { password } : {}),
        });
        setPassword("");
        setClearPassword(false);
        onSaved();
      } catch (e) {
        setErr(errorText(e));
      } finally {
        setSaving(false);
      }
      return;
    }
    setSaving(true);
    try {
      await panelCall(ctx, "configure_network", { source: sourceId, mode: nextMode });
      onSaved();
    } catch (e) {
      if (rollbackMode) setMode(rollbackMode);
      setErr(errorText(e));
    } finally {
      setSaving(false);
    }
  };

  const tunHint = t("Bypasses system and app proxy settings only. If your proxy app enables TUN virtual adapter mode, configure split routing in the proxy app.");

  return <div className="mkb-f-sec">
    <h3>
      {t("Network route")}
      {mode === "direct" && (
        <TxTooltip label={tunHint}>
          <span className="mkb-dp-route-tip" tabIndex={0}>{t("TUN note")}</span>
        </TxTooltip>
      )}
    </h3>
    <div className="mkb-dp-route">
      <TxSegmented
        size="sm"
        label={t("Network route")}
        value={mode}
        onChange={next => {
          const prevMode = mode;
          const m = next as "global" | "direct" | "custom";
          setMode(m);
          setErr(null);
          if (m !== "custom") void save(m, prevMode);
        }}
        options={[
          { value: "global", label: t("Follow global") },
          { value: "direct", label: t("Direct") },
          { value: "custom", label: t("Custom proxy") },
        ]}
      />
      {mode === "custom" && <div className="mkb-dp-route-form">
        <div className="mkb-dp-route-row">
          <TxSegmented
            size="sm"
            label={t("Protocol")}
            value={protocol}
            onChange={next => setProtocol(next as "http" | "socks5")}
            options={[
              { value: "http", label: "HTTP" },
              { value: "socks5", label: "SOCKS5" },
            ]}
          />
          <TxInput
            aria-label={t("Host")}
            placeholder="127.0.0.1"
            value={host}
            onChange={e => setHost(e.target.value)}
          />
          <TxInput
            aria-label={t("Port")}
            className="mkb-dp-route-port"
            type="number"
            placeholder="7890"
            value={port}
            onChange={e => setPort(e.target.value)}
          />
        </div>
        <div className="mkb-dp-route-row">
          <TxInput
            aria-label={t("Username")}
            placeholder={t("Username (optional)")}
            autoComplete="off"
            value={username}
            onChange={e => setUsername(e.target.value)}
          />
          <TxInput
            aria-label={t("Password")}
            type="password"
            autoComplete="new-password"
            placeholder={network.passwordConfigured && !clearPassword ? t("•••••••• (set)") : t("Password (optional)")}
            value={password}
            onChange={e => { setPassword(e.target.value); setClearPassword(false); }}
          />
        </div>
        <div className="mkb-dp-acts">
          <TxButton size="sm" variant="primary" loading={saving} disabled={busy || (!dirty && network.mode === "custom")} onClick={() => void save("custom")}>
            <span>{t("Save route")}</span>
          </TxButton>
          {network.passwordConfigured && !clearPassword && (
            <TxButton size="sm" variant="quiet" disabled={busy || saving} onClick={() => { setPassword(""); setClearPassword(true); }}>
              <span>{t("Clear password")}</span>
            </TxButton>
          )}
        </div>
      </div>}
      {err && <span className="mkb-fixing">{err}</span>}
    </div>
  </div>;
}

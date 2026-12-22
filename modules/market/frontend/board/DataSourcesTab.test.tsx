import { describe, expect, it } from "vitest";
import type { SettingSpec } from "../panel/data";
import type { LiveSourceRow } from "./dataPanelShared";
import {
  buildSourceConfigurePayload,
  buildSourceGivesRows,
  canApplyMt5Timezone,
  isSecretFieldConfigured,
  mt5TerminalOptionLabel,
  parseMt5TimezoneRule,
  sourceSettingsResetKey,
  visibleSourceSettings,
} from "./DataSourcesTab";

function makeLiveSourceRow(overrides: {
  sourceId: string;
  name: string;
  credentials?: string;
  paid?: boolean;
  localGateway?: boolean;
  state?: LiveSourceRow["state"];
  schema?: SettingSpec[];
  values?: Record<string, string | number | boolean | null>;
  keyConfigured?: boolean | null;
  configuredSecrets?: string[];
}): LiveSourceRow {
  return {
    source: {
      sourceId: overrides.sourceId,
      name: overrides.name,
      kinds: ["bars"],
      assetClasses: ["equity"],
      credentials: overrides.credentials ?? "none",
      paid: overrides.paid ?? false,
      localGateway: overrides.localGateway ?? false,
    },
    enabled: true,
    state: overrides.state ?? "not_configured",
    problem: null,
    coverage: [],
    settings: {
      schema: overrides.schema ?? [],
      values: overrides.values ?? {},
      keyConfigured: overrides.keyConfigured ?? null,
      configuredSecrets: overrides.configuredSecrets ?? [],
    },
    network: { mode: "system", hasProxy: false },
    data: { hasData: false, files: 0, bytes: 0, rows: 0, instruments: 0 },
    usage: [],
  };
}

describe("DataSourcesTab A3 configuration form contract", () => {
  it("exposes non-secret settings even when credentials is none (SEC, IB, Futu OpenD) and hides MT5 specialized fields", () => {
    const secSchema: SettingSpec[] = [
      { name: "contactEmail", label: "Contact e-mail", type: "string", secret: false, required: true },
    ];
    expect(visibleSourceSettings("sec", secSchema).map(s => s.name)).toEqual(["contactEmail"]);

    const ibSchema: SettingSpec[] = [
      { name: "port", label: "Gateway or TWS port", type: "integer", secret: false, required: true, default: 4001 },
      { name: "clientId", label: "Client id", type: "integer", secret: false, required: false, default: 17 },
    ];
    expect(visibleSourceSettings("ib", ibSchema).map(s => s.name)).toEqual(["port", "clientId"]);

    const mt5Schema: SettingSpec[] = [
      { name: "terminalPath", label: "Terminal path", type: "string", secret: false, required: false },
      { name: "timezoneRule", label: "Timezone rule", type: "string", secret: false, required: false, default: "auto" },
      { name: "requestsPerMinute", label: "Requests per minute", type: "integer", secret: false, required: false, default: 60 },
    ];
    expect(visibleSourceSettings("mt5", mt5Schema).map(s => s.name)).toEqual(["requestsPerMinute"]);
  });

  it("tracks per-field configuredSecrets accurately for multi-secret sources (Futu OpenAPI / Alpaca)", () => {
    expect(isSecretFieldConfigured("appKey", ["appKey"], false, 2)).toBe(true);
    expect(isSecretFieldConfigured("privateKey", ["appKey"], false, 2)).toBe(false);
    // Fallback when configuredSecrets is absent: only single-secret sources can infer from coarse keyConfigured
    expect(isSecretFieldConfigured("apiKey", undefined, true, 1)).toBe(true);
    expect(isSecretFieldConfigured("appKey", undefined, true, 2)).toBe(false);
  });

  it("IRON RULE: never submits untouched empty secrets and preserves existing secrets when editing non-secret fields", () => {
    const schema: SettingSpec[] = [
      { name: "requestsPerMinute", label: "Requests per minute", type: "integer", secret: false, required: false, default: 60 },
      { name: "appKey", label: "App Key", type: "string", secret: true, required: true },
      { name: "privateKey", label: "Private Key (PEM)", type: "string", secret: true, multiline: true, required: true },
    ];

    // 1. Editing only RPM -> payload has ONLY requestsPerMinute, never appKey or privateKey.
    const rpmOnly = buildSourceConfigurePayload(
      schema,
      { requestsPerMinute: 60 },
      { requestsPerMinute: "120", appKey: "", privateKey: "   " },
    );
    expect(rpmOnly.error).toBeNull();
    expect(rpmOnly.values).toEqual({ requestsPerMinute: 120 });
    expect("appKey" in rpmOnly.values).toBe(false);
    expect("privateKey" in rpmOnly.values).toBe(false);

    // 2. Replacing only privateKey -> appKey omitted so stored appKey stays intact.
    const pemSample = `${"-----BEGIN "}PRIVATE KEY-----\nabc\n${"-----END "}PRIVATE KEY-----`;
    const replacePem = buildSourceConfigurePayload(
      schema,
      { requestsPerMinute: 60 },
      { requestsPerMinute: "60", appKey: "", privateKey: pemSample },
    );
    expect(replacePem.error).toBeNull();
    expect(replacePem.values).toEqual({
      privateKey: pemSample,
    });
    expect("appKey" in replacePem.values).toBe(false);

    // 3. Invalid integer rejected cleanly.
    const badInt = buildSourceConfigurePayload(
      schema,
      { requestsPerMinute: 60 },
      { requestsPerMinute: "not-a-number" },
    );
    expect(badInt.error).not.toBeNull();

    // 4. Non-positive requestsPerMinute returns explicit positive-integer validation error.
    const zeroRpm = buildSourceConfigurePayload(
      schema,
      { requestsPerMinute: 60 },
      { requestsPerMinute: "0" },
    );
    expect(zeroRpm.error).toBe("Requests per minute must be a positive integer");
  });

  it("preserves explicit 0 on optional integer fields when base value is null", () => {
    const schema: SettingSpec[] = [
      { name: "clientId", label: "Client id", type: "integer", secret: false, required: false },
    ];
    const built = buildSourceConfigurePayload(schema, { clientId: null }, { clientId: "0" });
    expect(built.error).toBeNull();
    expect(built.values).toEqual({ clientId: 0 });
  });

  it("commits required non-secret defaults on initial Save for unconfigured gateways (IB / Futu OpenD)", () => {
    const ibSchema: SettingSpec[] = [
      { name: "port", label: "Gateway or TWS port", type: "integer", secret: false, required: true, default: 4001 },
      { name: "clientId", label: "Client id", type: "integer", secret: false, required: false, default: 17 },
    ];
    const built = buildSourceConfigurePayload(
      ibSchema,
      { port: 4001, clientId: 17 },
      {},
      { includeRequiredDefaults: true },
    );
    expect(built.error).toBeNull();
    expect(built.values).toEqual({ port: 4001 });
  });

  it("keeps sourceSettingsResetKey stable across 4s background polls with fresh object references so user drafts are never wiped", () => {
    const poll1 = makeLiveSourceRow({
      sourceId: "futu_openapi",
      name: "Futu OpenAPI",
      credentials: "required",
      values: { requestsPerMinute: 60 },
      configuredSecrets: ["appKey"],
    });
    const poll2 = makeLiveSourceRow({
      sourceId: "futu_openapi",
      name: "Futu OpenAPI",
      credentials: "required",
      values: { requestsPerMinute: 60 },
      configuredSecrets: ["appKey"],
    });
    expect(poll1.settings.values).not.toBe(poll2.settings.values);
    expect(poll1.settings.configuredSecrets).not.toBe(poll2.settings.configuredSecrets);
    expect(sourceSettingsResetKey(poll1)).toBe(sourceSettingsResetKey(poll2));

    // Actual state change (e.g. second secret saved or switching source) MUST change resetKey.
    const afterSave = makeLiveSourceRow({
      sourceId: "futu_openapi",
      name: "Futu OpenAPI",
      credentials: "required",
      values: { requestsPerMinute: 60 },
      configuredSecrets: ["appKey", "privateKey"],
    });
    const otherSource = makeLiveSourceRow({
      sourceId: "sec",
      name: "SEC EDGAR company facts",
      credentials: "none",
      values: { contactEmail: null },
      configuredSecrets: [],
    });
    expect(sourceSettingsResetKey(afterSave)).not.toBe(sourceSettingsResetKey(poll1));
    expect(sourceSettingsResetKey(otherSource)).not.toBe(sourceSettingsResetKey(poll1));
  });
});

describe("DataSourcesTab MT5 right pane & Gives formatting", () => {
  it("omits redundant source name prefix, joins timeframes with comma-space, and renders em-dash for reference kinds", () => {
    const mt5Rows = buildSourceGivesRows({
      source: { sourceId: "mt5", name: "MetaTrader 5" },
      coverage: [
        { scope: { markets: ["mt5:*"] }, kind: "listings", live: "none" },
        {
          scope: { markets: ["mt5:*"] },
          kind: "bars",
          periods: [
            { timeframe: "1m" },
            { timeframe: "5m" },
            { timeframe: "1h" },
            { timeframe: "1d" },
          ],
          live: "realtime",
        },
        {
          scope: { markets: ["mt5:*"] },
          kind: "quotes",
          periods: [{ timeframe: "1m" }],
          live: "realtime",
        },
      ],
    });
    expect(mt5Rows).toEqual([
      { left: "Symbol directory", right: "—" },
      { left: "Bars · 1m, 5m, 1h, 1d", right: "Realtime" },
      { left: "Quotes · 1m", right: "Realtime" },
    ]);

    const hkexRows = buildSourceGivesRows({
      source: { sourceId: "hkex", name: "HKEX list of securities" },
      coverage: [
        { scope: { markets: ["HK"] }, kind: "listings", live: "none" },
      ],
    });
    expect(hkexRows).toEqual([
      { left: "HK · Symbol directory", right: "—" },
    ]);

    const allMarketRows = buildSourceGivesRows({
      source: { sourceId: "custom", name: "Custom feed" },
      coverage: [
        { scope: {}, kind: "bars", periods: [{ timeframe: "1d" }], live: "none" },
      ],
    });
    expect(allMarketRows).toEqual([
      { left: "All markets · Bars · 1d", right: "Historical only" },
    ]);
  });

  it("parses MT5 timezone rules and disables Apply when clock is unchanged unless selection is required", () => {
    expect(parseMt5TimezoneRule("")).toEqual({ rule: "ny17", offset: 3 });
    expect(parseMt5TimezoneRule("eu")).toEqual({ rule: "eu", offset: 3 });
    expect(parseMt5TimezoneRule("fixed:0")).toEqual({ rule: "fixed", offset: 0 });
    expect(parseMt5TimezoneRule("fixed:-5")).toEqual({ rule: "fixed", offset: -5 });

    // Unset effectiveRule -> applying default ny17 is allowed
    expect(canApplyMt5Timezone("ny17", 3, "", false)).toBe(true);
    // Already set to ny17 -> unchanged should be disabled
    expect(canApplyMt5Timezone("ny17", 3, "ny17", false)).toBe(false);
    // Changed to eu -> enabled
    expect(canApplyMt5Timezone("eu", 3, "ny17", false)).toBe(true);
    // Fixed offset unchanged vs changed
    expect(canApplyMt5Timezone("fixed", 2, "fixed:2", false)).toBe(false);
    expect(canApplyMt5Timezone("fixed", 3, "fixed:2", false)).toBe(true);
    // When backend explicitly requires timezone confirmation -> enabled even if matching
    expect(canApplyMt5Timezone("ny17", 3, "ny17", true)).toBe(true);
  });

  it("formats MT5 terminal dropdown options cleanly and disambiguates duplicate names", () => {
    const single = [{ path: "C:\\Program Files\\MetaTrader 5\\terminal64.exe", folder: "MetaTrader 5" }];
    expect(mt5TerminalOptionLabel(single[0]!, single)).toBe("MetaTrader 5");

    const distinct = [
      { path: "C:\\MT5\\A\\terminal64.exe", server: "BrokerA-Live", account: "1001" },
      { path: "C:\\MT5\\B\\terminal64.exe", server: "BrokerB-Demo", account: "2002" },
    ];
    expect(mt5TerminalOptionLabel(distinct[0]!, distinct)).toBe("BrokerA-Live (1001)");
    expect(mt5TerminalOptionLabel(distinct[1]!, distinct)).toBe("BrokerB-Demo (2002)");

    const duplicates = [
      { path: "C:\\MT5\\A\\terminal64.exe", folder: "MetaTrader 5" },
      { path: "D:\\MT5\\B\\terminal64.exe", folder: "MetaTrader 5" },
    ];
    expect(mt5TerminalOptionLabel(duplicates[0]!, duplicates)).toBe("MetaTrader 5 — C:\\MT5\\A\\terminal64.exe");
    expect(mt5TerminalOptionLabel(duplicates[1]!, duplicates)).toBe("MetaTrader 5 — D:\\MT5\\B\\terminal64.exe");
  });
});

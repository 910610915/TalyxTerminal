import { t } from "../i18n";

/** Parse the same lookback lists in the property column and the two-axis dialog. */
export function readAxis(name: string, text: string): {values:(number|string)[]; error:string|null} {
  if (!text.trim()) return {values:[], error:null};
  const parts = text.split(/[,，、]/).map(item => item.trim());
  if (parts.includes("")) return {values:[], error:t("Enter a number between separators.")};
  const values = parts.map(part => Number.isNaN(Number(part)) ? part : Number(part));
  if (name === "lookback" && values.some(v => typeof v !== "number" || !Number.isInteger(v) || v < 20 || v > 2520)) {
    return {values:[], error:t("Lookback must be 20 to 2520 whole trading days.")};
  }
  if (values.length < 2 || new Set(values).size !== values.length) {
    return {values:[], error:t("Each sweep axis needs at least two distinct values.")};
  }
  if (values.some(v => typeof v !== typeof values[0] || typeof v === "number" && !Number.isFinite(v))) {
    return {values:[], error:t("Use consistent, finite sweep values.")};
  }
  return {values, error:null};
}

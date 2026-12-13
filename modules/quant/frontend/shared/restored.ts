import { t } from "../i18n";
import type { ObjectDetail } from "../objects";

export type RestoredObject = ObjectDetail & {restore?: {extraFiles?: string[]; nonTextFiles?: string[]; commonDifferences?: string[]}; commonCodeDiff?: string[]};

export function restoreNotice(restored: {restore?: {extraFiles?: string[]; nonTextFiles?: string[]; commonDifferences?: string[]}; commonCodeDiff?: string[]}): string {
  const extra = restored.restore?.extraFiles ?? [];
  const nonText = restored.restore?.nonTextFiles ?? [];
  const common = restored.commonCodeDiff ?? restored.restore?.commonDifferences ?? [];
  const groups: [string, string[]][] = [
    [t("New files kept"), extra],
    [t("Non-text files kept"), nonText],
    [t("Common files differ"), common],
  ];
  return groups.map(([label, names]) => names.length ? `${label}: ${names.join(", ")}` : "").filter(Boolean).join(" · ");
}

/* Reads frozen source files and frozen report/metadata for a passive snapshot version. */
import { t } from "../i18n";
import { useEffect, useState } from "react";
import { mdy } from "./format";
import type { LibraryApi } from "./api";

export interface CodeView {
  title: string;
  file: string;
  files: string[];
  lines: string[];
  frozen: string;
  from: string;
}

export function useCode(
  api: LibraryApi,
  itemId: string,
  versionId: string | undefined,
  requestedFile?: string,
): CodeView | null {
  const [view, setView] = useState<CodeView | null>(null);

  useEffect(() => {
    let live = true;
    setView(null);
    void (async () => {
      const detail = await api.item(itemId, versionId ? { versionId } : {});
      const version = detail.selectedVersion;
      if (!version) {
        return {
          title: detail.item.name,
          file: t("No version"),
          files: [],
          lines: [t("This item has no published versions.")],
          frozen: "",
          from: "",
        };
      }
      const [srcBundle, repBundle] = await Promise.all([
        api.source(version.versionId), api.report(version.versionId),
      ]);
      const entries: { file: string; text: string }[] = [...srcBundle.files];
      if (repBundle.report !== null) {
        entries.push({ file: "report.json", text: JSON.stringify(repBundle.report, null, 2) });
      }
      if (entries.length === 0) {
        entries.push({
          file: "metadata.json",
          text: JSON.stringify(
            {
              versionId: version.versionId,
              version: version.version,
              sourceKind: version.sourceKind,
              freezeId: version.freezeId,
              currency: version.currency,
              calendarId: version.calendarId,
              netOfCost: version.netOfCost,
              meta: version.meta,
            },
            null,
            2,
          ),
        });
      }

      const fileNames = entries.map(e => e.file);
      const picked = (requestedFile ? entries.find(e => e.file === requestedFile) : undefined) ?? entries[0];
      const title = `${detail.item.name} v${version.version}`;
      const frozen = t("Frozen with v{version}, read-only", { version: version.version });
      const from = mdy(version.createdAt);
      return {
        title,
        file: picked.file,
        files: fileNames,
        lines: picked.text.split("\n"),
        frozen,
        from,
      };
    })().then(
      value => {
        if (live) setView(value);
      },
      () => {
        if (live) {
          setView({
            title: t("Frozen code"),
            file: t("Unavailable"),
            files: [],
            lines: [t("The frozen code could not be read.")],
            frozen: "",
            from: "",
          });
        }
      },
    );
    return () => {
      live = false;
    };
  }, [api, itemId, versionId, requestedFile]);

  return view;
}

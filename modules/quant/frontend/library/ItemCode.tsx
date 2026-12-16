/* Frozen source / report viewer beside an open snapshot version (read-only). */
import { t } from "../i18n";
import { useEffect, useRef } from "react";
import { TxIcon, TxIconButton, TxSelect } from "@talyx/sdk";

export function CodePane({
  title,
  file,
  files,
  lines,
  errorLine,
  error,
  frozen,
  from,
  onSelectFile,
  onClose,
}: {
  title: string;
  file: string;
  files?: string[];
  lines: string[];
  errorLine?: number | null;
  error?: string | null;
  frozen: string;
  from: string;
  onSelectFile?: (name: string) => void;
  onClose?: () => void;
}) {
  const bad = useRef<HTMLDivElement>(null);
  useEffect(() => {
    bad.current?.scrollIntoView({ block: "center" });
  }, [errorLine, file]);

  return (
    <div className="lb-code">
      <div className="lb-code-tabs">
        <span>
          <TxIcon name="code" />
          {title}
        </span>
        {onClose && <TxIconButton size="sm" icon="close" label={t("Close code")} onClick={onClose} />}
      </div>
      <div className="lb-code-file">
        {files && files.length > 1 && onSelectFile ? (
          <TxSelect aria-label={t("Frozen file")} value={file} onChange={e => onSelectFile(e.target.value)}>
            {files.map(name => (
              <option key={name} value={name}>
                {name}
              </option>
            ))}
          </TxSelect>
        ) : (
          <span>{file}</span>
        )}
      </div>
      <div className="lb-code-body" role="region" aria-label={t("Frozen code")}>
        {lines.map((line, index) => (
          <div
            key={index}
            className="lb-code-line"
            data-bad={index + 1 === errorLine ? "" : undefined}
            ref={index + 1 === errorLine ? bad : undefined}
          >
            <span className="lb-code-n">{index + 1}</span>
            <span className="lb-code-t">{line || " "}</span>
            {index + 1 === errorLine && error && <div className="lb-code-peek">{error}</div>}
          </div>
        ))}
      </div>
      <div className="lb-code-foot">
        <span>{frozen}</span>
        <span>{from}</span>
      </div>
    </div>
  );
}

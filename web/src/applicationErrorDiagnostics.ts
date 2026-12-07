export type FrontendErrorSource =
  | "bootstrap"
  | "panel"
  | "react"
  | "unhandled-rejection"
  | "window-error";

export interface FrontendErrorRecord {
  readonly id: number;
  readonly timestamp: number;
  readonly source: FrontendErrorSource;
  readonly message: string;
  readonly details: Readonly<Record<string, unknown>>;
}

export interface FrontendDiagnosticsHandle {
  read(): readonly FrontendErrorRecord[];
  clear(): void;
}

export type FrontendErrorReporter = (
  source: FrontendErrorSource,
  error: unknown,
  details?: Readonly<Record<string, unknown>>,
) => void;

const MAX_DIAGNOSTIC_RECORDS = 200;
const records: FrontendErrorRecord[] = [];
let nextRecordId = 1;

function formatErrorMessage(error: unknown): string {
  if (error instanceof Error) {
    return error.message || error.name;
  }
  if (typeof error === "string") {
    return error;
  }
  try {
    return JSON.stringify(error);
  } catch {
    return String(error);
  }
}

export function readFrontendErrors(): readonly FrontendErrorRecord[] {
  return records.slice();
}

export function clearFrontendErrors(): void {
  records.length = 0;
}

export const reportFrontendError: FrontendErrorReporter = (
  source,
  error,
  details,
) => {
  const entry: FrontendErrorRecord = {
    id: nextRecordId++,
    timestamp: Date.now(),
    source,
    message: formatErrorMessage(error),
    details: details ? { ...details } : {},
  };
  records.push(entry);
  if (records.length > MAX_DIAGNOSTIC_RECORDS) {
    records.splice(0, records.length - MAX_DIAGNOSTIC_RECORDS);
  }
  console.error(`[TALYX] Frontend ${source}`, error, details ?? {});
};

declare global {
  interface Window {
    __talyxDiagnostics?: FrontendDiagnosticsHandle;
  }
}

export function installWindowErrorDiagnostics(
  target: Window = window,
  report: FrontendErrorReporter = reportFrontendError,
): void {
  target.__talyxDiagnostics = {
    read: readFrontendErrors,
    clear: clearFrontendErrors,
  };
  target.addEventListener("error", (event) => {
    report("window-error", event.error ?? event.message);
  });
  target.addEventListener("unhandledrejection", (event) => {
    report("unhandled-rejection", event.reason);
  });
}

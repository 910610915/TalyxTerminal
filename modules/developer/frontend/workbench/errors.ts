export const message = (error: unknown) => error instanceof Error ? error.message : String(error);

/** Concise one-line summary for multi-line Python tracebacks or build output. */
export function failureLine(text: string): string {
  const lines = text.split(/\r?\n/).map(line => line.trimEnd()).filter(Boolean);
  return [...lines].reverse().find(line => /^[A-Za-z_][\w.]*(Error|Exception|Exit|Interrupt)\b/.test(line)) ?? lines[0] ?? text;
}

/* Pure HTML tag stripper & entity decoder so news/events/filings never render raw HTML markup or entities. */

const NAMED_ENTITIES: Record<string, string> = {
  amp: "&",
  lt: "<",
  gt: ">",
  quot: "\"",
  apos: "'",
  nbsp: " ",
  ndash: "–",
  mdash: "—",
  hellip: "…",
  lsquo: "‘",
  rsquo: "’",
  ldquo: "“",
  rdquo: "”",
  bull: "•",
  middot: "·",
  copy: "©",
  reg: "®",
  trade: "™",
  euro: "€",
  pound: "£",
  yen: "¥",
};

function decodeEntitiesOnce(text: string): string {
  return text.replace(/&(#x[0-9a-fA-F]+|#\d+|[a-zA-Z]+);/g, (full, body: string) => {
    if (body.startsWith("#x") || body.startsWith("#X")) {
      const cp = Number.parseInt(body.slice(2), 16);
      return Number.isFinite(cp) && cp > 0 && cp <= 0x10ffff ? String.fromCodePoint(cp) : full;
    }
    if (body.startsWith("#")) {
      const cp = Number.parseInt(body.slice(1), 10);
      return Number.isFinite(cp) && cp > 0 && cp <= 0x10ffff ? String.fromCodePoint(cp) : full;
    }
    const named = NAMED_ENTITIES[body.toLowerCase()];
    return named !== undefined ? named : full;
  });
}

/** Convert potentially HTML-bearing news/event titles or summaries into clean plain text. */
export function sanitizePlainText(raw: string | null | undefined, preserveNewlines = false): string {
  if (!raw) return "";
  let s = String(raw);
  // Decode double-encoded entities before tag stripping (e.g. &lt;p&gt;).
  s = decodeEntitiesOnce(s);
  if (preserveNewlines) {
    s = s.replace(/<\s*br\s*\/?\s*>/gi, "\n");
    s = s.replace(/<\/\s*(?:p|div|li|tr|h[1-6]|blockquote)\s*>/gi, "\n");
  } else {
    s = s.replace(/<\s*br\s*\/?\s*>/gi, " ");
    s = s.replace(/<\/\s*(?:p|div|li|tr|h[1-6]|blockquote)\s*>/gi, " ");
  }
  s = s.replace(/<\s*(?:script|style)[^>]*>[\s\S]*?<\s*\/\s*(?:script|style)\s*>/gi, "");
  s = s.replace(/<[^>]+>/g, "");
  s = decodeEntitiesOnce(s);
  if (preserveNewlines) {
    return s
      .replace(/\r\n?/g, "\n")
      .replace(/[ \t\f\v]+/g, " ")
      .replace(/ *\n */g, "\n")
      .replace(/\n{3,}/g, "\n\n")
      .trim();
  }
  return s.replace(/\s+/g, " ").trim();
}

/** Allow only http:// or https:// external URLs (blocks javascript:, data:, file:, vbscript:, etc.). */
export function safeExternalUrl(raw: string | null | undefined): string | null {
  if (!raw) return null;
  const trimmed = String(raw).trim();
  if (!trimmed) return null;
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
    return parsed.href;
  } catch {
    return null;
  }
}

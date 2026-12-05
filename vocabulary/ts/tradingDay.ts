/**
 * General trading-day conversion from UTC instants using an IANA timezone and day-start cutoff.
 * Mirrors vocabulary/trading_day.py.
 */

const TIME_RE = /^([01]\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?$/;

function parseDayStartSeconds(dayStart?: string | null): number {
  if (!dayStart) return 0;
  const match = TIME_RE.exec(dayStart.trim());
  if (!match) throw new Error(`Invalid dayStart ${dayStart}; expected HH:MM or HH:MM:SS`);
  return Number(match[1]) * 3600 + Number(match[2]) * 60 + Number(match[3] ?? "0");
}

function toDate(instant: Date | number | bigint | string, unit: "s" | "ms" | "ns"): Date {
  if (instant instanceof Date) return instant;
  if (typeof instant === "string") {
    const trimmed = instant.trim();
    if (/^-?\d+$/.test(trimmed)) return toDate(BigInt(trimmed), unit);
    const parsed = new Date(trimmed);
    if (Number.isNaN(parsed.getTime())) throw new Error(`Invalid timestamp: ${instant}`);
    return parsed;
  }
  if (typeof instant === "bigint") {
    if (unit === "ns") return new Date(Number(instant / 1_000_000n));
    if (unit === "s") return new Date(Number(instant * 1_000n));
    return new Date(Number(instant));
  }
  if (unit === "ns") return new Date(Math.floor(instant / 1_000_000));
  if (unit === "s") return new Date(instant * 1_000);
  return new Date(instant);
}

function nextCalendarDay(year: number, month: number, day: number): string {
  const next = new Date(Date.UTC(year, month - 1, day + 1));
  return next.toISOString().slice(0, 10);
}

/**
 * Map a UTC instant to its trading date ("YYYY-MM-DD") under (timezone, dayStart).
 * When dayStart is non-zero (e.g. "17:00" in "America/New_York"), any instant with local
 * wall-clock time >= dayStart belongs to the next calendar date.
 */
export function tradingDay(
  instant: Date | number | bigint | string,
  timezone = "UTC",
  dayStart?: string | null,
  unit: "s" | "ms" | "ns" = "ms",
): string {
  const cutoff = parseDayStartSeconds(dayStart);
  const date = toDate(instant, unit);
  const formatter = new Intl.DateTimeFormat("en-US", {
    timeZone: timezone || "UTC",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hourCycle: "h23",
  });
  const parts = Object.fromEntries(formatter.formatToParts(date).map(part => [part.type, part.value]));
  const year = Number(parts.year);
  const month = Number(parts.month);
  const day = Number(parts.day);
  const seconds = Number(parts.hour) * 3600 + Number(parts.minute) * 60 + Number(parts.second);
  if (cutoff > 0 && seconds >= cutoff) {
    return nextCalendarDay(year, month, day);
  }
  return `${String(year).padStart(4, "0")}-${String(month).padStart(2, "0")}-${String(day).padStart(2, "0")}`;
}

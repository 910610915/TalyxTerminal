import type { Platform } from "@talyx/sdk";
import { t } from "./i18n";

/** Resolve a channel ID or case-insensitive display name against the loaded channel list/map. */
export function findSignalChannel(
  raw: unknown,
  channels: Record<string, Platform.SignalChannel> | readonly Platform.SignalChannel[],
): Platform.SignalChannel | null {
  const ref = typeof raw === "string" ? raw.trim() : "";
  if (!ref) return null;
  if (!Array.isArray(channels)) {
    const record = channels as Record<string, Platform.SignalChannel>;
    const direct = record[ref];
    if (direct) return direct;
  } else {
    const direct = channels.find(ch => ch.channelId === ref);
    if (direct) return direct;
  }
  const list = Array.isArray(channels) ? channels : Object.values(channels);
  const lowered = ref.toLowerCase();
  const matches = list
    .filter(ch => ch.name.trim().toLowerCase() === lowered)
    .sort((a, b) => (a.enabled === b.enabled ? a.channelId.localeCompare(b.channelId) : a.enabled ? -1 : 1));
  return matches[0] ?? null;
}

/** Dropdown option label including degraded state suffixes (`Disabled`, `Error`, `Reconnecting`). */
export function signalChannelOptionLabel(
  channel: Pick<Platform.SignalChannel, "name" | "enabled" | "state">,
): string {
  if (!channel.enabled || channel.state === "disabled") {
    return `${channel.name} (${t("Disabled")})`;
  }
  if (channel.state === "error") {
    return `${channel.name} (${t("Error")})`;
  }
  if (channel.state === "reconnecting") {
    return `${channel.name} (${t("Reconnecting")})`;
  }
  return channel.name;
}

/** Fallback dropdown label for a channel reference that is missing from the loaded channel list. */
export function missingSignalChannelLabel(raw: string, loaded: boolean): string {
  if (!loaded) return t("Loading…");
  if (raw.startsWith("sig_")) return t("Deleted channel");
  return `${raw} (${t("Not found")})`;
}

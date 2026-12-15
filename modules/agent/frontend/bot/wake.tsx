import { t } from "../i18n";
import { TxIcon } from "@talyx/sdk";
import type { Wake } from "./model";

/* What woke a run, in words and as an icon: on the line above the run in the
   stream (after Grok Bot's centred lines) and in Runs. A module event shows
   the name the module declares for it, then the routine. */

const ICON: Record<Wake["kind"], Parameters<typeof TxIcon>[0]["name"]> = {
  you: "user", mention: "message", schedule: "clock", event: "bolt", catchup: "history", resumed: "restore",
};

function eventLabel(wake: Extract<Wake, { kind: "event" }>): string {
  if (wake.channelName?.trim()) return wake.channelName.trim();
  const raw = wake.event.trim();
  if (!raw || raw === "signals.events" || raw === "platform.signals.events") {
    return t("External signal");
  }
  if (/^[a-z0-9_]+(?:\.[a-z0-9_]+)*$/i.test(raw) && /[._]/.test(raw)) {
    const stripped = raw.startsWith("platform.") ? raw.slice("platform.".length) : raw;
    const words = stripped.replace(/[._]+/g, " ").trim();
    return words ? words[0].toUpperCase() + words.slice(1) : raw;
  }
  return raw;
}

export function wakeText(wake: Wake): string {
  switch (wake.kind) {
    case "you":
      if (wake.routine) return wake.test ? t("Test run: {routine}", { routine: wake.routine }) : wake.routine;
      return t("You");
    case "mention": return t("Mentioned by {name}", { name: wake.name });
    case "schedule": return wake.routine;
    case "event": {
      const base = `${eventLabel(wake)} · ${wake.routine}`;
      return wake.count && wake.count > 1 ? `${base} (${wake.count})` : base;
    }
    case "catchup": return t("Catch-up: {routine}, due {due}", { routine: wake.routine, due: wake.due });
    case "resumed": return t("Resumed: stopped at {time}", { time: wake.stopped });
  }
}

export function WakeIcon({ wake }: { wake: Wake }) {
  return <TxIcon name={wake.kind === "you" && wake.test ? "play" : ICON[wake.kind]} />;
}

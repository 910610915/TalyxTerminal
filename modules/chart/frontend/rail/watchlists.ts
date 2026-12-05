/* Watchlists: the workspace's lists (Market keeps them; market.watchlists stream brings every change) and Market's
   quotes for the rows shown. */
import { useEffect, useState } from "react";
import type { Json, ModuleContext } from "@talyx/sdk";
import type { Instrument } from "@talyx/vocab";
import { createClient, type ContractTypes } from "../../../market/public/ts/types";
import { t } from "../i18n";
import { message, store } from "../store";
import type { Section, Watchlist } from "../wire";

type QuotesItem = ContractTypes["stream:quotes"]["item"]["items"][number];
export type QuoteRow = Pick<QuotesItem, "quote" | "problem">;

/** Watchlists larger than this stay in Market; Chart's rail and alert picker only show lists up to 200 symbols. */
export const MAX_CHART_WATCHLIST_MEMBERS = 200;

export function watchlistMemberCount(list: Watchlist): number {
  let total = 0;
  for (const section of list.sections ?? []) total += section.members?.length ?? 0;
  return total;
}

export function isChartWatchlistEligible(list: Watchlist): boolean {
  return watchlistMemberCount(list) <= MAX_CHART_WATCHLIST_MEMBERS;
}

/** Localize Market's seeded default watchlist name so Chinese UI never displays mixed "Watchlist". */
export function watchlistDisplayName(name: string): string {
  return name.trim() === "Watchlist" ? t("Watchlist") : name;
}

/** Format a watchlist picker label for alerts without producing mixed "自选：Watchlist" on the default list. */
export function watchlistAlertLabel(name: string): string {
  if (name.trim() === "Watchlist") return t("Default watchlist");
  return t("Watchlist: {name}", { name });
}

export async function createWatchlist(ctx: ModuleContext, name: string): Promise<string | null> {
  const client = createClient(ctx);
  const res = await client.write_watchlist({ operation: { op: "create", name, sections: [{ name: "" }] } });
  return res.watchlist?.id ?? null;
}

export async function deleteWatchlist(ctx: ModuleContext, watchlistId: string): Promise<void> {
  const client = createClient(ctx);
  await client.write_watchlist({ operation: { op: "delete", watchlistId } });
}

/** One change to a list at its current revision (a list changed elsewhere first is refused and the refusal shown). */
export async function editWatchlist(ctx: ModuleContext, watchlistId: string, change: (list: Watchlist) => { name?: string; sections?: Section[] } | null): Promise<void> {
  const list = store.getState().watchlists[watchlistId], patch = change(list);
  if (!patch) return;
  const client = createClient(ctx);
  await client.write_watchlist({
    operation: {
      op: "update",
      watchlistId,
      revision: list.revision,
      ...(patch.name !== undefined ? { name: patch.name } : {}),
      ...(patch.sections !== undefined ? {
        sections: patch.sections.map(sec => ({
          id: sec.id,
          name: sec.name,
          members: sec.members.map(m => ({ instrument: m.instrument as unknown as NonNullable<NonNullable<ContractTypes["instruments.get"]["input"]["records"]>[number]> })),
        })),
      } : {}),
    },
  });
}

/** A new symbol goes at the end of the list's first section (a list without sections gets one). */
export function addToWatchlist(ctx: ModuleContext, watchlistId: string, instrument: Instrument): Promise<void> {
  return editWatchlist(ctx, watchlistId, list => {
    if (list.sections.some(section => section.members.some(member => member.instrument.instrumentId === instrument.instrumentId))) return null;
    const [first, ...rest] = list.sections.length ? list.sections : [{ id: "main", name: "", members: [] }];
    return { sections: [{ ...first, members: [...first.members, { instrument }] }, ...rest] };
  });
}

export function removeFromWatchlist(ctx: ModuleContext, watchlistId: string, instrumentId: string): Promise<void> {
  return editWatchlist(ctx, watchlistId, list => ({
    sections: list.sections.map(section => ({ ...section, members: section.members.filter(member => member.instrument.instrumentId !== instrumentId) })),
  }));
}

/** Market's quotes for these instruments; the set is subscribed again when it changes (Market keeps the upstreams). */
export function useQuotes(ctx: ModuleContext, instruments: Instrument[]): { quotes: Record<string, QuoteRow>; error: string | null } {
  const [quotes, setQuotes] = useState<Record<string, QuoteRow>>({});
  const [error, setError] = useState<string | null>(null);
  const key = instruments.map(item => item.instrumentId).join(",");
  useEffect(() => {
    if (!instruments.length) return;
    setError(null);
    const params = { instruments } as ContractTypes["stream:quotes"]["params"];
    const subscription = ctx.streams.subscribe("market.quotes", params as unknown as Json, value => {
      const item = value as unknown as ContractTypes["stream:quotes"]["item"];
      setQuotes(current => ({ ...current, ...Object.fromEntries(item.items.map(row => [row.instrumentId, { quote: row.quote, problem: row.problem }])) }));
    }, { onEnd: failed => { if (failed) setError(failed.message); } });
    const opened = subscription.then(value => value, failed => { setError(message(failed)); return null; });
    return () => { void opened.then(value => value?.close()); };
  // The instruments are keyed by id: the same set is the same subscription.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ctx, key]);
  return { quotes, error };
}

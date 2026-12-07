/* Watchlists: the workspace's lists (Market keeps them; market.watchlists stream brings every change) and Market's
   quotes for the rows shown, plus lightweight pending-section & feedback coordination with SymbolSearch. */
import { useEffect, useState } from "react";
import type { Json, ModuleContext, Subscription } from "@talyx/sdk";
import type { Instrument } from "@talyx/vocab";
import { createClient, type ContractTypes } from "../../../market/public/ts/types";
import { onPageVisible } from "../api";
import { t } from "../i18n";
import { message, store } from "../store";
import type { Section, Watchlist } from "../wire";
import { normalizeWatchlistSections, planAddToWatchlist } from "./watchlistHelpers";

type QuotesItem = ContractTypes["stream:quotes"]["item"]["items"][number];
export type QuoteRow = Pick<QuotesItem, "quote" | "problem">;

/** Watchlists larger than this stay in Market; Chart's rail and alert picker only show lists up to 200 symbols. */
export const MAX_CHART_WATCHLIST_MEMBERS = 200;

export type AddWatchlistResult =
  | { status: "added"; sectionId: string; sectionName: string }
  | { status: "duplicate"; existingSectionId: string; existingSectionName: string; message: string }
  | { status: "limit_reached"; limit: number; message: string };

export interface WatchlistFeedback {
  watchlistId: string;
  message: string | null;
  expandedSectionId?: string;
}

const pendingSectionTargets = new Map<string, { watchlistId: string; sectionId: string | null }>();
const feedbackListeners = new Set<(feedback: WatchlistFeedback) => void>();

/** Record the target section before opening SymbolSearch in watchlist mode, isolated per Chart panel. */
export function setPendingWatchlistSection(panelId: string, watchlistId: string, sectionId: string | null): void {
  pendingSectionTargets.set(panelId, { watchlistId, sectionId });
}

/** Read the currently staged target section for `(panelId, watchlistId)` without clearing it. */
export function peekPendingWatchlistSection(panelId: string, watchlistId: string): string | null {
  const target = pendingSectionTargets.get(panelId);
  return target?.watchlistId === watchlistId ? target.sectionId : null;
}

/** Read and clear the staged target section for `panelId` when SymbolSearch picks a symbol or closes (or clear all when omitted). */
export function consumePendingWatchlistSection(panelId?: string, watchlistId?: string): string | null {
  if (panelId === undefined) {
    pendingSectionTargets.clear();
    return null;
  }
  const target = pendingSectionTargets.get(panelId);
  if (!target) return null;
  if (watchlistId !== undefined && target.watchlistId !== watchlistId) return null;
  pendingSectionTargets.delete(panelId);
  return target.sectionId;
}

/** Deliver duplicate / limit / error / auto-expand feedback from SymbolSearch back to WatchlistPanel. */
export function notifyWatchlistFeedback(feedback: WatchlistFeedback): void {
  for (const listener of feedbackListeners) listener(feedback);
}

export function subscribeWatchlistFeedback(listener: (feedback: WatchlistFeedback) => void): () => void {
  feedbackListeners.add(listener);
  return () => { feedbackListeners.delete(listener); };
}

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
  const list = store.getState().watchlists[watchlistId];
  if (!list) throw new Error(t("The watchlist was deleted"));
  const patch = change(list);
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

/** Add a symbol to the target section (falling back to the first section), reporting duplicates and enforcing the
    200-symbol Chart rail cap before writing so adding a 201st symbol never makes the watchlist silently disappear. */
export async function addToWatchlist(
  ctx: ModuleContext,
  watchlistId: string,
  instrument: Instrument,
  sectionId?: string | null,
): Promise<AddWatchlistResult> {
  let outcome: AddWatchlistResult | null = null;
  await editWatchlist(ctx, watchlistId, latest => {
    const plan = planAddToWatchlist(latest, instrument, sectionId, MAX_CHART_WATCHLIST_MEMBERS);
    if (plan.status === "duplicate") {
      outcome = {
        status: "duplicate",
        existingSectionId: plan.existingSection.id,
        existingSectionName: plan.existingSection.name,
        message: plan.message,
      };
      return null;
    }
    if (plan.status === "limit_reached") {
      outcome = {
        status: "limit_reached",
        limit: plan.limit,
        message: plan.message,
      };
      return null;
    }
    outcome = { status: "added", sectionId: plan.sectionId, sectionName: plan.sectionName };
    return { sections: plan.sections };
  });
  return outcome!;
}

export function removeFromWatchlist(ctx: ModuleContext, watchlistId: string, instrumentId: string): Promise<void> {
  return editWatchlist(ctx, watchlistId, list => ({
    sections: normalizeWatchlistSections(
      list.sections.map(section => ({ ...section, members: section.members.filter(member => member.instrument.instrumentId !== instrumentId) })),
    ),
  }));
}

export const QUOTES_RECONNECT_BASE_MS = 1_000;
export const QUOTES_RECONNECT_MAX_MS = 10_000;

/** Exponential backoff for market.quotes reconnects: 1s -> 2s -> 4s -> 8s -> 10s cap. */
export function quotesReconnectDelay(attempt: number): number {
  const step = Math.max(0, Math.floor(attempt));
  return Math.min(QUOTES_RECONNECT_BASE_MS * 2 ** step, QUOTES_RECONNECT_MAX_MS);
}

/** Subscribe to `market.quotes` with exponential-backoff reconnect on stream end/failure and immediate wake on page visibility. */
export function subscribeQuotesWithReconnect(
  ctx: ModuleContext,
  instruments: Instrument[],
  handlers: {
    onItems: (items: QuotesItem[]) => void;
    onError: (error: string | null) => void;
  },
): () => void {
  let disposed = false;
  let attempt = 0;
  let generation = 0;
  let disconnected = false;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let currentSub: Subscription | null = null;

  const clearTimer = () => {
    if (timer !== null) {
      clearTimeout(timer);
      timer = null;
    }
  };

  const closeCurrent = () => {
    const sub = currentSub;
    currentSub = null;
    if (sub) void sub.close();
  };

  const scheduleReconnect = () => {
    if (disposed || timer !== null) return;
    disconnected = true;
    const delay = quotesReconnectDelay(attempt++);
    timer = setTimeout(() => {
      timer = null;
      connect();
    }, delay);
  };

  const connect = () => {
    if (disposed) return;
    clearTimer();
    closeCurrent();
    disconnected = false;
    const gen = ++generation;
    let ended = false;
    const params = { instruments } as ContractTypes["stream:quotes"]["params"];
    let opening: Promise<Subscription>;
    try {
      opening = ctx.streams.subscribe(
        "market.quotes",
        params as unknown as Json,
        value => {
          if (disposed || ended || gen !== generation) return;
          attempt = 0;
          handlers.onError(null);
          const item = value as unknown as ContractTypes["stream:quotes"]["item"];
          if (item.items?.length) handlers.onItems(item.items);
        },
        {
          onEnd: failed => {
            if (disposed || ended || gen !== generation) return;
            ended = true;
            currentSub = null;
            if (failed) handlers.onError(failed.message);
            scheduleReconnect();
          },
        },
      );
    } catch (failed) {
      if (disposed || gen !== generation) return;
      handlers.onError(message(failed));
      scheduleReconnect();
      return;
    }
    void opening.then(
      sub => {
        if (disposed || ended || gen !== generation) {
          void sub.close();
          return;
        }
        attempt = 0;
        currentSub = sub;
        handlers.onError(null);
      },
      failed => {
        if (disposed || ended || gen !== generation) return;
        ended = true;
        handlers.onError(message(failed));
        scheduleReconnect();
      },
    );
  };

  const stopVisibility = onPageVisible(() => {
    if (disposed) return;
    if (disconnected || timer !== null) {
      attempt = 0;
      connect();
    }
  });

  connect();

  return () => {
    disposed = true;
    generation += 1;
    clearTimer();
    stopVisibility();
    closeCurrent();
  };
}

/** Market's quotes for these instruments; re-subscribes when the set changes and auto-reconnects on drops. */
export function useQuotes(ctx: ModuleContext, instruments: Instrument[]): { quotes: Record<string, QuoteRow>; error: string | null } {
  const [quotes, setQuotes] = useState<Record<string, QuoteRow>>({});
  const [error, setError] = useState<string | null>(null);
  const key = instruments.map(item => item.instrumentId).join(",");
  useEffect(() => {
    if (!instruments.length) {
      setError(null);
      return;
    }
    setError(null);
    return subscribeQuotesWithReconnect(ctx, instruments, {
      onItems: items => {
        setQuotes(current => ({
          ...current,
          ...Object.fromEntries(items.map(row => [row.instrumentId, { quote: row.quote, problem: row.problem }])),
        }));
      },
      onError: setError,
    });
  // The instruments are keyed by id: the same set is the same subscription.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ctx, key]);
  return { quotes, error };
}

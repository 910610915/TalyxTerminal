import { useCallback, useEffect, useRef, useState } from "react";
import type { ModuleContext } from "@talyx/sdk";
import type { ModelChoice } from "../chat/model";
import { chatModelChoices } from "../chat/live";
import type { AgentClient } from "../data/client";
import { subscribeAndLoad } from "../data/useAgent";
import { botRequest, type Listing, type LiveThread } from "./api";
import type { Bot, Group } from "./model";
import type { BotView } from "./BotSidebar";

interface UseBotSyncOptions {
  ctx: ModuleContext;
  client: AgentClient;
  current: string | null;
  initialLine?: string;
  fail(reason: unknown): void;
  onView(view: BotView): void;
}

export function useBotSync({ ctx, client, current, initialLine, fail, onView }: UseBotSyncOptions) {
  const [bots, setBots] = useState<Bot[]>([]);
  const [groups, setGroups] = useState<Group[]>([]);
  const [sections, setSections] = useState<string[]>([]);
  const [models, setModels] = useState<ModelChoice[]>([]);
  /** What the composer can attach: the summary of the view the user is looking at, if any. */
  const [viewSummary, setViewSummary] = useState<string | null>(null);
  const [raw, setRaw] = useState<LiveThread | null>(null);
  const initial = useRef(true);
  const version = useRef(0);

  const refresh = useCallback(async () => {
    const request = ++version.current;
    const [listing, line] = await Promise.all([
      botRequest<Listing>(ctx, "list"),
      current ? botRequest<LiveThread>(ctx, "read", { id: current }) : null,
    ]);
    if (request !== version.current) return;
    setBots(listing.bots);
    setGroups(listing.groups);
    setSections(listing.sections);
    setRaw(line);
    if (initial.current) {
      initial.current = false;
      const all = [...listing.bots, ...listing.groups];
      const first = all.find((e) => e.id === initialLine) ?? all.find((e) => !e.hidden);
      if (first) onView({ kind: "chat", id: first.id });
      else if (listing.bots.length || listing.groups.length) onView({ kind: "chat", id: "" });
    }
  }, [ctx, current, initialLine, onView]);

  useEffect(() => {
    void client
      .conversation<{ view: string | null }>("composer")
      .then(value => setViewSummary(value.view))
      .catch(fail);
  }, [client, fail]);

  useEffect(() => {
    const loadModels = async () => {
      const data = await client.readSettings();
      setModels(chatModelChoices(data));
      await refresh();
    };
    return subscribeAndLoad(
      () => ctx.events.subscribe("agent.settings_changed", () => void loadModels().catch(fail), { onReopen: () => void loadModels().catch(fail) }),
      loadModels,
      fail,
    );
  }, [client, ctx, fail, refresh]);

  useEffect(() => {
    if (initialLine) onView({ kind: "chat", id: initialLine });
  }, [initialLine, onView]);

  useEffect(() => {
    let active = true,
      timer: number | undefined,
      reconnectTimer: number | undefined,
      attempt = 0,
      socket: WebSocket | null = null;
    const load = () => {
      if (!active) return;
      window.clearTimeout(timer);
      timer = window.setTimeout(() => {
        void refresh().catch(fail);
      }, 40);
    };
    const connect = () => {
      if (!active) return;
      socket = ctx.routes.websocket("bot-events");
      socket.addEventListener("open", () => {
        attempt = 0;
        load();
      });
      socket.addEventListener("message", load);
      const scheduleReconnect = () => {
        if (!active) return;
        const delay = Math.min(15000, 500 * 2 ** attempt);
        attempt += 1;
        window.clearTimeout(reconnectTimer);
        reconnectTimer = window.setTimeout(connect, delay);
      };
      socket.addEventListener("close", scheduleReconnect);
      socket.addEventListener("error", () => socket?.close());
    };
    connect();
    void refresh().catch(fail);
    return () => {
      active = false;
      version.current++;
      window.clearTimeout(timer);
      window.clearTimeout(reconnectTimer);
      socket?.close();
    };
  }, [ctx, refresh, fail]);

  useEffect(() => {
    const update = () =>
      void botRequest(ctx, "presence", {
        id: ctx.visible.get() && document.visibilityState === "visible" ? current : null,
        panelId: ctx.panelRef?.panelId,
      }).catch(fail);
    const unwatch = ctx.visible.watch(update);
    update();
    document.addEventListener("visibilitychange", update);
    return () => {
      unwatch();
      document.removeEventListener("visibilitychange", update);
      void botRequest(ctx, "presence", { id: null, panelId: ctx.panelRef?.panelId }).catch(fail);
    };
  }, [ctx, current, fail]);

  return { bots, setBots, groups, sections, models, viewSummary, raw, refresh };
}

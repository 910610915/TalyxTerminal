import { requestPanelBack, usePanelBack } from "@talyx/sdk";
import { t } from "../i18n";
import { useCallback, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { TxButton, TxIconButton, TxDialog, useTxToast, type ModuleContext } from "@talyx/sdk";
import type { ItemActions } from "../chat/Items";
import { AgentClient } from "../data/client";
import type { AgentMemory } from "../data/types";
import { chatFromSnapshot } from "../chat/live";
import { NewBot, NewGroup, type Draft } from "./Create";
import { Rail, type RailPage } from "./Rail";
import type { Bot, Entry, ExperienceFiles, Group, Thread } from "./model";
import { botRequest, RailContext, readData, type BotLibrary } from "./api";
import { BotExperienceView } from "./BotExperienceView";
import { BotSidebar, entryFacts, type BotView } from "./BotSidebar";
import { BotHeader, BotThread } from "./BotThread";
import { useBotSync } from "./useBotSync";

/* The Bot panel, copied from Grok Bot: bots and groups in a sidebar (pinned
   ones as tiles on top, the rest under the user's own sections, hidden ones
   folded at the bottom), the chosen chat in the middle with the bot's
   messages as bubbles, its routines and settings in a rail on the right.
   TALYX adds: each run marked with what woke it, run history and spend in the
   rail, Pause in the head. */

const NEW_DRAFT: Draft = { name: "", look: { shape: "circle", tint: "blue" } };

export function BotPanel({ ctx, mode, initialLine }: { ctx: ModuleContext; mode?: ReactNode; initialLine?: string }) {
  const toast = useTxToast();
  const [library, setLibrary] = useState<BotLibrary>({ skills: [], knowledge: [], channels: [] });
  const [view, setView] = useState<BotView>({ kind: "new-bot" });
  const [client] = useState(() => new AgentClient(ctx));
  const [rail, setRail] = useState<{ open: boolean; page: RailPage }>({ open: false, page: { kind: "overview" } });
  const [search, setSearch] = useState("");
  const [showHidden, setShowHidden] = useState(false);
  const [draft, setDraft] = useState<Draft>(NEW_DRAFT);
  const [deleting, setDeleting] = useState<Entry | null>(null);
  const [reply, setReply] = useState<{ bot: string; text: string } | null>(null);
  const [prefill, setPrefill] = useState<{ text: string; n: number } | undefined>(undefined);
  const [expView, setExpView] = useState<{ botId: string; file: "lessons" | "ledger" } | null>(null);
  const [expData, setExpData] = useState<ExperienceFiles | null>(null);
  const [expEditing, setExpEditing] = useState(false);
  const root = useRef<HTMLDivElement>(null);

  const current = view.kind === "chat" ? view.id : null;
  const fail = useCallback(
    (reason: unknown) =>
      toast({
        title: t("Bot request failed"),
        detail: reason instanceof Error ? reason.message : String(reason),
        tone: "failed",
      }),
    [toast],
  );
  const { bots, setBots, groups, sections, models, viewSummary, raw, refresh } = useBotSync({
    ctx, client, current, initialLine, fail, onView: setView,
  });

  const byId = new Map(bots.map(bot => [bot.id, bot]));
  const bot = current ? byId.get(current) ?? null : null;
  const group = current ? groups.find(item => item.id === current) ?? null : null;
  const thread: Thread | null =
    raw && raw.id === current
      ? {
          ...raw,
          blocks: raw.blocks.map((block) => ({
            ...block,
            items: block.snapshot ? chatFromSnapshot(block.snapshot, models).items : block.items,
          })),
        }
      : null;

  const pending = useRef<Promise<unknown>>(Promise.resolve());
  const command = useCallback(
    <T,>(op: string, value: Record<string, unknown> = {}) => {
      const work = pending.current.then(() => botRequest<T>(ctx, op, value));
      pending.current = work.catch(fail);
      return work;
    },
    [ctx, fail],
  );
  const loadLibrary = useCallback(() => {
    void botRequest<BotLibrary>(ctx, "library").then(setLibrary).catch(fail);
  }, [ctx, fail]);
  // Live-refresh signalChannels whenever external signal channels are created, updated, renamed, or deleted.
  useEffect(() => {
    let active = true;
    let timer: number | undefined;
    const schedule = () => {
      if (!active) return;
      window.clearTimeout(timer);
      timer = window.setTimeout(() => {
        if (active) loadLibrary();
      }, 60);
    };
    const sub = ctx.streams.subscribe("platform.signals.changes", {}, schedule);
    void sub.catch(() => undefined);
    return () => {
      active = false;
      window.clearTimeout(timer);
      void sub.then(handle => handle.close()).catch(() => undefined);
    };
  }, [ctx, loadLibrary]);
  const mutate = (op: string, value: Record<string, unknown>) => {
    void command(op, value)
      .then(refresh)
      .catch(() => undefined);
  };
  const wide = () => (root.current?.clientWidth ?? 0) > 1000;

  useLayoutEffect(() => setRail(value => ({ ...value, open: wide() })), []);
  // Narrowing past the rail's room closes it: it never covers the chat on its own
  useEffect(() => {
    let was = wide();
    const observer = new ResizeObserver(() => { const now = wide(); if (was && !now) setRail(value => ({ ...value, open: false })); was = now; });
    observer.observe(root.current!);
    return () => observer.disconnect();
  }, []);

  const changeBot = (id: string, change: Partial<Bot>) => {
    const previous = byId.get(id);
    if (!previous) return;
    if (change.routines) {
      const removed = previous.routines.find((r) => !change.routines!.some((n) => n.id === r.id));
      if (removed) mutate("delete_routine", { id: removed.id });
      else {
        const changed = change.routines.find(
          (r) => r.active !== previous.routines.find((n) => n.id === r.id)?.active,
        );
        if (changed) mutate("toggle_routine", { id: changed.id, active: changed.active });
      }
      return;
    }
    const { state, spend, ...fields } = change;
    setBots((existing) => existing.map((b) => (b.id === id ? { ...b, ...change } : b)));
    mutate("patch", {
      id,
      changes: { ...fields, ...(state && { paused: state === "paused" }), ...(spend && { limit: spend.limit }) },
    });
  };
  const changeGroup = (id: string, changes: Partial<Group>) => {
    mutate("patch", { id, changes });
  };
  const setEntry = (entry: Entry, change: Partial<Bot & Group>) =>
    entry.kind === "bot" ? changeBot(entry.bot.id, change) : changeGroup(entry.group.id, change);

  const [visited, setVisited] = useState<BotView[]>([]);
  const choose = (next: BotView, remember = true) => {
    if (remember && (next.kind !== view.kind || (next.kind === "chat" && next.id !== current))) {
      setVisited(stack => [...stack.slice(-39), view]);
    }
    setView(next); setReply(null); setPrefill(undefined); setExpView(null); setExpEditing(false);
    setRail({ open: next.kind === "chat" && wide(), page: { kind: "overview" } });
  };
  const loadExperience = useCallback(async (botId: string) => {
    const data = await botRequest<ExperienceFiles>(ctx, "experience_read", { id: botId });
    setExpData(data);
    return data;
  }, [ctx]);
  const openExperience = (botId: string, file: "lessons" | "ledger") => {
    setExpEditing(false);
    setExpView({ botId, file });
    void loadExperience(botId).catch(fail);
  };
  const saveExperience = (botId: string, file: "lessons" | "ledger", content: string) => {
    void command<ExperienceFiles>("experience_save_file", { id: botId, file, content })
      .then(saved => {
        setExpData(saved);
        setExpEditing(false);
        setBots(prev => prev.map(item => item.id === botId ? {
          ...item,
          experience: {
            mode: saved.mode,
            folder: saved.folder,
            displayPath: saved.displayPath,
            lessonsCount: saved.lessonsCount,
            standingCount: saved.standingCount,
            ledgerCount: saved.ledgerCount,
            backupsCount: saved.backups.length,
            lastConsolidatedAt: saved.lastConsolidatedAt,
          },
        } : item));
        return refresh();
      })
      .catch(() => undefined);
  };
  const rollbackExperience = async (botId: string, backupId?: string) => {
    try {
      await command("experience_rollback", { id: botId, ...(backupId ? { backupId } : {}) });
      await refresh();
      if (expView?.botId === botId) await loadExperience(botId);
    } catch {
      // command already displays toast
    }
  };
  const actions: ItemActions = {
    openExperience,
    open: (ref) => {
      if (ref.target) void ctx.platform.panels.openTarget(ref.target).catch(fail);
      else if (ref.panel) void client.openPanel(ref.panel).catch(fail);
      else if (ref.path) {
        const block = raw?.blocks.find(b => b.snapshot?.cards.some(c => c.type === "answer" && c.attachments.includes(ref.id)));
        if (block?.snapshot) void client.conversation("open_file", { conversationId: block.snapshot.conversation.id, path: ref.path }).catch(fail);
      } else if (ref.url) window.open(ref.url, "_blank", "noopener,noreferrer");
      else void client.openReference(ref.id).catch(fail);
    },
    pane: () => setRail({ open: true, page: { kind: "overview" } }),
    copy: (text) => { void navigator.clipboard.writeText(text).catch(fail); },
    retry: (cardId) => {
      const block = raw?.blocks.find((b) => b.snapshot?.cards.some((c) => c.id === cardId));
      if (block?.snapshot) mutate("retry", { id: block.id, cardId });
    },
    fork: () => undefined,
    failure: () => ctx.platform.settings.open("agent.models"),
    decide: (id, decision, reason) => {
      const card = raw?.blocks.flatMap((b) => b.snapshot?.cards ?? []).find((c) => c.id === id && c.type === "approval");
      if (card?.type === "approval")
        void client.decide(id, card.version, decision === "always" ? "allow_conversation" : decision, reason).then(refresh).catch(fail);
    },
    undo: (id, undone) => {
      const block = raw?.blocks.find((b) => b.snapshot?.cards.some((c) => c.id === id));
      if (!block?.snapshot) return;
      // A "Remembered" line undoes that one memory, as in a chat; an "Always loaded" line undoes standing; the changes card undoes the whole run.
      if (block.snapshot.cards.some((c) => c.id === id && c.type === "memory_saved"))
        void client.conversation("memory_decision", { conversationId: block.snapshot.conversation.id, cardId: id, direction: undone ? "undo" : "redo" }).then(refresh).catch(fail);
      else if (block.snapshot.cards.some((c) => c.id === id && c.type === "experience_promoted"))
        void client.conversation("experience_decision", { conversationId: block.snapshot.conversation.id, cardId: id, direction: undone ? "undo" : "redo" }).then(refresh).catch(fail);
      else mutate("revert_run", { id: block.id, direction: undone ? "undo" : "redo" });
    },
  };
  /** A bot's own memories, every page of them, from Agent's memory service. */
  const memories = async (id: string) => {
    const all: AgentMemory[] = [];
    for (let offset: number | null = 0; offset !== null; ) {
      const page = await client.memoryList({ botId: id, status: "active", offset });
      all.push(...page.items);
      offset = page.nextOffset;
    }
    return all;
  };
  /** Rejects when the message did not go: the box puts the text back, and the toast says why. */
  const send = (text: string, includeView = false, paths: string[] = [], uploads: File[] = []) => {
    if (!current) return Promise.resolve();
    const args = { id: current, text, reply, includeView: !!viewSummary && includeView };
    const work = (async () => {
      const attachments: Record<string, string[]> = {};
      if (paths.length || uploads.length) {
        const recipients = await botRequest<Record<string, string>>(ctx, "recipients", args);
        for (const [member, conversationId] of Object.entries(recipients)) {
          const ids = paths.length ? await client.conversation<string[]>("attach_paths", { conversationId, paths }) : [];
          for (const file of uploads) ids.push((await client.upload(conversationId, file)).id);
          attachments[member] = ids;
        }
      }
      const { skipped } = await botRequest<{ skipped: { botId: string; name: string; reason: string }[] }>(ctx, "send", { ...args, attachments });
      setReply(null);
      // Sent to the others: the message is posted, so nothing is put back to send again.
      for (const item of skipped) toast({ title: t("{name} didn't get this message", { name: item.name }), detail: item.reason, tone: "info" });
      void refresh().catch(fail);
    })();
    work.catch(fail);
    return work;
  };
  const stopRun = () => {
    if (current) mutate("stop", { id: current });
  };
  const create = (made: Draft) => {
    void command<{ id: string }>("create", { ...made })
      .then(async (result) => {
        if (made.rrule)
          await command("save_routine", {
            botId: result.id, name: made.name, instruction: made.duty, when: made.when, zone: made.zone, rrule: made.rrule,
          });
        choose({ kind: "chat", id: result.id });
        setDraft(NEW_DRAFT);
      })
      .catch(() => undefined);
  };

  const entries: Entry[] = [
    ...bots.map(item => ({ kind: "bot" as const, bot: item })),
    ...groups.map(item => ({ kind: "group" as const, group: item })),
  ];
  const allHidden = !search && entries.length > 0 && entries.every(entry => entryFacts(entry).hidden);
  const head = bot ?? group;
  const running = thread?.running ?? false;

  const back = () => {
    if (expEditing || root.current?.querySelector("[data-unsent]")) {
      toast({title: t("Finish editing or clear the draft before going back."), tone: "info"});
      return true;
    }
    if (expView) setExpView(null);
    else if (rail.open && rail.page.kind !== "overview") {
      const page = rail.page;
      setRail({open: true, page: page.kind === "allowed" ? {kind: "settings", bot: page.bot} : {kind: "overview"}});
    } else {
      const index = visited.map(item => item.kind === "chat"
        ? item.id !== current && (byId.has(item.id) || groups.some(g => g.id === item.id))
        : item.kind !== view.kind).lastIndexOf(true);
      if (index < 0) return false;
      choose(visited[index], false);
      setVisited(visited.slice(0, index));
    }
    return true;
  };
  usePanelBack(ctx, back, "section");
  const navigation = <><TxIconButton size="sm" icon="arrow-left" label={t("Back")}
    onClick={() => requestPanelBack(ctx)} />{mode}</>;
  return <div ref={root} className="bot-panel">
    <BotSidebar
      mode={navigation} bots={bots} groups={groups} entries={entries} byId={byId} sections={sections}
      view={view} current={current} draft={draft} search={search} showHidden={showHidden}
      onSearch={setSearch} onShowHidden={setShowHidden} onChoose={choose}
      onOpenSettings={id => { choose({ kind: "chat", id }); setRail({ open: true, page: { kind: "settings", bot: id } }); }}
      onChangeBot={changeBot} onSetEntry={setEntry} onMutate={mutate} onDelete={setDeleting}
    />
    <div className="bot-main">
      {view.kind === "new-bot" && <NewBot draft={draft} onDraft={setDraft} onCreate={create} mode={navigation} />}
      {view.kind === "new-group" && <NewGroup bots={bots.filter(item => !item.hidden)} mode={navigation} onCreate={members => {
        void command<{ id: string }>("create_group", { members }).then(({ id }) => choose({ kind: "chat", id })).catch(() => undefined);
      }} />}
      {view.kind === "chat" && allHidden && <div className="bot-all-hidden">
        <p className="bot-all-hidden-title">{t("All your bots are hidden")}</p>
        <TxButton onClick={() => setShowHidden(true)}>{t("Show hidden bots")}</TxButton>
      </div>}
      {view.kind === "chat" && !allHidden && head && thread && <>
        <BotHeader mode={navigation} bot={bot} group={group} head={head} byId={byId} rail={rail} onRail={setRail} onChangeBot={changeBot} onStopRun={stopRun} />
        <div className="bot-body">
          <div className="bot-center">
            {expView && bot && expView.botId === bot.id
              ? <BotExperienceView
                bot={bot} file={expView.file} data={expData}
                canRollback={expView.file === "lessons" && !!expData?.backups.length}
                editing={expEditing} onEditingChange={setExpEditing}
                onBack={back}
                onRollback={() => void rollbackExperience(bot.id)}
                onOpenFolder={() => void command("experience_open_folder", { id: bot.id, file: expView.file }).catch(() => undefined)}
                onSave={content => saveExperience(bot.id, expView.file, content)}
              />
              : <BotThread
                current={current} bot={bot} group={group} head={head} byId={byId} thread={thread} running={running}
                lastStartedAt={raw?.blocks.at(-1)?.snapshot?.turns[0]?.startedAt}
                models={models} viewSummary={viewSummary} reply={reply} prefill={prefill} actions={actions}
                findFiles={client.findFiles} onReply={setReply} onSend={send} onStop={stopRun}
                onManageModels={() => ctx.platform.settings.open("agent.models")}
              />}
          </div>
          {rail.open && <RailContext.Provider value={{
            models, library, loadLibrary,
            routine: (op, args) => command(op, args).then(refresh),
            manageModels: () => ctx.platform.settings.open("agent.models"),
            manageSignalChannels: () => ctx.platform.settings.open("external_signals"),
            undo: (id, direction) => mutate("revert_run", { id, direction }),
            upload: (id, file) => { void readData(file).then(data => command("upload", { id, name: file.name, data: data.split(",")[1] })).then(loadLibrary).catch(fail); },
            memories: id => memories(id).catch(reason => { fail(reason); return null; }),
            editMemory: (note, body, remove = false) => client.memoryEdit(note.id, note.revision, body, remove).then(() => undefined, reason => { fail(reason); }),
            openExperience,
          }}><Rail page={rail.page} bot={bot} group={group} bots={byId} onPage={page => setRail({ open: true, page })}
            onBot={changeBot} onGroup={changeGroup} onPrefill={text => setPrefill(value => ({ text, n: (value?.n ?? 0) + 1 }))} /></RailContext.Provider>}
        </div>
      </>}
    </div>
    {/* Grok Bot's delete: says what goes, offers Hide instead */}
    <TxDialog open={deleting !== null} onOpenChange={open => { if (!open) setDeleting(null); }} title={deleting ? t("Delete {facts}?", { facts: entryFacts(deleting).name }) : ""}
      footer={deleting && <>
        <TxButton onClick={() => setDeleting(null)}>{t("Cancel")}</TxButton>
        <TxButton onClick={() => { setEntry(deleting, { hidden: true }); setDeleting(null); }}>{t("Hide instead")}</TxButton>
        <TxButton variant="primary" onClick={() => {
          const id = entryFacts(deleting).id;
          void command("delete", { id }).then(() => { if (current === id) choose({ kind: "new-bot" }); return refresh(); }).catch(() => undefined);
          setDeleting(null);
        }}>{t("Delete")}</TxButton></>}>
      <p className="bot-dialog-text">{deleting?.kind === "bot"
        ? t("Its chat, settings, memory, routines and run history are erased, and it leaves its groups. This can't be undone. Hiding keeps all of it out of the sidebar instead.")
        : t("The group's chat is erased. Its bots stay. This can't be undone.")}</p>
    </TxDialog>
  </div>;
}

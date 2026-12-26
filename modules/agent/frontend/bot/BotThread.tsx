import { t } from "../i18n";
import { useLayoutEffect, useRef, type ReactNode } from "react";
import { TxButton, TxIcon, TxIconButton, TxMenu, type TxMenuItem } from "@talyx/sdk";
import { Composer, type Mention } from "../chat/Composer";
import { AnswerReference, ItemView, Working, type ItemActions } from "../chat/Items";
import { Markdown, inline } from "../cards/markdown";
import type { ModelChoice } from "../chat/model";
import type { AgentClient } from "../data/client";
import { Avatar, GroupAvatar } from "./Avatar";
import type { RailPage } from "./Rail";
import { displayTime } from "./model";
import type { Block, Bot, Group, Thread } from "./model";
import { WakeIcon, wakeText } from "./wake";

interface BotHeaderProps {
  mode?: ReactNode;
  bot: Bot | null;
  group: Group | null;
  head: Bot | Group;
  byId: Map<string, Bot>;
  rail: { open: boolean; page: RailPage };
  onRail(next: { open: boolean; page: RailPage }): void;
  onChangeBot(id: string, change: Partial<Bot>): void;
  onStopRun(): void;
}

export function BotHeader({ mode, bot, group, head, byId, rail, onRail, onChangeBot, onStopRun }: BotHeaderProps) {
  const looks = (members: string[]) => members.flatMap(id => { const item = byId.get(id); return item ? [item.look] : []; });
  const groupRunning = Boolean(group && group.members.some(id => byId.get(id)?.state === "running"));
  const overflowItems: TxMenuItem[] = [
    ...(bot ? [
      bot.state === "paused"
        ? { id: "resume", label: t("Resume"), icon: "play" as const, onSelect: () => onChangeBot(bot.id, { state: "idle" }) }
        : { id: "pause", label: t("Pause"), icon: "pause" as const, onSelect: () => onChangeBot(bot.id, { state: "paused" }) },
      { id: "settings", label: t("Bot settings"), icon: "settings" as const, onSelect: () => onRail({ open: true, page: { kind: "settings", bot: bot.id } }) },
    ] : []),
    ...(groupRunning ? [{ id: "stop-all", label: t("Stop all"), icon: "stop" as const, onSelect: onStopRun }] : []),
    { id: "details", label: rail.open ? t("Hide details") : t("Show details"), icon: "columns" as const, separated: Boolean(bot || groupRunning), onSelect: () => onRail({ open: !rail.open, page: { kind: "overview" } }) },
  ];

  return <>
    <div className="bot-head">
      {mode && <span className="bot-head-mode">{mode}</span>}
      {/* The name opens details: a bot's Settings, a group's members */}
      {bot
        ? <TxButton variant="tool" size="sm" className="bot-title" title={t("Settings")} onClick={() => onRail({ open: true, page: { kind: "settings", bot: bot.id } })}>
          <Avatar look={bot.look} size="xs" /><span className="bot-title-name">{head.name}</span>
        </TxButton>
        : <TxButton variant="tool" size="sm" className="bot-title" title={t("Members")} onClick={() => onRail({ open: true, page: { kind: "overview" } })}>
          <GroupAvatar looks={looks(group!.members)} size="sm" /><span className="bot-title-name">{head.name}</span>
        </TxButton>}
      {bot?.state === "paused" && <span className="bot-head-state">{t("Paused")}</span>}
      {bot?.state === "unavailable" && <span className="bot-head-state" data-tone="unavailable" title={bot.unavailableReason ?? undefined}>{t("Unavailable")}</span>}
      <span className="bot-spacer" />
      {/* Stop lives in the message box, as in Grok Bot and Codex; the head keeps Pause, which also holds the routines */}
      <div className="bot-head-actions">
        {bot && (bot.state === "paused"
          ? <TxButton size="sm" variant="quiet" onClick={() => onChangeBot(bot.id, { state: "idle" })}><TxIcon name="play" />{t("Resume")}</TxButton>
          : <TxButton size="sm" variant="quiet" onClick={() => onChangeBot(bot.id, { state: "paused" })}><TxIcon name="pause" />{t("Pause")}</TxButton>)}
        {groupRunning && <TxButton size="sm" variant="quiet" onClick={onStopRun}>{t("Stop all")}</TxButton>}
        {bot && <TxIconButton size="sm" icon="settings" label={t("Bot settings")} tone={rail.open && rail.page.kind === "settings" ? "active" : "default"}
          onClick={() => onRail({ open: true, page: { kind: "settings", bot: bot.id } })} />}
        <TxIconButton size="sm" icon="columns" label={rail.open ? t("Hide details") : t("Show details")} tone={rail.open ? "active" : "default"}
          onClick={() => onRail({ open: !rail.open, page: { kind: "overview" } })} />
      </div>
      <span className="bot-head-overflow">
        <TxMenu label={t("Bot actions")} align="end" items={overflowItems} trigger={<TxIconButton size="sm" icon="more" label={t("Bot actions")} />} />
      </span>
    </div>
    {bot?.state === "unavailable" && <div className="bot-unavailable-banner" role="status">
      <TxIcon name="alert" />
      <span>{bot.unavailableReason || t("The model assigned to this bot is unavailable.")}</span>
      <TxButton size="sm" variant="quiet" onClick={() => onRail({ open: true, page: { kind: "settings", bot: bot.id } })}>{t("Open settings")}</TxButton>
    </div>}
  </>;
}

interface BotThreadProps {
  current: string | null;
  bot: Bot | null;
  group: Group | null;
  head: Bot | Group;
  byId: Map<string, Bot>;
  thread: Thread;
  running: boolean;
  lastStartedAt?: number | null;
  models: ModelChoice[];
  viewSummary: string | null;
  reply: { bot: string; text: string } | null;
  prefill?: { text: string; n: number };
  actions: ItemActions;
  findFiles: AgentClient["findFiles"];
  onReply(reply: { bot: string; text: string } | null): void;
  onSend(text: string, includeView?: boolean, paths?: string[], uploads?: File[]): Promise<void>;
  onStop(): void;
  onManageModels(): void;
}

export function BotThread({
  current, bot, group, head, byId, thread, running, lastStartedAt, models, viewSummary,
  reply, prefill, actions, findFiles, onReply, onSend, onStop, onManageModels,
}: BotThreadProps) {
  const stream = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    stream.current?.scrollTo({ top: stream.current.scrollHeight });
  }, [current, thread.blocks.length]);

  const looks = (members: string[]) => members.flatMap(id => { const item = byId.get(id); return item ? [item.look] : []; });
  const memberMentions: Mention[] = group ? [
    ...group.members.flatMap(id => {
      const member = byId.get(id);
      return member ? [{ id: member.id, name: member.name, detail: member.intro, lead: <Avatar look={member.look} size="xs" /> }] : [];
    }),
    { id: "everyone", name: "everyone", detail: t("Every bot in this group"), lead: <GroupAvatar looks={looks(group.members)} size="sm" /> },
  ] : [];

  return <>
    <div className="bot-stream" ref={stream}>
      <div className="bot-column">
        {thread.blocks.length === 0 && <p className="bot-empty">{group ? t("Say something to the group, or @ a bot") : t("No messages yet")}</p>}
        {thread.blocks.map((block, index) => <BlockView key={block.id} block={block} previous={thread.blocks[index - 1]} bots={byId} self={bot?.id} inGroup={group !== null} actions={actions}
          onReply={(speaker, text) => onReply({ bot: speaker, text })} />)}
        {running && <Working since={Math.max(0, Math.floor(Date.now() / 1000 - (lastStartedAt ?? Date.now() / 1000)))} />}
      </div>
    </div>
    <div className="bot-column bot-foot">
      <Composer key={current} bare placeholder={t("Message {name}", { name: head.name })} mentions={group ? memberMentions : undefined} prefill={prefill}
        extra={reply && <span className="chat-strip-item bot-replying"><TxIcon name="message" />{t("Replying to")} {byId.get(reply.bot)?.name}
          <span className="bot-replying-text">{reply.text}</span>
          <TxIconButton size="sm" icon="close" label={t("Don't reply")} onClick={() => onReply(null)} /></span>}
        choices={{ model: bot?.model ?? models[0]?.id ?? "", thinking: bot?.thinking ?? "", subagents: false, permission: bot?.permission ?? "auto", plan: false }}
        models={models} commands={[]} findFiles={findFiles} view={viewSummary} running={running} queued={[]} allowedCount={0}
        onChoices={() => undefined} onSend={onSend} onQueue={onSend} onQueued={() => undefined} onStop={onStop}
        onManageModels={onManageModels} />
    </div>
  </>;
}

function BlockView({ block, previous, bots, self, inGroup, actions, onReply }: {
  block: Block; previous?: Block; bots: Map<string, Bot>; self?: string; inGroup: boolean; actions: ItemActions; onReply(bot: string, text: string): void;
}) {
  const speaker = block.bot ? (bots.get(block.bot) ?? null) : null;
  const sameDay = previous && new Date(previous.at).toDateString() === new Date(block.at).toDateString();
  const showTime = !previous || !sameDay || block.wake && block.wake.kind !== "you";
  const mention = (id: string, key: string) => {
    const target = bots.get(id);
    return target
      ? <span key={key} className="bot-mention"><Avatar look={target.look} size="xs" />{target.name}</span>
      : <span key={key}>{id}</span>;
  };
  const own = block.items.filter(item => item.kind !== "user");
  return <>
    {showTime && <div className="bot-mark">
      <span>{displayTime(block.at)}</span>
      {block.wake && block.wake.kind !== "you" && <><span>·</span><WakeIcon wake={block.wake} /><span>{wakeText(block.wake)}</span></>}
    </div>}
    {block.items.filter(item => item.kind === "user").map(item => item.kind === "user" && <div key={item.id} className="chat-user">
      {block.reply && <div className="bot-quote"><TxIcon name="message" /><span className="bot-quote-name">{bots.get(block.reply.bot)?.name}</span><span className="bot-quote-text">{block.reply.text}</span></div>}
      {item.view && <div className="chat-user-context"><span className="chat-chip"><TxIcon name="chart" /><span>{item.view}</span></span></div>}
      <div className="chat-bubble">{inline(item.text, { reference: mention, link: (label, url, key) => <a key={key} className="chat-link" href={url} target="_blank" rel="noreferrer">{label}</a> })}</div>
    </div>)}
    {own.length > 0 && <div className="bot-said" data-group={inGroup || undefined}>
      {inGroup && speaker && <Avatar look={speaker.look} size="sm" className="bot-said-avatar" />}
      <div className="bot-said-items">
        {inGroup && (speaker || block.bot?.startsWith("former:")) && <span className="bot-said-name">{speaker?.name ?? block.bot?.slice(7)}</span>}
        {own.map(item => item.kind === "answer"
          ? <div key={item.id} className="bot-bubble-wrap">
            <Bubble>
              <Markdown text={item.text} renderers={{
                reference: (id, key) => bots.has(id) ? mention(id, key) : item.refs[id] ? <AnswerReference key={key} reference={item.refs[id]} open={actions.open} /> : id,
                link: (label, url, key) => <a key={key} className="chat-link" href={url} target="_blank" rel="noreferrer">{label}</a>,
              }} />
              {item.sources && <ol className="chat-sources">{item.sources.map(source => <li key={source.n}><a className="chat-link" href={"url" in source && typeof source.url === "string" ? source.url : undefined} target="_blank" rel="noreferrer">{source.title}</a> <span className="chat-meta">{source.site} · {source.published}</span></li>)}</ol>}
            </Bubble>
            {/* Grok Bot's Reply on a message: what you send next quotes it */}
            <span className="bot-bubble-actions">
              <TxIconButton size="sm" icon="message" label={t("Reply")} onClick={() => onReply(block.bot ?? self ?? "", plain(item.text))} />
              <TxIconButton size="sm" icon="copy" label={t("Copy")} onClick={() => actions.copy(item.text)} />
            </span>
          </div>
          : <div key={item.id} className="bot-item" data-kind={item.kind}><ItemView item={item} actions={actions} owner="bot" /></div>)}
      </div>
    </div>}
  </>;
}

/** A message's first line without its marks, for the reply quote. */
function plain(text: string): string {
  return text.replace(/\[\[ref:[^\]]+\]\]/g, "").replace(/（）|\(\)/g, "").replace(/[*#|`>-]/g, "").split("\n").find(line => line.trim())?.trim().slice(0, 90) ?? "";
}

/** A bot's message, as Grok Bot draws it: a bubble on the left. */
function Bubble({ children }: { children: ReactNode }) {
  return <div className="bot-bubble chat-answer">{children}</div>;
}

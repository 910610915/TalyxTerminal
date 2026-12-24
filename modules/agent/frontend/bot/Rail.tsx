import { t } from "../i18n";
import { useEffect, useRef, useState, type ReactNode } from "react";
import {
  TxButton, TxDialog, TxIcon, TxIconButton, TxInput, TxPopover, TxProgress, TxRow, TxSearch, TxSegmented, TxSelect, TxSettingsGroup, TxSwitch, TxTextarea, TxTooltip,
} from "@talyx/sdk";
import { approvalAction, changeKindLabel, changeLabel } from "../chat/live";
import { ModelButton, PermissionButton } from "../chat/Composer";

import { DragEdge, useDragWidth } from "../chat/resize";
import type { AgentMemory } from "../data/types";
import { useRailActions } from "./api";
import { Avatar } from "./Avatar";
import { BotPicker, LookPicker } from "./Create";
import { WakeIcon, wakeText } from "./wake";
import { displayTime } from "./model";
import type { Bot, Effect, EventSourceChoice, ExperienceMode, Group, Outcome, Routine, Run, SignalChannelChoice } from "./model";

function schemaHasProperty(schema: Record<string, unknown> | undefined, prop: string): boolean {
  if (!schema) return false;
  const direct = schema.properties as Record<string, unknown> | undefined;
  if (direct && prop in direct) return true;
  const ref = typeof schema.$ref === "string" ? schema.$ref : null;
  const defs = schema.$defs as Record<string, Record<string, unknown>> | undefined;
  if (ref && ref.startsWith("#/$defs/") && defs) {
    const target = defs[ref.slice("#/$defs/".length)];
    const refProps = target?.properties as Record<string, unknown> | undefined;
    if (refProps && prop in refProps) return true;
  }
  return false;
}

function usesSignalChannel(sourceId: string, sourceMeta?: EventSourceChoice, params?: Record<string, unknown>): boolean {
  return sourceId === "platform.signals.events"
    || Boolean(params && "channelId" in params)
    || schemaHasProperty(sourceMeta?.params, "channelId");
}

function formatEventWhen(sourceId: string, sourceMeta: EventSourceChoice | undefined, channelId: string, channels: SignalChannelChoice[]): string {
  const base = sourceMeta?.label || (sourceId === "platform.signals.events" ? t("External signal") : sourceId);
  if (!usesSignalChannel(sourceId, sourceMeta)) return base;
  if (!channelId) return `${base} · ${t("All enabled channels")}`;
  const found = channels.find(ch => ch.channelId === channelId);
  return found ? `${base} · ${found.name}` : base;
}

export function signalChannelOptionLabel(ch: SignalChannelChoice): string {
  if (!ch.enabled) return t("{name} (disabled)", { name: ch.name });
  if (ch.state === "error") return t("{name} (error)", { name: ch.name });
  if (ch.state === "reconnecting") return t("{name} (reconnecting)", { name: ch.name });
  return ch.name;
}

/** Filter a bot's runs for a single routine: match by stable routineId first, falling back to routine name only for legacy wakes lacking routineId. */
export function routineRuns(runs: Run[], routine: Pick<Routine, "id" | "name">): Run[] {
  return runs.filter(run => {
    const wake = run.wake;
    if ("routineId" in wake && wake.routineId) return wake.routineId === routine.id;
    return "routine" in wake && wake.routine === routine.name;
  });
}

/** Resolve live channel display name for signal-triggered routines so renames reflect immediately everywhere. */
export function displayRoutineWhen(
  routine: Routine,
  sources: EventSourceChoice[],
  signalChannels: SignalChannelChoice[],
): string[] {
  if (routine.kind !== "event") return routine.when;
  const sourceId = routine.source ?? "";
  const sourceMeta = sources.find(item => item.id === sourceId);
  if (!usesSignalChannel(sourceId, sourceMeta, routine.params)) return routine.when;
  const cid = typeof routine.params?.channelId === "string" ? routine.params.channelId : "";
  if (!cid) return routine.when;
  const live = signalChannels.find(ch => ch.channelId === cid);
  const liveName = live?.name
    || routine.channelName
    || (routine.sourceLabel && routine.sourceLabel !== t("External signal") && routine.sourceLabel !== "External signal"
      ? routine.sourceLabel
      : "");
  if (!liveName) return routine.when;
  const base = sourceMeta?.label || t("External signal");
  const suffix = routine.when[0]?.includes(t("Trigger unavailable")) ? ` · ${t("Trigger unavailable")}` : "";
  return [`${base} · ${liveName}${suffix}`];
}

/* The rail beside a bot's chat, copied from Grok Bot's: a stack of quiet
   sections (Routines with "+") and pages with a back arrow (Settings, a
   Routine). Settings opens from the bot's name in the head or its "…" menu
   in the sidebar; there is no gear here, which would read as TALYX's own
   settings. TALYX adds Runs and This month to the first page, and skills,
   knowledge, memory, always allowed and the spending limit to Settings.
   Its left edge drags to make it wider, and the width is kept. */

export type RailPage =
  | { kind: "overview" }
  | { kind: "settings"; bot: string }
  | { kind: "routine"; bot: string; routine: string }
  | { kind: "allowed"; bot: string }
  | { kind: "runs"; bot: string };

const outcomeInfo = (outcome: Outcome): { icon: Parameters<typeof TxIcon>[0]["name"]; label: string } => ({
  done: { icon: "check" as const, label: t("Done") }, quiet: { icon: "minus" as const, label: t("Nothing to report") }, running: { icon: "loader" as const, label: t("Running") },
  waiting: { icon: "circle" as const, label: t("Waiting for you") }, failed: { icon: "x-circle" as const, label: t("Failed") }, stopped: { icon: "stop" as const, label: t("Stopped") },
  skipped: { icon: "pause" as const, label: t("Skipped: paused") },
}[outcome]);

const money = (value: number, currency: string) =>
  `${value > 0 && value < 0.01 ? value.toFixed(4) : value.toFixed(2)} ${currency}`;
const byCurrency = (spend: { amounts: Record<string, string>; unpriced: boolean }) => {
  const values = Object.entries(spend.amounts).map(([currency, value]) => money(Number(value), currency));
  if (spend.unpriced) values.push(t("Unpriced usage"));
  return values.join(", ");
};

export function Rail({ page, bot, group, bots, onPage, onBot, onGroup, onPrefill }: {
  page: RailPage; bot: Bot | null; group: Group | null; bots: Map<string, Bot>;
  onPage: (page: RailPage) => void; onBot: (id: string, change: Partial<Bot>) => void;
  onGroup: (id: string, change: Partial<Group>) => void;
  /** Grok Bot makes and edits routines by talking: "+" and Edit put a sentence in the message box. */
  onPrefill: (text: string) => void;
}) {
  const subject = page.kind === "overview" ? bot : (bots.get(page.bot) ?? null);
  const back = page.kind === "overview" ? null
    : page.kind === "settings" ? { kind: "overview" as const }
    : { kind: "settings" as const, bot: page.bot };
  const title = { overview: "", settings: t("Settings"), routine: t("Routine"), allowed: t("Always allowed"), runs: t("Runs") }[page.kind];
  const drag = useDragWidth("bot-rail", 260, 560);
  const routineItem = page.kind === "routine" && subject ? subject.routines.find(item => item.id === page.routine) ?? null : null;
  return <aside className="bot-rail" aria-label={t("Details")} style={drag.style("--bot-rail-width")}>
    <DragEdge side="left" label={t("Resize the details")} drag={drag} />
    {back && <div className="bot-rail-head">
      <TxIconButton size="sm" icon="arrow-left" label={t("Back")} onClick={() => onPage(page.kind === "runs" || page.kind === "routine" || (page.kind === "settings" && group) ? { kind: "overview" } : back)} />
      <span className="bot-rail-title">{title}</span>
      <span className="bot-rail-gap" />
    </div>}
    <div className="bot-rail-body">
      {page.kind === "overview" && bot && <Overview bot={bot} onPage={onPage} onBot={change => onBot(bot.id, change)} onPrefill={onPrefill} />}
      {page.kind === "overview" && group && <Members group={group} bots={bots} onPage={onPage} onGroup={change => onGroup(group.id, change)} />}
      {page.kind === "settings" && subject && <Settings bot={subject} onPage={onPage} onBot={change => onBot(subject.id, change)} />}

      {page.kind === "routine" && subject && routineItem && <RoutinePage bot={subject} routine={routineItem}
        onBot={change => onBot(subject.id, change)} onPrefill={onPrefill} onDeleted={() => onPage({ kind: "overview" })} />}
      {page.kind === "allowed" && subject && <Allowed bot={subject} onBot={change => onBot(subject.id, change)} />}
      {page.kind === "runs" && subject && <RunList bot={subject} all />}
    </div>
  </aside>;
}

function Section({ title, action, children }: { title: string; action?: ReactNode; children: ReactNode }) {
  return <section className="bot-rail-section">
    <div className="bot-rail-section-head"><span className="bot-section-title">{title}</span>{action}</div>
    {children}
  </section>;
}

function Overview({ bot, onPage, onBot, onPrefill }: { bot: Bot; onPage: (page: RailPage) => void; onBot: (change: Partial<Bot>) => void; onPrefill: (text: string) => void }) {
  const [creating, setCreating] = useState(false);
  const { library } = useRailActions();
  const sources = library.eventSources ?? [];
  const signalChannels = library.signalChannels ?? [];
  return <>
    {bot.state === "unavailable" && <div className="bot-unavailable-banner" role="status">
      <TxIcon name="alert" />
      <span>{bot.unavailableReason || t("The model assigned to this bot is unavailable.")}</span>
    </div>}
    {/* What the bot is (duty, model, permission, budget) is one click away at the top, as in Grok Bot's details */}
    <TxButton variant="row" className="bot-line bot-settings-link" onClick={() => onPage({ kind: "settings", bot: bot.id })}>
      <TxIcon name="settings" /><span className="bot-line-copy"><span className="bot-line-title">{t("Settings")}</span>
        <span className="bot-line-sub">{bot.duty || t("No duty yet")}</span></span><TxIcon name="chevron" /></TxButton>
    <Section title={t("Routines")} action={<TxIconButton size="sm" icon="plus" label={t("New routine")} onClick={() => setCreating(true)} />}>
      {bot.routines.length === 0 && <p className="bot-rail-none">{t("No routines")}</p>}
      {/* Grok Bot's routine rows: a switch on each, "Paused" when off */}
      {bot.routines.map(routine => {
        const liveWhen = displayRoutineWhen(routine, sources, signalChannels);
        return <div key={routine.id} className="bot-routine-row" data-off={!routine.active || bot.state === "paused" || undefined}>
          <TxButton variant="row" className="bot-line" onClick={() => onPage({ kind: "routine", bot: bot.id, routine: routine.id })}>
            <TxIcon name={routine.kind === "schedule" ? "clock" : "bolt"} />
            <span className="bot-line-copy">
              <span className="bot-line-title">{routine.name}</span>
              <span className="bot-line-sub">{!routine.active ? t("Paused") : bot.state === "paused" ? t("Paused with the bot") : liveWhen[0]}</span>
              {routine.unavailable && <span className="bot-line-sub bot-routine-problem" title={routine.unavailableReason ?? undefined}>
                {routine.unavailableReason || t("Unavailable")}
              </span>}
            </span>
          </TxButton>
          {/* While the bot is paused its routines are held too: the switch shows them off and waits for Resume */}
          <TxSwitch hideLabel label={t("{name} on", { name: routine.name })} checked={routine.active && bot.state !== "paused"} disabled={bot.state === "paused"}
            onCheckedChange={active => onBot({ routines: bot.routines.map(item => item.id === routine.id ? { ...item, active } : item) })} />
        </div>;
      })}
    </Section>
    {creating && <NewRoutineDialog bot={bot} onClose={() => setCreating(false)} onPrefill={text => { setCreating(false); onPrefill(text); }} />}
    <Section title={t("Runs")} action={bot.runs.length > 4 ? <TxButton size="sm" variant="quiet" onClick={() => onPage({ kind: "runs", bot: bot.id })}>{t("Show all")}</TxButton> : undefined}>
      <RunList bot={bot} />
    </Section>
    <Section title={t("This month")}>
      <div className="bot-spend">
        <span className="bot-spend-total">{bot.spend.limit === null || bot.spend.month === null ? byCurrency(bot.spend) || money(0, bot.spend.currency) : money(bot.spend.month, bot.spend.currency)}</span>
        {bot.spend.limit !== null && <span className="bot-line-sub">{t("of {amount} limit", { amount: money(bot.spend.limit, bot.spend.currency) })}</span>}
      </div>
      {bot.spend.limit !== null && bot.spend.month !== null && <TxProgress value={bot.spend.limit ? bot.spend.month / bot.spend.limit * 100 : 100} className="bot-meter" />}
      <div className="bot-spend-parts">{bot.spend.parts.map(part => <div key={part.label} className="bot-spend-part">
        <span className="bot-line-title">{part.label}</span><span className="bot-line-sub">{part.runs === 1 ? t("1 run") : t("{count} runs", { count: part.runs })}</span><span className="bot-spend-amount">{byCurrency(part) || "—"}</span>
      </div>)}</div>
    </Section>
  </>;
}

/** Runs, newest first. A run that said nothing but changed something or remembered something says so on its row
    ("2 changes · 1 memory"); the row opens to those things, each with Undo, like the changes card in a chat. */
function RunList({ bot, all = false }: { bot: Bot; all?: boolean }) {
  const [open, setOpen] = useState<string | null>(null);
  const {undo} = useRailActions();
  if (!bot.runs.length) return <p className="bot-rail-none">{t("No runs yet")}</p>;
  return <div className="bot-runs">{(all ? bot.runs : bot.runs.slice(0, 4)).map(run => {
    const out = outcomeInfo(run.outcome);
    const body = <>
      <TxIcon name={out.icon} className="bot-run-mark" />
      <span className="bot-line-copy">
        <span className="bot-line-title">{displayTime(run.at)}</span>
        <span className="bot-line-sub bot-run-wake"><WakeIcon wake={run.wake} />{wakeText(run.wake)}</span>
        {run.notice && <span className="bot-line-sub bot-run-notice">{t("Notification not sent:")} {run.notice.message}</span>}
        {run.effects?.length ? <span className="bot-run-left">{left(run.effects)}<TxIcon name={open === run.id ? "chevron-down" : "chevron"} /></span> : null}
      </span>
      <span className="bot-run-figures"><span>{run.cost || "—"}</span><span className="bot-line-sub">{run.outcome === "skipped" ? "" : run.duration}</span></span>
    </>;
    return <div key={run.id} className="bot-run-entry">
      {run.effects?.length
        ? <TxButton variant="row" className="bot-run bot-run-open" data-outcome={run.outcome} title={out.label} aria-expanded={open === run.id}
          onClick={() => setOpen(open === run.id ? null : run.id)}>{body}</TxButton>
        : <div className="bot-run" data-outcome={run.outcome} title={out.label}>{body}</div>}
      {open === run.id && run.effects && <div className="bot-effects">{run.effects.map(effect => <div key={effect.id} className="bot-effect" data-undone={effect.undone || undefined} title={effect.reversible === false ? t("Not undoable") : undefined}>
        <span className="bot-line-copy"><span className="bot-line-title bot-effect-label">{effect.kind === "memory" ? t("Remembered: {label}", { label: effect.label }) : effect.action ? changeLabel({ label: effect.label, objectId: null, action: effect.action }) : effect.label}</span>
          {effect.what && <span className="bot-line-sub">{changeKindLabel(effect.what)}</span>}</span>
      </div>)}
        {run.effects.some(e=>e.reversible) && <TxButton size="sm" variant="quiet" onClick={()=>undo(run.id,run.effects!.filter(e=>e.reversible).every(e=>e.undone)?"redo":"undo")}>{run.effects.filter(e=>e.reversible).every(e=>e.undone)?t("Redo run"):t("Undo run")}</TxButton>}
      </div>}
    </div>;
  })}</div>;
}

/** "2 changes · 1 memory": what a quiet run left, still standing. */
function left(effects: Effect[]): string {
  const changes = effects.filter(item => item.kind === "change" && !item.undone).length, memory = effects.filter(item => item.kind === "memory" && !item.undone).length;
  return [changes && (changes === 1 ? t("1 change") : t("{count} changes", { count: changes })), memory && (memory === 1 ? t("1 memory") : t("{count} memories", { count: memory }))].filter(Boolean).join(" · ") || t("All undone");
}
/** A group's members, after Grok Bot's roster: each opens its settings; remove on hover; Add member is the same "To:" picker as a new group. */
function Members({ group, bots, onPage, onGroup }: { group: Group; bots: Map<string, Bot>; onPage: (page: RailPage) => void; onGroup: (change: Partial<Group>) => void }) {
  const [adding, setAdding] = useState(false);
  const [picked, setPicked] = useState<string[]>([]);
  return <Section title={t("Members")}>
    {group.members.flatMap(id => { const member = bots.get(id); return member ? [member] : []; }).map(member => <div key={member.id} className="bot-member-row">
      <TxButton variant="row" className="bot-line bot-member" onClick={() => onPage({ kind: "settings", bot: member.id })}>
        <Avatar look={member.look} size="md" state={member.state} />
        <span className="bot-line-copy"><span className="bot-line-title">{member.name}</span><span className="bot-line-sub">{member.intro}</span></span>
      </TxButton>
      {group.members.length > 2 && <span className="bot-member-remove"><TxIconButton size="sm" icon="close" label={t("Remove {name} from the group", { name: member.name })}
        onClick={() => onGroup({ members: group.members.filter(item => item !== member.id) })} /></span>}
    </div>)}
    <TxButton variant="row" className="bot-line bot-add" onClick={() => { setPicked([]); setAdding(true); }}><TxIcon name="plus" /><span className="bot-line-sub">{t("Add member")}</span></TxButton>
    <TxDialog open={adding} onOpenChange={setAdding} title={t("Add to {name}", { name: group.name })}
      footer={<><TxButton onClick={() => setAdding(false)}>{t("Cancel")}</TxButton>
        <TxButton variant="primary" disabled={!picked.length} onClick={() => { onGroup({ members: [...group.members, ...picked] }); setAdding(false); }}>{t("Add")}</TxButton></>}>
      <BotPicker bots={[...bots.values()].filter(bot => !bot.hidden && !group.members.includes(bot.id))} picked={picked} onPicked={setPicked} max={6 - group.members.length} autoFocus />
    </TxDialog>
  </Section>;
}


/** Builds the bot patch payload from ModelButton changes, preserving empty string `thinking: ""` to clear thinking. */
export function botModelPatch(change: { model?: string; thinking?: string }): Partial<Bot> {
  return {
    ...(change.model ? { model: change.model } : {}),
    ...(change.thinking !== undefined ? { thinking: change.thinking } : {}),
  };
}

/** Grok Bot's Settings page: the picture, name, intro and duty, then what the bot is given (skills and knowledge, picked
    the way Grok Bot adds integrations), how it runs (model and thinking in the message box's own button, permission,
    always allowed), what it remembers, and the rest folded under More. Routines stay on the first page, as in Grok Bot. */
function Settings({ bot, onPage, onBot }: { bot: Bot; onPage: (page: RailPage) => void; onBot: (change: Partial<Bot>) => void }) {
  const [picking, setPicking] = useState(false);
  const [adding, setAdding] = useState<"skills" | "knowledge" | null>(null);
  const [more, setMore] = useState(false);
  const [editing, setEditing] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const [nameDraft, setNameDraft] = useState(bot.name);
  const [introDraft, setIntroDraft] = useState(bot.intro);
  const [dutyDraft, setDutyDraft] = useState(bot.duty);
  const [limitDraft, setLimitDraft] = useState(bot.spend.limit === null ? "" : String(bot.spend.limit));
  const cancelled = useRef(false);
  const [notes, setNotes] = useState<AgentMemory[]>([]);
  const {models,library,upload,manageModels,loadLibrary,memories,editMemory,openExperience} = useRailActions();
  const chooser=useRef<HTMLInputElement>(null);
  useEffect(loadLibrary, []);
  useEffect(() => { setNameDraft(bot.name); }, [bot.id, bot.name]);
  useEffect(() => { setIntroDraft(bot.intro); }, [bot.id, bot.intro]);
  useEffect(() => { setDutyDraft(bot.duty); }, [bot.id, bot.duty]);
  useEffect(() => { setLimitDraft(bot.spend.limit === null ? "" : String(bot.spend.limit)); }, [bot.id, bot.spend.limit]);
  const commitLimit = () => {
    const trimmed = limitDraft.trim();
    if (!trimmed) {
      if (bot.spend.limit !== null) onBot({ spend: { ...bot.spend, limit: null } });
      return;
    }
    const parsed = Number(trimmed);
    if (!Number.isFinite(parsed) || parsed < 0) {
      setLimitDraft(bot.spend.limit === null ? "" : String(bot.spend.limit));
      return;
    }
    if (parsed !== bot.spend.limit) onBot({ spend: { ...bot.spend, limit: parsed } });
  };
  // Its own memories, read again whenever the bot's listing changes (a run may have remembered something).
  const readNotes = () => { void memories(bot.id).then(items => { if (items) setNotes(items); }); };
  useEffect(readNotes, [bot]);
  const skills=bot.skills.map(name=>library.skills.find(s=>s.name===name) ?? {name,detail:""});
  const expMode: ExperienceMode = bot.experienceMode ?? "off";
  const expFolder = bot.experienceFolder || "/workspace";
  const expSummary = bot.experience ?? { mode: expMode, folder: expFolder, displayPath: expFolder + "/experience", lessonsCount: 0, standingCount: 0, ledgerCount: 0, backupsCount: 0, lastConsolidatedAt: null };
  const writableFolders = library.writableFolders?.length
    ? library.writableFolders
    : [{ id: "/workspace", leaf: t("Workspace"), parent: t("this workspace"), path: "/workspace/experience", physical: "" }];
  return <div className="bot-settings">
    <div className="bot-settings-picture">
      <TxPopover open={picking} onOpenChange={setPicking} label={t("Picture")} align="start" className="bot-look-pop"
        trigger={<TxButton variant="quiet" className="bot-picture" aria-label={t("Change picture")}>
          <Avatar look={bot.look} size="xl" state={bot.state} /><span className="bot-picture-edit"><TxIcon name="edit" /></span>
        </TxButton>}>
        <LookPicker look={bot.look} onLook={look => onBot({ look })} />
      </TxPopover>
    </div>
    <label className="bot-field"><span>{t("Name")}</span><TxInput value={nameDraft} onChange={event => setNameDraft(event.target.value)}
      onBlur={() => { const next = nameDraft.trim(); if (next && next !== bot.name) onBot({ name: next }); else setNameDraft(bot.name); }}
      onKeyDown={event => { if (event.key === "Enter") event.currentTarget.blur(); }} /></label>
    <label className="bot-field"><span>{t("Intro for other bots")}</span><TxInput value={introDraft} onChange={event => setIntroDraft(event.target.value)}
      onBlur={() => { if (introDraft !== bot.intro) onBot({ intro: introDraft }); }}
      onKeyDown={event => { if (event.key === "Enter") event.currentTarget.blur(); }} /></label>
    <label className="bot-field"><span>{t("Duty")}</span><TxTextarea rows={7} value={dutyDraft} onChange={event => setDutyDraft(event.target.value)}
      onBlur={() => { if (dutyDraft !== bot.duty) onBot({ duty: dutyDraft }); }} /></label>

    <div className="bot-field"><span>{t("Skills")}</span>
      <div className="bot-picks">
        {skills.map(skill => <div key={skill.name} className="bot-pick">
          <span className="bot-line-copy"><span className="bot-line-title">{skill.name}</span>{skill.detail && <span className="bot-line-sub">{skill.detail}</span>}</span>
          <span className="bot-pick-remove"><TxIconButton size="sm" icon="close" label={t("Remove {name}", { name: skill.name })} onClick={() => onBot({ skills: bot.skills.filter(item => item !== skill.name) })} /></span>
        </div>)}
        <TxButton variant="row" size="sm" className="bot-when-add" onClick={() => setAdding("skills")}><TxIcon name="plus" />{t("Add skills")}</TxButton>
      </div>
    </div>

    <div className="bot-field"><span>{t("Knowledge")}</span>
      <div className="bot-picks">
        {bot.knowledge.map(path => {
          const kind = library.knowledge.find(item => item.path === path)?.kind ?? "file";
          return <div key={path} className="bot-pick bot-pick-path">
            <TxIcon name={kind === "folder" ? "folder" : "file"} />
            <span className="bot-line-copy"><span className="bot-line-title">{leaf(path)}</span><span className="bot-line-sub">{parent(path)}</span></span>
            <span className="bot-pick-remove"><TxIconButton size="sm" icon="close" label={t("Remove {leaf}", { leaf: leaf(path) })} onClick={() => onBot({ knowledge: bot.knowledge.filter(item => item !== path) })} /></span>
          </div>;
        })}
        <div className="bot-picks-foot">
          <TxButton variant="row" size="sm" className="bot-when-add" onClick={() => setAdding("knowledge")}><TxIcon name="plus" />{t("Add from Knowledge")}</TxButton>
          <TxInput ref={chooser} type="file" hidden onChange={event=>{const file=event.target.files?.[0];if(file)upload(bot.id,file);}}/>
          <TxButton variant="row" size="sm" className="bot-when-add bot-upload-add" onClick={()=>chooser.current?.click()}><TxIcon name="paperclip" />{t("Upload…")}</TxButton>
        </div>
      </div>
    </div>

    <TxSettingsGroup title={t("Model and permission")} className="bot-card">
      <TxRow title={t("Model")} detail={bot.state === "unavailable" ? (bot.unavailableReason || t("The model assigned to this bot is unavailable.")) : undefined}><ModelButton models={models} subagents={false}
        choices={{ model: bot.model, thinking: bot.thinking || models.find(item => item.id === bot.model)?.defaultLevel || "", subagents: false }}
        onChoices={change => onBot(botModelPatch(change))}
        onManageModels={manageModels} /></TxRow>
      <TxRow title={t("Permission")}><PermissionButton value={bot.permission} onChange={permission => onBot({ permission })} /></TxRow>
      <Drill title={t("Always allowed")} value={bot.allowed.length ? String(bot.allowed.length) : t("None")} onClick={() => onPage({ kind: "allowed", bot: bot.id })} />
    </TxSettingsGroup>

    <TxSettingsGroup title={t("Memory")} className="bot-card" action={<TxSwitch hideLabel label={t("Memory")} checked={bot.memoryOn} onCheckedChange={memoryOn => onBot({ memoryOn })} />}>
      {bot.memoryOn && !notes.length && <p className="bot-rail-none bot-memory-none">{t("Nothing remembered yet")}</p>}
      {bot.memoryOn && notes.map(note => editing === note.id
        ? <div key={note.id} className="bot-memory-edit">
          <TxTextarea rows={2} autoFocus value={draft} aria-label={t("Edit memory")} onChange={event => setDraft(event.target.value)}
            onBlur={() => { setEditing(null); if (!cancelled.current && draft !== note.body) void editMemory(note, draft).then(readNotes); cancelled.current = false; }}
            onKeyDown={event => { if (event.key === "Enter" && !event.shiftKey) { event.preventDefault(); event.currentTarget.blur(); } if (event.key === "Escape") { cancelled.current = true; event.currentTarget.blur(); } }} />
        </div>
        : <TxRow key={note.id} title={<span className="bot-note-text">{note.body}</span>} detail={displayTime(new Date(note.createdAt * 1000).toISOString())}>
          <span className="bot-memory-actions">
            <TxIconButton size="sm" icon="edit" label={t("Edit")} onClick={() => { setDraft(note.body); setEditing(note.id); }} />
            <TxIconButton size="sm" icon="trash" label={t("Forget this")} onClick={() => void editMemory(note, note.body, true).then(readNotes)} />
          </span>
        </TxRow>)}
    </TxSettingsGroup>

    <TxSettingsGroup className="bot-card" title={<span className="bot-exp-title">{t("Experience")}<TxTooltip label={t("Experimental. Lessons from finished work go into the knowledge folder chosen here as plain files you can read and edit; bots that choose the same folder share them. A lesson becomes a candidate for always loaded once it recurs 3 times in at least 2 different tasks within 30 days, and at most 12 are always loaded.")}>
      <span className="bot-exp-tag" tabIndex={0}>{t("experimental")}</span></TxTooltip></span>}>
      <TxRow title={t("Learn from finished work")}>
        <TxSegmented size="sm" value={expMode} onChange={mode => onBot({ experienceMode: mode as ExperienceMode })}
          options={[{ value: "off", label: t("Off") }, { value: "ask", label: t("Ask first") }, { value: "auto", label: t("Auto") }]} />
      </TxRow>
      {expMode !== "off" && <>
        <TxRow title={<span className="bot-exp-label">{t("Write to")}</span>}>
          <TxSelect aria-label={t("Write to")} className="bot-exp-select" value={expFolder}
            onChange={event => onBot({ experienceFolder: event.target.value })}>
            {writableFolders.map(folder => <option key={folder.id} value={folder.id}>{`${folder.leaf} · ${folder.parent}`}</option>)}
          </TxSelect>
        </TxRow>
        <TxRow title={t("Lessons")} detail={t("{loaded} always loaded", { loaded: expSummary.standingCount })}>
          <TxButton size="sm" variant="quiet" onClick={() => openExperience(bot.id, "lessons")}>{expSummary.lessonsCount}<TxIcon name="chevron" /></TxButton>
        </TxRow>
        <TxRow title={t("Ledger")}>
          <TxButton size="sm" variant="quiet" onClick={() => openExperience(bot.id, "ledger")}>{expSummary.ledgerCount}<TxIcon name="chevron" /></TxButton>
        </TxRow>
      </>}
    </TxSettingsGroup>

    <div className="bot-more-settings">
      <TxButton variant="quiet" size="sm" className="bot-more-toggle" aria-expanded={more} onClick={() => setMore(!more)}>{t("More")}<TxIcon name={more ? "chevron-down" : "chevron"} /></TxButton>
      {more && <TxSettingsGroup className="bot-card">
        <TxRow title={t("Notify when it needs you")}><TxSwitch hideLabel label={t("Notify when it needs you")} checked={bot.notify.needsYou} onCheckedChange={needsYou => onBot({ notify: { ...bot.notify, needsYou } })} /></TxRow>
        <TxRow title={t("Notify with results")}><TxSwitch hideLabel label={t("Notify with results")} checked={bot.notify.results} onCheckedChange={results => onBot({ notify: { ...bot.notify, results } })} /></TxRow>
        <TxRow title={t("Also send to")}><TxSelect aria-label={t("Also send to")} value={bot.notify.phone} onChange={event => onBot({ notify: { ...bot.notify, phone: event.target.value } })}>
          <option value="">{t("None")}</option>{library.channels.map(ch=><option key={ch.id} value={ch.id}>{ch.name}</option>)}</TxSelect></TxRow>
        <TxRow title={t("Monthly limit")} detail={t("{money} this month", { money: bot.spend.month === null ? byCurrency(bot.spend) : money(bot.spend.month, bot.spend.currency) })}>
          <TxInput className="bot-limit" inputMode="decimal" value={limitDraft} placeholder={t("No limit")} suffix={bot.spend.currency}
            onChange={event => setLimitDraft(event.target.value)} onBlur={commitLimit}
            onKeyDown={event => { if (event.key === "Enter") event.currentTarget.blur(); }} />
        </TxRow>
      </TxSettingsGroup>}
    </div>

    {adding === "skills" && <Library title={t("Add skills to {name}", { name: bot.name })} search={t("Search skills")} onClose={() => setAdding(null)}
      groups={[{ name: t("Global"), place: "global" }, { name: t("This workspace"), place: "workspace" }].map(group => ({ name: group.name,
        rows: library.skills.filter(skill => skill.place === group.place).map(skill => ({ key: skill.name, title: skill.name, detail: skill.detail })) }))}
      picked={bot.skills} onPicked={skills => onBot({ skills })} />}
    {adding === "knowledge" && <Library title={t("Add knowledge to {name}", { name: bot.name })} search={t("Search folders and files")} onClose={() => setAdding(null)}
      groups={[...new Set(library.knowledge.map(item => item.folder))].map(root => ({ name: root,
        rows: library.knowledge.filter(item => item.folder === root).map(item => ({ key: item.path, title: item.label, detail: item.size,
          icon: item.kind === "folder" ? "folder" as const : "file" as const })) }))}
      picked={bot.knowledge} onPicked={knowledge => onBot({ knowledge })} />}
  </div>;
}

const leaf = (path: string) => path.slice(path.lastIndexOf("/") + 1);
const parent = (path: string) => path.slice(0, path.lastIndexOf("/"));

/** Grok Bot's way of adding integrations: a dialog with a search over the library in groups, Add on each row (Added once
    in, which takes it out again). Changes apply as they are made; Done closes. */
function Library({ title, search, groups, picked, onPicked, onClose }: {
  title: string; search: string; picked: string[]; onPicked(picked: string[]): void; onClose(): void;
  groups: { name: string; rows: { key: string; title: string; detail: string; icon?: "folder" | "file" }[] }[];
}) {
  const [query, setQuery] = useState("");
  const shown = groups.map(group => ({ ...group, rows: group.rows.filter(row => !query || `${row.title} ${row.detail}`.toLowerCase().includes(query.toLowerCase())) }))
    .filter(group => group.rows.length);
  return <TxDialog open onOpenChange={open => { if (!open) onClose(); }} title={title} size="standard" footer={<TxButton variant="primary" onClick={onClose}>{t("Done")}</TxButton>}>
    <div className="bot-library">
      <TxSearch value={query} onValueChange={setQuery} placeholder={search} autoFocus />
      {!shown.length && <p className="bot-rail-none">{t("Nothing matches “{query}”", { query })}</p>}
      {shown.map(group => <section key={group.name} className="bot-library-group" aria-label={group.name}>
        <div className="bot-section-title bot-library-head">{group.name}</div>
        {group.rows.map(row => {
          const added = picked.includes(row.key);
          return <div key={row.key} className="bot-library-row">
            {row.icon && <TxIcon name={row.icon} />}
            <span className="bot-line-copy"><span className="bot-line-title">{row.title}</span><span className="bot-line-sub">{row.detail}</span></span>
            <TxButton size="sm" variant={added ? "quiet" : "default"} aria-pressed={added}
              onClick={() => onPicked(added ? picked.filter(item => item !== row.key) : [...picked, row.key])}>{added ? <><TxIcon name="check" />{t("Added")}</> : t("Add")}</TxButton>
          </div>;
        })}
      </section>)}
    </div>
  </TxDialog>;
}
function Drill({ title, value, onClick }: { title: string; value: string; onClick: () => void }) {
  return <TxButton variant="row" className="bot-drill" onClick={onClick}>
    <span className="bot-drill-title">{title}</span><span className="bot-line-sub">{value}</span><TxIcon name="chevron" />
  </TxButton>;
}

function NewRoutineDialog({ bot, onClose, onPrefill }: { bot: Bot; onClose: () => void; onPrefill: (text: string) => void }) {
  const api = useRailActions();
  const sources = api.library.eventSources ?? [];
  const signalChannelsLoaded = api.library.signalChannels !== undefined;
  const signalChannels = api.library.signalChannels ?? [];
  const [kind, setKind] = useState<"event" | "schedule">("event");
  const [name, setName] = useState("");
  const [instruction, setInstruction] = useState("");
  const [source, setSource] = useState("");
  const [channelId, setChannelId] = useState("");
  const [when, setWhen] = useState("");
  const [rrule, setRrule] = useState("FREQ=DAILY;BYHOUR=9;BYMINUTE=0;BYSECOND=0");
  const [zone, setZone] = useState(() => Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC");
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    api.loadLibrary();
    const onFocus = () => api.loadLibrary();
    window.addEventListener("focus", onFocus);
    return () => window.removeEventListener("focus", onFocus);
  }, [api.loadLibrary]);
  useEffect(() => {
    if (!source && sources.length) {
      const preferred = sources.find(item => item.id === "platform.signals.events") ?? sources[0];
      setSource(preferred.id);
    }
  }, [source, sources]);

  const selectedMeta = sources.find(item => item.id === source);
  const showChannelPicker = Boolean(source) && usesSignalChannel(source, selectedMeta);
  const autoWhen = kind === "event"
    ? formatEventWhen(source, selectedMeta, channelId, signalChannels)
    : when.trim();
  const canSubmit = Boolean(name.trim() && instruction.trim()) && (
    kind === "event" ? Boolean(source) : Boolean(rrule.trim() && zone.trim() && when.trim())
  );

  const submit = () => {
    if (!canSubmit || saving) return;
    setSaving(true);
    const payload: Record<string, unknown> = {
      botId: bot.id,
      name: name.trim(),
      instruction: instruction.trim(),
      when: (when.trim() || autoWhen),
    };
    if (kind === "event") {
      payload.source = source;
      payload.params = showChannelPicker && channelId ? { channelId } : {};
    } else {
      payload.rrule = rrule.trim();
      payload.zone = zone.trim();
    }
    void api.routine("save_routine", payload)
      .then(onClose)
      .catch(() => undefined)
      .finally(() => setSaving(false));
  };

  return <TxDialog open onOpenChange={open => { if (!open) onClose(); }} title={t("New routine")} size="standard"
    footer={<>
      <TxButton variant="quiet" onClick={() => onPrefill(t("Set up a routine to "))}>{t("Describe in chat")}</TxButton>
      <span className="bot-spacer" />
      <TxButton onClick={onClose}>{t("Cancel")}</TxButton>
      <TxButton variant="primary" disabled={!canSubmit || saving} onClick={submit}>{t("Create")}</TxButton>
    </>}>
    <div className="bot-settings">
      <TxSegmented value={kind} onChange={next => setKind(next as "event" | "schedule")}
        options={[{ value: "event", label: t("Event trigger") }, { value: "schedule", label: t("Schedule") }]} />
      <label className="bot-field"><span>{t("Name")}</span><TxInput value={name} onChange={event => setName(event.target.value)} placeholder={t("Routine name")} autoFocus /></label>
      <label className="bot-field"><span>{t("Instruction")}</span><TxTextarea rows={3} value={instruction} onChange={event => setInstruction(event.target.value)} placeholder={t("What should this bot do when triggered?")} /></label>
      {kind === "event" ? <>
        <label className="bot-field"><span>{t("Trigger source")}</span>
          <TxSelect aria-label={t("Trigger source")} value={source} onChange={event => { setSource(event.target.value); setChannelId(""); }}>
            {sources.length === 0 && <option value="">{t("No event sources available")}</option>}
            {sources.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}
          </TxSelect>
        </label>
        {showChannelPicker && <div className="bot-field">
          <div className="bot-field-head">
            <span>{t("Signal channel")}</span>
            <TxButton size="sm" variant="quiet" onClick={api.manageSignalChannels}>{t("Manage signal channels")}</TxButton>
          </div>
          <TxSelect aria-label={t("Signal channel")} value={channelId} onChange={event => setChannelId(event.target.value)}>
            <option value="">{t("All enabled channels")}</option>
            {signalChannels.map(ch => <option key={ch.channelId} value={ch.channelId}>
              {signalChannelOptionLabel(ch)}
            </option>)}
          </TxSelect>
          {signalChannelsLoaded && signalChannels.length === 0 && <div className="bot-channel-empty">
            <span className="bot-line-sub">{t("No external signal channels configured yet.")}</span>
          </div>}
        </div>}
        <label className="bot-field"><span>{t("When it fires")}</span><TxInput value={when} onChange={event => setWhen(event.target.value)} placeholder={autoWhen} /></label>
      </> : <>
        <label className="bot-field"><span>{t("When to run")}</span><TxInput value={when} onChange={event => setWhen(event.target.value)} placeholder={t("Weekdays at 09:00")} /></label>
        <label className="bot-field"><span>{t("Recurrence (RRULE)")}</span><TxInput value={rrule} onChange={event => setRrule(event.target.value)} /></label>
        <label className="bot-field"><span>{t("Time zone")}</span><TxInput value={zone} onChange={event => setZone(event.target.value)} /></label>
      </>}
    </div>
  </TxDialog>;
}

/** Grok Bot's Routine page: Active, Delete (asks first), Edit (by talking) and Test on top, then name, instruction, when, history. */
function RoutinePage({ bot, routine, onBot, onPrefill, onDeleted }: { bot: Bot; routine: Routine; onBot: (change: Partial<Bot>) => void; onPrefill: (text: string) => void; onDeleted: () => void }) {
  const [deleting, setDeleting] = useState(false);
  const api = useRailActions();
  const [testing, setTesting] = useState(false);
  const [nameDraft, setNameDraft] = useState(routine.name);
  const [instructionDraft, setInstructionDraft] = useState(routine.instruction);
  useEffect(() => { setNameDraft(routine.name); }, [routine.id, routine.name]);
  useEffect(() => { setInstructionDraft(routine.instruction); }, [routine.id, routine.instruction]);
  useEffect(() => {
    api.loadLibrary();
    const onFocus = () => api.loadLibrary();
    window.addEventListener("focus", onFocus);
    return () => window.removeEventListener("focus", onFocus);
  }, [api.loadLibrary]);
  const runs = routineRuns(bot.runs, routine);
  const sources = api.library.eventSources ?? [];
  const signalChannelsLoaded = api.library.signalChannels !== undefined;
  const signalChannels = api.library.signalChannels ?? [];
  const currentSource = routine.source ?? "";
  const selectedSourceMeta = sources.find(item => item.id === currentSource);
  const currentChannelId = typeof routine.params?.channelId === "string" ? routine.params.channelId : "";
  const showChannelPicker = routine.kind === "event" && usesSignalChannel(currentSource, selectedSourceMeta, routine.params);
  const channelMissing = signalChannelsLoaded && Boolean(currentChannelId) && !signalChannels.some(ch => ch.channelId === currentChannelId);
  const liveWhen = displayRoutineWhen(routine, sources, signalChannels);

  const saveEventTrigger = (nextSource: string, nextChannelId: string) => {
    const nextMeta = sources.find(item => item.id === nextSource);
    const hasChan = usesSignalChannel(nextSource, nextMeta);
    const nextParams = hasChan ? (nextChannelId ? { channelId: nextChannelId } : {}) : {};
    const nextWhen = formatEventWhen(nextSource, nextMeta, nextChannelId, signalChannels);
    void api.routine("save_routine", {
      id: routine.id,
      source: nextSource,
      params: nextParams,
      when: nextWhen,
    }).catch(() => undefined);
  };

  return <div className="bot-settings">
    <div className="bot-routine-top">
      <TxSwitch label={t("Active")} checked={routine.active} onCheckedChange={active => onBot({ routines: bot.routines.map(item => item.id === routine.id ? { ...item, active } : item) })} />
      <span className="bot-spacer" />
      <TxButton size="sm" onClick={() => onPrefill(t("Edit your routine: {name} — ", { name: routine.name }))}>{t("Edit")}</TxButton>
      <TxButton size="sm" onClick={() => setDeleting(true)}>{t("Delete")}</TxButton>
      <TxButton size="sm" variant="primary" disabled={testing} onClick={() => { setTesting(true); void api.routine("test_routine",{id:routine.id}).finally(()=>setTesting(false)).catch(()=>undefined); }}>{testing ? t("Running…") : t("Test run")}</TxButton>
    </div>
    {routine.unavailable && <div className="bot-routine-unavailable" role="status">
      <span>{routine.unavailableReason || t("Trigger source is unavailable.")}</span>
    </div>}
    <TxDialog open={deleting} onOpenChange={setDeleting} title={t("Delete {name}?", { name: routine.name })}
      footer={<><TxButton onClick={() => setDeleting(false)}>{t("Cancel")}</TxButton>
        <TxButton variant="primary" onClick={() => { onBot({ routines: bot.routines.filter(item => item.id !== routine.id) }); setDeleting(false); onDeleted(); }}>{t("Delete")}</TxButton></>}>
      <p className="bot-dialog-text">{t("{name} stops running it. Its past runs stay in the history.", { name: bot.name })}</p>
    </TxDialog>
    <label className="bot-field"><span>{t("Name")}</span><TxInput value={nameDraft} onChange={event => setNameDraft(event.target.value)}
      onBlur={() => { const next = nameDraft.trim(); if (next && next !== routine.name) void api.routine("save_routine", { id: routine.id, name: next }).catch(() => undefined); else setNameDraft(routine.name); }}
      onKeyDown={event => { if (event.key === "Enter") event.currentTarget.blur(); }} /></label>
    <label className="bot-field"><span>{t("Instruction")}</span><TxTextarea rows={4} value={instructionDraft} onChange={event => setInstructionDraft(event.target.value)}
      onBlur={() => { const next = instructionDraft.trim(); if (next && next !== routine.instruction) void api.routine("save_routine", { id: routine.id, instruction: next }).catch(() => undefined); else setInstructionDraft(routine.instruction); }} /></label>
    {routine.kind === "event" && <>
      <label className="bot-field"><span>{t("Trigger source")}</span>
        <TxSelect aria-label={t("Trigger source")} value={currentSource}
          onChange={event => saveEventTrigger(event.target.value, "")}>
          {currentSource && !selectedSourceMeta && <option value={currentSource}>{routine.sourceLabel || currentSource}</option>}
          {sources.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}
        </TxSelect>
      </label>
      {showChannelPicker && <div className="bot-field">
        <div className="bot-field-head">
          <span>{t("Signal channel")}</span>
          <TxButton size="sm" variant="quiet" onClick={api.manageSignalChannels}>{t("Manage signal channels")}</TxButton>
        </div>
        <TxSelect aria-label={t("Signal channel")} value={currentChannelId}
          onChange={event => saveEventTrigger(currentSource, event.target.value)}>
          <option value="">{t("All enabled channels")}</option>
          {!signalChannelsLoaded && currentChannelId && <option value={currentChannelId}>{routine.channelName || routine.sourceLabel || t("External signal")}</option>}
          {channelMissing && <option value={currentChannelId}>{t("Deleted channel")}</option>}
          {signalChannels.map(ch => <option key={ch.channelId} value={ch.channelId}>
            {signalChannelOptionLabel(ch)}
          </option>)}
        </TxSelect>
        {signalChannelsLoaded && signalChannels.length === 0 && <div className="bot-channel-empty">
          <span className="bot-line-sub">{t("No external signal channels configured yet.")}</span>
        </div>}
      </div>}
    </>}
    <div className="bot-field"><span>{routine.kind === "schedule" ? t("When to run") : t("When it fires")}</span>
      <div className="bot-when">
        {liveWhen.map(when => <div key={when} className="bot-when-row"><TxIcon name={routine.kind === "schedule" ? "clock" : "bolt"} /><span>{when}</span></div>)}
        <TxButton variant="row" size="sm" className="bot-when-add" onClick={()=>onPrefill(t("Add another trigger for {name}: ", { name: routine.name }))}><TxIcon name="plus" />{t("Add another")}</TxButton>
      </div>
    </div>
    {routine.next && <div className="bot-field"><span>{t("Next run")}</span><span className="bot-field-value">{routine.kind === "schedule" ? routine.next : displayTime(routine.next)}</span></div>}
    <div className="bot-field"><span>{t("Run history")}</span>
      {runs.length ? <div className="bot-runs">{runs.map(run => { const out = outcomeInfo(run.outcome); return <div key={run.id} className="bot-run" data-outcome={run.outcome} title={out.label}>
        <TxIcon name={out.icon} className="bot-run-mark" />
        <span className="bot-line-copy"><span className="bot-line-title">{displayTime(run.at)}</span><span className="bot-line-sub">{out.label}</span></span>
        <span className="bot-run-figures"><span>{run.cost || "—"}</span><span className="bot-line-sub">{run.tokens && t("{tokens} tokens", { tokens: run.tokens })}</span></span>
      </div>; })}</div> : <p className="bot-rail-none">{t("No runs yet")}</p>}
    </div>
  </div>;
}

function Allowed({ bot, onBot }: { bot: Bot; onBot: (change: Partial<Bot>) => void }) {
  if (!bot.allowed.length) return <p className="bot-rail-none">{t("Nothing is always allowed")}</p>;
  return <div className="bot-notes">{bot.allowed.map(action => {
    const label = approvalAction(action);
    return <div key={action} className="bot-allowed">
      <span className="bot-line-title" title={action}>{label}</span><span className="bot-spacer" />
      <TxIconButton size="sm" icon="trash" label={t("Remove {action}", { action: label })} onClick={() => onBot({ allowed: bot.allowed.filter(item => item !== action) })} />
    </div>;
  })}</div>;
}

import { language, translator } from "@talyx/sdk";
import { t } from "../i18n";
import type { AgentCard, AgentDefaults, AgentSettings, Conversation, ConversationSnapshot } from "../data/types";
import type { Chat, ChatActivity, Choices, Item, ModelChoice, Step, SubAgent } from "./model";

export function chatModelChoices(settings: AgentSettings): ModelChoice[] {
  return settings.models.filter(model => model.tools !== false).map(model => ({
    id: model.id, name: model.model, connection: settings.connections.find(conn => conn.id === model.connectionId)?.name ?? model.connectionId,
    window: model.contextWindow, levels: model.thinkingSchema.properties.effort?.enum ?? [], defaultLevel: model.thinkingDefault ?? "",
  }));
}

/** A new chat's choices, as the settings' defaults for new chats say: the model, its remembered thinking level, the permission. */
export function newChatChoices(defaults: AgentDefaults, models: ModelChoice[]): Choices {
  const model = models.find(m => m.id === defaults.modelId) ?? models[0];
  return {model: model?.id ?? "", thinking: model ? defaults.modelThinking[model.id] ?? model.defaultLevel : "",
    permission: defaults.defaultPermission, subagents: defaults.childrenEnabled, plan: false};
}

export function chatChoicesUpdate(changes: Partial<Choices>) {
  return { ...(changes.model !== undefined && { modelId: changes.model }), ...(changes.permission && {permission: changes.permission}),
    ...(changes.subagents !== undefined && {childrenEnabled: changes.subagents}), ...(changes.plan !== undefined && {planMode: changes.plan}),
    ...(changes.thinking !== undefined && {thinking: changes.thinking ? {effort: changes.thinking} : null}) };
}

export function activity(conversation: Conversation, failed = false): ChatActivity {
  return conversation.activity.waitingApproval ? "approval" : conversation.activity.running ? "running" : failed ? "failed" : "idle";
}

function nativeActionLabel(action: string): string | null {
  switch (action) {
    case "write_file": return t("Write file");
    case "edit_file": return t("Edit file");
    case "delete": return t("Delete");
    case "run_python": return t("Run Python");
    case "bot_manage": return t("Manage bot");
    case "bot_delete": return t("Delete bot");
    case "bot_read": return t("Read bot");
    case "experience_promote_lesson": return t("Always load this lesson");
    default: return null;
  }
}

export function approvalAction(action: string): string {
  const native = nativeActionLabel(action);
  if (native) return native;
  const [owner, ...parts] = action.split(".");
  const name = (parts.at(-1) ?? action).replaceAll("_", " ");
  const source = name.charAt(0).toUpperCase() + name.slice(1);
  const translated = translator(owner)(source);
  return language() === "en" || translated !== source ? translated : action;
}

const RAW_ACTION_LABEL = /^[a-z][a-z0-9_-]*(?:\.[a-z0-9_-]+)+$/i;

export function changeKindLabel(what: string): string {
  switch (what) {
    case "created": return t("Created");
    case "updated": return t("Updated");
    case "deleted": return t("Deleted");
    default: return what;
  }
}

export function changeLabel(item: {
  label: string;
  objectId: string | null;
  openTarget?: { module: string; panelType: string; objectId: string } | null;
  action?: string | null;
}): string {
  const raw = item.label.trim();
  const action = item.action ?? (item.objectId === null && (item.openTarget ?? null) === null && RAW_ACTION_LABEL.test(raw) ? raw : null);
  if (!action) return item.label;
  const native = nativeActionLabel(action);
  if (native) return native;
  const [owner, ...parts] = action.split(".");
  if (parts.length === 0) {
    const pretty = action.replaceAll("_", " ").trim();
    return pretty ? pretty.charAt(0).toUpperCase() + pretty.slice(1) : item.label;
  }
  const rest = parts.join(" ").replaceAll("_", " ").trim();
  const actionSource = rest ? rest.charAt(0).toUpperCase() + rest.slice(1) : action;
  const ownT = translator(owner);
  const translatedFull = ownT(actionSource);
  const actionLabel = translatedFull !== actionSource ? translatedFull : actionSource;
  if (owner.toLowerCase() === "platform") return actionLabel;
  const ownerSource = owner.replaceAll("_", " ").trim();
  const ownerLabel = ownerSource ? ownerSource.charAt(0).toUpperCase() + ownerSource.slice(1) : owner;
  const ownerTranslated = ownT(ownerLabel);
  return `${ownerTranslated} · ${actionLabel}`;
}

const errorTitles: Record<string, string> = {
  run_timeout: t("Time limit reached"),
  context_window_exceeded: t("Context window reached"),
  budget_exceeded: t("Spending limit reached"),
  step_limit: t("Step limit reached"),
  agent_internal_error: t("Agent stopped"),
};

function describe(card: AgentCard, retryable = false): Item[] {
  const id = card.id;
  switch (card.type) {
    case "plan": return [{kind:"plan", id:id+"_text", title:t("Proposed plan"), text:card.text},{kind:"plan-ask",id,state:card.state}];
    case "answer": {
      if (card.role === "user") return [{kind:"user", id, text:card.text, files:card.materials,
        view:card.view && typeof card.view==="object" && !Array.isArray(card.view) && typeof card.view.summary==="string" ? card.view.summary : undefined}];
      return [{kind:"answer", id, text:card.text, refs:Object.fromEntries(card.references.map(ref =>
        [ref.id, {id:ref.id, label:ref.label, ...(ref.kind === "object" ? {target:ref.target} : ref.kind === "source" ? {url:ref.target.url} : {panel:ref.target})}])),
        sources:card.sources.map((source, i) => ({
          n: i + 1,
          title: source.title,
          site: new URL(source.url).hostname,
          published: source.publishedAt ?? source.publishedRaw ?? "",
          url: source.url,
        }))}];
    }
    case "approval": {
      const input = card.input && typeof card.input === "object" && !Array.isArray(card.input) ? card.input : {};
      if (card.action === "experience_promote_lesson") {
        const lines = [
          typeof input.text === "string" ? input.text : "",
          typeof input.when === "string" && input.when ? `${t("Holds when")}: ${input.when}` : "",
          typeof input.evidence === "string" && input.evidence ? `${t("Evidence")}: ${input.evidence}` : "",
          typeof input.standing === "string" && input.standing ? `${t("Always loaded")}: ${input.standing}` : "",
        ].filter(Boolean);
        return [{kind:"approval",id,action:t("Always load this lesson"),target:typeof input.target === "string" ? input.target : "",
          lines,canAlwaysAllow:true,state:card.state === "consumed" ? "allowed" : card.state === "interrupted" ? "expired" : card.state,
          expires:card.state === "waiting" && card.expiresAt !== null ? card.expiresAt : undefined}];
      }
      const lines = Object.entries(input).map(([key,value]) => key.replaceAll("_"," ")+" · "+(typeof value === "string" ? value : JSON.stringify(value)));
      return [{kind:"approval",id,action:approvalAction(card.action),target:card.action.includes(".") ? card.action.split(".")[0] : "",
        lines,canAlwaysAllow:!card.proposal.risks.includes("delete") && !card.proposal.risks.includes("funds"),state:card.state === "consumed" ? "allowed" : card.state === "interrupted" ? "expired" : card.state,
        expires:card.state === "waiting" && card.expiresAt !== null ? card.expiresAt : undefined}];
    }
    case "changes": return [{kind:"changes", id, undone:card.undone, changes:card.items.map(item => ({
      id:item.callId+":"+(item.objectId ?? ""),label:changeLabel(item),what:item.kind,reversible:item.reversible,where:item.openTarget?.module ?? undefined,
      target:item.openTarget ?? undefined,path:item.objectId?.startsWith("/") ? item.objectId : undefined,
    }))}];
    case "todos": return [{kind:"todo",id,items:card.items.map(item => ({text:item.content,state:item.status === "completed" ? "done" : item.status === "in_progress" ? "active" : "open"}))}];
    case "summary": return [{kind:"result",id,title:card.title,subtitle:card.subtitle,target:card.openTarget,numbers:card.keyNumbers.map(n => ({
      label:n.label,value:[n.value,n.unit].filter(Boolean).join(" "),tone:n.direction === "none" ? undefined : n.direction}))}];
    case "error":
      if (card.code === "provider_error" || card.code === "provider_request_rejected") return [{kind:"error", id, title:card.message, text:"", retry:retryable && card.code === "provider_error"}];
      return [{kind:"error",id,title:errorTitles[card.code] ?? (retryable ? t("Run stopped") : t("Error")),text:card.message,retry:retryable}];
    case "compaction": return [{kind:"notice",id,text:t("Conversation compacted")}];
    case "memory_saved": return card.changeId ? [{kind:"memory", id, text:card.memory.body, undone:card.memory.status !== "active"}]
      : [{kind:"notice",id,text:card.memory.status === "active" ? t("Remembered: {text}", { text: card.memory.body }) : t("Forgot: {text}", { text: card.memory.body })}];
    case "experience_promoted": return [{kind:"experience", id, text:card.text, undone:card.undone}];
    case "experience_note": return [{kind:"experience-note", id, botId:card.botId, file:card.file, label:card.label, lessonId:card.lessonId}];
    case "child_run": {
      const state: SubAgent["state"] = card.state === "completed" ? "done" : card.state === "queued" ? "queued" :
        ["failed","interrupted","cancelled"].includes(card.state) ? "failed" : "running";
      return [{kind:"agents",id,agents:[{id,title:card.title,model:card.modelId,thinking:String(card.thinking?.effort ?? ""),
        state,now:card.resultPreview ?? card.lastAction ?? "",cost:card.usage.flatMap(u=>Object.entries(u.amounts).map(([currency,amount]) => amount+" "+currency)).join(", ")}]}];
    }
    default: return [];
  }
}

type Work = Extract<Item, {kind: "work"}>;
type TimedStep = { at: number; order: string; step: Step };

function workSteps(card: Extract<AgentCard, {type: "thinking" | "process_group"}>, answer?: Extract<AgentCard, {type:"answer"}>): TimedStep[] {
  if (card.type === "thinking") {
    // Thinking folds to one line; a click opens the whole of it.
    return [{at: card.startedAt, order: card.orderKey, step: {id: card.id, label: card.text, detail: card.text}}];
  }
  return card.steps.flatMap((step): TimedStep[] => {
    if ((step.action === "experience_record_ledger" || step.action === "experience_record_lesson") && step.state !== "failed") return [];
    const details = step.details !== null && typeof step.details === "object" && !Array.isArray(step.details) ? step.details : {};
    const text = typeof details.text === "string" ? details.text : "";
    if (card.id.startsWith("model_") && step.state === "completed" && (!text || (answer?.modelStepId ? step.id === answer.modelStepId : text.trim() === answer?.text.trim()))) return [];
    const effects = Array.isArray(details.effects) ? details.effects : [];
    const icon = effects.includes("delete") ? "delete" : effects.includes("external") ? "send" : effects.includes("code") ? "run" : effects.includes("write") ? "change" : "read";
    const isNote = !step.action && text.length > 0;
    return [{at: step.startedAt, order: step.orderKey, step: {
      id: step.id, label: step.state === "failed" ? t("This step failed") : isNote ? text : step.title, note: isNote && step.state !== "failed", icon,
      state: step.state === "running" || step.state === "failed" ? step.state : undefined,
      detail: isNote ? undefined : JSON.stringify(step.error ?? step.details, null, 2),
    }}];
  });
}

export function childSteps(cards: AgentCard[]): Step[] {
  return cards.flatMap(card => card.type === "thinking" || card.type === "process_group" ? workSteps(card) : [])
    .sort((a,b)=>a.at-b.at || a.order.localeCompare(b.order)).map(s=>s.step);
}

/** Model calls, reasoning and tool steps share the disclosure of the turn that owns them. A message added to a running
    turn sits where it came in: the work before it, the message, then the work after it steering. A message
    the turn never got to (it was stopped first) says so. */
export function chatItems(snapshot: Pick<ConversationSnapshot, "cards" | "turns">): Item[] {
  const entries: (Item | {turn: string})[] = [];
  const turns = new Map(snapshot.turns.map(turn => [turn.id, turn]));
  const busy = snapshot.turns.some(turn=>["queued","running","stopping","waiting_approval","waiting_business"].includes(turn.state));
  const answers = new Map(snapshot.cards.flatMap(card => card.type==="answer" && card.role==="assistant"
    ? [[card.turnId || snapshot.turns[0]?.id,card] as const] : []));
  const answerTurn = new Map([...answers].flatMap(([turnId, card]) => turnId ? [[card.id, turnId] as const] : []));
  // Quiet experience "tail" notes belong right under the turn's final reply bubble.
  const tails = new Map<string, Extract<Item, { kind: "experience-note" }>[]>();
  // Messages added to a turn after it began, by turn: where they split its work.
  const added = new Map<string, {id: string; at: number}[]>();
  const groups = new Map<string, {steps: TimedStep[]; first: number; last: number}>();
  // A turn that woke by itself (the chat's schedule) is marked above its first card.
  const marked = new Set<string>();
  for (const card of snapshot.cards) {
    const woken = turns.get(card.turnId ?? "");
    if (woken && woken.wake.kind !== "user" && !marked.has(woken.id)) {
      marked.add(woken.id);
      entries.push({kind:"wake", id:"wake_" + woken.id, at:woken.createdAt, wake:woken.wake});
    }
    if (card.type === "experience_note") {
      const owner = card.turnId || snapshot.turns[0]?.id || "";
      const existing = (tails.get(owner) ?? []).filter(item => item.file !== card.file);
      existing.push({kind:"experience-note", id:card.id, botId:card.botId, file:card.file, label:card.label, lessonId:card.lessonId});
      tails.set(owner, existing);
      continue;
    }
    if (card.type !== "process_group" && card.type !== "thinking") {
      const turn = turns.get(card.turnId ?? "");
      const state = turn?.state;
      const turnError = card.type === "error" && turn && card.id === "error_" + turn.id;
      // Retry requeues the same turn. Its stored terminal card can outlive the failed attempt.
      if (turnError && state !== "failed" && state !== "budget_exceeded") continue;
      const described = describe(card, !busy && !!turnError);
      if (card.type === "answer" && card.role === "user" && turn && card.id !== "user_" + turn.id) {
        added.set(turn.id, [...added.get(turn.id) ?? [], {id: card.id, at: card.createdAt}]);
        if (state === "cancelled" && turn.inbox.some(message => message.messageId === card.id))
          for (const item of described) if (item.kind === "user") item.undelivered = true;
      }
      entries.push(...described);
      continue;
    }
    // A Bot thread block contains exactly one run, including messages saved before turnId was exposed.
    const owner = card.turnId || (snapshot.turns.length === 1 ? snapshot.turns[0].id : undefined);
    if (!owner) continue;
    let group = groups.get(owner);
    if (!group) {
      group = {steps:[], first:card.createdAt, last:card.updatedAt};
      groups.set(owner, group);
      entries.push({turn: owner});
    }
    group.steps.push(...workSteps(card, answers.get(owner)));
    group.first = Math.min(group.first, card.createdAt);
    group.last = Math.max(group.last, card.updatedAt);
  }
  const segments = new Map<string, Work[]>();
  for (const [id, group] of groups) {
    const turn = turns.get(id);
    const steps = group.steps.sort((a,b) => a.at - b.at || a.order.localeCompare(b.order));
    const cuts = (added.get(id) ?? []).map(message => message.at);
    const parts: TimedStep[][] = cuts.map(() => []).concat([[]]);
    for (const entry of steps) parts[cuts.filter(at => at <= entry.at).length].push(entry);
    const end = turn?.finishedAt ?? group.last;
    const lastPart = parts.map(part => part.length > 0).lastIndexOf(true);
    segments.set(id, parts.map((part, index) => {
      const start = index === 0 ? turn?.startedAt ?? group.first : cuts[index - 1];
      const until = index === lastPart ? end : index < cuts.length ? cuts[index] : end;
      return {kind:"work", id:"work_" + id + (index ? "_" + index : ""), seconds:Math.max(0, Math.round(until - start)),
        running: index === lastPart && !!turn && turn.finishedAt === null && turn.state !== "waiting_approval" && turn.state !== "waiting_business",
        interrupted: index === lastPart && turn?.state === "cancelled", steps: part.map(entry => entry.step)};
    }));
  }
  const after = new Map([...added].flatMap(([turn, messages]) => messages.map((message, index) => [message.id, segments.get(turn)?.[index + 1]] as const)));
  const items: Item[] = [];
  for (const entry of entries) {
    if ("turn" in entry) { const first = segments.get(entry.turn)?.[0]; if (first) items.push(first); continue; }
    items.push(entry);
    if (entry.kind === "answer") {
      const owner = answerTurn.get(entry.id);
      const attached = owner ? tails.get(owner) : undefined;
      if (owner && attached) {
        items.push(...attached);
        tails.delete(owner);
      }
    }
    const next = after.get(entry.id);
    if (next) items.push(next);
  }
  for (const remaining of tails.values()) items.push(...remaining);
  return items.filter(item=>item.kind!=="work" || item.steps.length>0);
}

function taskStatus(card: Extract<AgentCard,{type:"task"|"result"}>) {
  const progress = card.task?.progress;
  if (card.type !== "task" || progress == null) return card.state;
  if (typeof progress === "string" || typeof progress === "number") return String(progress);
  if (typeof progress === "object" && !Array.isArray(progress)) {
    return [progress.stage, progress.progress].filter(value => typeof value === "string" || typeof value === "number").join(" · ") || card.state;
  }
  return card.state;
}

export function chatFromSnapshot(snapshot: ConversationSnapshot, models: ModelChoice[]): Chat {
  const c = snapshot.conversation, lastTurn = snapshot.turns.at(-1);
  return {id:c.id,title:c.title,activity:activity(c,lastTurn?.state === "failed"),items:chatItems(snapshot),
    queued:c.queued ?? [], choices:{model:c.modelId ?? "",thinking:String(c.thinking?.effort ?? models.find(m => m.id === c.modelId)?.defaultLevel ?? ""),
      plan:c.planMode ?? false,subagents:c.childrenEnabled,permission:c.permission},
    context:{used:c.context?.providerInputTokens ?? c.context?.estimatedInputTokens ?? 0, window:c.context?.window ?? models.find(m=>m.id === c.modelId)?.window ?? 0},
    tasks:snapshot.cards.flatMap(card => card.type === "task" || card.type === "result" ? [{
      id:card.callId,title:card.title,module:card.action.split(".")[0],state:card.type === "task" ? "running" : card.state === "completed" ? "done" : "failed",now:taskStatus(card),target:card.openTarget ?? undefined,
    }] : [])};
}

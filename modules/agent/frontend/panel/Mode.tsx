import { usePanelBack } from "@talyx/sdk";
import { t } from "../i18n";
import { useState } from "react";
import { TxSegmented, type ModuleContext } from "@talyx/sdk";
import { ChatPanel } from "../chat/ChatPanel";
import { BotPanel } from "../bot/BotPanel";
import { useAgentModeNavigation } from "../navigation";

/* Chats and bots in one panel, switched like Claude's desktop app switches
   Chat and Code: two separate lists, never mixed. Two Agent panels side by
   side can show one each. The platform's module picker offers one panel per
   module, so this needs no platform change. The panel remembers its side. */

export type Mode = "chats" | "bots";

export function ModeSwitch({ mode, onMode }: { mode: Mode; onMode: (mode: Mode) => void }) {
  return <TxSegmented label={t("Chats or bots")} size="sm" value={mode} onChange={onMode}
    options={[{ value: "chats", label: t("Chats") }, { value: "bots", label: t("Bots") }]} />;
}

export interface PanelState { mode?: Mode; conversationId?: string; objectId?: string; botLineId?: string }
export function AgentMode({ctx,initial,onState}: {ctx:ModuleContext;initial:PanelState;onState(next:PanelState):void}) {
  const [mode,setMode] = useState<Mode>(initial.mode ?? (initial.botLineId ? "bots" : "chats"));
  const [selected,setSelected] = useState(initial.conversationId ?? initial.objectId);
  const [botLine,setBotLine] = useState(initial.botLineId);
  useAgentModeNavigation(ctx, state => {
    const nextMode: Mode = state.mode ?? (state.botLineId ? "bots" : "chats");
    setMode(nextMode);
    if (state.conversationId) setSelected(state.conversationId);
    if (state.botLineId) setBotLine(state.botLineId);
    onState({ mode: nextMode, conversationId: state.conversationId ?? selected, botLineId: state.botLineId ?? botLine });
  });
  const switchMode = (next: Mode) => {
    setMode(next);
    onState({mode:next,conversationId:selected,botLineId:botLine});
  };
  usePanelBack(ctx, () => {
    if (mode !== "bots") return false;
    switchMode("chats");
    return true;
  });
  const control = <ModeSwitch mode={mode} onMode={switchMode} />;
  return mode === "chats" ? <ChatPanel ctx={ctx} initial={selected} mode={control} onSelect={id => {
    setSelected(id ?? undefined);onState({mode,conversationId:id ?? undefined,botLineId:botLine});
  }} /> : <BotPanel ctx={ctx} mode={control} initialLine={botLine} />;
}

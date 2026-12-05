import { useContext, useState } from "react";
import { ModuleContextProvider, TxButton, useTxToast, type ModuleContext } from "@talyx/sdk";
import { createClient } from "../../../agent/public/ts/types";
import { t } from "../i18n";

const finished = new Set(["completed", "failed", "cancelled", "interrupted"]);

export function ReviewRunButton({runId, state}: {runId: string; state: string}) {
  const ctx = useContext(ModuleContextProvider);
  return ctx && finished.has(state) ? <ReviewAction key={runId} ctx={ctx} runId={runId} /> : null;
}

function ReviewAction({ctx, runId}: {ctx: ModuleContext; runId: string}) {
  const [pending, setPending] = useState(false);
  const [canUpdate, setCanUpdate] = useState(false);
  const toast = useTxToast();
  async function open(updateResearch = false) {
    setPending(true);
    try {
      const {conversationId, canUpdateResearch} = await createClient(ctx).review_quant_run({runId, updateResearch});
      setCanUpdate(canUpdateResearch);
      const panels = ctx.platform.panels;
      const [existing] = panels.list("agent.chat");
      if (existing) {
        await ctx.actions.call("agent.navigate_conversation", {state: {mode: "chats", conversationId}}, {target: existing});
        panels.activate(existing);
      } else {
        await panels.openTarget({module: "agent", panelType: "chat", objectId: conversationId});
      }
      toast({tone: "done", title: t("Opened the Agent analysis"),
        detail: canUpdateResearch ? t("This analysis predates news and filings. You can update it here.") : undefined});
    } catch (error) {
      toast({title: t("Could not open the run analysis"), detail: error instanceof Error ? error.message : String(error)});
    } finally {
      setPending(false);
    }
  }
  return <><TxButton variant="primary" size="sm" loading={pending} onClick={e => {e.stopPropagation(); void open();}}
    onDoubleClick={e => e.stopPropagation()} onKeyDown={e => {if (e.key === "Enter" || e.key === " ") e.stopPropagation();}}>
    {t("Analyze with Agent")}</TxButton>
    {canUpdate && <TxButton size="sm" disabled={pending} onClick={e => {e.stopPropagation(); void open(true);}}
      onDoubleClick={e => e.stopPropagation()} onKeyDown={e => {if (e.key === "Enter" || e.key === " ") e.stopPropagation();}}>
      {t("Update with news and filings")}</TxButton>}</>;
}

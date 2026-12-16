/* A run's data notes: facts about its data that affect this result (missing names, stale feeds, truncation),
   folded behind one quiet button in the run's head, shared across Quant pages. */
import { t } from "../i18n";
import { useState } from "react";
import { TxButton, TxIcon, TxPopover } from "@talyx/sdk";
import "./datanotes.css";

export function DataNotes({notes}: {notes: string[]}) {
  const [open, setOpen] = useState(false);
  if (!notes.length) return null;
  return <TxPopover open={open} onOpenChange={setOpen} label={t("Data notes")} size="standard"
    trigger={<TxButton variant="quiet" size="sm" className="qx-datanotes">{notes.length === 1 ? t("1 data note") : t("{notesCount} data notes", { notesCount: notes.length })}<TxIcon name="chevron" /></TxButton>}>
    <ul className="qx-notelist">{notes.map((note, index) => <li key={index}>{note}</li>)}</ul>
  </TxPopover>;
}

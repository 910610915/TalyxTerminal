import { t } from "../i18n";
import { useState } from "react";
import { TxButton, TxIcon, TxIconButton, TxTextarea } from "@talyx/sdk";
import { Markdown } from "../cards/markdown";
import type { Bot, ExperienceFiles } from "./model";

interface BotExperienceViewProps {
  bot: Bot;
  file: "lessons" | "ledger";
  data: ExperienceFiles | null;
  canRollback: boolean;
  editing: boolean;
  onEditingChange(editing: boolean): void;
  onBack(): void;
  onRollback(): void;
  onOpenFolder(): void;
  onSave(content: string): void;
}

export function BotExperienceView({
  bot, file, data, canRollback, editing, onEditingChange, onBack, onRollback, onOpenFolder, onSave,
}: BotExperienceViewProps) {
  const [draft, setDraft] = useState("");
  const filePath = `${data?.displayPath ?? (bot.experienceFolder || "/workspace") + "/experience"}/${file}.md`;
  const markdown = file === "lessons" ? data?.lessonsMarkdown : data?.ledgerMarkdown;

  return <div className="bot-exp-file">
    <div className="bot-exp-file-head">
      <TxIconButton size="sm" icon="arrow-left" label={t("Back")} onClick={onBack} />
      <span className="bot-exp-path" title={filePath}>{filePath /* i18n-ignore: a path */}</span>
      <div className="bot-exp-file-actions">
        {canRollback && <TxButton size="sm" variant="quiet" onClick={onRollback}>{t("Rollback")}</TxButton>}
        <TxButton size="sm" variant="quiet" onClick={onOpenFolder}><TxIcon name="folder" />{t("Show in folder")}</TxButton>
        {editing
          ? <>
            <TxButton size="sm" variant="quiet" onClick={() => onEditingChange(false)}>{t("Cancel")}</TxButton>
            <TxButton size="sm" variant="primary" onClick={() => onSave(draft)}>{t("Save")}</TxButton>
          </>
          : <TxButton size="sm" variant="quiet" onClick={() => {
            setDraft(markdown ?? "");
            onEditingChange(true);
          }}><TxIcon name="edit" />{t("Edit")}</TxButton>}
      </div>
    </div>
    <div className="bot-exp-file-body chat-answer">
      {editing
        ? <TxTextarea className="bot-exp-editor" rows={20} value={draft} onChange={event => setDraft(event.target.value)} />
        : markdown?.trim()
          ? <Markdown text={markdown.replace(/<!--[\s\S]*?-->\s*/g, "")} renderers={{ reference: () => null, link: label => label }} />
          : <p className="bot-empty">{file === "lessons" ? t("No lessons recorded yet") : t("No ledger entries yet")}</p>}
    </div>
  </div>;
}

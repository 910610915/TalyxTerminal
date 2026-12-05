import { t } from "../i18n";
import { useEffect, useRef, useState, type MouseEvent, type ReactNode } from "react";
import {
  TxButton, TxContextMenu, TxIcon, TxIconButton, TxInput, TxMenu, TxSearch, type TxMenuItem,
} from "@talyx/sdk";
import { DragEdge, useDragWidth } from "../chat/resize";
import { Avatar, GroupAvatar, type Dot } from "./Avatar";
import type { Draft } from "./Create";
import { displayTime } from "./model";
import type { Bot, Entry, Group } from "./model";

export type BotView = { kind: "chat"; id: string } | { kind: "new-bot" } | { kind: "new-group" };

export const entryFacts = (entry: Entry) => (entry.kind === "bot" ? entry.bot : entry.group);

interface BotSidebarProps {
  mode?: ReactNode;
  bots: Bot[];
  groups: Group[];
  entries: Entry[];
  byId: Map<string, Bot>;
  sections: string[];
  view: BotView;
  current: string | null;
  draft: Draft;
  search: string;
  showHidden: boolean;
  onSearch(value: string): void;
  onShowHidden(value: boolean): void;
  onChoose(next: BotView): void;
  onOpenSettings(botId: string): void;
  onChangeBot(id: string, change: Partial<Bot>): void;
  onSetEntry(entry: Entry, change: Partial<Bot & Group>): void;
  onMutate(op: string, value: Record<string, unknown>): void;
  onDelete(entry: Entry): void;
}

export function BotSidebar({
  mode, bots, groups, entries, byId, sections, view, current, draft, search, showHidden,
  onSearch, onShowHidden, onChoose, onOpenSettings, onChangeBot, onSetEntry, onMutate, onDelete,
}: BotSidebarProps) {
  const [folded, setFolded] = useState<string[]>([]);
  const [menu, setMenu] = useState<{ id: string; x: number; y: number } | null>(null);
  const [renaming, setRenaming] = useState<string | null>(null);
  const [moreUnreads, setMoreUnreads] = useState(false);
  const sideWidth = useDragWidth("bot-list", 200, 420);
  const side = useRef<HTMLDivElement>(null);

  const match = (entry: Entry) => !search || entryFacts(entry).name.toLowerCase().includes(search.toLowerCase());
  const pinned = entries.filter(entry => entryFacts(entry).pinned && !entryFacts(entry).hidden && match(entry));
  const listed = entries
    .filter(entry => !entryFacts(entry).pinned && !entryFacts(entry).hidden && match(entry))
    .sort((a, b) => Date.parse(entryFacts(b).last.at) - Date.parse(entryFacts(a).last.at));
  const hidden = entries.filter(entry => entryFacts(entry).hidden && match(entry));
  const looks = (members: string[]) => members.flatMap(id => { const item = byId.get(id); return item ? [item.look] : []; });
  const dotOf = (entry: Entry): Dot => entry.kind === "bot" && entry.bot.state === "approval" ? "act" : entryFacts(entry).unread ? "unread" : undefined;

  // Grok Bot's "More unreads": a pill at the foot of the sidebar while an unread row is out of view below.
  const checkUnreads = () => {
    const element = side.current;
    if (!element) return;
    const bottom = element.getBoundingClientRect().bottom;
    setMoreUnreads(below(element, bottom).length > 0);
  };
  useEffect(() => {
    checkUnreads();
    const observer = new ResizeObserver(checkUnreads);
    if (side.current) observer.observe(side.current);
    return () => observer.disconnect();
  });

  const newSection = (entry?: Entry) => {
    let name = t("New section"), n = 2;
    while (sections.includes(name)) name = t("New section {number}", { number: n++ });
    onMutate("section", { name });
    if (entry) onSetEntry(entry, { section: name, pinned: false });
    setRenaming(`section:${name}`);
  };
  const entryMenu = (id: string): TxMenuItem[] => {
    const entry = entries.find(item => entryFacts(item).id === id);
    if (!entry) return [];
    const value = entryFacts(entry);
    return [
      ...entry.kind === "bot" ? [{ id: "settings", label: t("Settings"), icon: "settings" as const, onSelect: () => onOpenSettings(id) }] : [],
      { id: "rename", label: t("Rename"), icon: "edit", onSelect: () => setRenaming(id) },
      { id: "pin", label: value.pinned ? t("Unpin") : t("Pin"), icon: "bookmark", separated: true, onSelect: () => onSetEntry(entry, { pinned: !value.pinned }) },
      { id: "hide", label: value.hidden ? t("Show in sidebar") : t("Hide from sidebar"), icon: value.hidden ? "eye" : "eye-off", onSelect: () => onSetEntry(entry, { hidden: !value.hidden }) },
      ...entry.kind === "bot" ? [{ id: "pause", label: entry.bot.state === "paused" ? t("Resume") : t("Pause"), icon: entry.bot.state === "paused" ? "play" as const : "pause" as const,
        onSelect: () => onChangeBot(id, { state: entry.bot.state === "paused" ? "idle" : "paused" }) }] : [],
      // Grok Bot's "Move to": the user's sections, the unnamed rest, or a new section
      ...sections.map((section, index) => ({ id: `move-${section}`, label: section, icon: "folder" as const, group: index === 0 ? t("Move to") : undefined, separated: index === 0,
        checked: value.section === section && !value.pinned, onSelect: () => onSetEntry(entry, { section, pinned: false }) })),
      { id: "move-none", label: t("No section"), icon: "minus", group: sections.length ? undefined : t("Move to"), separated: !sections.length, checked: !value.section && !value.pinned,
        onSelect: () => onSetEntry(entry, { section: "", pinned: false }) },
      { id: "move-new", label: t("New section…"), icon: "plus", onSelect: () => newSection(entry) },
      { id: "delete", label: entry.kind === "bot" ? t("Delete bot…") : t("Delete group…"), icon: "trash", tone: "danger" as const, separated: true, onSelect: () => onDelete(entry) },
    ];
  };
  const sectionMenu = (section: string): TxMenuItem[] => [
    { id: "rename", label: t("Rename section"), icon: "edit", onSelect: () => setRenaming(`section:${section}`) },
    { id: "delete", label: t("Delete section"), icon: "trash", tone: "danger", separated: true, onSelect: () => onMutate("section", { old: section }) },
  ];
  const rename = (id: string, name: string) => {
    if (name.trim()) onMutate("patch", { id, changes: { name: name.trim() } });
    setRenaming(null);
  };
  const renameSection = (from: string, to: string) => {
    const name = to.trim();
    if (name && name !== from && !sections.includes(name)) onMutate("section", { old: from, name });
    setRenaming(null);
  };
  /** The "…" on a sidebar entry, shown on hover like Grok Bot's and Codex's. */
  const more = (id: string, name: string) => <span className="bot-more"><TxMenu label={name} align="end" items={entryMenu(id)}
    trigger={<TxIconButton size="sm" icon="more" label={t("More for {name}", { name })} />} /></span>;
  const context = (id: string) => (event: MouseEvent) => { event.preventDefault(); setMenu({ id, x: event.clientX, y: event.clientY }); };

  const row = (entry: Entry) => {
    const value = entryFacts(entry);
    const picture = entry.kind === "bot" ? <Avatar look={entry.bot.look} state={entry.bot.state} dot={dotOf(entry)} /> : <GroupAvatar looks={looks(entry.group.members)} dot={dotOf(entry)} />;
    if (renaming === value.id) return <div key={value.id} className="bot-entry bot-renaming">{picture}
      <TxInput autoFocus defaultValue={value.name} aria-label={t("Name")} className="bot-rename"
        onBlur={event => rename(value.id, event.target.value)} onKeyDown={event => { if (event.key === "Enter") rename(value.id, event.currentTarget.value); if (event.key === "Escape") setRenaming(null); }} />
    </div>;
    return <div key={value.id} className="bot-entry">
      <TxButton variant="row" className="bot-row" aria-current={value.id === current || undefined} data-unread={value.unread || undefined}
        title={value.name} onClick={() => onChoose({ kind: "chat", id: value.id })} onContextMenu={context(value.id)}>
        {picture}
        <span className="bot-row-copy">
          <span className="bot-row-top"><span className="bot-row-name">{value.name}</span><span className="bot-row-time">{displayTime(value.last.at)}</span></span>
          <span className="bot-row-bottom"><span className="bot-row-text">{value.last.text.replace(/\[\[ref:([^\]]+)\]\]/g, (_, id: string) => "@" + (byId.get(id)?.name ?? id))}</span></span>
        </span>
      </TxButton>
      {more(value.id, value.name)}
    </div>;
  };
  /** The entry for what is being made, selected while its page is open, like Grok Bot's "New Bot" row. */
  const making = view.kind !== "chat" && <div className="bot-entry">
    <TxButton variant="row" className="bot-row" aria-current>
      {view.kind === "new-bot" ? <Avatar look={draft.look} /> : <span className="bot-new-mark"><TxIcon name="messages" /></span>}
      <span className="bot-row-copy"><span className="bot-row-top"><span className="bot-row-name">
        {view.kind === "new-bot" ? draft.name || (bots.length ? t("New bot") : t("Create your first bot")) : t("New group")}</span></span></span>
    </TxButton>
  </div>;

  const unsectioned = listed.filter(entry => !entryFacts(entry).section || !sections.includes(entryFacts(entry).section!));
  const nothingMatches = search && !pinned.length && !listed.length && !hidden.length;

  return <>
    <aside className="bot-side" aria-label={t("Bots and groups")} style={{ width: sideWidth.width ?? undefined }}>
      <DragEdge side="right" label={t("Resize the bot list")} drag={sideWidth} />
      {mode && <div className="bot-mode">{mode}</div>}
      <div className="bot-side-head">
        <TxSearch className="bot-search" value={search} onValueChange={onSearch} placeholder={t("Search")} />
        <TxMenu label={t("New")} align="end" items={[
          { id: "bot", label: t("New bot"), icon: "plus", onSelect: () => onChoose({ kind: "new-bot" }) },
          { id: "group", label: t("New group"), icon: "messages", onSelect: () => onChoose({ kind: "new-group" }) },
          { id: "section", label: t("New section"), icon: "list", separated: true, onSelect: () => newSection() },
        ]} trigger={<TxIconButton size="sm" icon="plus" label={t("New")} className="bot-new" />} />
      </div>
      <div className="bot-side-wrap">
        <div className="bot-side-body" ref={side} onScroll={checkUnreads}>
          {making}
          {nothingMatches && <p className="bot-side-none">{t("No bots or groups match “{query}”", { query: search })}</p>}
          {!bots.length && !groups.length && view.kind !== "chat" && <p className="bot-side-none bot-side-empty">{t("No chats yet")}</p>}
          {pinned.length > 0 && <div className="bot-pins">{pinned.map(entry => {
            const value = entryFacts(entry);
            return <div key={value.id} className="bot-entry bot-pin-entry">
              <TxButton variant="row" className="bot-pin" aria-current={value.id === current || undefined} data-unread={value.unread || undefined} title={value.name}
                onClick={() => onChoose({ kind: "chat", id: value.id })} onContextMenu={context(value.id)}>
                {entry.kind === "bot" ? <Avatar look={entry.bot.look} size="lg" state={entry.bot.state} dot={dotOf(entry)} /> : <GroupAvatar looks={looks(entry.group.members)} dot={dotOf(entry)} />}
                <span className="bot-pin-name">{value.name}</span>
              </TxButton>
              {more(value.id, value.name)}
            </div>;
          })}</div>}
          {unsectioned.length > 0 && <div className="bot-rows">{unsectioned.map(row)}</div>}
          {sections.map(section => {
            const rows = listed.filter(entry => entryFacts(entry).section === section);
            if (search && !rows.length) return null;
            const isFolded = folded.includes(section);
            return <section key={section} className="bot-section" aria-label={section}>
              {renaming === `section:${section}`
                ? <TxInput autoFocus defaultValue={section} aria-label={t("Section name")} className="bot-section-rename"
                  onBlur={event => renameSection(section, event.target.value)}
                  onKeyDown={event => { if (event.key === "Enter") renameSection(section, event.currentTarget.value); if (event.key === "Escape") setRenaming(null); }} />
                : <div className="bot-section-head">
                  <TxButton variant="row" size="sm" className="bot-section-toggle" aria-expanded={!isFolded}
                    onClick={() => setFolded(all => isFolded ? all.filter(item => item !== section) : [...all, section])}>
                    <span className="bot-section-title">{section}</span><span className="bot-fold-indicator"><TxIcon name={isFolded ? "chevron" : "chevron-down"} /></span>
                  </TxButton>
                  <span className="bot-section-more"><TxMenu label={section} align="end" items={sectionMenu(section)} trigger={<TxIconButton size="sm" icon="more" label={t("More for {section}", { section })} />} /></span>
                </div>}
              {!isFolded && rows.length > 0 && <div className="bot-rows">{rows.map(row)}</div>}
            </section>;
          })}
          {hidden.length > 0 && <div className="bot-hidden">
            <TxButton variant="row" size="sm" className="bot-hidden-head" title={t("Hidden bots")} aria-expanded={showHidden} onClick={() => onShowHidden(!showHidden)}>
              <span>{t("Hidden bots")}</span><span className="bot-row-time">{hidden.length}</span>
            </TxButton>
            {showHidden && <div className="bot-rows">{hidden.map(row)}</div>}
          </div>}
        </div>
        {moreUnreads && <div className="bot-more-unreads"><TxButton size="sm" variant="quiet" onClick={() => {
          const element = side.current!;
          below(element, element.getBoundingClientRect().bottom)[0]?.scrollIntoView({ block: "center", behavior: "smooth" });
        }}><TxIcon name="arrow-down" />{t("More unreads")}</TxButton></div>}
      </div>
    </aside>
    {menu && <TxContextMenu open onOpenChange={open => { if (!open) setMenu(null); }} point={{ x: menu.x, y: menu.y }} label={t("Bot")} items={entryMenu(menu.id)} />}
  </>;
}

/** Unread entries whose middle is below `bottom` (the list's lower edge on screen). */
function below(list: HTMLElement, bottom: number): HTMLElement[] {
  return [...list.querySelectorAll<HTMLElement>("[data-unread]")].filter(row => { const box = row.getBoundingClientRect(); return box.top + box.height / 2 > bottom; });
}

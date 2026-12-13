import { t } from "../i18n";

interface Page<T> { items: T[]; total?: number | null; nextCursor?: string | null }

/** Finish a bounded public projection without mixing two revisions of the list. */
export async function allPages<T>(read: (cursor?: string) => Promise<Page<T>>): Promise<T[]> {
  const first = await read();
  const items = [...first.items];
  let cursor = first.nextCursor;
  const seen = new Set<string>();
  while (cursor) {
    if (seen.has(cursor)) throw new Error(t("The list changed. Reload and try again."));
    seen.add(cursor);
    const page = await read(cursor);
    if (page.total !== first.total) throw new Error(t("The list changed. Reload and try again."));
    items.push(...page.items);
    cursor = page.nextCursor;
  }
  if (first.total != null && items.length !== first.total) throw new Error(t("The list changed. Reload and try again."));
  return items;
}

export function selectRun<T extends {id: string}>(list: T[], id?: string): T | null {
  return id === undefined ? list[0] ?? null : list.find(row => row.id === id) ?? null;
}

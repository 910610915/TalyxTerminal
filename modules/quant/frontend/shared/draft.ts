import { createContext, createElement, useContext, useLayoutEffect, useMemo, useRef, type ReactNode } from "react";
import { ContractError } from "@talyx/sdk";
import { t } from "../i18n";
import type { Api, ObjectDetail, ResearchPatch } from "../objects";

export type Flush = () => boolean | Promise<boolean>;
export const FlushContext = createContext<{current: Flush | null} | null>(null);

export type DraftFailureKind = "conflict" | "validation" | "write";

export function isConflictError(reason: unknown): boolean {
  return reason instanceof ContractError && reason.code === "conflict";
}

export function draftFailureKind(reason: unknown): DraftFailureKind {
  if (isConflictError(reason)) return "conflict";
  if (reason instanceof ContractError && reason.code === "invalid_input") return "validation";
  return "write";
}

/** The field already shows its own explanation and is focused by checkFields. */
class FieldError extends Error {}
export function draftFailureMessage(reason: unknown): string | null {
  if (reason instanceof FieldError) return null;
  return reason instanceof Error ? reason.message : String(reason);
}

function combine(before: ResearchPatch | null, patch: ResearchPatch): ResearchPatch {
  const next = {...before, ...patch};
  // A mode/method change replaces its whole parameter set, including removals.
  if (before?.params && patch.params &&
      (!("objective" in patch.params) || before.params.objective === patch.params.objective)) {
    next.params = {...before.params, ...patch.params};
  }
  if (before?.libraryInputs && patch.libraryInputs) {
    next.libraryInputs = {...before.libraryInputs, ...patch.libraryInputs};
  }
  return next;
}

/** One writer per open object. Never advance a dirty baseline from a change event. */
export class Draft {
  private pending: ResearchPatch | null = null;
  private saving: Promise<ObjectDetail> | null = null;
  private timer?: ReturnType<typeof setTimeout>;
  private error: unknown = null;
  private operation: Promise<unknown> | null = null;
  private invalid: string | null = null;
  private revision = 0;

  constructor(private base: ObjectDetail, private api: Api,
    private saved: (value: ObjectDetail) => void, private fail: (reason: unknown) => void) {}

  private fields = new Set<() => string>();
  get dirty() { return !!(this.pending || this.saving || this.operation || this.invalid || this.fields.size); }

  /** Invalid text lives in its editor. Never submit the old, valid object behind it. */
  invalidField(reveal: () => string) {
    this.fields.add(reveal);
    return () => { this.fields.delete(reveal); };
  }

  private checkFields() {
    const first = this.fields.values().next();
    if (first.done) return;
    throw new FieldError(t("Check the value of {field}.", {field: first.value()}));
  }

  refresh(next: ObjectDetail) {
    if (!this.dirty && next.version >= this.base.version) this.base = next;
  }

  change = (patch: ResearchPatch, invalid: string | null = null) => {
    this.revision++;
    this.pending = combine(this.pending, patch);
    if (patch.params) this.invalid = invalid;
    // A new user edit recovers from non-conflict validation/write failures automatically;
    // version conflicts require explicit user resolution.
    if (this.error !== null && !isConflictError(this.error)) this.error = null;
    clearTimeout(this.timer);
    if (!this.invalid && !this.error) this.timer = setTimeout(() => void this.persist().catch(this.fail), 360);
  };

  private async drain(): Promise<ObjectDetail> {
    while (this.pending) {
      if (this.invalid) throw new Error(this.invalid);
      const patch: ResearchPatch = this.pending;
      const rev = this.revision;
      this.pending = null;
      try {
        this.base = await this.api.settings(this.base, patch);
      } catch (reason) {
        this.pending = combine(patch, this.pending ?? {});
        if (this.revision !== rev && !isConflictError(reason)) {
          clearTimeout(this.timer);
          continue;
        }
        this.error = reason;
        throw reason;
      }
    }
    this.error = null;
    this.saved(this.base);
    return this.base;
  }

  private async persist(): Promise<ObjectDetail> {
    clearTimeout(this.timer);
    if (this.operation) await this.operation;
    if (this.error) throw this.error;
    if (!this.saving && this.pending) {
      this.saving = this.drain().finally(() => { this.saving = null; });
    }
    return this.saving ?? this.base;
  }

  flush = async (): Promise<ObjectDetail> => {
    this.checkFields();
    const saved = await this.persist();
    this.checkFields();
    return saved;
  };

  get failed() {return this.error !== null;}
  get failureKind(): DraftFailureKind | null { return this.error === null ? null : draftFailureKind(this.error); }
  get snapshot() {return this.pending;}
  get baseline() {return this.base;}

  async reload() {
    const version = this.revision;
    const fresh = await this.api.read(this.base.id);
    if (version !== this.revision || this.saving || this.operation) throw new Error(t("Another edit is in progress."));
    this.error = this.pending = this.invalid = null;
    this.base = fresh;
    this.saved(fresh);
  }

  retry = () => {
    this.error = null;
    return this.flush();
  };

  leave: Flush = () => !this.dirty || this.flush().then(() => true, reason => {this.fail(reason); return false;});

  /** Transformations run only on a confirmed baseline and are never silently retried. */
  async transform<T>(action: (base: ObjectDetail) => Promise<T>, updated?: (result:T) => ObjectDetail) {
    const base = await this.flush();
    if (this.operation || this.pending || this.saving) throw new Error(t("Another edit is in progress."));
    const request = (async () => {
      const result = await action(base);
      this.base = updated ? updated(result) : await this.api.read(base.id);
      return result;
    })();
    this.operation = request;
    let result: T;
    try { result = await request; }
    finally { this.operation = null; }
    if (!this.pending) this.saved(this.base);
    return result;
  }

  save = async (patch: ResearchPatch) => {
    // A failed picker Apply belongs to the picker. Cancelling it must not leave
    // the rejected selection in the background autosave queue.
    if (patch.data) return this.transform(base => this.api.settings(base, patch), result => result);
    this.checkFields();
    this.change(patch);
    return this.flush();
  };

  apply = (runId: string, cell?: number | null) => this.transform(base => this.api.apply(runId, base, cell));
}

export const FieldContext = createContext<{draft: Draft; reveal(): void} | null>(null);
export function DraftFields({draft, reveal, children}: {draft: Draft; reveal(): void; children: ReactNode}) {
  const revealRef = useRef(reveal);
  revealRef.current = reveal;
  const value = useMemo(() => ({draft, reveal: () => revealRef.current()}), [draft]);
  return createElement(FieldContext.Provider, {value}, children);
}

export function useDraft(detail: ObjectDetail, api: Api, onDetail: (value: ObjectDetail) => void,
                         fail: (reason: unknown) => void) {
  const host = useContext(FlushContext);
  const callbacks = useRef({onDetail, fail});
  callbacks.current = {onDetail, fail};
  const draft = useMemo(
    () => new Draft(detail, api, value => callbacks.current.onDetail(value), reason => callbacks.current.fail(reason)),
    [detail.id, api],
  );
  useLayoutEffect(() => {draft.refresh(detail);}, [draft, detail]);
  useLayoutEffect(() => {
    if (!host) return;
    host.current = draft.leave;
    return () => { if (host.current === draft.leave) host.current = null; };
  }, [draft, host]);
  return draft;
}

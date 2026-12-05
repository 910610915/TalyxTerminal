import { signalValue, type Json, type ModuleWorkspaceContext, type WorkspaceIdentity, type WorkspaceSaved } from "@talyx/sdk";

const copy = <T,>(value: T): T => JSON.parse(JSON.stringify(value)) as T;
type SignalSource<T> = { get(): T; watch(callback: (value: T) => void): () => void };

export const DEFAULT_SAVE_HOOK_TIMEOUT_MS = 15_000;

async function withTimeout<T>(work: Promise<T>, timeoutMs: number): Promise<T> {
  if (!(timeoutMs > 0) || !Number.isFinite(timeoutMs)) return work;
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([
      work,
      new Promise<never>((_, reject) => {
        timer = setTimeout(() => reject(new Error(`Save timed out after ${timeoutMs} ms`)), timeoutMs);
      }),
    ]);
  } finally {
    if (timer !== undefined) clearTimeout(timer);
  }
}

/** The open workspace this window shows, and the modules' hooks run after it is saved. */
export class WorkspaceContextRuntime {
  readonly identity = signalValue<WorkspaceIdentity | null>(null);
  private savedHooks = new Map<string, Set<(saved: WorkspaceSaved) => Promise<void>>>();

  constructor(private readonly hookTimeoutMs: number = DEFAULT_SAVE_HOOK_TIMEOUT_MS) {}

  bind(identity: WorkspaceIdentity): void { this.identity.set(copy(identity)); }
  onSaved(owner: string, hook: (saved: WorkspaceSaved) => Promise<void>): () => void {
    let hooks = this.savedHooks.get(owner);
    if (!hooks) { hooks = new Set(); this.savedHooks.set(owner, hooks); }
    hooks.add(hook);
    return () => { hooks!.delete(hook); };
  }
  /** After a Save each module persists what it captured: each of its panels' own state, as its captureState gave it
      (the saved panels are `module:<owner>` envelopes around that state). Runs every module so successful ones keep
      their persisted state; if any fail, throws a combined error naming every failed module and reason. */
  async saved(
    input: { workspaceId: string; snapshotId: string; panels: ReadonlyArray<{ kind: string; state: unknown }> },
    displayName?: (owner: string) => string,
  ): Promise<void> {
    const failures: Array<{ owner: string; reason: string }> = [];
    for (const [owner, hooks] of this.savedHooks) {
      const panels = input.panels
        .filter(panel => panel.kind === `module:${owner}`)
        .map(panel => {
          const raw = panel.state;
          const inner = raw && typeof raw === "object" && "state" in raw ? (raw as { state?: Json }).state ?? null : null;
          return copy(inner);
        });
      for (const hook of hooks) {
        try {
          await withTimeout(hook({ workspaceId: input.workspaceId, snapshotId: input.snapshotId, panels }), this.hookTimeoutMs);
        } catch (error) {
          const message = error instanceof Error ? error.message : String((error as { message?: unknown })?.message ?? error);
          failures.push({ owner, reason: message });
        }
      }
    }
    if (failures.length > 0) {
      const summary = failures
        .map(({ owner, reason }) => `${displayName ? displayName(owner) : owner}: ${reason}`)
        .join("; ");
      throw new Error(summary);
    }
  }
  context(owner: string, own: <T>(source: SignalSource<T>) => SignalSource<T>, observe: (release: () => void) => () => void): ModuleWorkspaceContext {
    return {
      identity: own({ get: () => copy(this.identity.get()), watch: callback => this.identity.watch(value => callback(copy(value))) }),
      onSaved: hook => observe(this.onSaved(owner, hook)),
    };
  }
}

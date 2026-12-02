import {
  cancelCodeAgent,
  getCodeAgentRunResult,
  resumeCodeAgent,
  streamCodeAgent,
  sendCodeAgentInput,
  type UserInputReceipt,
  type CodeAgentMode,
  type CodeAgentStreamEvent,
  type CodeAgentToolCall,
  type ContextState,
  type ContextUsage,
  type ConversationMessage,
  type PermissionMode,
  type ReasoningEffort,
  type StreamHandlers,
  type TaskLedgerEntry,
  type WorkflowInput,
} from "../api/codeAgent";
import { toWireResource, type ResourceAttachment } from "../api/resources";
import type { AgentTurnData, FileEntry, RunControlState, Turn } from "./types";
import { latestUserTaskLabel } from "./taskHistory";
import { isAcceptedAnswer } from "./answerLifecycle";
import { HELPNET_TRANSPORT } from "../api/helpnet";

/**
 * Background run manager.
 *
 * The SSE reader for a chat run lives here — keyed by session id — NOT inside a
 * React hook. That is the whole point: when you switch chats, the React view
 * detaches but the reader keeps running and keeps accumulating its events into
 * this store. Returning to the chat re-attaches the view to the already-running
 * (or already-finished) snapshot.
 *
 * Why not "park and resume"? The backend resume endpoint 409s on a run that is
 * still `running` (it is only resumable once interrupted/terminal), and a client
 * disconnect *stops* the synchronous server generator (GeneratorExit ->
 * journal.finish(interrupted=True)). So the only way to truly continue in the
 * background is to never drop the reader. This manager is that kept-alive reader.
 */

const nid = () => `t${crypto.randomUUID()}`;

/** The accumulating, renderable state of one run. Mirrors what useAgentRun
 *  used to hold in React state, but lives outside React so it survives view
 *  detach. */
export type RunSnapshot = {
  turns: Turn[];
  running: boolean;
  runControlState: RunControlState;
  cancelError: string | null;
  taskLedger: TaskLedgerEntry[];
  contextUsage: ContextUsage | null;
  contextState: ContextState | null;
  /** True once a live usage/compaction event set the real meter, so a seed
   *  never clobbers it. */
  usageSeeded: boolean;
};

type Listener = () => void;

/** Persist hook: called when a run finishes (even off-screen) so the session
 *  is saved to the sidebar/storage without needing the view attached. */
export type PersistFn = (snapshot: RunSnapshot) => void;

type RunEntry = {
  /** Immutable private context; never registers a main-chat persistence hook. */
  helpnetDevice?: string;
  lastStoppedRunId?: string;
  snapshot: RunSnapshot;
  abort: AbortController | null;
  runId: string | null;
  runReady?: boolean;
  resuming?: boolean;
  startError?: Error;
  /** Agent turn id currently being streamed into. */
  activeAgentId: string | null;
  listeners: Set<Listener>;
  persist: PersistFn | null;
  /** Guards a duplicate persist when `done` fires and the view also reacts. */
  persistedAtDone: boolean;
  /** Mode of the in-flight run. */
  lastMode: CodeAgentMode | null;
  pendingInput?: { runId: string; requestId: string; text: string };
  cancellation?: Promise<void>;
};

type CodeAgentDoneEvent = Extract<CodeAgentStreamEvent, { type: "done" }>;

function acceptedWorkflowInput(call: CodeAgentToolCall): WorkflowInput | undefined {
  const input = call.workflow_input;
  if (call.tool !== "ask_user" || call.ok !== true || !input
    || typeof input.request_id !== "string" || !input.request_id.trim()
    || typeof input.question !== "string" || !input.question.trim()
    || typeof input.answer !== "string" || !input.answer.trim()) return undefined;
  return { request_id: input.request_id, question: input.question, answer: input.answer };
}

/** Ledger lines for a terminal `done`. Pure (exported for unit tests): the
 * task-outcome line as before, plus — ONLY on a non-solved terminal that
 * carries the server-derived `next_milestone` — an explicit
 * «Следующий шаг: …» line so an honest partial tells the user what remains. */
export function doneLedgerEntries(
  e: CodeAgentDoneEvent,
  action: string = e.stop_reason,
): TaskLedgerEntry[] {
  const cs = e.completion_status;
  const answerComplete = !e.answer_status || e.answer_status === "complete";
  const solved = answerComplete && (
    cs === "confirmed" || ((!cs || cs === "none") && e.ok && e.stop_reason === "answer")
  );
  const ledgerType = solved ? "final" : !e.ok || cs === "failed" ? "error" : "partial";
  const ledgerResult =
    e.error || (
      e.answer_status === "needs_input"
        ? "нужно уточнение пользователя"
        : e.answer_status === "degraded"
          ? "ответ с ограничениями"
          : solved
            ? "completed"
            : cs && cs !== "none"
              ? `задача: ${cs} (не solved)`
              : e.stop_reason
    );
  const entries: TaskLedgerEntry[] = [
    { timestamp: Date.now(), type: ledgerType, action, result: ledgerResult },
  ];
  if (!solved && e.next_milestone) {
    entries.push({
      timestamp: Date.now(),
      type: "partial",
      action: "next_milestone",
      result: `Следующий шаг: ${e.next_milestone}`,
    });
  }
  return entries;
}

const _runs = new Map<string, RunEntry>();

function contextUsageFromState(state: ContextState | null): ContextUsage | null {
  if (!state) return null;
  const direct = state as Partial<ContextUsage>;
  if (
    typeof direct.current_tokens === "number" &&
    typeof direct.reserved_output_tokens === "number" &&
    typeof direct.ctx_size === "number" &&
    typeof direct.percent === "number" &&
    typeof direct.free_tokens === "number" &&
    direct.breakdown &&
    typeof direct.breakdown === "object"
  ) {
    return direct as ContextUsage;
  }
  return state.last_context_usage || null;
}

function withUsageState(state: ContextState | null, usage: ContextUsage): ContextState {
  return { ...(state || {}), ...usage, last_context_usage: usage };
}

function emptySnapshot(state: ContextState | null = null): RunSnapshot {
  const contextUsage = contextUsageFromState(state);
  return {
    turns: [],
    running: false,
    runControlState: "idle",
    cancelError: null,
    taskLedger: [],
    contextUsage,
    contextState: state,
    usageSeeded: contextUsage != null,
  };
}

function ensureEntry(sessionId: string): RunEntry {
  let entry = _runs.get(sessionId);
  if (!entry) {
    entry = {
      snapshot: emptySnapshot(),
      abort: null,
      runId: null,
      lastMode: null,
      activeAgentId: null,
      listeners: new Set(),
      persist: null,
      persistedAtDone: false,
    };
    _runs.set(sessionId, entry);
  }
  return entry;
}

function notify(entry: RunEntry): void {
  for (const fn of entry.listeners) fn();
}

/** A run that just stopped running, for listeners outside any one chat (the companion's signal). */
export type FinishedRun = { sessionId: string; snapshot: RunSnapshot; durationMs: number; helpnet: boolean };
const _startedAt = new WeakMap<RunEntry, number>();
const _finishListeners = new Set<(run: FinishedRun) => void>();

/** Called once per run when it stops running (answered, failed or stopped). */
export function onRunFinished(listener: (run: FinishedRun) => void): () => void {
  _finishListeners.add(listener);
  return () => { _finishListeners.delete(listener); };
}

function runFinished(entry: RunEntry): void {
  const started = _startedAt.get(entry);
  _startedAt.delete(entry);
  if (started === undefined || !_finishListeners.size) return;
  // The entry may have been re-keyed since it started; its current key is the session.
  const sessionId = [..._runs].find(([, candidate]) => candidate === entry)?.[0];
  if (!sessionId) return;
  const run = { sessionId, snapshot: entry.snapshot, durationMs: Date.now() - started, helpnet: Boolean(entry.helpnetDevice) };
  for (const listener of _finishListeners) {
    try { listener(run); } catch { /* a listener never breaks the run */ }
  }
}

/** Replace the snapshot (immutably) and notify subscribers. */
function update(entry: RunEntry, fn: (s: RunSnapshot) => RunSnapshot): void {
  const wasRunning = entry.snapshot.running;
  entry.snapshot = fn(entry.snapshot);
  notify(entry);
  if (!wasRunning && entry.snapshot.running) _startedAt.set(entry, Date.now());
  else if (wasRunning && !entry.snapshot.running) runFinished(entry);
}

function patchAgent(
  entry: RunEntry,
  agentId: string,
  fn: (a: AgentTurnData) => AgentTurnData,
): void {
  update(entry, (s) => ({
    ...s,
    turns: s.turns.map((t) => (t.kind === "agent" && t.id === agentId ? fn(t) : t)),
  }));
}

// ── Public read API (consumed by useAgentRun via useSyncExternalStore) ──────

export function getSnapshot(sessionId: string): RunSnapshot {
  return _runs.get(sessionId)?.snapshot ?? EMPTY;
}
const EMPTY = emptySnapshot();

export function subscribe(sessionId: string, listener: Listener): () => void {
  const entry = ensureEntry(sessionId);
  entry.listeners.add(listener);
  return () => {
    entry.listeners.delete(listener);
    // Keep finished/idle entries with no listeners from leaking forever, but
    // never drop one that is still running in the background.
    // Private journals may lag a confirmed Stop. Keep the device cache across
    // view detach so an unavailable poll cannot erase output before coverage.
    if (!entry.helpnetDevice && entry.listeners.size === 0 && !entry.snapshot.running && entry.runId == null
      && !entry.snapshot.turns.some(turn => turn.kind === "agent" && turn.recoveryAttempt !== undefined)) {
      _runs.delete(sessionId);
    }
  };
}

export function isRunning(sessionId: string): boolean {
  const snapshot = _runs.get(sessionId)?.snapshot;
  return Boolean(snapshot && (snapshot.running || stopUnconfirmed(snapshot)));
}

function stopUnconfirmed(snapshot: RunSnapshot): boolean {
  return snapshot.runControlState === "stopping" || snapshot.runControlState === "cancel_failed";
}

/** Register where a finished run should be persisted. Re-set whenever the
 *  active session's persist closure changes (it captures project/model). */
export function setPersist(sessionId: string, persist: PersistFn | null): void {
  if (sessionId.startsWith("helpnet:") && persist) throw new Error("Helpnet history belongs to the operator, not the main chat store.");
  ensureEntry(sessionId).persist = persist;
}

/** Reuse the canonical stream owner with the operator's immutable device scope. */
export function bindHelpnetScope(sessionId: string, device: string): void {
  if (!/^client-[a-f0-9]{24}$/.test(device) || sessionId !== `helpnet:${device}`) throw new Error("Invalid Helpnet run scope.");
  const entry = ensureEntry(sessionId);
  if ((entry.helpnetDevice && entry.helpnetDevice !== device) || entry.persist) throw new Error("Helpnet run scope cannot change.");
  entry.helpnetDevice = device;
}

function requireScope(sessionId: string, entry: RunEntry): void {
  if (sessionId.startsWith("helpnet:") && entry.helpnetDevice !== sessionId.slice(8)) throw new Error("Helpnet transport is not bound.");
}

/** Read-only replay through the SAME event projection as the live stream owner. */
export function projectHelpnetJournal(device: string, runId: string, events: CodeAgentStreamEvent[], resumable: boolean): RunSnapshot {
  const id = `helpnet-agent:${runId}`;
  const entry: RunEntry = { snapshot: { ...emptySnapshot(), running: true,
    turns: [{ kind: "agent", id, runId, text: "", toolCalls: [], running: true, answerState: "draft" }] },
    helpnetDevice: device, abort: null, runId, activeAgentId: id, listeners: new Set(), persist: null,
    persistedAtDone: false, lastMode: "code" };
  const lastDone = events.map(event => event.type).lastIndexOf("done");
  wire(entry, id, async handlers => {
    handlers.onRunId?.(runId);
    events.forEach((event, index) => { if (event.type !== "done" || index === lastDone) handlers.onEvent?.(event); });
  });
  return { ...entry.snapshot, running: false, runControlState: "idle", cancelError: null,
    turns: entry.snapshot.turns.map(turn => turn.kind === "agent" ? { ...turn, running: false,
      reasoningActive: false, resumable, answerState: turn.answerState === "accepted" ? "accepted" : "interrupted" } : turn) };
}

/** Hydration can adopt a remote control token, but never opens/resumes a stream. */
export function hydrateHelpnetSnapshot(sessionId: string, device: string, snapshot: RunSnapshot, remoteRunId?: string): void {
  bindHelpnetScope(sessionId, device);
  const entry = ensureEntry(sessionId);
  if (entry.abort || stopUnconfirmed(entry.snapshot)) return;
  const remote = remoteRunId && remoteRunId !== entry.lastStoppedRunId ? remoteRunId : null;
  entry.snapshot = { ...snapshot, running: Boolean(remote), runControlState: remote ? "running" : entry.snapshot.runControlState === "stopped" ? "stopped" : "idle" };
  entry.runId = remote;
  entry.activeAgentId = remote ? snapshot.turns.find(turn => turn.kind === "agent" && turn.runId === remote)?.id || null : null;
  entry.lastMode = "code";
  notify(entry);
}

// ── Seeding / restoring ─────────────────────────────────────────────────────

/** Seed (or reset) a session's snapshot — used when restoring a saved chat or
 *  clearing a fresh one. Never touches a session that is actively running. */
export function seed(
  sessionId: string,
  turns: Turn[],
  ledger: TaskLedgerEntry[] = [],
  state: ContextState | null = null,
): void {
  const entry = ensureEntry(sessionId);
  if (entry.snapshot.running || stopUnconfirmed(entry.snapshot)) return;
  const pendingStop = turns.find((t): t is AgentTurnData => t.kind === "agent"
    && Boolean(t.runId) && (t.runControlState === "stopping" || t.runControlState === "cancel_failed"));
  const contextUsage = contextUsageFromState(state);
  entry.snapshot = {
    turns,
    running: false,
    runControlState: pendingStop ? "cancel_failed" : "idle",
    cancelError: pendingStop ? pendingStop.cancelError || "Остановка не подтверждена. Повтори Stop." : null,
    taskLedger: ledger,
    contextUsage,
    contextState: state,
    usageSeeded: contextUsage != null,
  };
  entry.runId = pendingStop?.runId || null;
  entry.activeAgentId = pendingStop?.id || null;
  notify(entry);
}

/** Apply a freshly-fetched context-profile seed if the meter is still unseeded
 *  and no live event has set it. */
export function applyContextSeed(sessionId: string, usage: ContextUsage): void {
  const entry = _runs.get(sessionId);
  if (!entry || entry.snapshot.usageSeeded || entry.snapshot.contextUsage) return;
  update(entry, (s) => ({ ...s, contextUsage: usage, contextState: withUsageState(s.contextState, usage) }));
}

// ── Wiring the SSE reader (shared by send + resume) ─────────────────────────

function wire(
  entry: RunEntry,
  agentId: string,
  invoke: (handlers: StreamHandlers & { signal: AbortSignal }) => Promise<void>,
  recovery?: { sessionId: string; attempt?: number },
): void {
  const ctrl = new AbortController();
  entry.abort = ctrl;
  entry.activeAgentId = agentId;
  entry.persistedAtDone = false;
  const ownsRun = () => entry.abort === ctrl;
  const patch = (fn: (a: AgentTurnData) => AgentTurnData) => patchAgent(entry, agentId, fn);
  const pushLedger = (item: TaskLedgerEntry) =>
    update(entry, (s) => ({ ...s, taskLedger: [...s.taskLedger, item].slice(-200) }));
  let attempt = recovery?.attempt;
  let reconciling = false;

  const handlers: StreamHandlers & { signal: AbortSignal } = {
    signal: ctrl.signal,
    onRunId: (id) => {
      if (!ownsRun()) return;
      entry.runId = id;
      entry.runReady = true;
      patch((a) => ({ ...a, runId: id }));
    },
    onEvent: (e: CodeAgentStreamEvent) => {
      if (!ownsRun() || stopUnconfirmed(entry.snapshot)) {
        if (e.type === "user_input_applied") {
          const turn = entry.snapshot.turns.find(t => t.kind === "agent" && t.id === agentId);
          if (turn?.kind === "agent" && !turn.running && turn.answerState === "interrupted" && turn.runId === e.run_id) {
            recordUserInput(entry, agentId, e.run_id, { request_id: e.request_id, text: e.text, state: "applied" });
            entry.persist?.(entry.snapshot);
          }
          return;
        }
        // Stop can race the server's accepted answer receipt. Retain only that
        // user input on this reader's stopped turn, never its other late output
        // or any state of the currently active run.
        if (e.type !== "tool_call") return;
        const input = acceptedWorkflowInput(e);
        const turn = entry.snapshot.turns.find((t) => t.kind === "agent" && t.id === agentId);
        if (!input || !turn || turn.kind !== "agent" || turn.running
          || turn.answerState !== "interrupted"
          || turn.toolCalls?.some(call => call.workflow_input?.request_id === input.request_id)) return;
        patch((a) => ({ ...a, toolCalls: [...(a.toolCalls ?? []), {
          step: e.step, tool: "ask_user", arguments: {}, result: "", ok: true, workflow_input: input,
        }] }));
        entry.persist?.(entry.snapshot);
        return;
      }
      if (e.type === "run_started" || e.type === "run_resumed") {
        entry.runId = e.run_id;
        entry.runReady = true;
        if (e.type === "run_resumed" && e.attempt !== undefined) attempt = e.attempt;
        patch((a) => ({ ...a, runId: e.run_id }));
      }
      if (e.type === "planning_started") patch((a) => ({ ...a, brainPhase: "planning" }));
      else if (e.type === "phase_changed") patch((a) => ({ ...a, brainPhase: e.phase }));
      else if (e.type === "planning_fallback") {
        patch((a) => ({ ...a, brainPhase: "execution" }));
      }
      else if (e.type === "tool_started") patch((a) => ({ ...a, activeTool: e.tool, reasoningActive: false }));
      else if (e.type === "user_input_applied") {
        recordUserInput(entry, agentId, e.run_id, { request_id: e.request_id, text: e.text, state: "applied" });
      }
      else if (e.type === "user_input_reply") {
        update(entry, (s) => ({ ...s, turns: s.turns.map(t => t.kind === "user" && t.steering?.runId === e.run_id
          && e.request_ids.includes(t.steering.requestId)
          ? { ...t, steering: { ...t.steering, reply: e.text } } : t) }));
      }
      else if (e.type === "step_started") {
        // Show only the CURRENT step's stream. Deltas used to concatenate across
        // all steps into one blob; final_response normally replaced it, but on
        // abort paths (LLM error / cancel / stream timeout) no final arrives and
        // the multi-step concat got persisted as the answer — and then fed back
        // into the next turn's history, teaching the model to repeat itself.
        patch((a) => (a.running ? { ...a, text: "", reasoning: undefined, reasoningActive: false, answerState: "draft", citations: undefined, sourceStatus: "none" } : a));
      }
      else if (e.type === "delta") patch((a) => ({ ...a, text: a.text + e.text, reasoningActive: false, answerState: "draft" }));
      else if (e.type === "step_note") patch((a) => a.stepNotes?.some(note => note.id === e.note_id) ? a : ({
        ...a, text: "", reasoningActive: false, stepNotes: [
          ...(a.stepNotes ?? []),
          { id: e.note_id, step: e.step, text: e.text, toolCallIndex: a.toolCalls.length },
        ],
      }));
      else if (e.type === "source_evidence") patch((a) => ({ ...a, sources: e.sources }));
      else if (e.type === "reasoning_delta") patch((a) => ({ ...a, reasoning: (a.reasoning ?? "") + e.text, reasoningActive: true }));
      else if (e.type === "tool_call") {
        patch((a) => ({ ...a, toolCalls: [...a.toolCalls, e], activeTool: undefined, reasoningActive: false }));
        const result = e.result.trim();
        pushLedger({
          timestamp: Date.now(),
          type: "tool_call",
          action: e.tool,
          // Show the real output (not a bland "completed") when the call failed
          // semantically: ok===false, an ERROR text, or a non-zero shell exit —
          // so an `exit=1` no longer reads as a success in the ledger.
          result: e.ok === false || /^error\b/i.test(result) || /\bexit=(?!0\b)\d+/.test(result) ? result.slice(0, 500) : `completed (${result.length} chars)`,
        });
      } else if (e.type === "context_compacted") {
        update(entry, (s) => {
          const contextState = e.context ? withUsageState(s.contextState, e.context) : { ...(s.contextState || {}) };
          const summary = (e.rolling_summary || "").trim();
          if (summary) {
            contextState.rolling_summary_text = summary;
            contextState.rolling_summary_updated_at = Date.now();
            contextState.rolling_summary_source = "code-agent-compaction";
          }
          return {
            ...s,
            usageSeeded: true,
            contextUsage: e.context || s.contextUsage,
            contextState,
          };
        });
        pushLedger({ timestamp: Date.now(), type: "compression", action: `step ${e.step}`, result: "completed" });
      } else if (e.type === "context_prepared") {
        update(entry, (s) => ({
          ...s,
          usageSeeded: true,
          contextUsage: e.context,
          contextState: withUsageState(s.contextState, e.context),
        }));
      } else if (e.type === "usage") {
        if (e.context) {
          update(entry, (s) => ({
            ...s,
            usageSeeded: true,
            contextUsage: e.context!,
            contextState: withUsageState(s.contextState, e.context!),
          }));
        }
        patch((a) => {
          const promptTokens = (a.promptTokens ?? 0) + (e.prompt_tokens || 0);
          const cachedPromptTokens = (a.cachedPromptTokens ?? 0) + (e.cached_prompt_tokens || 0);
          const ttftMs = e.ttft_ms ?? 0;
          return {
            ...a,
            genTokens: (a.genTokens ?? 0) + (e.completion_tokens || 0),
            promptTokens,
            cachedPromptTokens,
            cacheHitRatio: promptTokens > 0 ? cachedPromptTokens / promptTokens : 0,
            promptTokensPerSecond: e.prompt_tokens_per_second || a.promptTokensPerSecond,
            tokensPerSecond: e.tokens_per_second || a.tokensPerSecond,
            ttftMs: a.ttftMs ?? (ttftMs > 0 ? ttftMs : undefined),
          };
        });
      } else if (e.type === "final_response") patch((a) => ({ ...a, text: e.text, running: false, stopReason: "answer", answerState: "accepted", citations: e.citations ?? [], sourceStatus: e.source_status ?? "none", sources: e.sources ?? a.sources, answerStatus: e.answer_status || a.answerStatus, establishedFacts: e.established_facts || a.establishedFacts, recentToolOutput: e.recent_tool_output || a.recentToolOutput, media: e.media ?? a.media }));
      else if (e.type === "delivery_continuing") {
        // Informational slice boundary: the run keeps going on the SAME run_id
        // after context-window rollover. The turn
        // stays `running`; only the ledger surfaces the transition honestly.
        pushLedger({
          timestamp: Date.now(),
          type: "partial",
          action: `delivery ${e.slice}→${e.next_slice}`,
          result: `продолжаю тот же прогон (автопродолжение ${e.auto_continuation}, без лимита; причина: ${e.stop_reason})`,
        });
      }
      else if (e.type === "done") {
        // Ledger reports the TASK outcome (completion_status), not runtime ok — a
        // run can be ok=true yet unverified/partial/failed. SOLVED ("final") ⇔
        // completion_status === "confirmed", OR a no-criteria run that reached a
        // clean answer. failed verifier / runtime failure = "error". Everything
        // else that's ok-but-not-confirmed = "partial" (surfaced, never "solved").
        // On an honest-partial terminal the server-derived next_milestone gets
        // its own explicit ledger line (see doneLedgerEntries).
        const turnIndex = entry.snapshot.turns.findIndex(turn => turn.id === agentId);
        const action = latestUserTaskLabel(entry.snapshot.turns.slice(0, turnIndex + 1)) || e.stop_reason;
        for (const le of doneLedgerEntries(e, action)) pushLedger(le);
        patch((a) => ({
          ...a,
          running: false,
          activeTool: undefined,
          brainPhase: undefined,
          stopReason: a.answerState === "accepted" ? "answer" : e.stop_reason,
          answerState: a.answerState === "accepted" ? "accepted" : "interrupted",
          answerStatus: e.answer_status || a.answerStatus,
          error: a.answerState === "accepted" ? null : e.error,
          completionStatus: e.completion_status,
          criteria: e.criteria,
          resumable: Boolean(e.resumable),
          runId: e.run_id || a.runId,
          recoveryAttempt: undefined,
        }));
        update(entry, (s) => ({ ...s, running: false, runControlState: "idle", cancelError: null }));
        entry.runId = null;
        entry.activeAgentId = null;
        entry.abort = null;
        if (!entry.persistedAtDone) {
          entry.persistedAtDone = true;
          entry.persist?.(entry.snapshot);
        }
      }
    },
    onError: (err) => {
      if (!ownsRun() || reconciling) return;
      if (stopUnconfirmed(entry.snapshot)) {
        if (entry.resuming && !entry.runReady) {
          entry.startError = err;
          entry.resuming = false;
          notify(entry);
        }
        return;
      }
      const interrupted = (recoveryAttempt?: number) => {
        patch((a) => a.answerState === "accepted" ? { ...a, recoveryAttempt } : ({
          ...a, recoveryAttempt, running: false, answerState: "interrupted", activeTool: undefined,
          brainPhase: undefined, error: err.message, resumable: Boolean(a.runId),
        }));
        update(entry, (s) => ({ ...s, running: false, runControlState: "idle", cancelError: null }));
        entry.runId = null;
        entry.activeAgentId = null;
        entry.abort = null;
        if (!entry.persistedAtDone) {
          entry.persistedAtDone = true;
          entry.persist?.(entry.snapshot);
        }
      };
      const runId = entry.runId;
      const journalAttempt = attempt;
      if (!recovery || !runId || !entry.runReady || journalAttempt === undefined) {
        interrupted();
        return;
      }
      reconciling = true;
      // Read the journal after a lost SSE response. The original run remains the
      // only owner of the turn, including while a retry is waiting on the backend.
      void (async () => {
        for (const delay of [0, 300, 750]) {
          if (delay) await new Promise(resolve => setTimeout(resolve, delay));
          if (!ownsRun() || stopUnconfirmed(entry.snapshot)) return;
          const result = await getCodeAgentRunResult(runId, recovery.sessionId, journalAttempt,
            entry.helpnetDevice, entry.helpnetDevice ? HELPNET_TRANSPORT : undefined).catch(() => undefined);
          if (!ownsRun() || stopUnconfirmed(entry.snapshot)) return;
          if (result?.status === "terminal") {
            if (result.final_response) handlers.onEvent?.(result.final_response);
            handlers.onEvent?.(result.done);
            return;
          }
          if (result === null || result?.status === "interrupted") {
            interrupted();
            return;
          }
        }
        interrupted(journalAttempt);
      })();
    },
  };
  void invoke(handlers);
}

/** The existing backend health check calls this when the server can answer again. */
export function recoverDisconnectedRuns(): void {
  for (const [sessionId, entry] of _runs) {
    if (entry.helpnetDevice || entry.abort || entry.snapshot.running || stopUnconfirmed(entry.snapshot)) continue;
    const turn = entry.snapshot.turns.filter((item): item is AgentTurnData =>
      item.kind === "agent" && item.recoveryAttempt !== undefined && Boolean(item.runId)).at(-1);
    if (!turn?.runId) continue;
    const { runId } = turn;
    wire(entry, turn.id, async handlers => {
      handlers.onRunId?.(runId);
      handlers.onError?.(new Error(turn.error || "Поток завершился без итогового события."));
    }, { sessionId, attempt: turn.recoveryAttempt });
  }
}

// ── Public mutation API ─────────────────────────────────────────────────────

function recordUserInput(entry: RunEntry, agentId: string, runId: string, receipt: UserInputReceipt) {
  update(entry, (s) => {
    const index = s.turns.findIndex(t => t.kind === "user" && t.steering?.requestId === receipt.request_id && t.steering.runId === runId);
    const turns = [...s.turns];
    if (index >= 0) {
      const turn = turns[index];
      if (turn.kind === "user" && turn.steering) turns[index] = { ...turn,
        steering: { ...turn.steering, state: turn.steering.state === "applied" ? "applied" : receipt.state } };
    } else {
      const agentIndex = turns.findIndex(t => t.id === agentId);
      turns.splice(agentIndex < 0 ? turns.length : agentIndex, 0, { kind: "user", id: nid(), text: receipt.text,
        steering: { requestId: receipt.request_id, runId, state: receipt.state } });
    }
    return { ...s, turns };
  });
}

/** Add a user update to the existing run; its stream and Stop token stay intact. */
export async function steer(sessionId: string, text: string): Promise<void> {
  const entry = ensureEntry(sessionId);
  const agentId = entry.activeAgentId;
  if (!entry.snapshot.running || !agentId || entry.lastMode === null) {
    throw new Error("Уточнение пока недоступно для этого прогона. Текст сохранён.");
  }
  if (!entry.runReady) {
    // Send may follow the initial click before SSE supplies the run identity.
    // Wait on the existing owner; Stop/error/new run reject without losing text.
    await new Promise<void>((resolve, reject) => {
      const ready = () => {
        if (!entry.snapshot.running || entry.activeAgentId !== agentId) {
          entry.listeners.delete(ready);
          reject(new Error("Задача остановлена или завершилась. Текст сохранён."));
        } else if (entry.runReady && entry.runId) {
          entry.listeners.delete(ready);
          resolve();
        }
      };
      entry.listeners.add(ready);
      ready();
    });
  }
  const runId = entry.runId;
  if (!runId || !entry.snapshot.running || entry.activeAgentId !== agentId) {
    throw new Error("Задача остановлена или завершилась. Текст сохранён.");
  }
  const msg = text.trim();
  if (!msg) return;
  const pending = entry.pendingInput;
  const requestId = pending?.runId === runId && pending.text === msg ? pending.requestId : crypto.randomUUID().replace(/-/g, "");
  entry.pendingInput = { runId, requestId, text: msg };
  requireScope(sessionId, entry);
  const receipt = entry.helpnetDevice
    ? await sendCodeAgentInput(runId, sessionId, requestId, msg, entry.helpnetDevice, HELPNET_TRANSPORT)
    : await sendCodeAgentInput(runId, sessionId, requestId, msg);
  recordUserInput(entry, agentId, runId, receipt);
  if (entry.pendingInput?.requestId === requestId) entry.pendingInput = undefined;
}

export type SendArgs = {
  sessionId: string;
  text: string;
  mode: CodeAgentMode;
  projectRoot: string;
  model: string;
  /** Durable resources attached to this message (uploaded, not processed). */
  resources?: ResourceAttachment[];
  /** Approval policy picked in the composer's permission selector; undefined →
   *  backend default "ask". */
  permissionMode?: PermissionMode;
  /** Qwen reasoning depth selected in the composer. */
  reasoningEffort?: ReasoningEffort;
};

/** Start a run for a session. Appends the user + agent turns to that session's
 *  snapshot and begins streaming into it (in the background, regardless of
 *  which session is currently displayed). */
export function send(args: SendArgs): void {
  const { sessionId, text, mode, projectRoot, model, resources, permissionMode, reasoningEffort } = args;
  const msg = text.trim();
  const entry = ensureEntry(sessionId);
  requireScope(sessionId, entry);
  if (entry.helpnetDevice && resources?.length) throw new Error("Attachments are not supported in this Helpnet composer.");
  if (!msg || entry.snapshot.running || stopUnconfirmed(entry.snapshot)) return;

  const history: ConversationMessage[] = [];
  const seenWorkflowInputs = new Set<string>();
  let latestRecentOutput: string | undefined;  // most-recent agent turn's raw tool output
  let historyRunId: string | undefined;
  const rollingSummary = typeof entry.snapshot.contextState?.rolling_summary_text === "string"
    ? entry.snapshot.contextState.rolling_summary_text.trim()
    : "";
  if (rollingSummary) {
    history.push({ role: "assistant", content: `[CONTEXT SUMMARY]\n${rollingSummary}` });
  }
  for (const t of entry.snapshot.turns) {
    if (t.kind === "user") history.push({
      role: "user", content: t.text,
      ...(t.resources?.length ? { resources: t.resources.map(toWireResource) } : {}),
    });
    else if (t.kind === "agent") {
      // Accepted Workflow input remains user context even if this run was later
      // interrupted. Never infer it from arbitrary or legacy tool-result text.
      for (const call of t.toolCalls ?? []) {
        const input = acceptedWorkflowInput(call);
        if (!input || seenWorkflowInputs.has(input.request_id)) continue;
        seenWorkflowInputs.add(input.request_id);
        history.push({
          role: "user",
          content: `Ответ пользователя на уточнение Workflow:\n${JSON.stringify({
            request_id: input.request_id, question: input.question, answer: input.answer,
          })}`,
        });
      }
      if (!t.text || !isAcceptedAnswer(t)) continue;
      historyRunId = t.runId;
      history.push({ role: "assistant", content: t.text });
      // Carry the turn's tool-established facts back as an authoritative grounding
      // block (backend _coerce_history re-tags the [ПРОВЕРЕННЫЕ ФАКТЫ] prefix to a
      // system message). Without this the agent loses what it learned via tools and
      // confabulates factual follow-ups. Prefix must match backend FACTS_PREFIX.
      if (t.establishedFacts) {
        history.push({ role: "assistant", content: `[ПРОВЕРЕННЫЕ ФАКТЫ]\n${t.establishedFacts}` });
      }
      latestRecentOutput = t.recentToolOutput;  // overwritten each agent turn → ends as the last
    }
  }
  // Verbatim raw output of the MOST RECENT agent turn only (not every turn — it
  // would accumulate). Placed last, right before the new user message. Prefix must
  // match backend _RECENT_PREFIX; _coerce_history re-tags it to a system message.
  if (latestRecentOutput) {
    history.push({
      role: "assistant",
      content: `[РЕЗУЛЬТАТЫ ИНСТРУМЕНТОВ ПРОШЛОГО ХОДА]\n${latestRecentOutput}`,
    });
  }
  const agentId = nid();
  entry.runId = crypto.randomUUID().replace(/-/g, "");
  entry.runReady = false;
  entry.resuming = false;
  entry.startError = undefined;
  entry.lastMode = mode;
  const readyResources = (resources ?? []).filter((r) => r.status === "ready" && r.resource_id);
  // Per-message resources: surface a file chip in the transcript so the user
  // sees the message carried a file. The file is NOT processed here — the agent
  // reads it on demand via resource_process. "attached" renders neutrally.
  const fileEntries: FileEntry[] = (resources ?? [])
    .filter((r) => r && r.name && r.status !== "uploading")
    .map((r): FileEntry => ({
      name: r.name || "файл",
      isImage: r.kind === "image",
      status: r.status === "error" ? "error" : "attached",
    }));
  update(entry, (s) => ({
    ...s,
    running: true,
    runControlState: "running",
    cancelError: null,
    turns: [
      ...s.turns,
      ...(fileEntries.length ? [{ kind: "files" as const, id: nid(), files: fileEntries }] : []),
      { kind: "user", id: nid(), text: msg,
        ...(readyResources.length ? { resources: readyResources.map(toWireResource) } : {}),
      },
      { kind: "agent", id: agentId, toolCalls: [], text: "", running: true, answerState: "draft", runId: entry.runId || undefined },
    ],
  }));
  // One stream invoker for every mode. Ready resources ride along as ResourceRefs
  // (resource_id only); the agent reads their content via resource_process. The
  // session id retains provenance; historical IDs stay on their original turns.
  wire(entry, agentId, (handlers) =>
    streamCodeAgent({ message: msg, projectRoot, model, mode, conversationHistory: history, resources: readyResources, sessionId, permissionMode, reasoningEffort, runId: entry.runId || undefined,
      historyRunId,
      sourceRunIds: entry.snapshot.turns.filter((t): t is AgentTurnData => t.kind === "agent" && isAcceptedAnswer(t) && Boolean(t.citations?.length && t.runId)).map(t => t.runId!).slice(-8),
      ...(entry.helpnetDevice ? { helpnetDevice: entry.helpnetDevice, transport: HELPNET_TRANSPORT,
        projectRoot: "", autoRemember: false, resources: undefined } : {}),
      ...handlers }), { sessionId, attempt: 0 });
}

/** Resume a persisted interrupted/partial run for a session's agent turn. */
export function resume(sessionId: string, agentId: string, runId: string): void {
  const entry = ensureEntry(sessionId);
  requireScope(sessionId, entry);
  if (entry.snapshot.running || stopUnconfirmed(entry.snapshot)) return;
  entry.runId = runId;
  entry.runReady = false;
  entry.resuming = true;
  entry.startError = undefined;
  entry.lastMode = "code";
  update(entry, (s) => ({
    ...s,
    running: true,
    runControlState: "running",
    cancelError: null,
    turns: s.turns.map((t) => (t.kind === "agent" && t.id === agentId
      ? { ...t, running: true, reasoningActive: false, answerState: "draft", error: undefined, resumable: false, recoveryAttempt: undefined, runControlState: "running", cancelError: null }
      : t)),
  }));
  wire(entry, agentId, (handlers) => resumeCodeAgent(runId, { ...handlers,
    ...(entry.helpnetDevice ? { helpnetDevice: entry.helpnetDevice, transport: HELPNET_TRANSPORT } : {}) }), { sessionId });
}

/** Freeze output immediately; retain ownership until every cleanup is confirmed. */
export function stop(sessionId: string): Promise<void> {
  const entry = _runs.get(sessionId);
  if (!entry) return Promise.resolve();
  requireScope(sessionId, entry);
  if (entry.cancellation) return entry.cancellation;
  if (!entry.snapshot.running && !stopUnconfirmed(entry.snapshot)) return Promise.resolve();
  const rid = entry.runId;
  const readerAbort = entry.abort;
  const agentId = entry.activeAgentId;
  update(entry, (s) => ({
    ...s,
    running: false,
    runControlState: "stopping",
    cancelError: null,
    turns: s.turns.map((t) => (t.kind === "agent" && t.id === agentId ? { ...t, running: false,
      answerState: t.answerState === "accepted" ? "accepted" : "interrupted", activeTool: undefined, brainPhase: undefined,
      runControlState: "stopping", cancelError: null, resumable: false } : t)),
  }));
  entry.persist?.(entry.snapshot);
  const finish = () => {
    entry.lastStoppedRunId = rid || undefined;
    entry.cancellation = undefined;
    entry.abort = null;
    entry.runId = null;
    entry.activeAgentId = null;
    update(entry, (s) => ({ ...s, runControlState: "stopped", cancelError: null,
      turns: s.turns.map((t) => t.kind === "agent" && t.id === agentId
        ? { ...t, runControlState: "stopped", cancelError: null, resumable: Boolean(rid && entry.lastMode) } : t) }));
    readerAbort?.abort();
    entry.persist?.(entry.snapshot);
  };
  entry.cancellation = (async () => {
    // Install the shared attempt before a synchronous validation/API failure
    // can complete, so every failure remains available for another Stop.
    await Promise.resolve();
    try {
      if (!rid) throw new Error("Нет ID прогона для подтверждения остановки.");
      if (entry.resuming && !entry.runReady) {
        // Resume reuses a terminal ID. Its new route must expose the prepared
        // cancellation generation before Stop can acknowledge that identity.
        await new Promise<void>((resolve, reject) => {
          const timer = setTimeout(() => {
            entry.listeners.delete(ready);
            reject(new Error("Нет подтверждения запуска Resume. Повтори Stop."));
          }, 15000);
          const ready = () => {
            if (!entry.runReady && !entry.startError) return;
            clearTimeout(timer);
            entry.listeners.delete(ready);
            if (entry.startError) reject(entry.startError);
            else resolve();
          };
          entry.listeners.add(ready);
          ready();
        });
      }
      const result = entry.helpnetDevice
        ? await cancelCodeAgent(rid, entry.helpnetDevice, HELPNET_TRANSPORT)
        : await cancelCodeAgent(rid);
      if (!result.ok || result.state !== "stopped" || result.run_id !== rid) {
        throw new Error(result.error || "Сервер не подтвердил очистку ресурсов прогона.");
      }
      finish();
    } catch (error) {
      const reason = error instanceof Error ? error.message : "Не удалось подтвердить остановку.";
      update(entry, (s) => ({ ...s, runControlState: "cancel_failed", cancelError: reason,
        turns: s.turns.map((t) => t.kind === "agent" && t.id === agentId
          ? { ...t, runControlState: "cancel_failed", cancelError: reason, resumable: false } : t) }));
      entry.persist?.(entry.snapshot);
    } finally {
      if (entry.abort === readerAbort) entry.cancellation = undefined;
    }
  })();
  return entry.cancellation;
}

/** Append uploaded-files turn placeholders and return the turn id + a status
 *  setter, so the caller can drive uploads. Lives here so files survive a
 *  background switch too. */
export function appendFilesTurn(sessionId: string, names: { name: string; isImage: boolean; url?: string }[]): {
  turnId: string;
  setStatus: (idx: number, status: "uploading" | "saved" | "error") => void;
} {
  const entry = ensureEntry(sessionId);
  const turnId = nid();
  update(entry, (s) => ({
    ...s,
    turns: [...s.turns, { kind: "files", id: turnId, files: names.map((n) => ({ ...n, status: "uploading" as const })) }],
  }));
  const setStatus = (idx: number, status: "uploading" | "saved" | "error") =>
    update(entry, (s) => ({
      ...s,
      turns: s.turns.map((t) => (t.kind === "files" && t.id === turnId
        ? { ...t, files: t.files.map((f, i) => (i === idx ? { ...f, status } : f)) }
        : t)),
    }));
  return { turnId, setStatus };
}

/** Move a session's live run state to a new id (used when a lazily-created
 *  session id replaces the temporary "scratch" key after the first send). */
export function rekey(fromId: string, toId: string): void {
  if (fromId.startsWith("helpnet:") || toId.startsWith("helpnet:")) throw new Error("Helpnet runs cannot enter the main session store.");
  if (fromId === toId) return;
  const entry = _runs.get(fromId);
  if (!entry) return;
  _runs.delete(fromId);
  const existing = _runs.get(toId);
  if (existing && existing !== entry) {
    // Merge: prefer the live (running) entry. The target is normally empty.
    for (const fn of existing.listeners) entry.listeners.add(fn);
  }
  _runs.set(toId, entry);
  notify(entry);
}

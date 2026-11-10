/** Helpnet uses the canonical background owner; only transcript projection is private. */
import type { CodeAgentMode, PermissionMode, ReasoningEffort, TaskLedgerEntry } from "../api/codeAgent";
import type { HelpnetChatEvent, HelpnetHistoryProjection } from "../api/helpnet";
import * as bg from "./backgroundRuns";
import type { AgentTurnData, Turn } from "./types";

export type { HelpnetChatEvent, HelpnetHistoryProjection } from "../api/helpnet";
export type HelpnetTranscriptItem = { kind: "turn"; turn: Turn } | { kind: "event"; event: HelpnetChatEvent };

function session(deviceId: string): string {
  if (!/^client-[a-f0-9]{24}$/.test(deviceId)) throw new Error("Invalid Helpnet device.");
  const id = `helpnet:${deviceId}`;
  bg.bindHelpnetScope(id, deviceId);
  return id;
}

export function subscribeHelpnetRun(deviceId: string, listener: () => void): () => void {
  return bg.subscribe(session(deviceId), listener);
}
export function getHelpnetSnapshot(deviceId: string): bg.RunSnapshot {
  return bg.getSnapshot(session(deviceId));
}
export function sendHelpnetRun(deviceId: string, text: string, mode: CodeAgentMode,
  permissionMode: PermissionMode = "ask", reasoningEffort: ReasoningEffort = "none"): boolean {
  const id = session(deviceId);
  const control = bg.getSnapshot(id).runControlState;
  if (!text.trim() || bg.isRunning(id) || control === "stopping" || control === "cancel_failed") return false;
  bg.send({ sessionId: id, text, mode, permissionMode, reasoningEffort, projectRoot: "", model: "auto" });
  return true;
}
export function resumeHelpnetRun(deviceId: string, turnId: string, runId: string): void {
  if (!/^[a-f0-9]{32}$/.test(runId)) throw new Error("Invalid Helpnet run.");
  const id = session(deviceId);
  const snapshot = bg.getSnapshot(id);
  if (snapshot.running || snapshot.runControlState === "stopping" || snapshot.runControlState === "cancel_failed") return;
  let target = snapshot.turns.find(turn => turn.kind === "agent" && turn.runId === runId);
  if (!target) {
    target = { kind: "agent", id: `helpnet-agent:${runId}`, runId, text: "", toolCalls: [], running: false, resumable: true };
    bg.seed(id, [...snapshot.turns, target], snapshot.taskLedger, snapshot.contextState);
  }
  if (turnId && turnId !== target.id) throw new Error("Run does not belong to this transcript turn.");
  bg.resume(id, target.id, runId);
}
export function stopHelpnetRun(deviceId: string, remoteRunId?: string): Promise<void> {
  const id = session(deviceId);
  if (remoteRunId && !/^[a-f0-9]{32}$/.test(remoteRunId)) throw new Error("Invalid Helpnet run.");
  if (remoteRunId && !bg.isRunning(id)) {
    bg.hydrateHelpnetSnapshot(id, deviceId, bg.getSnapshot(id), remoteRunId);
  }
  return bg.stop(id);
}

/** Rehydrate only saved events. No request, model invocation or synthetic done. */
export function hydrateHelpnetRun(deviceId: string, projection: HelpnetHistoryProjection): void {
  if (projection.device !== deviceId) throw new Error("Transcript belongs to another PC.");
  const id = session(deviceId);
  const existing = bg.getSnapshot(id);
  const turns: Turn[] = [];
  const ledger: TaskLedgerEntry[] = [];
  let contextState: bg.RunSnapshot["contextState"] = null;
  let remoteRunId: string | undefined;
  const covered = new Set<string>();
  for (const run of projection.runs) {
    if (!/^[a-f0-9]{32}$/.test(run.run_id)) continue;
    if (run.finished === null) remoteRunId = run.run_id;
    if (!run.available || !run.event_ids.length) continue;
    if (run.events.some(event => event.type === "done")) covered.add(run.run_id);
    const saved = bg.projectHelpnetJournal(deviceId, run.run_id, run.events, run.resumable);
    if (projection.events.some(event => run.event_ids.includes(event.id) && event.kind === "user"))
      turns.push({ kind: "user", id: `helpnet-user:${run.run_id}`, text: run.question });
    turns.push(...saved.turns);
    ledger.push(...saved.taskLedger);
    if (saved.contextState) contextState = saved.contextState;
  }
  // A poll may precede the terminal journal flush or read a legacy/unavailable
  // journal. Preserve owned output/Stop evidence until that run is covered.
  const retained: Turn[] = [];
  let group: Turn[] = [];
  for (const turn of existing.turns) {
    group.push(turn);
    if (turn.kind === "agent") {
      if (!turn.runId || !covered.has(turn.runId)) retained.push(...group);
      group = [];
    }
  }
  retained.push(...group);
  if (retained.length) {
    const retainedIds = new Set(retained.map(turn => turn.id));
    const retainedRuns = new Set(retained.filter((turn): turn is AgentTurnData => turn.kind === "agent").map(turn => turn.runId));
    const removeIds = new Set(retainedIds);
    turns.forEach((turn, index) => {
      if (turn.kind === "agent" && retainedRuns.has(turn.runId)) {
        removeIds.add(turn.id);
        if (turns[index - 1]?.kind === "user") removeIds.add(turns[index - 1].id);
      }
    });
    const kept = turns.filter(turn => !removeIds.has(turn.id));
    turns.splice(0, turns.length, ...kept, ...retained);
    contextState = existing.contextState || contextState;
  }
  bg.hydrateHelpnetSnapshot(id, deviceId, { turns, taskLedger: retained.length ? existing.taskLedger : ledger.slice(-200), contextState,
    contextUsage: contextState?.last_context_usage || null, usageSeeded: contextState !== null,
    running: false, runControlState: "idle", cancelError: null }, remoteRunId);
}

/** Keep non-agent observations in order and replace only server-linked chat rows. */
export function helpnetTranscript(deviceId: string, projection: HelpnetHistoryProjection, turns: Turn[]): HelpnetTranscriptItem[] {
  if (projection.device !== deviceId) throw new Error("Transcript belongs to another PC.");
  const byEvent = new Map<number, Turn[]>();
  const hidden = new Set<number>();
  const represented = new Set<string>();
  for (const run of projection.runs) {
    const agentIndex = turns.findIndex(turn => turn.kind === "agent" && turn.runId === run.run_id);
    if (agentIndex < 0 || !run.event_ids.length) continue;
    const agent = turns[agentIndex] as AgentTurnData;
    const previous = turns[agentIndex - 1];
    const user = previous?.kind === "user" ? previous : undefined;
    const ids = new Set(run.event_ids);
    const rows = projection.events.filter(event => ids.has(event.id));
    if (!rows.length) continue;
    const userRow = rows.find(event => event.kind === "user");
    const answerRow = rows.find(event => event.kind === "assistant");
    const agentAt = answerRow?.id ?? rows[rows.length - 1].id;
    if (user && userRow) {
      byEvent.set(userRow.id, [...(byEvent.get(userRow.id) || []), user]); represented.add(user.id);
    }
    byEvent.set(agentAt, [...(byEvent.get(agentAt) || []), agent]); represented.add(agent.id);
    for (const row of rows) if (row.kind === "user" || row.kind === "assistant" || row.kind === "evidence") hidden.add(row.id);
  }
  const result: HelpnetTranscriptItem[] = [];
  for (const event of projection.events) {
    for (const turn of byEvent.get(event.id) || []) result.push({ kind: "turn", turn });
    if (hidden.has(event.id)) continue;
    if (event.kind === "user") result.push({ kind: "turn", turn: { kind: "user", id: `helpnet-event:${event.id}`, text: event.body } });
    else if (event.kind === "assistant") result.push({ kind: "turn", turn: {
      kind: "agent", id: `helpnet-event:${event.id}`, text: event.body, toolCalls: [], running: false,
    } });
    else result.push({ kind: "event", event });
  }
  for (const turn of turns) if (!represented.has(turn.id)) result.push({ kind: "turn", turn });
  return result;
}

import type { CompletionStatus, TaskLedgerEntry } from "../api/codeAgent";
import type { AgentTurnData, Turn } from "./types";

type TaskHistoryStatus = "final" | "observed" | "unverified" | "partial" | "error";
export type TaskHistoryItem = { id: string; label: string; type: TaskHistoryStatus };

const TERMINAL_TYPES = new Set<TaskLedgerEntry["type"]>(["final", "partial", "error"]);
const LEGACY_ACTIONS = new Set([
  "answer",
  "cancelled",
  "error",
  "timeout",
]);

function compactLabel(value: string): string {
  const text = value.replace(/\s+/g, " ").trim();
  return text.length <= 140 ? text : `${text.slice(0, 137)}...`;
}

export function latestUserTaskLabel(turns: Turn[]): string {
  for (let i = turns.length - 1; i >= 0; i -= 1) {
    const turn = turns[i];
    if (turn.kind === "user" && !turn.steering && turn.text.trim()) return compactLabel(turn.text);
  }
  return "";
}

export function taskCompletionStatus(turn: AgentTurnData): CompletionStatus | undefined {
  const completion = turn.completionStatus;
  // Older saved turns can pair a confirmed check with an unfinished answer.
  if (completion === "confirmed" && (
    turn.resumable || turn.error || (turn.stopReason && turn.stopReason !== "answer")
    || (turn.answerState && turn.answerState !== "accepted")
    || turn.answerStatus === "needs_input" || turn.answerStatus === "degraded"
  )) return "partial";
  return completion;
}

function taskStatus(turn: AgentTurnData): TaskHistoryStatus | undefined {
  const completion = taskCompletionStatus(turn);
  if (completion === "failed") return "error";
  if (completion === "confirmed") return "final";
  if (completion === "unverified") return "unverified";
  if (completion === "partial") return "partial";

  const actions = turn.toolCalls?.filter((call) => call.tool !== "todo_update" && call.tool !== "ask_user") ?? [];
  if (!turn.criteria?.length && actions.length === 0) return undefined;
  if (turn.error || turn.stopReason === "error" || turn.stopReason === "cancelled") return "error";
  if (turn.resumable || turn.answerStatus === "needs_input"
    || turn.answerStatus === "degraded") return "partial";
  return actions.some((call) => call.ok === true) ? "observed" : "partial";
}

/** Use the same terminal outcome as the corresponding answer in the transcript. */
function observedTasks(turns: Turn[]): TaskHistoryItem[] | undefined {
  const tasks = new Map<string, TaskHistoryItem>();
  let hasTerminalTurns = false;
  let label = "";
  for (const turn of turns) {
    if (turn.kind === "user" && !turn.steering) label = compactLabel(turn.text);
    if (turn.kind !== "agent" || turn.running || (turn.completionStatus === undefined && !(turn.runId && turn.stopReason))) continue;
    hasTerminalTurns = true;
    const id = turn.runId || turn.id;
    const originalLabel = tasks.get(id)?.label || label;
    tasks.delete(id);
    const type = taskStatus(turn);
    if (type && originalLabel) tasks.set(id, { id, label: originalLabel, type });
  }
  return hasTerminalTurns ? [...tasks.values()] : undefined;
}

export function taskHistoryItems(
  ledger: TaskLedgerEntry[],
  turns: Turn[],
  limit = 8,
): TaskHistoryItem[] {
  const observed = observedTasks(turns);
  if (observed) return observed.slice(-Math.max(1, limit)).reverse();

  // Older snapshots have only ledger outcomes; continuation rows were informational.
  const terminal = ledger.filter((entry) => TERMINAL_TYPES.has(entry.type)
    && !(entry.type === "partial" && (entry.action === "next_milestone" || /^delivery \d+→\d+$/.test(entry.action))));
  const users = turns
    .filter((turn): turn is Extract<Turn, { kind: "user" }> => turn.kind === "user" && !turn.steering)
    .map((turn) => compactLabel(turn.text));

  const items = terminal.map((entry, index): TaskHistoryItem => {
    const userIndex = users.length - terminal.length + index;
    const paired = userIndex >= 0 ? users[userIndex] : "";
    const label = LEGACY_ACTIONS.has(entry.action)
      ? paired || compactLabel(entry.action)
      : compactLabel(entry.action) || paired || "Задача";
    const type = entry.type === "error" || entry.type === "partial" ? entry.type : "observed";
    return { id: `${entry.timestamp}:${entry.action}`, label, type };
  });
  return items.slice(-Math.max(1, limit)).reverse();
}

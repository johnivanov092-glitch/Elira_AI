// A signal on the companion's spark (John 2026-12-02): a long task finished in the main window, or
// Helpnet has new alerts. The main window and the companion are two windows of one WebView profile,
// so the main window writes the signal to localStorage and the companion gets a `storage` event —
// the same way the theme follows between windows.
import type { FinishedRun } from "../workspace/backgroundRuns";

export const SIGNAL_KEY = "elira.companion.signal";
/** A task this long is worth a signal; shorter ones the user is still waiting for. */
export const LONG_TASK_MS = 30_000;

export type CompanionSignal =
  | { id: string; kind: "task"; sessionId: string; title: string; at: number }
  | { id: string; kind: "helpnet"; count: number; at: number };

/** The last question of the run, shortened: what the user will recognise. */
export function taskTitle(run: FinishedRun): string {
  const question = [...run.snapshot.turns].reverse().find((turn) => turn.kind === "user");
  const text = question && "text" in question ? question.text.replace(/\s+/g, " ").trim() : "";
  if (!text) return "задача";
  return text.length > 60 ? `${text.slice(0, 59)}…` : text;
}

/** A finished run of the main window worth a signal: long, answered or failed, not stopped by the user. */
export function taskSignal(run: FinishedRun, mainFocused: boolean, now = Date.now()): CompanionSignal | null {
  if (mainFocused || run.durationMs < LONG_TASK_MS || run.helpnet) return null;
  if (run.snapshot.runControlState === "stopped") return null;
  const last = [...run.snapshot.turns].reverse().find((turn) => turn.kind === "agent");
  if (!last || (last.kind === "agent" && last.stopReason === "cancelled")) return null;
  return { id: `${run.sessionId}:${now}`, kind: "task", sessionId: run.sessionId, title: taskTitle(run), at: now };
}

export function postSignal(signal: CompanionSignal): void {
  try { localStorage.setItem(SIGNAL_KEY, JSON.stringify(signal)); } catch { /* storage unavailable: no signal */ }
}

/** A signal read back from storage; anything malformed is no signal. */
export function readSignal(raw: string | null): CompanionSignal | null {
  if (!raw) return null;
  try {
    const value = JSON.parse(raw) as Partial<CompanionSignal> & Record<string, unknown>;
    if (typeof value.id !== "string" || typeof value.at !== "number") return null;
    if (value.kind === "task" && typeof value.sessionId === "string" && typeof value.title === "string") {
      return { id: value.id, kind: "task", sessionId: value.sessionId, title: value.title, at: value.at };
    }
    if (value.kind === "helpnet" && typeof value.count === "number") {
      return { id: value.id, kind: "helpnet", count: value.count, at: value.at };
    }
  } catch { /* not JSON */ }
  return null;
}

export function signalText(signal: CompanionSignal): string {
  return signal.kind === "task" ? `Готово: «${signal.title}»` : `Helpnet: новые оповещения — ${signal.count}`;
}

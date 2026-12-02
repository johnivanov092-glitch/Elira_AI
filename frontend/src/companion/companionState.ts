import type { RunSnapshot } from "../workspace/backgroundRuns";
import { isAcceptedAnswer } from "../workspace/answerLifecycle";
import type { AgentTurnData } from "../workspace/types";

export type CompanionState = "idle" | "listening" | "looking" | "thinking" | "speaking";

/** One line of the conversation shown in the bubble. */
export interface ThreadItem {
  id: string;
  role: "user" | "agent";
  /** The question, or the accepted answer of an agent turn. */
  text: string;
  running: boolean;
  /** What a running agent turn is doing now (its latest step note). */
  note: string | null;
  /** Why a finished agent turn has no answer. */
  notice: string | null;
}

export const COMPANION_TITLE = "Компаньон";

/** «Компаньон: <first question>», so separate companion chats tell apart in the chat list. */
export function companionTitle(turns: readonly { kind: string; text?: string }[]): string {
  const first = turns.find((turn) => turn.kind === "user")?.text?.replace(/\s+/g, " ").trim();
  if (!first) return COMPANION_TITLE;
  return `${COMPANION_TITLE}: ${first.length > 40 ? `${first.slice(0, 39)}…` : first}`;
}

/** The last exchanges in the bubble; older ones stay in the chat. */
export const THREAD_LIMIT = 6;

export function lastAgentTurn(snapshot: RunSnapshot | null): AgentTurnData | undefined {
  const turns = snapshot?.turns ?? [];
  for (let i = turns.length - 1; i >= 0; i -= 1) {
    const turn = turns[i];
    if (turn.kind === "agent") return turn;
  }
  return undefined;
}

export function noticeFor(turn: AgentTurnData): string {
  if (turn.runControlState === "stopping") return "Останавливаю…";
  if (turn.runControlState === "cancel_failed") {
    return `Остановка не подтверждена: ${turn.cancelError || "сервер не подтвердил очистку ресурсов"}. Повтори остановку.`;
  }
  if (turn.runControlState === "stopped") return "Остановлено.";
  if (turn.error) return `Не получилось: ${turn.error}`;
  if (turn.stopReason === "cancelled") return "Остановлено.";
  if (turn.stopReason === "workflow_request" || turn.answerStatus === "needs_input") {
    return "Нужно подтверждение или ответ — открой этот разговор в чате.";
  }
  return "Ответа нет — открой разговор в чате, там видно, на чём остановилась.";
}

/** Cleanup still owns the run after its display stream has stopped. */
export function runBusy(snapshot: RunSnapshot | null): boolean {
  return Boolean(snapshot?.running || snapshot?.runControlState === "stopping" || snapshot?.runControlState === "cancel_failed");
}

/** The latest step note of a running turn, shortened for the bubble. */
export function stepNote(turn: AgentTurnData | undefined): string | null {
  const note = turn?.running ? turn.stepNotes?.at(-1)?.text.trim() : "";
  if (!note) return null;
  const line = note.split("\n")[0];
  return line.length > 90 ? `${line.slice(0, 89)}…` : line;
}

/** Turns of this companion conversation the bubble shows: not hidden, user and agent only. */
export function threadOf(snapshot: RunSnapshot | null, hiddenIds: ReadonlySet<string>): ThreadItem[] {
  const items: ThreadItem[] = [];
  for (const turn of snapshot?.turns ?? []) {
    if (hiddenIds.has(turn.id)) continue;
    if (turn.kind === "user") {
      items.push({ id: turn.id, role: "user", text: turn.text, running: false, note: null, notice: null });
    } else if (turn.kind === "agent") {
      const answered = !turn.running && isAcceptedAnswer(turn) && Boolean(turn.text.trim());
      items.push({
        id: turn.id, role: "agent", text: answered ? turn.text : "", running: turn.running, note: stepNote(turn),
        notice: turn.running || answered ? null : noticeFor(turn),
      });
    }
  }
  return items.slice(-THREAD_LIMIT);
}

export interface StateInput {
  snapshot: RunSnapshot | null;
  capturing: boolean;
  inputOpen: boolean;
  /** Reading the answer aloud right now. */
  aloud: boolean;
  /** A fresh answer is typed out until this time. */
  speakingUntil: number;
  now: number;
}

export function deriveState({ snapshot, capturing, inputOpen, aloud, speakingUntil, now }: StateInput): CompanionState {
  if (capturing) return "looking";
  if (runBusy(snapshot)) return "thinking";
  if (aloud || now < speakingUntil) return "speaking";
  return inputOpen ? "listening" : "idle";
}

/** How long a fresh answer is typed out: short, capped so long answers do not drag. */
export function speakingMs(answer: string): number {
  return Math.min(6000, 700 + answer.length * 14);
}

/** A chat the companion created: «Компаньон» or «Компаньон: <first question>». */
export function isCompanionChat(title: string | null | undefined): boolean {
  return title === COMPANION_TITLE || Boolean(title?.startsWith(`${COMPANION_TITLE}: `));
}

/** The question part of a companion chat title, for the history list. */
export function historyLabel(title: string): string {
  return title.startsWith(`${COMPANION_TITLE}: `) ? title.slice(COMPANION_TITLE.length + 2) : "Разговор без названия";
}

/** «14:05» for today, «01.12 14:05» for an earlier day. */
export function shortTime(ms: number, now = Date.now()): string {
  const date = new Date(ms);
  const pad = (value: number) => String(value).padStart(2, "0");
  const time = `${pad(date.getHours())}:${pad(date.getMinutes())}`;
  return new Date(now).toDateString() === date.toDateString() ? time : `${pad(date.getDate())}.${pad(date.getMonth() + 1)} ${time}`;
}

/** Text selected in another program and sent with Ctrl+Shift+Q. */
export const SELECTION_LIMIT = 12000;
export type SelectionAction = "explain" | "translate" | "fix";

const SELECTION_ASK: Record<SelectionAction, string> = {
  explain: "Объясни простыми словами, что здесь написано.",
  translate: "Переведи этот текст: если он на русском — на английский, иначе — на русский. Дай только перевод.",
  fix: "Исправь в этом тексте ошибки (орфография, пунктуация, согласование), смысл и стиль не меняй. Дай исправленный текст целиком, потом коротко — что исправлено.",
};

/** The question for a selected text: one of the actions, or the user's own question. */
export function selectionPrompt(action: SelectionAction | { question: string }, text: string): string {
  const clipped = text.length > SELECTION_LIMIT ? `${text.slice(0, SELECTION_LIMIT)}\n…(дальше обрезано)` : text;
  const ask = typeof action === "string" ? SELECTION_ASK[action] : action.question.trim();
  return `${ask}\n\nТекст:\n${clipped}`;
}

/** Helpnet alerts: the first count is the baseline; a later rise is a signal. */
export function helpnetAlertStep(baseline: number | null, unread: number): { baseline: number; signal: boolean } {
  return { baseline: unread, signal: baseline !== null && unread > baseline };
}

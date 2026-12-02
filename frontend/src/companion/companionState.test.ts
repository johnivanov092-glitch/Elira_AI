import { describe, expect, it } from "vitest";
import type { RunSnapshot } from "../workspace/backgroundRuns";
import type { AgentTurnData, Turn } from "../workspace/types";
import { THREAD_LIMIT, companionTitle, deriveState, helpnetAlertStep, historyLabel, isCompanionChat, noticeFor, runBusy, selectionPrompt, SELECTION_LIMIT, shortTime, speakingMs, stepNote, threadOf } from "./companionState";

const agent = (id: string, patch: Partial<AgentTurnData> = {}): AgentTurnData => ({
  kind: "agent", id, toolCalls: [], text: "", running: false, ...patch,
});
const answered = (id: string, text: string) => agent(id, { text, answerState: "accepted", stopReason: "answer" });

const snapshot = (turns: Turn[]): RunSnapshot => ({
  turns, running: turns.some((turn) => turn.kind === "agent" && turn.running), runControlState: "idle", cancelError: null,
  taskLedger: [], contextUsage: null, contextState: null, usageSeeded: false,
});

const conversation = snapshot([
  { kind: "user", id: "u1", text: "Объясни экран" },
  answered("a1", "Это документация asyncio."),
  { kind: "user", id: "u2", text: "А что такое gather?" },
  agent("a2", { running: true, stepNotes: [{ id: "n1", step: 1, text: "Читаю снимок через vision.\nДальше OCR.", toolCallIndex: 0 }] }),
]);

const base = { capturing: false, inputOpen: false, aloud: false, speakingUntil: 0, now: 1000 };

describe("companion conversation", () => {
  it("keeps the exchanges after the hidden ones, with the running step", () => {
    const items = threadOf(conversation, new Set(["u1", "a1"]));
    expect(items.map((item) => [item.role, item.text, item.running])).toEqual([
      ["user", "А что такое gather?", false],
      ["agent", "", true],
    ]);
    expect(items[1].note).toBe("Читаю снимок через vision.");
  });

  it("shows answers and explains a turn without one", () => {
    const items = threadOf(snapshot([
      { kind: "user", id: "u1", text: "Вопрос" }, answered("a1", "Ответ"),
      { kind: "user", id: "u2", text: "Ещё" }, agent("a2", { error: "backend unavailable" }),
    ]), new Set());
    expect(items[1]).toMatchObject({ role: "agent", text: "Ответ", notice: null });
    expect(items[3].notice).toContain("backend unavailable");
  });

  it("shows only the last exchanges", () => {
    const turns: Turn[] = [];
    for (let i = 0; i < 6; i += 1) turns.push({ kind: "user", id: `u${i}`, text: `q${i}` }, answered(`a${i}`, `a${i}`));
    const items = threadOf(snapshot(turns), new Set());
    expect(items).toHaveLength(THREAD_LIMIT);
    expect(items.at(-1)?.text).toBe("a5");
  });

  it("shortens a long step note to its first line", () => {
    expect(stepNote(agent("a", { running: true, stepNotes: [{ id: "n", step: 1, text: "x".repeat(200), toolCallIndex: 0 }] }))).toHaveLength(90);
    expect(stepNote(answered("a", "готово"))).toBeNull();
  });
});

describe("companion state", () => {
  it("looks while capturing and thinks while the run goes", () => {
    expect(deriveState({ ...base, snapshot: conversation, capturing: true })).toBe("looking");
    expect(deriveState({ ...base, snapshot: conversation })).toBe("thinking");
  });

  it("speaks while typing a fresh answer or reading it aloud", () => {
    const done = snapshot([{ kind: "user", id: "u1", text: "Вопрос" }, answered("a1", "Ответ")]);
    expect(deriveState({ ...base, snapshot: done, speakingUntil: 2000 })).toBe("speaking");
    expect(deriveState({ ...base, snapshot: done, aloud: true })).toBe("speaking");
    expect(deriveState({ ...base, snapshot: done, inputOpen: true })).toBe("listening");
    expect(deriveState({ ...base, snapshot: null })).toBe("idle");
  });

  it("caps the typing time of long answers", () => {
    expect(speakingMs("коротко")).toBeLessThan(1000);
    expect(speakingMs("x".repeat(5000))).toBe(6000);
  });

  it("keeps cleanup ownership visible after the display stream stops", () => {
    const stopping = { ...snapshot([agent("a", { runControlState: "stopping" })]), runControlState: "stopping" as const };
    expect(runBusy(stopping)).toBe(true);
    expect(deriveState({ ...base, snapshot: stopping })).toBe("thinking");
    expect(noticeFor(agent("a", { runControlState: "stopping" }))).toBe("Останавливаю…");
    const failed = { ...stopping, runControlState: "cancel_failed" as const, cancelError: "process 7312 is still alive" };
    expect(runBusy(failed)).toBe(true);
    expect(noticeFor(agent("a", { runControlState: "cancel_failed", cancelError: failed.cancelError })))
      .toContain("Остановка не подтверждена: process 7312 is still alive");
    expect(noticeFor(agent("a", { runControlState: "stopped" }))).toBe("Остановлено.");
    expect(runBusy({ ...failed, runControlState: "stopped", cancelError: null })).toBe(false);
  });
});

describe("companionTitle", () => {
  it("names a companion chat by its first question, shortened, so chats tell apart", () => {
    expect(companionTitle([])).toBe("Компаньон");
    expect(companionTitle([agent("a1"), { kind: "user", id: "u1", text: "  что\nна   экране? " } as Turn])).toBe("Компаньон: что на экране?");
    const long = "а".repeat(60);
    expect(companionTitle([{ kind: "user", id: "u1", text: long } as Turn])).toBe(`Компаньон: ${"а".repeat(39)}…`);
  });
});

describe("history, selected text and Helpnet helpers", () => {
  it("recognises companion chats and labels them by their question", () => {
    expect(isCompanionChat("Компаньон")).toBe(true);
    expect(isCompanionChat("Компаньон: что на экране?")).toBe(true);
    expect(isCompanionChat("Компаньонка")).toBe(false);
    expect(isCompanionChat(null)).toBe(false);
    expect(historyLabel("Компаньон: что на экране?")).toBe("что на экране?");
    expect(historyLabel("Компаньон")).toBe("Разговор без названия");
  });

  it("shows only the time for today and the date for earlier days", () => {
    const now = new Date(2026, 11, 2, 18, 0).getTime();
    expect(shortTime(new Date(2026, 11, 2, 9, 5).getTime(), now)).toBe("09:05");
    expect(shortTime(new Date(2026, 10, 30, 23, 41).getTime(), now)).toBe("30.11 23:41");
  });

  it("builds the question for a selected text and clips a very long one", () => {
    expect(selectionPrompt("fix", "превет")).toMatch(/^Исправь в этом тексте ошибки[^]*\n\nТекст:\nпревет$/);
    expect(selectionPrompt({ question: " Кто автор? " }, "цитата")).toBe("Кто автор?\n\nТекст:\nцитата");
    const long = selectionPrompt("explain", "я".repeat(SELECTION_LIMIT + 5));
    expect(long.endsWith("…(дальше обрезано)")).toBe(true);
    expect(long).not.toContain("я".repeat(SELECTION_LIMIT + 1));
  });

  it("treats the first Helpnet count as the baseline and only a rise as a signal", () => {
    expect(helpnetAlertStep(null, 4)).toEqual({ baseline: 4, signal: false });
    expect(helpnetAlertStep(4, 5)).toEqual({ baseline: 5, signal: true });
    expect(helpnetAlertStep(5, 2)).toEqual({ baseline: 2, signal: false });
  });
});

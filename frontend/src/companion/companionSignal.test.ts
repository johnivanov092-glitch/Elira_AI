import { describe, expect, it } from "vitest";
import type { FinishedRun } from "../workspace/backgroundRuns";
import type { Turn } from "../workspace/types";
import { LONG_TASK_MS, readSignal, signalText, taskSignal } from "./companionSignal";

const run = (patch: Partial<FinishedRun> = {}, turns: Turn[] = [
  { kind: "user", id: "u1", text: "Собери  отчёт\nпо продажам" },
  { kind: "agent", id: "a1", toolCalls: [], text: "Готово", running: false, answerState: "accepted", stopReason: "answer" },
]): FinishedRun => ({
  sessionId: "chat-1", durationMs: LONG_TASK_MS, helpnet: false, ...patch,
  snapshot: { turns, running: false, runControlState: "idle", cancelError: null, taskLedger: [], contextUsage: null, contextState: null, usageSeeded: false, ...patch.snapshot },
});

describe("task signal of the main window", () => {
  it("signals a long finished task while the user is elsewhere, titled by its question", () => {
    expect(taskSignal(run(), false, 5)).toEqual({ id: "chat-1:5", kind: "task", sessionId: "chat-1", title: "Собери отчёт по продажам", at: 5 });
  });

  it("stays quiet for a short task, a focused main window, a stopped task and Helpnet runs", () => {
    expect(taskSignal(run({ durationMs: LONG_TASK_MS - 1 }), false)).toBeNull();
    expect(taskSignal(run(), true)).toBeNull();
    expect(taskSignal(run({ helpnet: true }), false)).toBeNull();
    expect(taskSignal(run({}, [{ kind: "user", id: "u1", text: "x" },
      { kind: "agent", id: "a1", toolCalls: [], text: "", running: false, stopReason: "cancelled" }]), false)).toBeNull();
  });

  it("reads back only well-formed signals", () => {
    const signal = taskSignal(run(), false, 7)!;
    expect(readSignal(JSON.stringify(signal))).toEqual(signal);
    expect(readSignal(JSON.stringify({ id: "h", kind: "helpnet", count: 3, at: 1 }))).toEqual({ id: "h", kind: "helpnet", count: 3, at: 1 });
    for (const raw of [null, "", "{", JSON.stringify({ kind: "task" }), JSON.stringify({ id: "x", at: 1, kind: "other" })]) {
      expect(readSignal(raw)).toBeNull();
    }
    expect(signalText({ id: "h", kind: "helpnet", count: 3, at: 1 })).toBe("Helpnet: новые оповещения — 3");
  });
});

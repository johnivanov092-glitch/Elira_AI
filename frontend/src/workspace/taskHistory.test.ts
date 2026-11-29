import { describe, expect, it } from "vitest";
import type { TaskLedgerEntry } from "../api/codeAgent";
import type { Turn } from "./types";
import { latestUserTaskLabel, taskHistoryItems } from "./taskHistory";

describe("taskHistoryItems", () => {
  it("keeps a steering update inside its original task", () => {
    const turns: Turn[] = [
      { kind: "user", id: "u", text: "Исходная задача" },
      { kind: "user", id: "update", text: "Сохрани данные", steering: { requestId: "a", runId: "run", state: "applied" } },
    ];
    expect(latestUserTaskLabel(turns)).toBe("Исходная задача");
    expect(taskHistoryItems([{ timestamp: 1, type: "final", action: "answer", result: "completed" }], turns)[0].label).toBe("Исходная задача");
  });
  it("restores task labels from chat turns for legacy terminal ledger rows", () => {
    const turns: Turn[] = [
      { kind: "user", id: "u1", text: "Сделай лендинг" },
      { kind: "agent", id: "a1", text: "Готово", toolCalls: [], running: false },
      { kind: "user", id: "u2", text: "Добавь параллакс" },
      { kind: "agent", id: "a2", text: "Не завершено", toolCalls: [], running: false },
    ];
    const ledger: TaskLedgerEntry[] = [
      { timestamp: 1, type: "tool_call", action: "write_file", result: "completed" },
      { timestamp: 2, type: "final", action: "answer", result: "completed" },
      { timestamp: 3, type: "error", action: "cancelled", result: "cancelled" },
    ];

    expect(taskHistoryItems(ledger, turns)).toEqual([
      expect.objectContaining({ label: "Добавь параллакс", type: "error" }),
      expect.objectContaining({ label: "Сделай лендинг", type: "observed" }),
    ]);
  });

  it("keeps task outcomes and omits conversation and continuation entries", () => {
    const turns: Turn[] = [
      { kind: "user", id: "u1", text: "Создай ORBIT" },
      { kind: "agent", id: "a1", runId: "orbit", text: "Готово", toolCalls: [], running: false, completionStatus: "unverified" },
      { kind: "user", id: "u2", text: "Запусти сайт" },
      { kind: "agent", id: "a2", runId: "start", text: "Сайт открыт", running: false, completionStatus: "none", toolCalls: [
        { step: 1, tool: "run_server", arguments: {}, result: "listening", ok: true, server_started: true },
      ] },
      { kind: "user", id: "u3", text: "Спасибо" },
      { kind: "agent", id: "a3", runId: "thanks", text: "Пожалуйста", toolCalls: [], running: false, completionStatus: "none" },
    ];
    const ledger: TaskLedgerEntry[] = [
      { timestamp: 1, type: "partial", action: "delivery 1→2", result: "продолжаю" },
      { timestamp: 2, type: "partial", action: "Создай ORBIT", result: "unverified" },
      { timestamp: 3, type: "partial", action: "next_milestone", result: "следующий шаг" },
      { timestamp: 4, type: "final", action: "Запусти сайт", result: "completed" },
      { timestamp: 5, type: "final", action: "Спасибо", result: "completed" },
    ];

    expect(taskHistoryItems(ledger, turns)).toEqual([
      { id: "start", label: "Запусти сайт", type: "observed" },
      { id: "orbit", label: "Создай ORBIT", type: "unverified" },
    ]);
  });

  it("updates the same task when a resumed run actually confirms its criteria", () => {
    const turns: Turn[] = [
      { kind: "user", id: "u", text: "Создай ORBIT" },
      { kind: "agent", id: "a1", runId: "orbit", text: "Требования открыты", toolCalls: [], running: false, completionStatus: "unverified" },
      { kind: "user", id: "u2", text: "Проверь клавиатуру", steering: { requestId: "r", runId: "orbit", state: "applied" } },
      { kind: "agent", id: "a2", runId: "orbit", text: "Проверила", toolCalls: [], running: false, completionStatus: "confirmed" },
    ];

    expect(taskHistoryItems([], turns)).toEqual([{ id: "orbit", label: "Создай ORBIT", type: "final" }]);
  });

  it("shows only terminal outcomes and keeps the newest bounded entries", () => {
    const ledger: TaskLedgerEntry[] = Array.from({ length: 10 }, (_, i) => ({
      timestamp: i,
      type: i % 2 ? "partial" : "final",
      action: `Задача ${i}`,
      result: "completed",
    }));

    const items = taskHistoryItems(ledger, [], 3);
    expect(items.map((item) => item.label)).toEqual(["Задача 9", "Задача 8", "Задача 7"]);
  });
});

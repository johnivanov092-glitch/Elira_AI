import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { ChatTasks } from "./sharedChatTasks";
import { AgentTurnView } from "./AgentTurn";
import type { TaskLedgerEntry } from "../api/codeAgent";
import type { AgentTurnData } from "./types";

describe("shared chat tasks", () => {
  it("renders no task disclosure without terminal entries", () => {
    const ledger: TaskLedgerEntry[] = [{ timestamp: 1, type: "tool_call", action: "check", result: "" }];
    expect(renderToStaticMarkup(<ChatTasks ledger={ledger} turns={[]} />)).toBe("");
  });

  it("keeps cancelled work partial and newest terminal tasks first", () => {
    const ledger: TaskLedgerEntry[] = [
      { timestamp: 1, type: "final", action: "Проверить сеть", result: "" },
      { timestamp: 2, type: "partial", action: "cancelled", result: "" },
    ];
    const html = renderToStaticMarkup(<ChatTasks ledger={ledger} turns={[
      { kind: "user", id: "first", text: "Проверить сеть" },
      { kind: "user", id: "second", text: "Проверить журналы Windows" },
    ]} />);
    expect(html).toContain("Задачи чата");
    expect(html.indexOf("Проверить журналы Windows")).toBeLessThan(html.indexOf("Проверить сеть"));
    expect(html).toContain("частично");
    expect(html).toContain("есть результат");
    expect(html).not.toContain(">готово<");
    expect(html).not.toContain("open=");
  });

  it("uses the same saved task outcome for readiness and the task list", () => {
    const turn: AgentTurnData = {
      kind: "agent",
      id: "a",
      runId: "orbit",
      text: "Проверила сайт",
      running: false,
      completionStatus: "unverified",
      criteria: [{ text: "Пауза анимации", status: "unconfirmed" }],
      toolCalls: [{ step: 1, tool: "run_bash", arguments: {}, result: "exit=0", ok: true }],
    };
    const readiness = renderToStaticMarkup(<AgentTurnView turn={turn} />);
    const tasks = renderToStaticMarkup(<ChatTasks ledger={[]} turns={[
      { kind: "user", id: "u", text: "Проверь ORBIT" },
      turn,
    ]} />);

    expect(readiness).toContain("Готовность задачи");
    expect(readiness).toContain("· не подтверждено");
    expect(tasks).toContain(">не подтверждено<");
    expect(tasks).not.toContain(">готово<");
  });

  it.each([
    { answerStatus: "degraded" },
    { answerStatus: "needs_input" },
    { answerState: "interrupted", stopReason: "cancelled" },
  ] as const)(
    "keeps old confirmed checks with an unfinished answer partial (%j)",
    (terminal) => {
      const turn: AgentTurnData = {
        kind: "agent",
        id: "a",
        runId: "orbit",
        text: "Проверила часть задачи",
        running: false,
        completionStatus: "confirmed",
        ...terminal,
        criteria: [{ text: "Пауза анимации", status: "confirmed" }],
        toolCalls: [],
      };
      const readiness = renderToStaticMarkup(<AgentTurnView turn={turn} />);
      const tasks = renderToStaticMarkup(<ChatTasks ledger={[]} turns={[
        { kind: "user", id: "u", text: "Проверь ORBIT" },
        turn,
      ]} />);

      expect(readiness).toContain("· частично подтверждено");
      expect(tasks).toContain(">частично<");
      expect(tasks).not.toContain(">готово<");
    },
  );
});

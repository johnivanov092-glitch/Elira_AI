import { describe, expect, it } from "vitest";
import type { CodeAgentToolCall } from "../api/codeAgent";
import { deriveArtifacts } from "./artifacts";
import { deserializeTurns, serializeTurns } from "./turnCodec";
import type { AgentTurnData, Turn } from "./types";

function agent(id: string, toolCalls: CodeAgentToolCall[]): AgentTurnData {
  return { kind: "agent", id, toolCalls, text: "Готово", running: false, completionStatus: "confirmed" };
}

function call(tool: string, fields: Partial<CodeAgentToolCall>): CodeAgentToolCall {
  return { step: 1, tool, arguments: {}, result: "Результат вызова", ...fields };
}

describe("chat history codec", () => {
  it("stores one copy of a superseded exact file snapshot and restores it without a run journal", () => {
    const path = "src/index.html";
    const first = "Исходное содержимое\n".repeat(20);
    const second = "Первое изменение\n".repeat(20);
    const third = "Второе изменение\n".repeat(20);
    const created = call("write_file", { touched_path: path, new_content: first, diff_action: "create" });
    const olderEdit = call("edit_file", { touched_path: path, old_content: first, new_content: second, diff_action: "edit" });
    const latestEdit = call("edit_file", { touched_path: path, old_content: second, new_content: third, diff_action: "edit" });
    const download = call("file_gen", { ok: true, download_url: "/api/skills/download/report.docx" });
    const turns = [agent("older", [created, olderEdit]), agent("latest", [latestEdit, download])];

    const saved = JSON.stringify(serializeTurns(turns));
    const raw = JSON.parse(saved) as AgentTurnData[];
    expect(raw[0].toolCalls[1]).toHaveProperty("old_content_from_previous", true);
    expect(raw[0].toolCalls[1]).not.toHaveProperty("old_content");
    expect(raw[1].toolCalls[0]).toEqual(latestEdit);
    expect(turns[0].toolCalls[1]).toEqual(olderEdit);
    expect(saved.length).toBeLessThan(JSON.stringify(turns).length);

    const restored = deserializeTurns(raw);
    expect(restored).toEqual(turns);
    expect(deriveArtifacts(restored)).toEqual(deriveArtifacts(turns));
    expect(JSON.stringify(serializeTurns(restored))).toBe(saved);
  });

  it("omits only redundant tool checkpoints and retains the actual result and receipts", () => {
    const workflow = { request_id: "r1", question: "Какая папка?", answer: "src" };
    const tool = call("ask_user", { ok: true, workflow_input: workflow, arguments: { question: workflow.question } });
    const streamed = {
      ...tool,
      task_outcome: { witnesses: ["checkpoint"] },
      command_progress: { cursor: 100 },
      runtime_activation: { active_tools: ["ask_user"] },
    };
    const turn = { ...agent("turn", [streamed]), runId: "orphaned-run", establishedFacts: "Вход получен" };
    const turns: Turn[] = [
      { kind: "user", id: "user", text: "Проверить дерево", resources: [{ resource_id: "res-1" }] },
      turn,
    ];

    const restored = deserializeTurns(JSON.parse(JSON.stringify(serializeTurns(turns))));
    expect(restored).toEqual([turns[0], { ...turn, toolCalls: [tool] }]);
    expect(turn.toolCalls[0]).toEqual(streamed);
  });

  it("keeps independent legacy diffs inline, including after a write with no snapshot", () => {
    const previous = "Содержимое другого файла\n".repeat(20);
    const other = call("write_file", { touched_path: "src/other", new_content: previous });
    const firstEdit = call("edit_file", { touched_path: "src/index", old_content: previous, new_content: previous });
    const noSnapshot = call("write_file", { touched_path: "src/index" });
    const afterGap = call("edit_file", { touched_path: "src/index", old_content: previous, new_content: "Новое" });
    const latest = call("write_file", { touched_path: "src/latest", new_content: "Текущий предпросмотр" });
    const turns = [agent("legacy", [other, firstEdit, noSnapshot, afterGap, latest])];

    const raw = JSON.parse(JSON.stringify(serializeTurns(turns))) as AgentTurnData[];
    expect(raw[0].toolCalls).toEqual(turns[0].toolCalls);
    expect(deserializeTurns(turns)).toEqual(turns);
  });
});

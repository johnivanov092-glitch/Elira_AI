// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import type { CodeAgentToolCall } from "../api/codeAgent";
import { lineStat, ToolActivity, ToolCallGroup } from "./ToolCallGroup";

const read: CodeAgentToolCall = {
  step: 1, tool: "read_file", arguments: { path: "src/example.ts" }, result: "File contents", ok: true,
};

describe("activity timeline (owner's variant A, 2026-12-01)", () => {
  it.each([
    ["read_file", "Читаю файл"],
    ["grep", "Ищу в проекте"],
    ["web_search", "Ищу в интернете"],
    ["Шаг 2/3: Проверка файла", "Шаг 2/3: Проверка файла"],
  ])("shows the actual active %s event as a live line on the current step", (tool, label) => {
    const html = renderToStaticMarkup(<ToolCallGroup calls={[read]} activeTool={tool} />);
    expect(html).toContain("data-activity-timeline");
    expect(html).toContain(label);
    expect(html).toContain("tool-activity-spinner");
    expect(html).toContain('aria-live="polite"');
    expect(html).toContain("activity-dot-live");
    expect(html).not.toContain("<details");
  });

  it("shows only the reasoning indicator before the first tool", () => {
    const html = renderToStaticMarkup(<ToolActivity calls={[]} reasoning />);
    expect(html).toContain("Рассуждаю");
    expect(html).not.toContain("data-activity-timeline");
    expect(renderToStaticMarkup(<ToolActivity calls={[]} />)).toBe("");
  });

  it("shows finished tools as chips without live animation", () => {
    const html = renderToStaticMarkup(<ToolCallGroup calls={[read, { ...read, arguments: { path: "D:\\work\\app\\gui.py" } }]} />);
    expect(html).toContain("src/example.ts");
    expect(html).toContain(">app/gui.py<");
    expect(html).not.toContain(">D:\\work");
    expect(html).toContain('title="read_file D:\\work\\app\\gui.py"');
    expect(html).toContain("bg-success");
    expect(html).not.toContain("tool-activity-spinner");
    expect(html).not.toContain("tool-activity-live");
  });

  it("keeps heavy arguments and results unmounted until a chip is opened", () => {
    const result = "x".repeat(5000) + "END_OF_RESULT";
    const html = renderToStaticMarkup(<ToolCallGroup calls={[{ ...read, arguments: { path: "a.ts", offset: 250, nested: { encoding: "utf-8" } }, result, exit_code: 0 }]} />);
    expect(html).not.toContain("Аргументы");
    expect(html).not.toContain("encoding");
    expect(html).not.toContain("END_OF_RESULT");
    expect(html).not.toContain("data-tool-detail");
  });

  it("marks a failed call on its chip and its step without printing the error text", () => {
    const html = renderToStaticMarkup(<ToolCallGroup calls={[{ ...read, ok: false, result: "Файл не найден" }]} />);
    expect(html).toContain("text-danger");
    expect(html).toContain("bg-danger");
    expect(html).not.toContain("Файл не найден");
    expect(html).not.toContain("tool-activity-spinner");
  });

  it("does not animate a stopped operation or report unverified calls as success", () => {
    const html = renderToStaticMarkup(<ToolCallGroup calls={[{ ...read, ok: undefined }]} activeTool="read_file" stopReason="timeout" />);
    expect(html).toContain("таймаут · задача не завершена");
    expect(html).not.toContain("tool-activity-spinner");
    expect(html).not.toContain("bg-success");
  });

  it("groups three or more consecutive calls of one tool and limits a long step", () => {
    const reads = [1, 2, 3].map((n) => ({ ...read, arguments: { path: `f${n}.ts` } }));
    const grouped = renderToStaticMarkup(<ToolCallGroup calls={reads} />);
    expect(grouped).toContain('data-tool-group="read_file"');
    expect(grouped).toContain("×3");
    expect(grouped).not.toContain("f2.ts");
    const tools = ["glob", "grep", "read_file", "run_bash", "web_search", "web_fetch", "grep", "read_file", "glob", "run_bash", "grep"];
    const long = renderToStaticMarkup(<ToolCallGroup calls={tools.map((tool) => ({ ...read, tool, arguments: { pattern: tool } }))} />);
    expect(long).toContain("+ ещё 3");
  });

  it("puts each note on the line before its own tools, with earlier tools first", () => {
    const html = renderToStaticMarkup(<ToolActivity
      calls={[read, { ...read, tool: "edit_file", arguments: { path: "app/gui.py", old_string: "a", new_string: "b" } }]}
      notes={[{ id: "fix", step: 2, text: "Вношу правку.", toolCallIndex: 1 }]}
    />);
    expect(html.match(/data-activity-node=/g)).toHaveLength(2);
    expect(html.indexOf("src/example.ts")).toBeLessThan(html.indexOf("Вношу правку."));
    expect(html.indexOf("Вношу правку.")).toBeLessThan(html.indexOf("app/gui.py"));
  });

  it("opens a chip's arguments and result on click and closes them again", async () => {
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);
    await act(async () => root.render(<ToolCallGroup calls={[{ ...read, result: "RESULT_TEXT" }]} />));
    const chip = container.querySelector<HTMLButtonElement>('[data-tool-chip="read_file"]')!;
    expect(container.textContent).not.toContain("RESULT_TEXT");
    await act(async () => chip.click());
    expect(chip.getAttribute("aria-pressed")).toBe("true");
    expect(container.querySelector("[data-tool-detail]")?.textContent).toContain("RESULT_TEXT");
    await act(async () => chip.click());
    expect(container.querySelector("[data-tool-detail]")).toBeNull();
    await act(async () => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
  });
});

describe("lineStat", () => {
  it("counts only the lines an edit changed, not repeated context", () => {
    const call: CodeAgentToolCall = { ...read, tool: "edit_file", arguments: {
      path: "a.py", old_string: "def f():\n    return 1\n# end", new_string: "def f():\n    x = 2\n    return x\n# end",
    } };
    expect(lineStat(call)).toEqual({ added: 2, removed: 1 });
  });
  it("counts written lines and skips failed or unrelated calls", () => {
    expect(lineStat({ ...read, tool: "write_file", arguments: { path: "b.txt", content: "1\n2\n3" } })).toEqual({ added: 3, removed: 0 });
    expect(lineStat({ ...read, tool: "edit_file", ok: false, arguments: { old_string: "a", new_string: "b" } })).toBeUndefined();
    expect(lineStat(read)).toBeUndefined();
  });
});

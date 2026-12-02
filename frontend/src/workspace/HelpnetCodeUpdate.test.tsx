// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { HelpnetRestartOutcome, HelpnetRuntimeCode } from "../api/helpnet";
import { HelpnetCodeUpdate, restartReason } from "./HelpnetCodeUpdate";

function code(changes: Partial<HelpnetRuntimeCode> = {}, last: HelpnetRestartOutcome | null = null): HelpnetRuntimeCode {
  return { stale: true, loaded_commit: "c5c1d9a", current_commit: "1a2b3c4", uncommitted: 0, started_at: 1000,
    restart: { task_installed: true, last }, ...changes };
}

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.unstubAllGlobals();
});

async function show(props: Parameters<typeof HelpnetCodeUpdate>[0]) {
  await act(async () => root.render(<HelpnetCodeUpdate pollMs={3_600_000} restartPollMs={3_600_000} {...props} />));
}

describe("Helpnet operator restart button", () => {
  it("stays hidden while the operator runs the working tree's backend code", async () => {
    await show({ load: async () => code({ stale: false }) });
    expect(container.innerHTML).toBe("");
  });

  it("names both versions and offers the restart when the backend changed", async () => {
    await show({ load: async () => code() });
    expect(container.textContent).toContain("оператор работает на c5c1d9a, в папке 1a2b3c4");
    expect(container.querySelector("button")?.textContent).toBe("Перезапустить");
  });

  it.each([
    [{ uncommitted: 3 }, "незакоммиченные правки бэкенда (3)"],
    [{ restart: { task_installed: false, last: null } }, "Задача перезапуска не установлена"],
  ])("explains instead of offering the button (%j)", async (changes, text) => {
    await show({ load: async () => code(changes) });
    expect(container.textContent).toContain(text);
    expect(container.querySelector("button")).toBeNull();
  });

  it("restarts, waits through the operator's absence and confirms the new process", async () => {
    let clock = 5_000_000;
    let state = "before";
    const restart = vi.fn(async (): Promise<HelpnetRestartOutcome> => ({ status: "requested" }));
    const load = vi.fn(async () => {
      if (state === "away") throw new Error("Failed to fetch");
      if (state === "after") return code({ stale: false, loaded_commit: "1a2b3c4", started_at: clock / 1000 + 5 });
      return code();
    });
    await show({ load, restart, now: () => clock, restartPollMs: 10 });
    await act(async () => container.querySelector("button")!.click());
    expect(restart).toHaveBeenCalledOnce();
    expect(container.textContent).toContain("Перезапускаю оператор Helpnet");
    state = "away";
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 40)); });
    expect(container.textContent).toContain("Перезапускаю оператор Helpnet");
    state = "after";
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 40)); });
    expect(container.textContent).toContain("Оператор перезапущен на 1a2b3c4.");
  });

  it("shows the task's refusal in Russian and the route's own refusal text", async () => {
    let refused = false;
    const load = async () => refused
      ? code({}, { status: "refused", reason: "the runtime is not quiet: {'agent_runs': 1}" })
      : code();
    await show({ load, restart: async () => { refused = true; return { status: "requested" }; }, restartPollMs: 10 });
    await act(async () => container.querySelector("button")!.click());
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 40)); });
    expect(container.textContent).toContain("Перезапуск не выполнен: в чатах ПК идёт работа");
    await act(async () => container.querySelector("button")!.click());
    await show({ load: async () => code(), restart: async () => { throw new Error("Код бэкенда не менялся с запуска — перезапуск не нужен."); } });
    await act(async () => container.querySelector("button")!.click());
    expect(container.textContent).toContain("Перезапуск не выполнен: Код бэкенда не менялся");
  });

  it("translates known script refusals and keeps unknown ones", () => {
    expect(restartReason("a Helpnet factory operation holds the enrollment lock; nothing was changed")).toContain("выдача пакета");
    expect(restartReason("D:/x: the Helpnet factories do not import cleanly (SyntaxError)")).toContain("не загружается");
    expect(restartReason("restart task did not start")).toContain("планировщик Windows не запустил");
    expect(restartReason("something new")).toBe("something new");
  });
});

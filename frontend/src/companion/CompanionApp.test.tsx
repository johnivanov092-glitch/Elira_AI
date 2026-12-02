// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { StreamCodeAgentArgs } from "../api/codeAgent";

const fake = vi.hoisted(() => ({
  create: vi.fn(), get: vi.fn(), patch: vi.fn(), cancel: vi.fn(), speechStop: vi.fn(),
  native: false, regions: vi.fn(), drag: vi.fn(), upload: vi.fn(),
  list: vi.fn(), openMain: vi.fn(), openHelpnet: vi.fn(), helpnet: vi.fn(), voiceToggle: vi.fn(),
  selection: null as null | ((capture: { text?: string | null; error?: string | null }) => void),
  voice: null as null | { onText: (text: string) => void; onFailure: (failure: "no-microphone" | "nothing-heard" | "transcription-failed") => void },
  handlers: [] as StreamCodeAgentArgs[],
}));
vi.mock("../api/helpnet", () => ({ helpnetRequest: fake.helpnet }));
vi.mock("../workspace/useVoiceInput", () => ({
  useVoiceInput: (onText: (text: string) => void, onFailure: (failure: "no-microphone" | "nothing-heard" | "transcription-failed") => void) => {
    fake.voice = { onText, onFailure };
    return { recording: false, busy: false, toggle: fake.voiceToggle };
  },
}));
vi.mock("../api/resources", async (importOriginal) => ({
  ...await importOriginal<typeof import("../api/resources")>(),
  uploadResource: fake.upload,
}));
vi.mock("../api/codeAgent", async (importOriginal) => ({
  ...await importOriginal<typeof import("../api/codeAgent")>(),
  createCodeSession: fake.create,
  getCodeSession: fake.get,
  patchCodeSession: fake.patch,
  cancelCodeAgent: fake.cancel,
  listCodeSessions: fake.list,
  streamCodeAgent: (args: StreamCodeAgentArgs) => {
    fake.handlers.push(args);
    return new Promise<void>(() => {});
  },
}));
vi.mock("../components/MarkdownRenderer", () => ({ default: ({ content }: { content: string }) => <div>{content}</div> }));
vi.mock("../workspace/voice", () => ({ speak: async () => {}, stop: fake.speechStop }));
vi.mock("./tauriBridge", () => ({
  inTauri: () => fake.native, onExplainScreen: async () => () => {}, setHitRegions: fake.regions,
  startWindowDrag: fake.drag, openMainChat: fake.openMain, captureScreen: vi.fn(), pngFile: vi.fn(),
  openHelpnet: fake.openHelpnet,
  onSelection: async (handler: (capture: { text?: string | null; error?: string | null }) => void) => {
    fake.selection = handler;
    return () => {};
  },
}));

import CompanionApp from "./CompanionApp";
import * as bg from "../workspace/backgroundRuns";
import { serializeTurns } from "../workspace/turnCodec";

let root: Root;
let container: HTMLDivElement;
let sessionId: string;

const button = (label: string): HTMLButtonElement => {
  const found = container.querySelector<HTMLButtonElement>(`button[aria-label="${label}"]`);
  if (!found) throw new Error(`Missing button ${label}`);
  return found;
};

async function click(element: Element): Promise<void> {
  await act(async () => { element.dispatchEvent(new MouseEvent("click", { bubbles: true })); });
}

async function ask(question: string): Promise<StreamCodeAgentArgs> {
  await click(button("Элира — мини"));
  const input = container.querySelector<HTMLInputElement>(".cmp-input input")!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, question);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await act(async () => {
    input.form!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  });
  const handler = fake.handlers.at(-1);
  if (!handler) throw new Error("Companion did not start its canonical run");
  await act(async () => { handler.onRunId?.(handler.runId!); });
  return handler;
}

beforeEach(async () => {
  vi.useFakeTimers();
  localStorage.clear();
  (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  sessionId = `companion-${crypto.randomUUID()}`;
  fake.handlers.length = 0;
  fake.create.mockReset().mockResolvedValue({ id: sessionId });
  fake.get.mockReset().mockResolvedValue(undefined);
  fake.patch.mockReset().mockResolvedValue({});
  fake.cancel.mockReset().mockImplementation(async (runId: string) => ({ ok: true, state: "stopped", run_id: runId }));
  fake.speechStop.mockClear();
  fake.native = false;
  fake.regions.mockReset().mockResolvedValue(undefined);
  fake.drag.mockReset().mockResolvedValue(undefined);
  fake.upload.mockReset().mockImplementation(async (file: File) => (
    { resource_id: "shot", name: file.name, kind: "image", content_type: file.type, size: file.size }));
  fake.list.mockReset().mockResolvedValue([]);
  fake.openMain.mockReset().mockResolvedValue(undefined);
  fake.openHelpnet.mockReset().mockResolvedValue(undefined);
  fake.helpnet.mockReset().mockRejectedValue(new Error("Helpnet is not running"));
  fake.voiceToggle.mockReset();
  fake.selection = null;
  fake.voice = null;
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  await act(async () => { root.render(<CompanionApp />); });
});

afterEach(async () => {
  await act(async () => { root.unmount(); });
  container.remove();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

describe("companion mini-chat interactions", () => {
  it("shows only the round Spark: no full-body figure and no view switch", async () => {
    expect(container.querySelector(".cmp-mini-mark")).not.toBeNull();
    expect(container.querySelector(".cmp-figure, .cmp-body, .cmp-root img")).toBeNull();
    expect(container.querySelector('button[aria-label="Показать персонажа"], button[aria-label="Свернуть в мини"]')).toBeNull();
    // «Объясни экран» is only in the chat box; nothing waits under the idle spark.
    expect(container.querySelector(".cmp-dock")).toBeNull();
    await click(button("Элира — мини"));
    expect(container.querySelector('.cmp-input button[title="Объясни экран (Ctrl+Shift+E)"]')).not.toBeNull();
  });

  it("attaches a screenshot pasted with Ctrl+V to the next question, and leaves text pastes alone", async () => {
    await click(button("Элира — мини"));
    const input = container.querySelector<HTMLInputElement>(".cmp-input input")!;
    const paste = async (clipboardData: unknown) => {
      const event = new Event("paste", { bubbles: true, cancelable: true }) as Event & { clipboardData: unknown };
      event.clipboardData = clipboardData;
      await act(async () => { input.dispatchEvent(event); });
      return event.defaultPrevented;
    };
    expect(await paste({ items: [], getData: () => "обычный текст" })).toBe(false);
    expect(container.querySelector(".cmp-file")).toBeNull();

    const shot = new File(["png"], "image.png", { type: "image/png" });
    expect(await paste({ items: [{ kind: "file", type: "image/png", getAsFile: () => shot }], getData: () => "" })).toBe(true);
    expect(container.querySelector(".cmp-file")?.textContent).toMatch(/^Скриншот \d{2}-\d{2}-\d{2}\.png$/);
    expect(fake.upload).toHaveBeenCalledWith(expect.any(File), sessionId);
    await act(async () => { await Promise.resolve(); });
    expect(container.querySelector<HTMLButtonElement>('.cmp-input button[aria-label="Отправить"]')!.disabled).toBe(true);

    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "Что на скриншоте?");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => { input.form!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })); });
    const handler = fake.handlers.at(-1)!;
    expect(handler.message).toBe("Что на скриншоте?");
    expect(handler.resources?.map((item) => item.resource_id)).toEqual(["shot"]);
    expect(container.querySelector(".cmp-file")).toBeNull();
    expect(fake.create).toHaveBeenCalledTimes(1);
  });

  it("reopens its saved chat from the Spark", async () => {
    const handler = await ask("Сохрани мини-разговор");
    await act(async () => {
      handler.onEvent?.({ type: "final_response", step: 1, text: "Сохранённый мини-ответ", citations: [] });
      handler.onEvent?.({ type: "done", ok: true, run_id: handler.runId!, steps: 1, stop_reason: "answer", error: null });
    });
    const ids = bg.getSnapshot(sessionId).turns.map(turn => turn.id);
    await click(button("Закрыть мини-чат"));
    await click(button("Элира — мини"));
    expect(container.querySelector(".cmp-bubble")?.textContent).toContain("Сохранённый мини-ответ");
    expect(bg.getSnapshot(sessionId).turns.map(turn => turn.id)).toEqual(ids);
    expect(fake.create).toHaveBeenCalledTimes(1); expect(fake.cancel).not.toHaveBeenCalled();
  });

  it("hides the open chat on a second click of the Spark and shows it again on the next", async () => {
    const handler = await ask("Покажи и спрячь");
    await act(async () => {
      handler.onEvent?.({ type: "final_response", step: 1, text: "Ответ остаётся", citations: [] });
      handler.onEvent?.({ type: "done", ok: true, run_id: handler.runId!, steps: 1, stop_reason: "answer", error: null });
    });
    expect(container.querySelector(".cmp-bubble")).not.toBeNull();
    await click(button("Элира — мини"));
    expect(container.querySelector(".cmp-bubble")).toBeNull();
    expect(container.querySelector(".cmp-input")).toBeNull();
    await click(button("Элира — мини"));
    expect(container.querySelector(".cmp-bubble")?.textContent).toContain("Ответ остаётся");
    expect(fake.cancel).not.toHaveBeenCalled();
  });

  it("stays the round Spark with an old full-view preference or unavailable storage", async () => {
    localStorage.setItem("elira.companion.viewMode", "full");
    await act(async () => { root.unmount(); });
    root = createRoot(container);
    await act(async () => { root.render(<CompanionApp />); });
    expect(container.querySelector(".cmp-mini-mark")).not.toBeNull();
    expect(container.querySelector(".cmp-body")).toBeNull();

    const read = vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => { throw new Error("storage unavailable"); });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("storage unavailable"); });
    await act(async () => { root.unmount(); });
    root = createRoot(container);
    await act(async () => { root.render(<CompanionApp />); });
    expect(container.querySelector(".cmp-mini-mark")).not.toBeNull();
    expect(container.querySelector(".cmp-body")).toBeNull();
    read.mockRestore();
  });

  it("uses only the approved Spark after upgrading from a saved alternate mini logo", async () => {
    localStorage.setItem("elira.companion.viewMode", "mini");
    localStorage.setItem("elira.companion.miniStyle", "elira");
    await act(async () => { root.unmount(); });
    root = createRoot(container);
    await act(async () => { root.render(<CompanionApp />); });
    expect(container.querySelector('svg.cmp-mini-mark[aria-label="Elira"] image')?.getAttribute("href")).toContain("elira-spark.svg");
    expect(container.querySelector('[aria-label="Значок мини"]')).toBeNull();
    expect(container.querySelector('[data-hit="mini-style"]')).toBeNull();
    expect(container.querySelector('button[aria-label="Логотип Элиры"]')).toBeNull();
    expect(fake.create).not.toHaveBeenCalled();
  });

  it("keeps the current conversation and canonical Stop after closing the bubble", async () => {
    const handler = await ask("Не теряй текущую задачу");
    const ids = bg.getSnapshot(sessionId).turns.map((turn) => turn.id);
    expect(bg.isRunning(sessionId)).toBe(true);
    expect(fake.cancel).not.toHaveBeenCalled();
    expect(bg.getSnapshot(sessionId).turns.map((turn) => turn.id)).toEqual(ids);
    expect(container.querySelector(".cmp-bubble")?.textContent).toContain("Не теряй текущую задачу");
    await click(button("Закрыть мини-чат"));
    const stop = button("Остановить задачу");
    expect(stop.closest(".cmp-dock")).not.toBeNull();
    await click(stop);
    expect(fake.cancel).toHaveBeenCalledWith(handler.runId);
    expect(bg.getSnapshot(sessionId).runControlState).toBe("stopped");
    expect(bg.getSnapshot(sessionId).turns.map((turn) => turn.id)).toEqual(ids);
    expect(fake.create).toHaveBeenCalledTimes(1);
    await click(button("Элира — мини"));
    expect(container.querySelector(".cmp-bubble")?.textContent).toContain("Не теряй текущую задачу");
  });

  it("keeps an unsent question and reopens the same input from the Spark keyboard control", async () => {
    await click(button("Элира — мини"));
    const input = container.querySelector<HTMLInputElement>(".cmp-input input")!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "Мой черновик");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => {
      input.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    });
    expect(container.querySelector(".cmp-input")).toBeNull();
    // Keyboard activation and accessibility Invoke use the same native button click.
    await click(button("Элира — мини"));
    expect(container.querySelector<HTMLInputElement>(".cmp-input input")?.value).toBe("Мой черновик");
    expect(fake.create).not.toHaveBeenCalled();
  });

  it("reports only the Spark hit region while idle and does not open the chat after a drag", async () => {
    fake.native = true;
    vi.spyOn(globalThis, "requestAnimationFrame").mockImplementation((callback) => { callback(0); return 1; });
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
      return this.classList.contains("cmp-mini") ? new DOMRect(490, 388, 52, 52) : new DOMRect(446, 448, 106, 30);
    });
    await act(async () => { root.unmount(); });
    root = createRoot(container);
    await act(async () => { root.render(<CompanionApp />); });
    expect(fake.regions).toHaveBeenLastCalledWith([{ x: 490, y: 388, width: 52, height: 52 }]);
    const mini = container.querySelector(".cmp-mini")!;
    const pointer = (type: string, x: number) => {
      const event = new MouseEvent(type, { bubbles: true, button: 0, buttons: 1, screenX: x, screenY: 100 });
      mini.dispatchEvent(event);
    };
    await act(async () => { pointer("pointerdown", 100); pointer("pointermove", 110); pointer("pointerup", 110); });
    await act(async () => { mini.dispatchEvent(new MouseEvent("click", { bubbles: true, detail: 1 })); });
    expect(fake.drag).toHaveBeenCalledTimes(1);
    expect(container.querySelector(".cmp-input")).toBeNull();
    // Native dragging can consume pointerup/click; the next keyboard activation must still work.
    await act(async () => { pointer("pointerdown", 100); pointer("pointermove", 110); });
    await click(mini);
    expect(container.querySelector(".cmp-input")).not.toBeNull();
    expect(fake.create).not.toHaveBeenCalled();
  });

  it("closes with X, keeps the avatar and canonical history, and reopens the same answer", async () => {
    const handler = await ask("Сохрани этот разговор");
    const ids = bg.getSnapshot(sessionId).turns.map((turn) => turn.id);
    const speechBefore = fake.speechStop.mock.calls.length;
    await click(button("Закрыть мини-чат"));
    expect(container.querySelector(".cmp-bubble")).toBeNull();
    expect(container.querySelector(".cmp-input")).toBeNull();
    expect(container.querySelector('[aria-label="Элира — мини"]')).not.toBeNull();
    expect(fake.speechStop.mock.calls.length).toBe(speechBefore + 1);
    expect(fake.cancel).not.toHaveBeenCalled();
    expect(bg.getSnapshot(sessionId).turns.map((turn) => turn.id)).toEqual(ids);

    await act(async () => {
      handler.onEvent?.({ type: "final_response", step: 1, text: "Сохранённый ответ", citations: [] });
      handler.onEvent?.({ type: "done", ok: true, run_id: handler.runId!, steps: 1, stop_reason: "answer", error: null });
    });
    expect(container.querySelector(".cmp-bubble")).toBeNull();
    await click(button("Элира — мини"));
    await act(async () => { vi.advanceTimersByTime(7000); });
    expect(container.querySelector(".cmp-bubble")?.textContent).toContain("Сохрани этот разговор");
    expect(container.querySelector(".cmp-bubble")?.textContent).toContain("Сохранённый ответ");
    expect(bg.getSnapshot(sessionId).turns.map((turn) => turn.id)).toEqual(ids);
    expect(fake.create).toHaveBeenCalledTimes(1);
  });

  it("stops only its bound canonical run, reports unconfirmed cleanup and retries that same ID", async () => {
    const handler = await ask("Долгая задача");
    // The final answer may arrive before tool cleanup/done; keep it and still show cancellation errors.
    await act(async () => {
      handler.onEvent?.({ type: "final_response", step: 1, text: "Ответ уже принят", citations: [] });
    });
    const unrelated = `other-${crypto.randomUUID()}`;
    bg.send({ sessionId: unrelated, text: "Другая задача", mode: "code", projectRoot: "", model: "auto" });
    const stop = vi.spyOn(bg, "stop");
    let finish!: (receipt: unknown) => void;
    fake.cancel.mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }));
    await click(button("Остановить задачу"));
    expect(stop).toHaveBeenCalledWith(sessionId);
    expect(fake.cancel).toHaveBeenCalledWith(handler.runId);
    expect(button("Останавливаю…").disabled).toBe(true);
    expect(container.textContent).toContain("Останавливаю…");
    expect(container.textContent).not.toContain("Остановлено.");
    expect(container.querySelector<HTMLInputElement>(".cmp-reply input")?.disabled).toBe(true);
    expect(bg.isRunning(unrelated)).toBe(true);

    await act(async () => {
      finish({ ok: false, state: "cancel_failed", run_id: handler.runId, error: "process 7312 is still alive" });
    });
    expect(container.textContent).toContain("Остановка не подтверждена: process 7312 is still alive");
    expect(container.querySelector('[role="alert"]')?.textContent).toContain("process 7312 is still alive");
    expect(button("Повторить остановку").disabled).toBe(false);
    expect(container.querySelector<HTMLInputElement>(".cmp-reply input")?.disabled).toBe(true);
    expect(bg.getSnapshot(sessionId).runControlState).toBe("cancel_failed");

    await click(button("Повторить остановку"));
    expect(fake.cancel.mock.calls.map(([id]) => id)).toEqual([handler.runId, handler.runId]);
    expect(bg.getSnapshot(sessionId).runControlState).toBe("stopped");
    expect(container.textContent).toContain("Остановлено.");
    expect(container.querySelector(".cmp-root")?.className).not.toContain("cmp--speaking");
    expect(container.querySelector<HTMLInputElement>(".cmp-reply input")?.disabled).toBe(false);
    expect(bg.isRunning(unrelated)).toBe(true);
    await bg.stop(unrelated);
  });

  it("keeps Stop available after closing an active conversation", async () => {
    const handler = await ask("Фоновая задача");
    await click(button("Закрыть мини-чат"));
    expect(container.querySelector(".cmp-bubble")).toBeNull();
    const stop = button("Остановить задачу");
    expect(stop.closest(".cmp-dock")).not.toBeNull();
    await click(stop);
    expect(fake.cancel).toHaveBeenCalledWith(handler.runId);
    expect(bg.getSnapshot(sessionId).runControlState).toBe("stopped");
    expect(container.querySelector(".cmp-bubble")).toBeNull();
  });

  it("starts a new conversation in a new chat and leaves the previous chat as it was", async () => {
    const handler = await ask("Первый разговор");
    // A running task keeps its conversation: no new one until it answers or is stopped.
    expect(button("Новый разговор").disabled).toBe(true);
    await act(async () => {
      handler.onEvent?.({ type: "final_response", step: 1, text: "Ответ первого", citations: [] });
      handler.onEvent?.({ type: "done", ok: true, run_id: handler.runId!, steps: 1, stop_reason: "answer", error: null });
    });
    expect(fake.patch).toHaveBeenCalledWith(sessionId, expect.objectContaining({ title: "Компаньон: Первый разговор" }));
    const first = sessionId;
    const savedFirst = () => fake.patch.mock.calls.filter(([id]) => id === first).at(-1)?.[1] as { turns: unknown[] };
    const saved = savedFirst();
    expect(saved.turns).toHaveLength(2);

    await click(button("Новый разговор"));
    expect(container.querySelector(".cmp-bubble")).toBeNull();
    expect(localStorage.getItem("elira.companion.sessionId")).toBeNull();
    const input = container.querySelector<HTMLInputElement>(".cmp-input input")!;
    const second = `companion-${crypto.randomUUID()}`;
    fake.create.mockResolvedValueOnce({ id: second });
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "Второй разговор");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => { input.form!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })); });

    expect(fake.create).toHaveBeenCalledTimes(2);
    expect(fake.handlers.at(-1)!.sessionId).toBe(second);
    expect(localStorage.getItem("elira.companion.sessionId")).toBe(second);
    // The previous chat keeps what it saved: nothing rewrites or empties it.
    expect(savedFirst()).toBe(saved);
    const bubble = container.querySelector(".cmp-bubble")?.textContent ?? "";
    expect(bubble).toContain("Второй разговор");
    expect(bubble).not.toContain("Ответ первого");
    await bg.stop(second);
  });

  it("lists past companion chats only and continues the picked one in the bubble", async () => {
    fake.list.mockResolvedValue([
      { id: "other", title: "Обычный чат", updated_at: 3, created_at: 1, project_root: null, model: null, num_ctx: null, pinned: false },
      { id: "older", title: "Компаньон: Старый вопрос", updated_at: 2, created_at: 1, project_root: null, model: null, num_ctx: null, pinned: false },
    ]);
    fake.get.mockImplementation(async (id: string) => id === "older" ? {
      id, title: "Компаньон: Старый вопрос", turns: serializeTurns([
        { kind: "user", id: "u-old", text: "Старый вопрос" },
        { kind: "agent", id: "a-old", toolCalls: [], text: "Старый ответ", running: false, answerState: "accepted", stopReason: "answer" },
      ]), task_ledger: [], context_state: null,
    } : undefined);
    await click(button("Элира — мини"));
    await click(button("Прошлые разговоры"));
    const items = [...container.querySelectorAll(".cmp-history-list button")].map((item) => item.textContent);
    expect(items).toHaveLength(1);
    expect(items[0]).toContain("Старый вопрос");

    await click(container.querySelector(".cmp-history-list button")!);
    const bubble = container.querySelector(".cmp-bubble")?.textContent ?? "";
    expect(bubble).toContain("Старый вопрос");
    expect(bubble).toContain("Старый ответ");
    expect(localStorage.getItem("elira.companion.sessionId")).toBe("older");
    expect(container.querySelector(".cmp-caret")).toBeNull(); // an old answer is not typed out again
    expect(fake.create).not.toHaveBeenCalled();
  });

  it("attaches a file dropped on the spark to the next question", async () => {
    const report = new File(["отчёт"], "отчёт.pdf", { type: "application/pdf" });
    const drop = new Event("drop", { bubbles: true, cancelable: true }) as Event & { dataTransfer: unknown };
    drop.dataTransfer = { types: ["Files"], files: [report] };
    await act(async () => { button("Элира — мини").dispatchEvent(drop); });
    expect(drop.defaultPrevented).toBe(true);
    expect(fake.upload).toHaveBeenCalledWith(report, sessionId);
    expect(container.querySelector(".cmp-input .cmp-file")?.textContent).toContain("отчёт.pdf");

    const input = container.querySelector<HTMLInputElement>(".cmp-input input")!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "О чём отчёт?");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => { input.form!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })); });
    expect(fake.handlers.at(-1)!.resources?.map((item) => item.resource_id)).toEqual(["shot"]);
  });

  it("asks a spoken question at once and says when the microphone is unavailable", async () => {
    await click(button("Элира — мини"));
    await click(button("Спросить голосом"));
    expect(fake.voiceToggle).toHaveBeenCalledTimes(1);
    await act(async () => { fake.voice!.onText("Какая погода завтра?"); });
    expect(fake.handlers.at(-1)!.message).toBe("Какая погода завтра?");
    await bg.stop(sessionId);
    await act(async () => { fake.voice!.onFailure("no-microphone"); });
    expect(container.querySelector(".cmp-bubble")?.textContent).toContain("Нет доступа к микрофону.");
  });

  it("offers explain, translate and fix for a text selected in another program", async () => {
    await act(async () => { await Promise.resolve(); });
    await act(async () => { fake.selection!({ text: "Hello, world" }); });
    expect(container.querySelector(".cmp-pick-text")?.textContent).toBe("Hello, world");
    await click([...container.querySelectorAll(".cmp-pick button")].find((item) => item.textContent?.includes("Переведи"))!);
    const message = fake.handlers.at(-1)!.message;
    expect(message).toContain("Переведи этот текст");
    expect(message).toContain("Hello, world");
    expect(container.querySelector(".cmp-pick")).toBeNull();
    await bg.stop(sessionId);

    await act(async () => { fake.selection!({ text: "" }); });
    expect(container.querySelector(".cmp-pick")).toBeNull();
    expect(container.textContent).toContain("Не нашла выделенного текста");
  });

  it("lights the spark for a long task of the main window and for new Helpnet alerts", async () => {
    const signal = { id: "s1", kind: "task", sessionId: "main-chat", title: "Собери отчёт", at: 1 };
    await act(async () => {
      window.dispatchEvent(new StorageEvent("storage", { key: "elira.companion.signal", newValue: JSON.stringify(signal) }));
    });
    expect(button("Элира — мини").className).toContain("cmp-mini--signal");
    expect(container.querySelector(".cmp-signal")?.textContent).toContain("Готово: «Собери отчёт»");
    await click([...container.querySelectorAll(".cmp-signal button")].find((item) => item.textContent === "Открыть чат")!);
    expect(fake.openMain).toHaveBeenCalledWith("main-chat");
    expect(button("Элира — мини").className).not.toContain("cmp-mini--signal");

    // Helpnet: the first count is the starting point, only a rise is a signal.
    await act(async () => { root.unmount(); });
    fake.helpnet.mockReset().mockResolvedValueOnce({ unread: 2 }).mockResolvedValue({ unread: 3 });
    root = createRoot(container);
    await act(async () => { root.render(<CompanionApp />); });
    expect(container.querySelector(".cmp-signal")).toBeNull();
    await act(async () => { vi.advanceTimersByTime(20_000); });
    await act(async () => { await Promise.resolve(); });
    expect(container.querySelector(".cmp-signal")?.textContent).toContain("Helpnet: новые оповещения — 3");
    await click([...container.querySelectorAll(".cmp-signal button")].find((item) => item.textContent === "Открыть Helpnet")!);
    expect(fake.openHelpnet).toHaveBeenCalledTimes(1);
  });
});

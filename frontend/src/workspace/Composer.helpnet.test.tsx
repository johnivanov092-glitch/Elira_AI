// @vitest-environment jsdom
import { act, useState } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const io = vi.hoisted(() => ({ upload: vi.fn(), library: vi.fn(), microphone: vi.fn(() => null) }));
vi.mock("../api/resources", () => ({ uploadResource: io.upload }));
vi.mock("../api/library", () => ({ importResourceToLibrary: io.library }));
vi.mock("./MicButton", () => ({ MicButton: io.microphone }));
import { Composer } from "./Composer";

let root: Root;
let container: HTMLDivElement;
beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.clear();
  io.upload.mockClear(); io.library.mockClear(); io.microphone.mockClear();
  container = document.createElement("div"); document.body.append(container); root = createRoot(container);
});
afterEach(async () => {
  await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals();
});
const click = async (node: Element) => act(async () => { node.dispatchEvent(new MouseEvent("click", { bubbles: true })); });
async function type(text: string) {
  const input = container.querySelector("textarea")!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(input, text);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}
function Harness({ onSend, running = false }: { onSend: Parameters<typeof Composer>[0]["onSend"]; running?: boolean }) {
  const [value, setValue] = useState("");
  return <Composer scope="helpnet" allowSteering={false} value={value} onChange={setValue} sessionId="helpnet:client-test"
    onSend={onSend} running={running} onStop={() => {}} />;
}

it("uses the real shared Brain/shield controls without project uploads, microphone, library or plugin IO", async () => {
  localStorage.setItem("elira.permissionMode", "bypass"); localStorage.setItem("elira.thinking", "medium");
  const send = vi.fn().mockResolvedValue(true);
  await act(async () => root.render(<Harness onSend={send}/>));
  expect(container.querySelector('input[type="file"]')).toBeNull();
  expect(container.querySelector('[aria-label="Скиллы и плагины"]')).toBeNull();
  expect(container.querySelector('[aria-label="Проект, файлы, скиллы"]')).toBeNull();
  expect(container.querySelector("textarea")!.placeholder).not.toContain("перетащи");
  await click(container.querySelector('[aria-label="Права доступа: Спрашивать"]')!);
  await click([...container.querySelectorAll("button")].find(node => node.textContent?.includes("Контроль риска"))!);
  await click(container.querySelector('[aria-label="Мышление: Выкл"]')!);
  await click([...container.querySelectorAll("button")].find(node => node.textContent?.includes("Максимальное"))!);
  await type("Проверь выбранный ПК");
  await click(container.querySelector('[aria-label="Отправить"]')!);
  expect(send).toHaveBeenCalledWith("Проверь выбранный ПК", "code", undefined, "accept_edits", "xhigh");
  expect(container.querySelector("textarea")!.value).toBe("");
  expect(localStorage.getItem("elira.permissionMode")).toBe("bypass");
  expect(localStorage.getItem("elira.thinking")).toBe("medium");
  expect(localStorage.getItem("helpnet.permissionMode")).toBe("accept_edits");
  expect(localStorage.getItem("helpnet.thinking")).toBe("xhigh");
  expect(io.upload).not.toHaveBeenCalled(); expect(io.library).not.toHaveBeenCalled(); expect(io.microphone).not.toHaveBeenCalled();
});

it("keeps the submitted draft on refusal and bounds the shared autosize to ten lines", async () => {
  const send = vi.fn().mockResolvedValue(false);
  await act(async () => root.render(<Harness onSend={send}/>));
  const input = container.querySelector("textarea")!;
  input.style.lineHeight = "20px"; input.style.paddingTop = "0px"; input.style.paddingBottom = "0px";
  let height = 600;
  Object.defineProperty(input, "scrollHeight", { get: () => height });
  await type("Многострочная задача");
  expect(input.style.height).toBe("200px"); expect(input.style.overflowY).toBe("auto");
  await click(container.querySelector('[aria-label="Отправить"]')!);
  expect(input.value).toBe("Многострочная задача");
  height = 20; await type("Коротко");
  expect(input.style.height).toBe("20px"); expect(input.style.overflowY).toBe("hidden");
});

it("retains a real Stop while unsupported steering cannot dispatch another private task", async () => {
  const send = vi.fn().mockResolvedValue(true), stop = vi.fn();
  await act(async () => root.render(<Composer scope="helpnet" allowSteering={false} value="Следующая задача" onChange={() => {}}
    sessionId="helpnet:client-test" onSend={send} running={true} runControlState="running" onStop={stop}/>));
  expect(container.querySelector("textarea")!.disabled).toBe(true);
  expect((container.querySelector('[aria-label="Отправить уточнение"]') as HTMLButtonElement).disabled).toBe(true);
  await click(container.querySelector('[aria-label="Остановить"]')!);
  expect(stop).toHaveBeenCalledOnce(); expect(send).not.toHaveBeenCalled();
});

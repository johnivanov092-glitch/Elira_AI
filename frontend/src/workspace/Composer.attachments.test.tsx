// @vitest-environment jsdom
import { act, useState } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { ResourceRef } from "../api/resources";
import { Composer, type ComposerAttachControls } from "./Composer";

const upload = vi.hoisted(() => vi.fn());
vi.mock("../api/resources", () => ({ uploadResource: upload }));
vi.mock("./MicButton", () => ({ MicButton: () => null }));

let root: Root;
let container: HTMLDivElement;
let controls: ComposerAttachControls;

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.clear();
  upload.mockReset();
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.unstubAllGlobals();
});

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: Error) => void;
  const promise = new Promise<T>((ok, fail) => {
    resolve = ok;
    reject = fail;
  });
  return { promise, resolve, reject };
}

function resource(file: File, id: string): ResourceRef {
  return { resource_id: id, name: file.name, kind: "document", content_type: file.type, size: file.size };
}

function Harness({ send }: { send: Parameters<typeof Composer>[0]["onSend"] }) {
  const [value, setValue] = useState("Проверь вложения");
  return <Composer sessionId="attachment-chat" value={value} onChange={setValue}
    running={false} onStop={() => {}} onSend={send} onAttachReady={(next) => { controls = next; }} />;
}

const render = async (send: Parameters<typeof Composer>[0]["onSend"]) => act(async () => {
  root.render(<Harness send={send} />);
});
const attach = async (...files: File[]) => act(async () => controls.attachFiles(files));
function button(label: string, parent: ParentNode = container): HTMLButtonElement {
  const element = parent.querySelector<HTMLButtonElement>(`button[aria-label="${label}"]`);
  if (!element) throw new Error(`Missing button: ${label}`);
  return element;
}
const click = async (node: HTMLButtonElement) => act(async () => node.click());

it("keeps the draft and cancels a deferred send when one attachment fails", async () => {
  const good = new File(["good"], "ready.txt");
  const bad = new File(["bad"], "broken.txt");
  const pending = deferred<ResourceRef>();
  upload.mockResolvedValueOnce(resource(good, "good")).mockReturnValueOnce(pending.promise);
  const send = vi.fn().mockResolvedValue(true);
  await render(send);
  await attach(good, bad);
  await click(button("Отправить"));
  expect(send).not.toHaveBeenCalled();

  await act(async () => pending.reject(new Error("Сервер недоступен")));
  expect(send).not.toHaveBeenCalled();
  expect(container.querySelector("textarea")!.value).toBe("Проверь вложения");
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("broken.txt");
  expect(container.querySelector('[title="Сервер недоступен"]')).not.toBeNull();

  const failedChip = container.querySelector('[title="Сервер недоступен"]')!;
  await click(button("Убрать вложение", failedChip));
  expect(send).not.toHaveBeenCalled();
  await click(button("Отправить"));
  expect(send).toHaveBeenCalledOnce();
  expect(send.mock.calls[0][2]).toEqual([{ ...resource(good, "good"), status: "ready" }]);
});

it("retries a failed chip once with the original file and waits for a new send", async () => {
  const file = new File(["retry"], "retry.txt");
  const retry = deferred<ResourceRef>();
  upload.mockRejectedValueOnce(new Error("Сеть недоступна")).mockReturnValueOnce(retry.promise);
  const send = vi.fn().mockResolvedValue(true);
  await render(send);
  await attach(file);
  await click(button("Отправить"));
  expect(send).not.toHaveBeenCalled();

  const retryButton = button("Повторить загрузку retry.txt");
  await act(async () => {
    retryButton.click();
    retryButton.click();
  });
  expect(upload.mock.calls).toEqual([[file, "attachment-chat"], [file, "attachment-chat"]]);
  await act(async () => retry.resolve(resource(file, "retried")));
  expect(container.querySelector('[role="alert"]')).toBeNull();
  expect(send).not.toHaveBeenCalled();
  await click(button("Отправить"));
  expect(send).toHaveBeenCalledOnce();
  expect(send.mock.calls[0][2]).toEqual([{ ...resource(file, "retried"), status: "ready" }]);
});

it("waits for both overlapping uploads even if the files have the same name", async () => {
  const first = new File(["first"], "same.txt");
  const second = new File(["second"], "same.txt");
  const firstUpload = deferred<ResourceRef>();
  const secondUpload = deferred<ResourceRef>();
  upload.mockReturnValueOnce(firstUpload.promise).mockReturnValueOnce(secondUpload.promise);
  const send = vi.fn().mockResolvedValue(true);
  await render(send);
  await attach(first);
  await click(button("Отправить"));
  await attach(second);
  await act(async () => firstUpload.resolve(resource(first, "one")));
  expect(send).not.toHaveBeenCalled();

  await act(async () => secondUpload.resolve(resource(second, "two")));
  expect(send).toHaveBeenCalledOnce();
  expect(send.mock.calls[0][2]).toEqual([
    { ...resource(first, "one"), status: "ready" },
    { ...resource(second, "two"), status: "ready" },
  ]);
});

async function paste(items: { file?: File; text?: string }): Promise<boolean> {
  const textarea = container.querySelector("textarea")!;
  const event = new Event("paste", { bubbles: true, cancelable: true }) as Event & { clipboardData: unknown };
  event.clipboardData = {
    items: items.file ? [{ kind: "file", type: items.file.type, getAsFile: () => items.file }] : [],
    getData: (type: string) => (type === "text/plain" ? items.text ?? "" : ""),
  };
  await act(async () => { textarea.dispatchEvent(event); });
  return event.defaultPrevented;
}

it("attaches a pasted screenshot like a picked file and sends it", async () => {
  const shot = new File(["png"], "image.png", { type: "image/png" });
  upload.mockImplementation(async (file: File) => ({ ...resource(file, "shot"), kind: "image" }));
  const send = vi.fn().mockResolvedValue(true);
  await render(send);
  expect(await paste({ file: shot })).toBe(true);
  const uploaded = upload.mock.calls[0][0] as File;
  expect(uploaded.name).toMatch(/^Скриншот \d{2}-\d{2}-\d{2}\.png$/);
  expect(uploaded.type).toBe("image/png");
  expect(container.textContent).toContain("Скриншот");
  expect(container.querySelector("textarea")!.value).toBe("Проверь вложения");
  await click(button("Отправить"));
  expect(send.mock.calls[0][2]).toEqual([{ ...resource(uploaded, "shot"), kind: "image", status: "ready" }]);
});

it("leaves an ordinary text paste alone, even when an image rides along", async () => {
  await render(vi.fn().mockResolvedValue(true));
  expect(await paste({ text: "просто текст" })).toBe(false);
  expect(await paste({ text: "ячейка таблицы", file: new File(["png"], "image.png", { type: "image/png" }) })).toBe(false);
  expect(upload).not.toHaveBeenCalled();
});

it("clears only the attachments in the accepted send", async () => {
  const first = new File(["first"], "first.txt");
  const next = new File(["next"], "next.txt");
  upload.mockResolvedValueOnce(resource(first, "one")).mockResolvedValueOnce(resource(next, "two"));
  const sent = deferred<boolean>();
  const send = vi.fn().mockReturnValue(sent.promise);
  await render(send);
  await attach(first);
  await click(button("Отправить"));
  await attach(next);
  await act(async () => sent.resolve(true));

  expect(send).toHaveBeenCalledOnce();
  expect(send.mock.calls[0][2]).toEqual([{ ...resource(first, "one"), status: "ready" }]);
  expect(container.textContent).not.toContain("first.txt");
  expect(container.textContent).toContain("next.txt");
});

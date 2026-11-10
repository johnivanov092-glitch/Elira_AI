// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { useHelpnetRefresh } from "./useHelpnetRefresh";

let root: Root;
let container: HTMLDivElement;
function View({ load }: { load: (signal: AbortSignal) => Promise<string> }) {
  const state = useHelpnetRefresh(load, 60_000);
  return <div><button onClick={() => void state.refresh()}>Refresh</button><span>{state.refreshing ? "loading" : "idle"}</span>
    <output>{state.data}</output><p>{state.error}</p>{state.refreshedAt && <time>{state.refreshedAt.toISOString()}</time>}</div>;
}
beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true); vi.useFakeTimers();
  container = document.createElement("div"); document.body.append(container); root = createRoot(container);
});
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.useRealTimers(); vi.unstubAllGlobals(); });
const mount = async (load: (signal: AbortSignal) => Promise<string>) => act(async () => root.render(<View load={load}/>));
const refresh = async () => act(async () => { container.querySelector("button")!.click(); });

it("bounds reads with a caller-owned signal and permits retry after timeout", async () => {
  let oldResolve!: (value: string) => void;
  const load = vi.fn<(signal: AbortSignal) => Promise<string>>().mockImplementationOnce(() => new Promise(resolve => { oldResolve = resolve; })).mockResolvedValue("new");
  await mount(load);
  expect(container.textContent).toContain("loading");
  await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
  expect(load.mock.calls[0][0].aborted).toBe(true);
  expect(container.textContent).toContain("Сервер не ответил за 15 с");
  expect(container.textContent).toContain("idle");
  await refresh();
  expect(container.querySelector("output")?.textContent).toBe("new");
  expect(container.querySelector("time")).not.toBeNull();
  await act(async () => oldResolve("old"));
  expect(container.querySelector("output")?.textContent).toBe("new");
});

it("aborts a superseded request and ignores its late response", async () => {
  let oldResolve!: (value: string) => void;
  const load = vi.fn<(signal: AbortSignal) => Promise<string>>().mockImplementationOnce(() => new Promise(resolve => { oldResolve = resolve; })).mockResolvedValue("newer");
  await mount(load); await refresh();
  expect(load.mock.calls[0][0].aborted).toBe(true);
  await act(async () => oldResolve("older"));
  expect(container.querySelector("output")?.textContent).toBe("newer");
  expect(container.textContent).not.toContain("aborted");
});

it("keeps the previous snapshot visible after a failed refresh", async () => {
  const load = vi.fn<(signal: AbortSignal) => Promise<string>>().mockResolvedValueOnce("saved").mockRejectedValueOnce(new Error("network failed"));
  await mount(load); await refresh();
  expect(container.querySelector("output")?.textContent).toBe("saved");
  expect(container.textContent).toContain("network failed");
  expect(container.textContent).toContain("idle");
});

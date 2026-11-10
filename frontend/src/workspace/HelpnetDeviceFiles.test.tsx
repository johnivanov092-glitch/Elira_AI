// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const api = vi.hoisted(() => ({ request: vi.fn(), transport: { baseUrl: "http://127.0.0.1:8742" } }));
vi.mock("../api/helpnet", () => ({ helpnetRequest: api.request, HELPNET_TRANSPORT: api.transport }));
import { HelpnetDeviceFiles } from "./HelpnetDeviceFiles";

let root: Root;
let container: HTMLDivElement;
beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  container = document.createElement("div"); document.body.append(container); root = createRoot(container);
  api.request.mockReset().mockImplementation(async (path: string) => ({ workspace: "PC workspace", files: [
    { id: path, name: path.includes("client-a") ? "Alpha.txt" : "Beta.zip", size: 1024, modified: 100,
      url: `${path}/download/file`, kind: "document" },
  ] }));
});
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); });

it("reads only the selected workspace and uses the existing Helpnet download transport", async () => {
  await act(async () => root.render(<HelpnetDeviceFiles deviceId="client-a"/>));
  expect(api.request).toHaveBeenCalledWith("/api/helpnet/devices/client-a/files", { signal: expect.any(AbortSignal) });
  const link = container.querySelector<HTMLAnchorElement>('a[download="Alpha.txt"]')!;
  expect(link.href).toBe("http://127.0.0.1:8742/api/helpnet/devices/client-a/files/download/file");
  expect(link.download).toBe("Alpha.txt");
  expect(container.textContent).not.toContain("Beta.zip");
  await act(async () => root.render(<HelpnetDeviceFiles key="client-b" deviceId="client-b"/>));
  expect(container.textContent).toContain("Beta.zip");
  expect(container.textContent).not.toContain("Alpha.txt");
});

it("shows a read failure instead of claiming an empty workspace", async () => {
  api.request.mockRejectedValue(new Error("unavailable"));
  await act(async () => root.render(<HelpnetDeviceFiles deviceId="client-a"/>));
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("unavailable");
  expect(container.textContent).not.toContain("Файлов пока нет");
});

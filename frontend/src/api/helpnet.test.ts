import { afterEach, describe, expect, it, vi } from "vitest";
import { request, withAuth } from "./client";
import { cancelCodeAgent, fetchCodeAgentImage, resumeCodeAgent, sendCodeAgentInput, streamCodeAgent } from "./codeAgent";
import { downloadHelpnetBootstrapInstaller, fetchHelpnetBootstrap, fetchHelpnetHistory, HELPNET_TRANSPORT, helpnetRequest,
  issueHelpnetBootstrap, openHelpnetWorkspace, replaceHelpnetBootstrap, revokeHelpnetBootstrap } from "./helpnet";
import { createPortableSecret, createPortableVault, getPortableVaultStatus, listPendingWorkflowRequests, resolveWorkflowRequest, streamWorkflowEvents, unlockPortableVault } from "./workflows";

const native = vi.hoisted(() => ({ invoke: vi.fn(), isTauri: vi.fn(() => true) }));
vi.mock("@tauri-apps/api/core", () => native);
const device = "client-" + "a".repeat(24);
const json = (body: unknown) => new Response(JSON.stringify(body), { headers: { "Content-Type": "application/json" } });
const done = () => new Response('data: {"type":"done","ok":true}\n\n', { headers: { "Content-Type": "text/event-stream", "X-Run-Id": "run-1" } });

afterEach(() => { vi.restoreAllMocks(); native.invoke.mockReset(); });

describe("immutable Helpnet operator transport", () => {
  it("keeps bootstrap secrets out of metadata reads and uses fixed operator paths and POST bodies", async () => {
    const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(async url => String(url).endsWith("bootstrap-installer")
      ? new Response("fixture", {headers:{"Content-Type":"application/octet-stream"}})
      : json({protocol:1,issue:null,code:"synthetic secret"}));
    expect(await fetchHelpnetBootstrap(device)).toEqual({protocol:1,issue:null});
    await issueHelpnetBootstrap(device, "a".repeat(32));
    await replaceHelpnetBootstrap(device, "issue-a", "b".repeat(32));
    await revokeHelpnetBootstrap(device, "issue-a");
    expect(await downloadHelpnetBootstrapInstaller()).toBeInstanceOf(Blob);
    expect(fetch.mock.calls.map(([url]) => String(url))).toEqual([
      `http://127.0.0.1:8742/api/helpnet/devices/${device}/maintenance/bootstrap-code`,
      `http://127.0.0.1:8742/api/helpnet/devices/${device}/maintenance/bootstrap-code`,
      `http://127.0.0.1:8742/api/helpnet/devices/${device}/maintenance/bootstrap-code/issue-a/replace`,
      `http://127.0.0.1:8742/api/helpnet/devices/${device}/maintenance/bootstrap-code/issue-a`,
      "http://127.0.0.1:8742/api/helpnet/maintenance/bootstrap-installer",
    ]);
    expect(JSON.parse(String(fetch.mock.calls[1][1]?.body))).toEqual({request_id:"a".repeat(32)});
    expect(JSON.parse(String(fetch.mock.calls[2][1]?.body))).toEqual({request_id:"b".repeat(32)});
    expect(fetch.mock.calls[3][1]?.method).toBe("DELETE");
    expect(fetch.mock.calls.every(([,options]) => options?.cache === "no-store")).toBe(true);
    await expect(fetchHelpnetBootstrap("../other")).rejects.toThrow();
    expect(fetch).toHaveBeenCalledTimes(5);
  });
  it("keeps simultaneous main and support requests on their own origins and credentials", async () => {
    const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(async () => json({ ok: true }));
    await Promise.all([
      request("/api/models", {}, Object.freeze({ baseUrl: "http://127.0.0.1:8000", token: "main-only" })),
      helpnetRequest("/api/helpnet/devices"),
    ]);
    const main = fetch.mock.calls.find(([url]) => String(url).includes(":8000/"))!;
    const support = fetch.mock.calls.find(([url]) => String(url).includes(":8742/"))!;
    expect(new Headers(main[1]?.headers).get("Authorization")).toBe("Bearer main-only");
    expect(new Headers(support[1]?.headers).has("Authorization")).toBe(false);
    expect(withAuth({}, HELPNET_TRANSPORT).has("Authorization")).toBe(false);
    expect(Object.isFrozen(HELPNET_TRANSPORT)).toBe(true);
    await request("/api/models");
    expect(String(fetch.mock.calls.at(-1)?.[0])).toBe("http://127.0.0.1:8000/api/models");
  });

  it("routes start, resume and Stop to the same operator with the selected device", async () => {
    const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(async url => String(url).endsWith("/cancel")
      ? json({ ok: true, run_id: "run-1", state: "stopped" }) : done());
    await streamCodeAgent({ message: "Check this PC", projectRoot: "", helpnetDevice: device,
      autoRemember: false, permissionMode: "ask", mode: "search", reasoningEffort: "medium", transport: HELPNET_TRANSPORT });
    await resumeCodeAgent("run-1", { helpnetDevice: device, transport: HELPNET_TRANSPORT });
    await cancelCodeAgent("run-1", device, HELPNET_TRANSPORT);
    expect(fetch.mock.calls.every(([url]) => String(url).startsWith("http://127.0.0.1:8742/"))).toBe(true);
    const start = JSON.parse(String(fetch.mock.calls[0][1]?.body));
    expect(start).toMatchObject({ helpnet_device: device, auto_remember: false, permission_mode: "ask", mode: "search", reasoning_effort: "medium" });
    expect(String(fetch.mock.calls[1][0])).toContain(`resume?helpnet_device=${device}`);
    expect(JSON.parse(String(fetch.mock.calls[2][1]?.body))).toEqual({ run_id: "run-1", helpnet_device: device });
    await streamCodeAgent({ message: "ordinary project", projectRoot: "C:/Project" });
    expect(String(fetch.mock.calls.at(-1)?.[0])).toBe("http://127.0.0.1:8000/api/code-agent/stream");
  });

  it("keeps approval list, resolution, event stream and secret vault on the support operator", async () => {
    const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(async url => String(url).includes("/events/stream")
      ? new Response('id: 7\ndata: {"type":"ready","last_id":7}\n\n')
      : json(String(url).includes("workflow-requests?") ? { requests: [] } : { ok: true }));
    const scope = { helpnetDevice: device, codeAgentRunId: "run-1" };
    await listPendingWorkflowRequests(scope, HELPNET_TRANSPORT);
    await resolveWorkflowRequest("approval-1", "accept", {}, scope, HELPNET_TRANSPORT);
    await streamWorkflowEvents({ transport: HELPNET_TRANSPORT });
    await getPortableVaultStatus(HELPNET_TRANSPORT);
    await createPortableVault("synthetic passphrase", HELPNET_TRANSPORT);
    await unlockPortableVault("synthetic passphrase", "passphrase", HELPNET_TRANSPORT);
    await createPortableSecret({ kind: "token", value: "synthetic" }, HELPNET_TRANSPORT);
    expect(fetch.mock.calls).toHaveLength(7);
    expect(fetch.mock.calls.every(([url, init]) => String(url).startsWith("http://127.0.0.1:8742/") && !new Headers(init?.headers).has("Authorization"))).toBe(true);
    expect(String(fetch.mock.calls[0][0])).toContain(`helpnet_device=${device}&code_agent_run_id=run-1`);
    expect(JSON.parse(String(fetch.mock.calls[1][1]?.body))).toMatchObject({ helpnet_device: device, code_agent_run_id: "run-1" });
  });

  it("opens the native singleton through the existing shell command", async () => {
    native.invoke.mockResolvedValue(undefined);
    await openHelpnetWorkspace();
    expect(native.invoke).toHaveBeenCalledWith("open_helpnet_window");
  });

  it("reads only the selected private transcript and rejects invalid device paths before HTTP", async () => {
    const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValue(json({ device, events: [], runs: [] }));
    await fetchHelpnetHistory(device);
    expect(String(fetch.mock.calls[0][0])).toBe(`http://127.0.0.1:8742/api/helpnet/devices/${device}/transcript`);
    expect(() => fetchHelpnetHistory("../other")).toThrow();
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it("reconciles lost input ACK on the same operator and device, without repeating POST", async () => {
    const requestId = "a".repeat(32);
    const receipt = { request_id: requestId, text: "private clarification", state: "queued" };
    const fetch = vi.spyOn(globalThis, "fetch")
      .mockRejectedValueOnce(new TypeError("lost ACK"))
      .mockResolvedValueOnce(json({ items: [receipt] }));
    expect(await sendCodeAgentInput("run-1", `helpnet:${device}`, requestId, receipt.text, device, HELPNET_TRANSPORT)).toEqual(receipt);
    expect(fetch.mock.calls).toHaveLength(2);
    expect(fetch.mock.calls.every(([url]) => String(url).startsWith("http://127.0.0.1:8742/"))).toBe(true);
    expect(JSON.parse(String(fetch.mock.calls[0][1]?.body))).toMatchObject({ helpnet_device: device });
    expect(String(fetch.mock.calls[1][0])).toContain(`helpnet_device=${device}`);
    expect(fetch.mock.calls[1][1]?.method).not.toBe("POST");
  });

  it("keeps private gallery fetches on the operator and never falls back to main on failure", async () => {
    const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response("unavailable", { status: 404 }));
    await expect(fetchCodeAgentImage("https://example.test/private.png", undefined, HELPNET_TRANSPORT)).rejects.toThrow();
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(String(fetch.mock.calls[0][0])).toContain("http://127.0.0.1:8742/api/code-agent/image?");
    expect(new Headers(fetch.mock.calls[0][1]?.headers).has("Authorization")).toBe(false);
  });
});

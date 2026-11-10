import { afterEach, describe, expect, it, vi } from "vitest";
import { cancelCodeAgent, resumeCodeAgent, streamCodeAgent } from "./codeAgent";
import type { ReasoningEffort } from "./codeAgent";
import type { ResourceRef } from "./resources";

// An empty SSE response so streamCodeAgent's reader completes immediately; we
// only care about the REQUEST body it sent.
function emptyStreamResponse(): Response {
  const body = new ReadableStream<Uint8Array>({ start(c) { c.close(); } });
  return new Response(body, { status: 200, headers: { "X-Run-Id": "run-test" } });
}

describe("streamCodeAgent request body — resource boundary", () => {
  afterEach(() => vi.restoreAllMocks());

  it("retains the selected Helpnet device on stream, resume and Stop", async () => {
    const device = "client-" + "a".repeat(24);
    const calls: { url: string; body: Record<string, unknown> }[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (url, init) => {
      calls.push({ url: String(url), body: init?.body ? JSON.parse(String(init.body)) : {} });
      return String(url).endsWith("/cancel")
        ? new Response(JSON.stringify({ ok: true, found: true, run_id: "test", state: "stopped" }))
        : emptyStreamResponse();
    });
    await streamCodeAgent({ message: "hostname", projectRoot: "", helpnetDevice: device, autoRemember: false });
    await resumeCodeAgent("test", { helpnetDevice: device });
    await cancelCodeAgent("test", device);
    expect(calls[0].body.helpnet_device).toBe(device);
    expect(calls[0].body.auto_remember).toBe(false);
    expect(calls[1].url).toContain("/resume?helpnet_device=" + device);
    expect(calls[2].body).toEqual({ run_id: "test", helpnet_device: device });
  });

  async function capture(
    resources: ResourceRef[],
    sessionId: string,
    reasoningEffort?: ReasoningEffort,
  ) {
    let captured: Record<string, unknown> = {};
    vi.spyOn(globalThis, "fetch").mockImplementation(
      async (_url: RequestInfo | URL, init?: RequestInit) => {
        captured = JSON.parse(String(init?.body ?? "{}"));
        return emptyStreamResponse();
      },
    );
    await streamCodeAgent({
      message: "расшифруй запись", projectRoot: "/proj", resources, sessionId,
      reasoningEffort,
      onEvent: () => {}, onError: () => {},
    });
    return captured;
  }

  it("sends ResourceRefs (resource_id only) and session_id — never File, bytes, text, or a path", async () => {
    const ref: ResourceRef = {
      resource_id: "res-777", name: "C:/secret/voice.ogg", kind: "audio",
      content_type: "audio/ogg", size: 999,
    };
    const body = await capture([ref], "sess-abc");

    expect(body.session_id).toBe("sess-abc");
    expect(body.resources).toEqual([{ resource_id: "res-777" }]);
    // The legacy eager-text channel is gone.
    expect(body.attachments).toBeUndefined();
    // No content, no path, no bytes anywhere in the serialized body.
    const serialized = JSON.stringify(body);
    expect(serialized).not.toContain("C:/secret");
    expect(serialized).not.toContain("voice.ogg");
    expect(serialized.toLowerCase()).not.toContain("text");
  });

  it("omits resources and session_id when there are none", async () => {
    const body = await capture([], "");
    expect(body.resources).toBeUndefined();
    expect(body.session_id).toBeUndefined();
  });

  it("sends the selected reasoning effort without the legacy boolean", async () => {
    const body = await capture([], "", "medium");
    expect(body.reasoning_effort).toBe("medium");
    expect(body.thinking).toBeUndefined();
  });

  it("sends the opaque server history reference without client protocol messages", async () => {
    let body: Record<string, unknown> = {};
    vi.spyOn(globalThis, "fetch").mockImplementation(async (_url, init) => {
      body = JSON.parse(String(init?.body));
      return emptyStreamResponse();
    });
    await streamCodeAgent({ message: "continue", projectRoot: "", historyRunId: "accepted-run",
      conversationHistory: [{ role: "assistant", content: "Accepted" }] });
    expect(body.history_run_id).toBe("accepted-run");
    expect(body.conversation_history).toEqual([{ role: "assistant", content: "Accepted" }]);
  });

  it("sends historical user attachments as IDs only, apart from current resources", async () => {
    let body: Record<string, unknown> = {};
    vi.spyOn(globalThis, "fetch").mockImplementation(async (_url, init) => {
      body = JSON.parse(String(init?.body));
      return emptyStreamResponse();
    });
    const ref = { resource_id: "a".repeat(32), name: "UNTRUSTED NAME", content: "PRIVATE FILE CONTENT" };
    await streamCodeAgent({
      message: "follow-up", projectRoot: "", sessionId: "s1",
      conversationHistory: [
        { role: "user", content: "read this", resources: [ref] },
        { role: "assistant", content: "read", resources: [ref] },
      ],
    });
    expect(body.resources).toBeUndefined();
    expect(body.conversation_history).toEqual([
      { role: "user", content: "read this", resources: [{ resource_id: ref.resource_id }] },
      { role: "assistant", content: "read" },
    ]);
    expect(JSON.stringify(body)).not.toContain("UNTRUSTED NAME");
    expect(JSON.stringify(body)).not.toContain("PRIVATE FILE CONTENT");
  });
});

import { beforeEach, describe, expect, it, vi } from "vitest";
import type { CodeAgentStreamEvent, StreamCodeAgentArgs } from "../api/codeAgent";
import { HELPNET_TRANSPORT, type HelpnetHistoryProjection } from "../api/helpnet";

const fake = vi.hoisted(() => ({ streams: [] as StreamCodeAgentArgs[], resume: vi.fn(), cancel: vi.fn(), input: vi.fn() }));
vi.mock("../api/codeAgent", () => ({
  streamCodeAgent: (args: StreamCodeAgentArgs) => { fake.streams.push(args); return new Promise<void>(() => {}); },
  resumeCodeAgent: fake.resume, cancelCodeAgent: fake.cancel, sendCodeAgentInput: fake.input,
}));
import * as bg from "./backgroundRuns";
import { getHelpnetSnapshot, helpnetTranscript, hydrateHelpnetRun, resumeHelpnetRun, sendHelpnetRun, stopHelpnetRun, subscribeHelpnetRun } from "./helpnetRunState";

let sequence = 0;
let device: string;
let other: string;
const run = "a".repeat(32);
const anotherRun = "b".repeat(32);
const blank = (id = device): HelpnetHistoryProjection => ({ device: id, events: [], runs: [] });
const finishedEvents: CodeAgentStreamEvent[] = [
  { type: "delta", step: 1, text: "draft" },
  { type: "usage", step: 1, prompt_tokens: 40, cached_prompt_tokens: 20, completion_tokens: 3, total_tokens: 43,
    tokens_per_second: 4.5, ttft_ms: 800 },
  { type: "final_response", step: 1, text: "same answer" },
  { type: "done", ok: true, steps: 1, stop_reason: "answer", error: null },
];
function projection(id = device): HelpnetHistoryProjection {
  return { device: id, events: [
    { id: 1, kind: "user", body: "same question", created: 1 },
    { id: 2, kind: "assistant", body: "same answer", created: 2 },
    { id: 3, kind: "diagnostic", body: "Windows log", created: 3 },
  ], runs: [{ run_id: run, question: "same question", started: 1, finished: 2, event_ids: [1, 2],
    available: true, resumable: false, events: finishedEvents }] };
}
beforeEach(() => {
  device = `client-${(++sequence).toString(16).padStart(24, "0")}`;
  other = `client-${(++sequence).toString(16).padStart(24, "0")}`;
  fake.streams.length = 0;
  fake.cancel.mockReset().mockImplementation(async id => ({ ok: true, state: "stopped", run_id: id }));
  fake.resume.mockReset().mockImplementation(() => new Promise<void>(() => {}));
});

describe("device-bound canonical run ownership", () => {
  it("streams mode/Brain to the private operator and keeps late device-A events out of B", () => {
    expect(sendHelpnetRun(device, "same question", "code", "ask", "medium")).toBe(true);
    const a = fake.streams[0];
    expect(a).toMatchObject({ helpnetDevice: device, transport: HELPNET_TRANSPORT, autoRemember: false,
      projectRoot: "", mode: "code", reasoningEffort: "medium", permissionMode: "ask" });
    a.onRunId?.(run);
    sendHelpnetRun(other, "other PC", "search");
    a.onEvent?.({ type: "delta", step: 1, text: "private A" });
    a.onEvent?.({ type: "tool_call", step: 1, tool: "ssh_run_ps", arguments: {}, result: "PC A", ok: true });
    a.onEvent?.(finishedEvents[1]);
    expect(getHelpnetSnapshot(device).turns.at(-1)).toMatchObject({ text: "private A", genTokens: 3, ttftMs: 800 });
    expect(JSON.stringify(getHelpnetSnapshot(other))).not.toContain("private A");
    expect(getHelpnetSnapshot(other).taskLedger).toEqual([]);
    expect(sendHelpnetRun(device, "duplicate", "code")).toBe(false);
  });

  it("preserves stopped draft, tools, metrics and tasks across repeated unavailable polls", async () => {
    const detach = subscribeHelpnetRun(device, () => {});
    sendHelpnetRun(device, "same question", "code");
    const handler = fake.streams[0];
    handler.onRunId?.(run);
    handler.onEvent?.({ type: "delta", step: 1, text: "partial result" });
    handler.onEvent?.({ type: "tool_call", step: 1, tool: "ssh_run_ps", arguments: {}, result: "real output", ok: true });
    handler.onEvent?.(finishedEvents[1]);
    await stopHelpnetRun(device);
    const saved = getHelpnetSnapshot(device);
    detach(); // Device switch/unmount must not discard an uncovered stopped run.
    const pending = { ...blank(), runs: [{ ...projection().runs[0], available: false, event_ids: [], events: [], finished: null }] };
    hydrateHelpnetRun(device, pending);
    hydrateHelpnetRun(device, pending);
    expect(getHelpnetSnapshot(device).turns).toEqual(saved.turns);
    expect(getHelpnetSnapshot(device).taskLedger).toEqual(saved.taskLedger);
    expect(getHelpnetSnapshot(device)).toMatchObject({ running: false, runControlState: "stopped" });
    expect(fake.streams).toHaveLength(1);
    expect(fake.resume).not.toHaveBeenCalled();
    expect(fake.cancel).toHaveBeenCalledWith(run, device, HELPNET_TRANSPORT);
  });

  it("never persists a private final into the main sidebar/session or touches its snapshot", () => {
    const main = `main-${device}`;
    const persist = vi.fn();
    bg.seed(main, [{ kind: "user", id: "main-user", text: "ordinary main" }]);
    bg.setPersist(main, persist);
    const before = bg.getSnapshot(main);
    sendHelpnetRun(device, "private", "code");
    const handler = fake.streams[0]; handler.onRunId?.(run);
    finishedEvents.forEach(event => handler.onEvent?.(event));
    expect(persist).not.toHaveBeenCalled();
    expect(bg.getSnapshot(main)).toBe(before);
    expect(JSON.stringify(bg.getSnapshot(main))).not.toContain("same answer");
  });

  it("never turns an uncertain cancellation into success through poll or late done", async () => {
    sendHelpnetRun(device, "check", "code");
    const handler = fake.streams[0]; handler.onRunId?.(run);
    fake.cancel.mockResolvedValueOnce({ ok: false, state: "cancel_failed", run_id: run, error: "child still alive" });
    await stopHelpnetRun(device);
    handler.onEvent?.(finishedEvents.at(-1)!);
    hydrateHelpnetRun(device, blank());
    expect(getHelpnetSnapshot(device)).toMatchObject({ runControlState: "cancel_failed", cancelError: "child still alive" });
    expect(sendHelpnetRun(device, "next", "code")).toBe(false);
    await stopHelpnetRun(device);
    expect(getHelpnetSnapshot(device).runControlState).toBe("stopped");
  });

  it("adopts only remote control after reload, and Stop never resumes execution", async () => {
    const saved = projection(); saved.runs[0].finished = null; saved.runs[0].events = [];
    hydrateHelpnetRun(device, saved);
    expect(getHelpnetSnapshot(device).running).toBe(true);
    await stopHelpnetRun(device, run);
    expect(fake.cancel).toHaveBeenCalledWith(run, device, HELPNET_TRANSPORT);
    expect(fake.resume).not.toHaveBeenCalled(); expect(fake.streams).toEqual([]);
  });

  it("uses a scoped placeholder to continue a legacy run, without main persistence", () => {
    resumeHelpnetRun(device, "", run);
    expect(fake.resume).toHaveBeenCalledWith(run, expect.objectContaining({ helpnetDevice: device, transport: HELPNET_TRANSPORT }));
    expect(getHelpnetSnapshot(device).turns.at(-1)).toMatchObject({ runId: run, text: "" });
    expect(() => bg.setPersist(`helpnet:${device}`, () => {})).toThrow(/operator/);
    expect(() => bg.rekey(`helpnet:${device}`, "main")).toThrow(/main session/);
    expect(() => hydrateHelpnetRun(device, blank(other))).toThrow(/another PC/);
  });
});

describe("durable journal projection", () => {
  it("replays saved events after a fresh mount with real metrics, without SSE or model calls", () => {
    const history = projection();
    hydrateHelpnetRun(device, history);
    const snapshot = getHelpnetSnapshot(device);
    expect(snapshot.turns.at(-1)).toMatchObject({ text: "same answer", answerState: "accepted",
      genTokens: 3, promptTokens: 40, cachedPromptTokens: 20, cacheHitRatio: 0.5, ttftMs: 800 });
    const rendered = helpnetTranscript(device, history, snapshot.turns);
    expect(rendered.filter(item => item.kind === "turn")).toHaveLength(2);
    expect(rendered.at(-1)).toMatchObject({ kind: "event", event: { body: "Windows log" } });
    expect(fake.streams).toEqual([]); expect(fake.resume).not.toHaveBeenCalled();
  });

  it("reconciles a live final and repeated poll by exact IDs, including identical prompts", () => {
    sendHelpnetRun(device, "same question", "code");
    const handler = fake.streams[0]; handler.onRunId?.(run);
    finishedEvents.forEach(event => handler.onEvent?.(event));
    const history = projection();
    history.events.push({ id: 4, kind: "user", body: "same question", created: 4 }, { id: 5, kind: "assistant", body: "same answer", created: 5 });
    history.runs.push({ ...history.runs[0], run_id: anotherRun, event_ids: [4, 5], started: 4, finished: 5 });
    hydrateHelpnetRun(device, history); hydrateHelpnetRun(device, history);
    const turns = getHelpnetSnapshot(device).turns;
    expect(turns).toHaveLength(4);
    expect(new Set(turns.map(turn => turn.id)).size).toBe(4);
    expect(helpnetTranscript(device, history, turns).filter(item => item.kind === "turn")).toHaveLength(4);
  });

  it("leaves ambiguous legacy rows as honest text with no invented metrics or event correlation", () => {
    const history = projection(); history.runs[0].event_ids = []; history.runs[0].available = false;
    hydrateHelpnetRun(device, history);
    const rows = helpnetTranscript(device, history, getHelpnetSnapshot(device).turns);
    expect(rows[1]).toEqual({ kind: "turn", turn: { kind: "agent", id: "helpnet-event:2", text: "same answer", toolCalls: [], running: false } });
    expect(getHelpnetSnapshot(device).taskLedger).toEqual([]);
    expect(getHelpnetSnapshot(device).contextUsage).toBeNull();
  });
});

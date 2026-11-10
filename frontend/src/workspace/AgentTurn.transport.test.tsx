// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { HELPNET_TRANSPORT } from "../api/helpnet";
import { AgentTurnView } from "./AgentTurn";
import { Transcript } from "./Transcript";
import type { AgentTurnData } from "./types";

const fake = vi.hoisted(() => ({ speak: vi.fn(), stop: vi.fn(), image: vi.fn() }));
vi.mock("./voice", () => ({ getAutoSpeak: () => false, speak: fake.speak, stop: fake.stop }));
vi.mock("../api/codeAgent", async (original) => ({
  ...await original<typeof import("../api/codeAgent")>(), fetchCodeAgentImage: fake.image,
}));

let root: Root;
let container: HTMLDivElement;
beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  fake.speak.mockReset().mockResolvedValue(true);
  fake.image.mockReset().mockResolvedValue(new Blob(["image"], { type: "image/png" }));
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL = vi.fn(() => "blob:private-image");
    static revokeObjectURL = vi.fn();
  });
  container = document.createElement("div"); document.body.append(container); root = createRoot(container);
});
afterEach(async () => {
  await act(async () => root.unmount());
  container.remove(); vi.unstubAllGlobals(); vi.restoreAllMocks();
});

const answer = (): AgentTurnData => ({
  kind: "agent", id: "private-answer", running: false, answerState: "accepted", stopReason: "answer",
  text: "[report.pdf](/api/skills/download/report.pdf)\n\n![capture](/api/skills/view/capture.png)",
  toolCalls: [{ step: 1, tool: "resource_publish", arguments: {}, result: "Published", ok: true,
    download_url: "/api/skills/download/report.pdf", download_name: "report.pdf" }],
});

describe("shared turn transport", () => {
  it("keeps private markdown assets and download chips private through Transcript, preserving main default", () => {
    const turn = answer();
    const support = renderToStaticMarkup(<Transcript turns={[turn]} apiTransport={HELPNET_TRANSPORT} />);
    expect(support).toContain('href="http://127.0.0.1:8742/api/skills/download/report.pdf"');
    expect(support).toContain('src="http://127.0.0.1:8742/api/skills/view/capture.png"');
    expect(support).toContain("data-download-chip=");
    expect(support).not.toContain(":8000/");
    const main = renderToStaticMarkup(<Transcript turns={[turn]} />);
    expect(main).toContain('href="http://127.0.0.1:8000/api/skills/download/report.pdf"');
    expect(main).not.toContain(":8742/");
  });

  it("forwards private speech and gallery fetches without routing either through main", async () => {
    const turn = { ...answer(), media: [{ type: "image" as const, url: "https://images.example/one.png",
      source_url: "https://example.com/source", title: "Image", source: "example.com" }] };
    await act(async () => root.render(<AgentTurnView turn={turn} apiTransport={HELPNET_TRANSPORT} />));
    expect(fake.image).toHaveBeenCalledWith(turn.media[0].url, expect.any(AbortSignal), HELPNET_TRANSPORT);
    const button = container.querySelector<HTMLButtonElement>('button[aria-label="Озвучить"]');
    expect(button).not.toBeNull();
    await act(async () => button!.click());
    expect(fake.speak).toHaveBeenCalledWith(turn.text, HELPNET_TRANSPORT);
  });

  it("shows only real live draft text on opt-in, never hidden reasoning or accepted-only speech", () => {
    const draft: AgentTurnData = { kind: "agent", id: "draft", running: true, answerState: "draft",
      text: "Реальный фрагмент ответа", reasoning: "HIDDEN-REASONING", reasoningActive: true, toolCalls: [] };
    const main = renderToStaticMarkup(<AgentTurnView turn={draft} />);
    expect(main).not.toContain(draft.text);
    const support = renderToStaticMarkup(<Transcript turns={[draft]} showStreamingDraft apiTransport={HELPNET_TRANSPORT} />);
    expect(support).toContain(draft.text);
    expect(support).toContain("Ответ формируется…");
    expect(support).toContain("Рассуждаю");
    expect(support).not.toContain("HIDDEN-REASONING");
    expect(support).not.toContain('aria-label="Озвучить"');
    expect(support).not.toContain("data-turn-activity");
    const finished = renderToStaticMarkup(<AgentTurnView turn={{ ...answer(), stepNotes: [
      { id: "note", step: 1, text: "Проверяю журнал.", toolCallIndex: 0 },
    ] }} showStreamingDraft apiTransport={HELPNET_TRANSPORT} />);
    expect(finished).toContain("data-turn-activity");
    expect(finished).not.toContain("Ответ формируется…");
  });
});

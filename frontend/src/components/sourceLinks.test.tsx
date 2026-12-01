// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { AgentTurnView } from "../workspace/AgentTurn";
import type { AgentTurnData } from "../workspace/types";
import { isSourceLabel } from "./sourceLinks";

const STH = "https://www.servethehome.com/asus-turbo-radeon-pro-ai-r9700-review/";
const AMD = "https://www.amd.com/en/products/graphics/workstations/radeon-ai-pro/amd-radeon-ai-pro-r9700.html";
// The R9700 answer of 2026-12-01, as the backend rendered it.
const ANSWER = [
  "Это рабочая видеокарта AMD для ИИ.",
  "",
  `- 32 ГБ GDDR6, 640 ГБ/с [servethehome.com, 24.11.2026](${STH})`,
  `- PCIe Gen5 x16, 300 Вт [servethehome.com, 24.11.2026](${STH})`,
  `- Спецификации [amd.com](${AMD})`,
  `- Подробнее в [обзоре ASUS](${STH}) и \`[amd.com](${AMD})\` в коде`,
].join("\n");

function turn(text: string): AgentTurnData {
  return { kind: "agent", id: "r9700", running: false, text, answerState: "accepted", stopReason: "answer", toolCalls: [] };
}

describe("source links as site icons (owner 2026-12-02)", () => {
  it("recognises only the labels the backend writes for read pages", () => {
    expect(isSourceLabel("servethehome.com, 24.11.2026", STH)).toBe(true);
    expect(isSourceLabel("www.servethehome.com", STH)).toBe(true);
    expect(isSourceLabel("amd.com", AMD)).toBe(true);
    expect(isSourceLabel("обзоре ASUS", STH)).toBe(false);
    expect(isSourceLabel("servethehome.com review", STH)).toBe(false);
    expect(isSourceLabel("amd.com", STH)).toBe(false);
  });

  it("shows each cited page as its favicon with the site and date on hover, and no list under the answer", () => {
    const html = renderToStaticMarkup(<AgentTurnView turn={turn(ANSWER)} />);
    expect(html.match(/class="md-source-icon"/g)).toHaveLength(3);
    expect(html).toContain(`/api/code-agent/favicon?url=${encodeURIComponent(STH)}`);
    expect(html).toContain('title="servethehome.com, 24.11.2026\n' + STH + '"');
    expect(html).toContain('aria-label="Источник: amd.com"');
    expect(html).not.toContain(">servethehome.com, 24.11.2026<");
    expect(html).not.toContain("data-answer-sources");
    expect(html).toContain(">обзоре ASUS<");
    expect(html).toContain("[amd.com](");
  });

  it("falls back to a globe when the site has no icon", async () => {
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);
    await act(async () => root.render(<AgentTurnView turn={turn(`Факт [amd.com](${AMD})`)} />));
    const icon = container.querySelector(".md-source-icon")!;
    expect(icon.querySelector("img")).not.toBeNull();
    await act(async () => icon.querySelector("img")!.dispatchEvent(new Event("error")));
    expect(icon.querySelector("img")).toBeNull();
    expect(icon.querySelector("svg.lucide-globe")).not.toBeNull();
    expect(icon.getAttribute("href")).toBe(AMD);
    await act(async () => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
  });

  it("leaves an answer without code-made links unchanged", () => {
    const html = renderToStaticMarkup(<AgentTurnView turn={turn("Готово.")} />);
    expect(html).not.toContain("md-source-icon");
  });
});

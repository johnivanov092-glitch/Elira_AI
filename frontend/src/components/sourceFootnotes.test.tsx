import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { AgentTurnView } from "../workspace/AgentTurn";
import type { AgentTurnData } from "../workspace/types";
import { isSourceLabel, sourceFootnotes } from "./sourceFootnotes";

const STH = "https://www.servethehome.com/asus-turbo-radeon-pro-ai-r9700-review/";
const AMD = "https://www.amd.com/en/products/graphics/workstations/radeon-ai-pro/ai-9000-series/amd-radeon-ai-pro-r9700.html";
// The R9700 answer of 2026-12-01, as the backend rendered it.
const ANSWER = [
  "Это рабочая видеокарта AMD для ИИ.",
  "",
  `- 32 ГБ GDDR6, 640 ГБ/с [servethehome.com, 24.11.2026](${STH})`,
  `- PCIe Gen5 x16, 300 Вт [servethehome.com, 24.11.2026](${STH})`,
  `- До 4 карт в станции [servethehome.com, 24.11.2026](${STH}), спецификации [amd.com](${AMD})`,
  `- Подробнее в [обзоре ASUS](${STH}) и \`[amd.com](${AMD})\` в коде`,
].join("\n");

describe("source footnotes", () => {
  it("recognises only the labels the backend writes for read pages", () => {
    expect(isSourceLabel("servethehome.com, 24.11.2026", STH)).toBe(true);
    expect(isSourceLabel("www.servethehome.com", STH)).toBe(true);
    expect(isSourceLabel("amd.com", AMD)).toBe(true);
    expect(isSourceLabel("обзоре ASUS", STH)).toBe(false);
    expect(isSourceLabel("servethehome.com review", STH)).toBe(false);
    expect(isSourceLabel("amd.com", STH)).toBe(false);
  });

  it("numbers each page once by first appearance and ignores code", () => {
    expect(sourceFootnotes(ANSWER)).toEqual([
      { n: 1, url: STH, label: "servethehome.com, 24.11.2026" },
      { n: 2, url: AMD, label: "amd.com" },
    ]);
    expect(sourceFootnotes("Без ссылок.")).toEqual([]);
  });

  it("shows small marks in the answer and every source once under it", () => {
    const turn: AgentTurnData = { kind: "agent", id: "r9700", running: false, text: ANSWER, answerState: "accepted", stopReason: "answer", toolCalls: [] };
    const html = renderToStaticMarkup(<AgentTurnView turn={turn} />);
    expect(html.match(/class="md-source-ref"/g)).toHaveLength(4);
    expect(html.match(/>servethehome\.com, 24\.11\.2026</g)).toHaveLength(1);
    const sources = html.slice(html.indexOf("data-answer-sources"));
    expect(sources).toContain(">1</span> — ");
    expect(sources).toContain(">servethehome.com, 24.11.2026<");
    expect(sources).toContain(">2</span> — ");
    expect(sources).toContain(">amd.com<");
    expect(html).toContain(">обзоре ASUS<");
    expect(html).toContain("[amd.com](");
  });

  it("leaves an answer without code-made links unchanged", () => {
    const turn: AgentTurnData = { kind: "agent", id: "plain", running: false, text: "Готово.", answerState: "accepted", stopReason: "answer", toolCalls: [] };
    const html = renderToStaticMarkup(<AgentTurnView turn={turn} />);
    expect(html).not.toContain("data-answer-sources");
    expect(html).not.toContain("md-source-ref");
  });
});

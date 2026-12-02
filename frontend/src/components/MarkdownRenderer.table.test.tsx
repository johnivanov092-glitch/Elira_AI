import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import MarkdownRenderer from "./MarkdownRenderer";

// Owner 2026-12-02: a cinema listing came without a header row and showed as raw "| … |" text.
const listing = [
  "Вот что показывают в кинотеатрах Алматы сейчас:",
  "",
  "|---|---|---|",
  "| Голодные игры: Рассвет Жатвы | 7.6 | 16 кинотеатров |",
  "| Дворняшка | — | 11 кинотеатров |",
  "| Как ограбить банк | 6.1 | сегодня, 2 декабря, 9 кинотеатров |",
  "",
  "Список неполный.",
].join("\n");

describe("Markdown tables", () => {
  it("renders rows that start straight from the separator as a table without a header", () => {
    const html = renderToStaticMarkup(<MarkdownRenderer content={listing} />);
    expect(html).toContain('<table class="md-table">');
    expect(html).not.toContain("<thead>");
    expect(html.match(/<tr>/g)).toHaveLength(3);
    expect(html).toContain("<td>Голодные игры: Рассвет Жатвы</td><td>7.6</td><td>16 кинотеатров</td>");
    expect(html).not.toContain("|---|");
    expect(html).toContain('<p class="md-paragraph">Список неполный.</p>');
  });

  it("stops a paragraph right above a header-less table", () => {
    const html = renderToStaticMarkup(<MarkdownRenderer content={"Афиша:\n|---|---|\n| Скрудж | 7.8 |"} />);
    expect(html).toContain('<p class="md-paragraph">Афиша:</p>');
    expect(html).toContain("<td>Скрудж</td><td>7.8</td>");
  });

  it("keeps a table with a header row as before", () => {
    const html = renderToStaticMarkup(<MarkdownRenderer content={"| Фильм | Рейтинг |\n|---|--:|\n| Скрудж | 7.8 |"} />);
    expect(html).toContain("<thead><tr><th>Фильм</th><th style=\"text-align:right\">Рейтинг</th></tr></thead>");
    expect(html).toContain("<td>Скрудж</td><td style=\"text-align:right\">7.8</td>");
  });

  it("leaves a lone separator and a horizontal rule alone", () => {
    const html = renderToStaticMarkup(<MarkdownRenderer content={"Текст\n\n---\n\n|---|---|\n\nКонец"} />);
    expect(html).not.toContain("<table");
    expect(html).toContain('<hr class="md-hr"/>');
  });
});

import { renderToStaticMarkup } from "react-dom/server";
import { expect, it } from "vitest";
import MarkdownRenderer from "./MarkdownRenderer";
import { HELPNET_TRANSPORT } from "../api/helpnet";

it("keeps Helpnet downloads and inline images on its operator without changing project rendering", () => {
  const content = "[report.pdf](/api/skills/download/report.pdf)\n\n![screenshot](/api/skills/view/screen.png)";
  const support = renderToStaticMarkup(<MarkdownRenderer content={content} apiTransport={HELPNET_TRANSPORT}/>);
  expect(support).toContain('href="http://127.0.0.1:8742/api/skills/download/report.pdf"');
  expect(support).toContain('src="http://127.0.0.1:8742/api/skills/view/screen.png"');
  expect(support).not.toContain(":8000/");
  const project = renderToStaticMarkup(<MarkdownRenderer content={content}/>);
  expect(project).toContain('href="http://127.0.0.1:8000/api/skills/download/report.pdf"');
  expect(project).not.toContain(":8742/");
});

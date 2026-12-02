import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { PublishedImages } from "./PublishedImages";

const transport = { baseUrl: "http://127.0.0.1:8000" } as never;

describe("published images in the answer", () => {
  it("shows a published picture and leaves other files to their chips", () => {
    const html = renderToStaticMarkup(<PublishedImages apiTransport={transport} downloads={[
      { key: "1:/api/skills/download/shkatulka-poster.png", url: "/api/skills/download/shkatulka-poster.png", name: "shkatulka-poster.png" },
      { key: "2:/api/skills/download/report.docx", url: "/api/skills/download/report.docx", name: "report.docx" },
      { key: "3:/api/skills/download/frame.JPG", url: "/api/skills/download/frame.JPG", name: "frame.JPG" },
    ]} />);
    expect(html).toContain('src="http://127.0.0.1:8000/api/skills/download/shkatulka-poster.png"');
    expect(html).toContain('src="http://127.0.0.1:8000/api/skills/download/frame.JPG"');
    expect(html).not.toContain("report.docx");
    expect(html.match(/<img /g)).toHaveLength(2);
  });

  it("renders nothing without pictures", () => {
    expect(renderToStaticMarkup(<PublishedImages downloads={[
      { key: "1:/x.pdf", url: "/x.pdf", name: "x.pdf" },
    ]} />)).toBe("");
  });
});

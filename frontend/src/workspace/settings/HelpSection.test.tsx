import { renderToStaticMarkup } from "react-dom/server";
import { expect, it } from "vitest";
import { HelpSection } from "./HelpSection";

it("explains the companion first, then the main window, the tray, Telegram and Helpnet", () => {
  const html = renderToStaticMarkup(<HelpSection />);
  const titles = [...html.matchAll(/<h3[^>]*>([^<]+)<\/h3>/g)].map((match) => match[1]);
  expect(titles).toEqual(["Компаньон", "Главное окно", "Трей", "Telegram", "Helpnet"]);
  // The companion's hotkeys are named key by key.
  expect(html).toContain("<kbd");
  for (const key of ["Ctrl", "Shift", "E", "Q", "K"]) expect(html).toContain(`>${key}</kbd>`);
  expect(html).toContain("ещё один клик прячет его");
  expect(html).toContain("Закрыть Elira");
});

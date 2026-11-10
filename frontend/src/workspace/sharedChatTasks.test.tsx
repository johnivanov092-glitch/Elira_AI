import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { ChatTasks } from "./sharedChatTasks";
import type { TaskLedgerEntry } from "../api/codeAgent";

describe("shared chat tasks", () => {
  it("renders no task disclosure without terminal entries", () => {
    const ledger: TaskLedgerEntry[] = [{ timestamp: 1, type: "tool_call", action: "check", result: "" }];
    expect(renderToStaticMarkup(<ChatTasks ledger={ledger} turns={[]} />)).toBe("");
  });

  it("keeps cancelled work partial and newest terminal tasks first", () => {
    const ledger: TaskLedgerEntry[] = [
      { timestamp: 1, type: "final", action: "Проверить сеть", result: "" },
      { timestamp: 2, type: "partial", action: "cancelled", result: "" },
    ];
    const html = renderToStaticMarkup(<ChatTasks ledger={ledger} turns={[
      { kind: "user", id: "first", text: "Проверить сеть" },
      { kind: "user", id: "second", text: "Проверить журналы Windows" },
    ]} />);
    expect(html).toContain("Задачи чата");
    expect(html.indexOf("Проверить журналы Windows")).toBeLessThan(html.indexOf("Проверить сеть"));
    expect(html).toContain("частично");
    expect(html.match(/>готово</g)).toHaveLength(1);
    expect(html).not.toContain("open=");
  });
});

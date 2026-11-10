import { renderToStaticMarkup } from "react-dom/server";
import type { ReactElement } from "react";
import { beforeEach, afterEach, describe, expect, it, vi } from "vitest";

const fixture = vi.hoisted(() => ({
  unread: 0,
  available: null as boolean | null,
  effects: [] as Array<() => void | (() => void)>,
  request: vi.fn(),
  interval: vi.fn(),
  clearInterval: vi.fn(),
}));
vi.mock("react", async (original) => ({
  ...await original<typeof import("react")>(),
  useState: (initial: unknown) => typeof initial === "number"
    ? [fixture.unread, (value: number) => { fixture.unread = value; }]
    : [fixture.available, (value: boolean | null) => { fixture.available = value; }],
  useEffect: (effect: () => void | (() => void)) => { fixture.effects.push(effect); },
}));
vi.mock("../api/helpnet", () => ({ helpnetRequest: fixture.request }));
vi.mock("./ContextLibraryChip", () => ({ ContextLibraryChip: () => null }));
vi.mock("./DriftChip", () => ({ DriftChip: () => null }));
vi.mock("./ReleaseUpdateChip", () => ({ ReleaseUpdateChip: () => null }));

import { Topbar } from "./Topbar";

const props = () => ({ project: "C:\\Projects\\Owner", onPickProject: vi.fn(), onSupport: vi.fn(),
  onSettings: vi.fn(), previewOpen: false, onTogglePreview: vi.fn() });
const render = () => renderToStaticMarkup(<Topbar {...props()} />);
const settle = async () => { await Promise.resolve(); await Promise.resolve(); };

beforeEach(() => {
  fixture.unread = 0;
  fixture.available = null;
  fixture.effects.length = 0;
  fixture.request.mockReset();
  fixture.interval.mockReset().mockReturnValue(12);
  fixture.clearInterval.mockReset();
  vi.stubGlobal("window", { setInterval: fixture.interval, clearInterval: fixture.clearInterval });
});
afterEach(() => vi.unstubAllGlobals());

describe("native Helpnet entry", () => {
  it("keeps the folder label compact, preserves its path in the title and places the original mark beside Helpnet", () => {
    const html = render();
    expect(html).toContain('title="Папка проекта: C:\\Projects\\Owner"');
    expect(html).toContain("<span>Папка</span>");
    expect(html).not.toContain(">C:\\Projects\\Owner<");
    expect(html).toContain("helpnet-mark.svg");
    expect(html).toContain("<span>Helpnet</span>");
    expect(html).not.toContain("Удалённая поддержка");
    expect(html.indexOf("<span>Папка</span>")).toBeLessThan(html.indexOf("<span>Helpnet</span>"));
  });

  it("sends the Helpnet button to its dedicated opener callback", () => {
    const callbacks = props();
    const element = Topbar(callbacks);
    const children = element.props.children as ReactElement<{onClick: () => void}>[];
    children.find(child => child && child.props.onClick === callbacks.onSupport)!.props.onClick();
    expect(callbacks.onSupport).toHaveBeenCalledOnce();
    expect(callbacks.onPickProject).not.toHaveBeenCalled();
  });

  it("offers the sidebar restore control only when the sidebar is hidden", () => {
    expect(render()).not.toContain('aria-label="Показать список чатов"');
    const onExpandSidebar = vi.fn();
    const element = Topbar({ ...props(), onExpandSidebar });
    const children = element.props.children as ReactElement<{onClick: () => void}>[];
    children.find(child => child && child.props.onClick === onExpandSidebar)!.props.onClick();
    expect(onExpandSidebar).toHaveBeenCalledOnce();
    const html = renderToStaticMarkup(<Topbar {...props()} onExpandSidebar={onExpandSidebar} />);
    expect(html).toContain('aria-label="Показать список чатов"');
    expect(html).toContain('aria-expanded="false"');
  });

  it("polls the dedicated Helpnet transport and clears a stale badge when it goes offline", async () => {
    fixture.request.mockResolvedValueOnce({ unread: 7 });
    render();
    fixture.effects[0]();
    await settle();
    expect(fixture.request).toHaveBeenCalledWith("/api/helpnet/alerts", { timeoutMs: 4000 });
    expect(render()).toContain('aria-label="Новые оповещения">7</span>');
    fixture.request.mockRejectedValueOnce(new Error("Helpnet is offline"));
    await fixture.interval.mock.calls[0][0]();
    const offline = render();
    expect(offline).toContain('aria-label="Helpnet недоступен"');
    expect(offline).not.toContain('aria-label="Новые оповещения"');
    expect(offline).not.toContain("disabled");
  });

  it.each([-1, 1.5, "3"])("does not treat malformed alert counts (%s) as a ready server", async (unread) => {
    fixture.request.mockResolvedValueOnce({ unread });
    render();
    fixture.effects[0]();
    await settle();
    expect(fixture.available).toBe(false);
    expect(fixture.unread).toBe(0);
  });

  it("stops polling and ignores a response after its workspace unmounts", async () => {
    let finish!: (value: {unread:number}) => void;
    fixture.request.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
    render();
    const cleanup = fixture.effects[0]();
    if (!cleanup) throw new Error("Polling has no cleanup");
    cleanup();
    finish({ unread: 42 });
    await settle();
    expect(fixture.clearInterval).toHaveBeenCalledWith(12);
    expect(fixture.unread).toBe(0);
    expect(fixture.available).toBeNull();
  });
});

// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { getTheme, initTheme, setTheme, THEMES } from "./theme";

beforeEach(() => { localStorage.clear(); document.documentElement.removeAttribute("data-theme"); });
afterEach(() => { vi.restoreAllMocks(); });

it("initializes the saved theme and subscribes once across repeated window initialization", () => {
  localStorage.setItem("elira-theme", "light");
  const listen = vi.spyOn(window, "addEventListener");
  initTheme(); initTheme();
  expect(document.documentElement.dataset.theme).toBe("light");
  expect(listen.mock.calls.filter(([name]) => name === "storage")).toHaveLength(1);
});

it("follows another window's theme and falls back for invalid, deleted and cleared settings", () => {
  initTheme();
  const change = (key: string | null, newValue: string | null) => window.dispatchEvent(
    new StorageEvent("storage", { key, newValue, storageArea: localStorage }),
  );
  change("elira-theme", "solar");
  expect(document.documentElement.dataset.theme).toBe("solar");
  change("unrelated", "light");
  expect(document.documentElement.dataset.theme).toBe("solar");
  for (const value of ["unknown", null]) {
    setTheme("light"); change("elira-theme", value);
    expect(document.documentElement.dataset.theme).toBe("dark");
  }
  setTheme("light"); change(null, null);
  expect(document.documentElement.dataset.theme).toBe("dark");
  window.dispatchEvent(new StorageEvent("storage", { key: "elira-theme", newValue: "light", storageArea: sessionStorage }));
  expect(document.documentElement.dataset.theme).toBe("dark");
});

it("applies same-window selection immediately and survives unavailable persistence", () => {
  setTheme("cursor");
  expect(getTheme()).toBe("cursor");
  expect(document.documentElement.dataset.theme).toBe("cursor");
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("storage unavailable"); });
  expect(() => setTheme("light")).not.toThrow();
  expect(document.documentElement.dataset.theme).toBe("light");
  vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => { throw new Error("storage unavailable"); });
  expect(getTheme()).toBe("dark");
});

it("offers Графит as a dark theme that is kept after a restart", () => {
  expect(THEMES.find((theme) => theme.id === "graphite")).toMatchObject({ label: "Графит", dark: true });
  setTheme("graphite");
  initTheme();
  expect(getTheme()).toBe("graphite");
  expect(document.documentElement.dataset.theme).toBe("graphite");
});

// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
const api = vi.hoisted(() => ({ fetch: vi.fn(), issue: vi.fn(), replace: vi.fn(), revoke: vi.fn(), download: vi.fn(), copy: vi.fn(),
  native: vi.fn(), openUrl: vi.fn(), transport: Object.freeze({ baseUrl: "http://127.0.0.1:8742" }) }));
vi.mock("@tauri-apps/api/core", () => ({ isTauri: api.native }));
vi.mock("@tauri-apps/plugin-opener", () => ({ openUrl: api.openUrl }));
vi.mock("../api/helpnet", () => ({ fetchHelpnetBootstrap: api.fetch, issueHelpnetBootstrap: api.issue,
  replaceHelpnetBootstrap: api.replace, revokeHelpnetBootstrap: api.revoke, downloadHelpnetBootstrapInstaller: api.download,
  HELPNET_TRANSPORT: api.transport }));
import { HelpnetBootstrap, HelpnetInstallerDownload } from "./HelpnetBootstrap";
import type { HelpnetBootstrapIssue, HelpnetBootstrapState } from "../api/helpnet";
import type { MaintenanceDeviceFields, MaintenanceJob } from "./HelpnetMaintenance";

const now = 1_800_000_000;
const pc = "client-" + "a".repeat(24);
const code = "00000-00000-00000-00000-000000";
const device: MaintenanceDeviceFields & { id: string; vpn_removal: null; hostname: string } = {
  id: pc, hostname: "HN-W11-LAB", vpn_removal: null, registration_state: "registered", registration_active: true,
  can_reregister: false, reregister_mode: null, eligibility_reason: "active", package_sync_required: false,
  maintenance: { protocol: 1, source_ready: true, credential_ready: true, state: "offline", last_seen: now,
    inventory_revision: 1, capabilities: ["module.update"], components: [], job: null },
};
const issue = (overrides: Partial<HelpnetBootstrapIssue> = {}): HelpnetBootstrapIssue => ({
  id: "issue-a", device: pc, request_id: "a".repeat(32), package_request_id: "b".repeat(32), job_id: "job-a",
  kind: "recovery", operations: ["module.update"], package_sha256: "c".repeat(64), manifest_sha256: "d".repeat(64),
  request_sha256: "e".repeat(64), source_manifest_sha256: "f".repeat(64), created_at: now,
  expires_at: now + 900, package_expires_at: now + 3600, state: "issued", claimed_at: null, can_replace: true, can_revoke: true,
  ...overrides,
});
const job = (state: MaintenanceJob["state"]): MaintenanceJob => ({ id: "job-a", device: pc, request_id: "b".repeat(32),
  state, plan_sha: "c".repeat(64), operations: ["module.update"], download_kind: "recovery", created: now,
  expires: now + 3600, lease_until: null, attempt: 0, receipts: [], error: null });
let root: Root;
let container: HTMLDivElement;
let state: HelpnetBootstrapState;
const refreshList = vi.fn();
const button = (text: string) => [...container.querySelectorAll("button")].find(node => node.textContent === text)!;
const click = async (element: Element) => act(async () => { element.dispatchEvent(new MouseEvent("click", { bubbles: true })); });
const render = async (value = device, currentJob: MaintenanceJob | null = null) => act(async () => {
  root.render(<HelpnetBootstrap key={value.id} device={value} job={currentJob} refreshList={refreshList}/>);
});
beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.useFakeTimers(); vi.setSystemTime(now * 1000);
  vi.stubGlobal("navigator", { clipboard: { writeText: api.copy } });
  container = document.createElement("div"); document.body.append(container); root = createRoot(container);
  state = { protocol: 1, issue: null };
  api.fetch.mockReset().mockImplementation(async () => state);
  api.issue.mockReset().mockImplementation(async () => { state = { protocol: 1, issue: issue() }; return { ...state, code }; });
  api.replace.mockReset().mockImplementation(async () => { state = { protocol: 1, issue: issue({ id: "issue-b" }) }; return { ...state, code }; });
  api.revoke.mockReset().mockImplementation(async () => { state = { protocol: 1, issue: issue({ state: "revoked", can_replace: false, can_revoke: false }) }; return state; });
  api.copy.mockReset().mockResolvedValue(undefined); api.download.mockReset(); refreshList.mockReset(); localStorage.clear();
  api.native.mockReset().mockReturnValue(false); api.openUrl.mockReset().mockResolvedValue(undefined);
});
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });

it("only reads metadata on mount and polling, and explains the exact target and scope", async () => {
  await render();
  await act(async () => vi.advanceTimersByTime(599_999));
  expect(api.fetch).toHaveBeenCalledTimes(1);
  await act(async () => vi.advanceTimersByTime(1));
  expect(api.fetch).toHaveBeenCalledTimes(2);
  expect(api.issue).not.toHaveBeenCalled(); expect(api.replace).not.toHaveBeenCalled(); expect(api.revoke).not.toHaveBeenCalled();
  expect(container.textContent).toContain("ПК: HN-W11-LAB");
  expect(container.textContent).toContain("Состав следующего патча сервер определит");
  expect(container.textContent).toContain("уже должен работать VPN Helpnet");
  await render({ ...device, maintenance: { ...device.maintenance, credential_ready: false } });
  expect(container.textContent).toContain("Состав следующего патча сервер определит");
  expect(container.querySelector("select")).toBeNull();
});

it("describes the issued package from its authoritative scope separately from the next issue hint", async () => {
  state = { protocol: 1, issue: issue({ kind: "initial_patch", operations: ["registration.refresh", "module.update"] }) };
  await render(device, job("awaiting_receipt"));
  expect(container.querySelector(".helpnet-bootstrap-issued-scope")?.textContent).toContain("начальный патч. Действия: Регистрация, Модуль обслуживания");
  expect(container.querySelector(".helpnet-bootstrap-next-scope")?.textContent).toContain("Состав следующего патча сервер определит");
  state = { protocol: 1, issue: issue({ kind: "recovery", operations: ["module.update"] }) };
  await click(button("Обновить состояние кода"));
  await render({ ...device, maintenance: { ...device.maintenance, credential_ready: false } }, job("awaiting_receipt"));
  expect(container.querySelector(".helpnet-bootstrap-issued-scope")?.textContent).toContain("восстановление. Действия: Модуль обслуживания");
  expect(container.querySelector(".helpnet-bootstrap-issued-scope")?.textContent).not.toContain("Регистрация");
  expect(container.querySelector(".helpnet-bootstrap-next-scope")?.textContent).toContain("Состав следующего патча сервер определит");
});

it("requires the matching unclaimed job before replace or revoke, even when code metadata is stale", async () => {
  state = { protocol: 1, issue: issue() };
  const disabled = () => {
    expect((button("Заменить неиспользованный код") as HTMLButtonElement).disabled).toBe(true);
    expect((button("Отозвать неиспользованный код") as HTMLButtonElement).disabled).toBe(true);
  };
  await render(); disabled();
  await render(device, { ...job("awaiting_receipt"), id: "other-job" }); disabled();
  await render(device, { ...job("awaiting_receipt"), attempt: 1 }); disabled();
  await render(device, job("awaiting_receipt"));
  expect((button("Заменить неиспользованный код") as HTMLButtonElement).disabled).toBe(false);
  expect((button("Отозвать неиспользованный код") as HTMLButtonElement).disabled).toBe(false);
  for (const state of ["running", "unconfirmed", "verified", "failed"] as const) {
    await render(device, job(state)); disabled();
  }
  expect(api.replace).not.toHaveBeenCalled(); expect(api.revoke).not.toHaveBeenCalled();
});

it("reveals only the issuing response, copies by click and never persists the code", async () => {
  const storage = vi.spyOn(Storage.prototype, "setItem");
  await render(); await click(button("Выдать одноразовый код"));
  expect((container.querySelector('[aria-label="Одноразовый код"]') as HTMLInputElement).value).toBe(code);
  expect(api.copy).not.toHaveBeenCalled();
  await click(button("Скопировать код")); expect(api.copy).toHaveBeenCalledWith(code);
  await click(button("Скрыть код")); expect(container.querySelector('[aria-label="Одноразовый код"]')).toBeNull();
  await click(button("Обновить состояние кода")); expect(container.querySelector('[aria-label="Одноразовый код"]')).toBeNull();
  expect(storage).not.toHaveBeenCalled(); expect(window.location.href).not.toContain(code);
});

it("issues a code for the same prepared unclaimed package instead of creating a second job", async () => {
  const existing = job("awaiting_receipt");
  await render(device, existing);
  expect((button("Выдать одноразовый код") as HTMLButtonElement).disabled).toBe(false);
  await click(button("Выдать одноразовый код"));
  expect(api.issue).toHaveBeenCalledWith(pc, existing.request_id);
});

it("keeps in-flight, foreign and incompatible prepared jobs blocked", async () => {
  for (const current of [
    { ...job("awaiting_receipt"), attempt: 1 },
    { ...job("awaiting_receipt"), device: "other" },
    { ...job("awaiting_receipt"), operations: ["vpn.repair"] as MaintenanceJob["operations"] },
    { ...job("awaiting_receipt"), expires: now - 1 },
    job("cancel_requested"),
  ]) {
    await render(device, current);
    expect((button("Выдать одноразовый код") as HTMLButtonElement).disabled).toBe(true);
  }
  expect(api.issue).not.toHaveBeenCalled();
});

it("clears the code when the selected PC changes", async () => {
  await render(); await click(button("Выдать одноразовый код"));
  state = { protocol: 1, issue: null };
  await render({ ...device, id: "client-" + "b".repeat(24), hostname: "OTHER-PC" });
  expect(container.querySelector('[aria-label="Одноразовый код"]')).toBeNull();
  expect(container.textContent).toContain("OTHER-PC");
});

it("clears an expired code without issuing a replacement or unblocking the existing job", async () => {
  await render(); await click(button("Выдать одноразовый код")); await render(device, job("awaiting_receipt"));
  await act(async () => vi.advanceTimersByTime(901_000));
  expect(container.querySelector('[aria-label="Одноразовый код"]')).toBeNull();
  expect(container.textContent).toContain("Срок кода истёк");
  expect((button("Выдать одноразовый код") as HTMLButtonElement).disabled).toBe(true);
  expect(api.issue).toHaveBeenCalledTimes(1); expect(api.replace).not.toHaveBeenCalled();
});

it("keeps a claimed code distinct from verified and blocks an unconfirmed job", async () => {
  await render(); await click(button("Выдать одноразовый код"));
  state = { protocol: 1, issue: issue({ state: "claimed", claimed_at: now, can_replace: false, can_revoke: false }) };
  await click(button("Обновить состояние кода")); await render(device, job("awaiting_receipt"));
  expect(container.querySelector('[aria-label="Одноразовый код"]')).toBeNull();
  expect(container.textContent).toContain("результат ещё не подтверждён");
  expect(container.textContent).not.toContain("Установка подтверждена сервером");
  await render(device, job("unconfirmed"));
  expect((button("Выдать одноразовый код") as HTMLButtonElement).disabled).toBe(true);
  expect(container.textContent).toContain("повторный запуск заблокирован");
  await render(device, job("verified")); expect(container.textContent).toContain("Установка подтверждена сервером");
});

it("handles metadata-only replay and explicitly replaces or revokes the same unclaimed issue", async () => {
  api.issue.mockImplementation(async () => { state = { protocol: 1, issue: issue() }; return state; });
  await render(); await click(button("Выдать одноразовый код")); await render(device, job("awaiting_receipt"));
  expect(container.querySelector('[aria-label="Одноразовый код"]')).toBeNull();
  expect(container.textContent).toContain("повторно не показывается");
  expect((button("Выдать одноразовый код") as HTMLButtonElement).disabled).toBe(true);
  await click(button("Заменить неиспользованный код"));
  expect(api.replace.mock.calls[0].slice(0, 2)).toEqual([pc, "issue-a"]);
  expect(api.issue).toHaveBeenCalledTimes(1);
  expect((container.querySelector('[aria-label="Одноразовый код"]') as HTMLInputElement).value).toBe(code);
  await click(button("Отозвать неиспользованный код")); expect(api.revoke).toHaveBeenCalledWith(pc, "issue-b");
  expect(container.querySelector('[aria-label="Одноразовый код"]')).toBeNull();
  expect(container.textContent).toContain("доступ к ПК не удалён");
});

it("does not replay a timed out issuance and keeps copy errors free of the secret", async () => {
  api.issue.mockRejectedValueOnce(new DOMException("timeout", "AbortError"));
  await render(); await click(button("Выдать одноразовый код"));
  expect(container.textContent).toContain("Автоматического повтора нет"); expect(api.issue).toHaveBeenCalledTimes(1);
  await click(button("Выдать одноразовый код"));
  expect(api.issue.mock.calls[0][1]).toBe(api.issue.mock.calls[1][1]);
  api.copy.mockRejectedValueOnce(new Error(code)); await click(button("Скопировать код"));
  expect(container.querySelector('[role="alert"]')?.textContent).toBe("Не удалось скопировать код. Выделите и скопируйте его вручную.");
});

it("offers a native browser download with a fixed loopback URL and no code or blob request", async () => {
  const fetch = vi.fn(), create = vi.fn();
  vi.stubGlobal("fetch", fetch); vi.stubGlobal("URL", { createObjectURL: create });
  await act(async () => root.render(<HelpnetInstallerDownload/>));
  const link = container.querySelector<HTMLAnchorElement>('a[aria-label="Скачать Helpnet-Setup.exe"]')!;
  expect(link.textContent).toBe("Скачать патч Helpnet (Helpnet-Setup.exe)");
  expect(link.href).toBe("http://127.0.0.1:8742/api/helpnet/maintenance/bootstrap-installer");
  expect(link.download).toBe("Helpnet-Setup.exe");
  let browserNavigation = false;
  const interceptNavigation = (event: MouseEvent) => {
    browserNavigation = !event.defaultPrevented;
    event.preventDefault(); // Keep the test inside jsdom after observing native navigation.
  };
  document.body.addEventListener("click", interceptNavigation);
  try {
    await act(async () => { link.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true })); });
  } finally { document.body.removeEventListener("click", interceptNavigation); }
  expect(browserNavigation).toBe(true);
  expect(api.openUrl).not.toHaveBeenCalled(); expect(fetch).not.toHaveBeenCalled(); expect(create).not.toHaveBeenCalled();
  expect(api.download).not.toHaveBeenCalled(); expect(api.fetch).not.toHaveBeenCalled(); expect(api.issue).not.toHaveBeenCalled();
  expect(api.replace).not.toHaveBeenCalled(); expect(api.revoke).not.toHaveBeenCalled();
});

it("uses the existing Tauri opener with the HTTP installer URL instead of a WebView blob", async () => {
  api.native.mockReturnValue(true);
  const fetch = vi.fn(), create = vi.fn();
  vi.stubGlobal("fetch", fetch); vi.stubGlobal("URL", { createObjectURL: create });
  await act(async () => root.render(<HelpnetInstallerDownload/>));
  const link = container.querySelector<HTMLAnchorElement>('a[aria-label="Скачать Helpnet-Setup.exe"]')!;
  const event = new MouseEvent("click", { bubbles: true, cancelable: true });
  await act(async () => { link.dispatchEvent(event); });
  expect(event.defaultPrevented).toBe(true);
  expect(api.openUrl).toHaveBeenCalledOnce();
  expect(api.openUrl).toHaveBeenCalledWith("http://127.0.0.1:8742/api/helpnet/maintenance/bootstrap-installer");
  expect(fetch).not.toHaveBeenCalled(); expect(create).not.toHaveBeenCalled(); expect(api.download).not.toHaveBeenCalled();
  expect(api.fetch).not.toHaveBeenCalled(); expect(api.issue).not.toHaveBeenCalled();
  expect(api.replace).not.toHaveBeenCalled(); expect(api.revoke).not.toHaveBeenCalled();
});

it("stays out of the way while the module is on line, unless a code is live or a package is prepared", async () => {
  const healthy = { ...device, maintenance: { ...device.maintenance, state: "ready" as const } };
  await render(healthy);
  expect(container.querySelector('[aria-label="Одноразовый код установки"]')).toBeNull();
  expect(container.textContent).toBe("");
  state = { protocol: 1, issue: issue() };
  await act(async () => root.unmount()); root = createRoot(container);
  await render(healthy, job("awaiting_receipt"));
  expect(container.querySelector('[aria-label="Одноразовый код установки"]')).not.toBeNull();
  expect(container.textContent).toContain("Код выдан");
  state = { protocol: 1, issue: issue({ state: "revoked", can_replace: false, can_revoke: false }) };
  await act(async () => root.unmount()); root = createRoot(container);
  await render(healthy);
  expect(container.querySelector('[aria-label="Одноразовый код установки"]')).toBeNull();
  state = { protocol: 1, issue: null };
  await act(async () => root.unmount()); root = createRoot(container);
  await render(healthy, { ...job("awaiting_receipt"), request_id: "b".repeat(32) });
  expect(container.textContent).toContain("Код будет выдан для уже подготовленного пакета");
  await act(async () => root.unmount()); root = createRoot(container);
  await render({ ...healthy, maintenance: { ...healthy.maintenance, state: "offline" as const } });
  expect(button("Выдать одноразовый код")).toBeDefined();
});

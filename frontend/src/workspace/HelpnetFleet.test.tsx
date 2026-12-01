// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { FleetDevice, FleetSnapshot, UpdateCatalog, UpdateRollout } from "../api/helpnetFleet";

const api = vi.hoisted(() => ({ request: vi.fn(), transport: Object.freeze({ baseUrl: "http://127.0.0.1:8742" }) }));
vi.mock("../api/helpnet", () => ({ helpnetRequest: api.request, HELPNET_TRANSPORT: api.transport,
  fetchHelpnetHistory: (device: string) => api.request(`/api/helpnet/devices/${device}/transcript`) }));
vi.mock("./Composer", () => ({ Composer: () => <div data-testid="chat-composer"/> }));
vi.mock("./Transcript", () => ({ Transcript: () => null }));
vi.mock("./sharedChatTasks", () => ({ ChatTasks: () => null }));
vi.mock("./WorkflowRequestCard", () => ({ WorkflowRequestTray: () => null }));
vi.mock("./HelpnetDeviceAccess", () => ({ HelpnetDeviceAccess: () => null }));
vi.mock("./HelpnetPackageControls", () => ({ HelpnetPackageControls: () => null }));
vi.mock("./HelpnetCodeUpdate", () => ({ HelpnetCodeUpdate: () => null }));
vi.mock("./HelpnetMaintenance", async importOriginal => ({ ...await importOriginal<typeof import("./HelpnetMaintenance")>(), HelpnetMaintenance: () => <div data-testid="maintenance"/> }));

import { HelpnetFleet } from "./HelpnetFleet";
import { HelpnetWorkspace } from "./HelpnetWorkspace";

const labId = "client-" + "a".repeat(24);
const pilotId = "client-" + "b".repeat(24);
const groupId = "client-" + "c".repeat(24);
const folderId = "folder-" + "a".repeat(32);
const now = 1_800_000_000;
const source = "d".repeat(64);
const planSha = "e".repeat(64);
let root: Root;
let container: HTMLDivElement;
let fleet: FleetSnapshot;
let catalog: UpdateCatalog;
let openDevice: ReturnType<typeof vi.fn>;

const device = (id: string, hostname: string, overrides: Partial<FleetDevice> = {}): FleetDevice => ({
  id, hostname, description: "Лабораторный стенд", folder_id: folderId, company_id: folderId, company_name: "Lab", company_path: "Lab / QA",
  last_contact: { at: now - 60, source: "maintenance" }, disk: { free_bytes: 50 * 1024 ** 3, observed_at: now - 60 }, unread: 0, notify_unread: 0,
  watch: null, maintenance: { state: "ready", credential_ready: true, last_seen: now - 60, inventory_revision: 1, components: [], job: null },
  issues: [], maintenance_window: null, device_window: null, component_deliveries: {}, ...overrides,
});
const rollout = (overrides: Partial<UpdateRollout> = {}): UpdateRollout => ({
  id: "rollout-" + "a".repeat(32), request_id: "1".repeat(32), created: now, source_sha256: source, operations: ["module.update"],
  state: "ready", index: 0, total: 2, targets: [{ device: labId, stage: "lab", operations: ["module.update"] }, { device: pilotId, stage: "pilot", operations: ["module.update"] }],
  current: { device: labId, stage: "lab", operations: ["module.update"] }, plan: null, job: null, can_advance: false, receipt_observed_at: null, error: null, ...overrides,
});

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.spyOn(Date, "now").mockReturnValue(now * 1000);
  container = document.createElement("div"); document.body.append(container); root = createRoot(container);
  openDevice = vi.fn();
  fleet = { as_of: now, folders: [{ id: folderId, name: "Lab", parent_id: null }],
    devices: [device(labId, "LAB-A"), device(pilotId, "LAB-B"), device(groupId, "LAB-C")],
    companies: [{ id: folderId, name: "Lab", device_count: 3, attention_count: 0, stale_count: 0, notify_unread: 0, window_until: null }] };
  catalog = { as_of: now, source_ready: true, source_sha256: source, release_notes: ["Проверенные исходники лаборатории"], components: [
    { component: "module", title: "Модуль обслуживания", operation: "module.update", available_version: "1", description: "Доставка собственного модуля", comparison: "source" },
    { component: "branding", title: "Оформление Helpnet", operation: "branding.repair", available_version: null, description: "Оформление", comparison: "source" },
    { component: "rustdesk", title: "RustDesk", operation: null, available_version: "1.4", description: "Ремонт установленной версии", comparison: "unavailable" },
  ], devices: fleet.devices.map(item => ({ device: item.id, components: [{ component: "module", installed_version: "1", available_version: "1", state: "unknown", reason: "Нет квитанции текущего источника" }] })), rollouts: [] };
  api.request.mockReset().mockImplementation(async (path, options) => {
    if (path === "/api/helpnet/fleet") return structuredClone(fleet);
    if (path === "/api/helpnet/updates") return structuredClone(catalog);
    if (path === "/api/helpnet/maintenance/devices") return fleet.devices.map(item => ({ ...item, label: item.description, display_name: item.description, company: item.company_name,
      registration_active: true, registration_state: "registered", revoked: null, vpn_removal: null, rename_pending: false }));
    if (path === "/api/helpnet/folders") return fleet.folders;
    if (path.endsWith("/maintenance")) return { protocol: 1, source_ready: true, ...fleet.devices.find(item => path.includes(item.id))!.maintenance };
    if (path === "/api/helpnet/directory/sync") return { state: "synced", source_ready: true, attempts: 0, max_attempts: 3 };
    if (path.endsWith("/transcript")) return { device: path.split("/").at(-2), events: [{ id: 1, kind: "system", body: "Fixture", created: now }], runs: [] };
    if (path.endsWith("/watch")) return { state: "idle" };
    if (path.endsWith("/agent")) return { running: false, resumable: false, run_id: null, workflow_root: null };
    if (path.includes("/seen/") && options?.method === "PUT") return { ok: true };
    throw new Error("Unexpected lab endpoint " + path);
  });
});
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });
const mount = async (mode: "summary" | "updates" = "summary") => act(async () => root.render(<HelpnetFleet mode={mode} openDevice={openDevice}/>));
const click = async (node: Element) => act(async () => { node.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true })); });
const button = (text: string) => [...container.querySelectorAll("button")].find(node => node.textContent?.trim() === text)!;
const submit = async (node: Element) => act(async () => { node.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })); });
const select = async (label: string, value: string) => act(async () => { const node = container.querySelector<HTMLSelectElement>(`[aria-label="${label}"]`)!; node.value = value; node.dispatchEvent(new Event("change", { bubbles: true })); });
const writes = () => api.request.mock.calls.filter(([, options]) => options?.method && options.method !== "GET");

it("distinguishes absent and stale evidence without contacting PCs or inventing disk percentages", async () => {
  fleet.devices[0] = device(labId, "LAB-A", { last_contact: null, disk: null, issues: [{ code: "contact_unknown", severity: "warning", message: "Нет сведений о контакте" }] });
  fleet.devices[1] = device(pilotId, "LAB-B", { last_contact: { at: now - 3600, source: "registration" }, issues: [{ code: "contact_stale", severity: "warning", message: "Контакт устарел" }] });
  await mount();
  const cards = container.querySelectorAll(".helpnet-fleet-device");
  expect(cards[0].textContent).toContain("Нет данных");
  expect(cards[1].textContent).toContain("Контакт устарел");
  expect(cards[2].textContent).toContain("50 ГиБ свободно");
  expect(container.textContent).not.toMatch(/\d+%|Онлайн|Online/);
  expect(writes()).toEqual([]);
  expect(api.request.mock.calls.map(([path]) => path)).toEqual(["/api/helpnet/fleet"]);
  await select("Фильтр состояния", "unknown"); expect(container.querySelectorAll(".helpnet-fleet-device")).toHaveLength(1);
  await select("Фильтр состояния", "stale"); expect(container.querySelector(".helpnet-fleet-device")?.textContent).toContain("LAB-B");
  await click(button("Открыть чат и обслуживание")); expect(openDevice).toHaveBeenCalledWith(pilotId);
});

it("sets and clears a scoped service window while retaining actual issues and unread history", async () => {
  fleet.devices[0] = device(labId, "LAB-A", { unread: 4, notify_unread: 4, issues: [{ code: "disk_low", severity: "warning", message: "Мало свободного места" }] });
  const original = api.request.getMockImplementation()!;
  api.request.mockImplementation(async (path, options) => {
    if (path === "/api/helpnet/fleet/windows" && options?.method === "PUT") {
      const window = { until: now + 3600, reason: "", scope: "device" as const, id: labId };
      fleet.devices[0] = { ...fleet.devices[0], notify_unread: 0, maintenance_window: window, device_window: window }; return { until: now + 3600 };
    }
    if (path.startsWith("/api/helpnet/fleet/windows?") && options?.method === "DELETE") { fleet.devices[0] = { ...fleet.devices[0], notify_unread: 4, maintenance_window: null, device_window: null }; return { cleared: true }; }
    return original(path, options);
  });
  await mount();
  let card = container.querySelector(".helpnet-fleet-device")!;
  await submit(card.querySelector(".helpnet-fleet-window form")!);
  expect(writes()[0]).toEqual(["/api/helpnet/fleet/windows", { method: "PUT", body: { scope: "device", id: labId, minutes: 60, reason: "" } }]);
  card = container.querySelector(".helpnet-fleet-device")!;
  expect(card.textContent).toContain("Непрочитано: 4"); expect(card.textContent).toContain("Мало свободного места"); expect(card.textContent).toContain("0 оповещений");
  await click([...card.querySelectorAll("button")].find(node => node.textContent === "Снять окно")!);
  expect(writes()[1]).toEqual([`/api/helpnet/fleet/windows?scope=device&id=${labId}`, { method: "DELETE" }]);
});

it("keeps the selected chat mounted beside its summary and updates without short polling", async () => {
  vi.useFakeTimers();
  await act(async () => root.render(<HelpnetWorkspace/>));
  expect(container.querySelector('[data-testid="chat-composer"]')).not.toBeNull();
  await click(button("Сводка"));
  expect(container.querySelector('[data-testid="chat-composer"]')).not.toBeNull();
  expect(container.querySelectorAll(".helpnet-device-brief")).toHaveLength(1);
  expect(container.querySelector(".helpnet-fleet-device")).toBeNull();
  expect(container.querySelector(".helpnet-device-brief")?.textContent).not.toContain("Свободное место");
  expect(button("Открыть чат и обслуживание")).toBeUndefined();
  expect(container.querySelector(".helpnet-device-preview")?.textContent).not.toContain("LAB-B");
  const contactPaths = () => api.request.mock.calls.filter(([path]) => /\/(transcript|watch|agent|seen\/\d+)$/.test(path)).length;
  const initial = contactPaths();
  const inventoryPaths = () => api.request.mock.calls.filter(([path]) => ["/api/helpnet/maintenance/devices", "/api/helpnet/directory/sync", "/api/helpnet/folders"].includes(path)).length;
  const initialInventory = inventoryPaths();
  fleet.devices[0].unread = 4;
  await act(async () => { await vi.advanceTimersByTimeAsync(20_000); });
  expect(contactPaths()).toBe(initial);
  expect(inventoryPaths()).toBe(initialInventory);
  await click(button("Обновления"));
  await act(async () => { await vi.advanceTimersByTimeAsync(20_000); });
  expect(contactPaths()).toBe(initial);
  expect(inventoryPaths()).toBe(initialInventory);
  expect(writes()).toEqual([]);
  await click(button("Компоненты"));
  expect(container.querySelector('[data-testid="chat-composer"]')).not.toBeNull();
  expect(contactPaths()).toBe(initial);
});

it("limits preview updates and actions to the selected PC", async () => {
  catalog.rollouts = [rollout()];
  await act(async () => root.render(<HelpnetFleet mode="updates" deviceId={pilotId} openDevice={openDevice}/>));
  expect(container.querySelectorAll(".helpnet-update-device")).toHaveLength(1);
  expect(container.textContent).toContain("LAB-B");
  expect(container.textContent).not.toContain("LAB-A");
  expect(container.textContent).not.toContain("LAB-C");
  expect(container.querySelector(".helpnet-update-rollouts")).toBeNull();
  expect(container.querySelector(".helpnet-update-rollout-form")).toBeNull();
  expect(container.querySelector('[aria-label="Лабораторный ПК"]')).toBeNull();
  expect(container.querySelector('[aria-label="Компания обновлений"]')).toBeNull();
  await click(button("Открыть ПК / ремонт"));
  expect(openDevice).toHaveBeenCalledWith(pilotId);
  expect(writes()).toEqual([]);
});

it("loads selected-PC inventory even when the independent contact summary read fails", async () => {
  const original = api.request.getMockImplementation()!;
  const empty = { status: "available" as const, collected_at: now, error_code: null, truncated: false, total_count: 0, rows: [] };
  api.request.mockImplementation(async (path, options) => {
    if (path === "/api/helpnet/fleet") throw new Error("contact summary unavailable");
    if (path === `/api/helpnet/devices/${pilotId}/maintenance`) return { protocol: 1, last_seen: now, computer_received_at: now,
      computer: { version: 1, collected_at: now, sections: { system: empty, cpu: empty, memory: empty, memory_modules: empty, baseboard: empty, bios: empty,
        gpu: empty, physical_disks: empty, volumes: empty, adapters: empty, software: empty, updates: empty, antivirus: empty, firewall: empty, bitlocker: empty,
        os: { ...empty, total_count: 1, rows: [{ caption: "Selected PC Windows", edition: null, version: null, build: null, ubr: null, display_version: null, architecture: null, installed_at: null, boot_at: null, uptime_seconds: null }] } } } };
    return original(path, options);
  });
  await act(async () => root.render(<HelpnetFleet mode="summary" deviceId={pilotId} openDevice={openDevice}/>));
  expect(container.textContent).toContain("contact summary unavailable");
  expect(container.textContent).toContain("Selected PC Windows");
  expect(api.request.mock.calls.filter(([path]) => path.endsWith("/maintenance")).map(([path]) => path)).toEqual([`/api/helpnet/devices/${pilotId}/maintenance`]);
  expect(writes()).toEqual([]);
});

it("does not offer to clear an inherited company window as a device override", async () => {
  fleet.devices[0] = device(labId, "LAB-A", { maintenance_window: { scope: "company", id: folderId, until: now + 7200, reason: "Lab" } });
  fleet.companies[0].window_until = now + 7200;
  await mount();
  const card = container.querySelector(".helpnet-fleet-device")!;
  expect(card.textContent).toContain("Окно компании");
  expect([...card.querySelectorAll("button")].some(node => node.textContent === "Снять окно")).toBe(false);
  expect([...container.querySelectorAll(".helpnet-fleet-companies button")].some(node => node.textContent === "Снять окно")).toBe(true);
});

it("creates only a draft with explicit Lab, pilot and selected company devices", async () => {
  const original = api.request.getMockImplementation()!;
  api.request.mockImplementation(async (path, options) => {
    if (path === "/api/helpnet/updates/rollouts" && options?.method === "POST") { const result = rollout(); catalog.rollouts = [result]; return result; }
    return original(path, options);
  });
  await mount("updates");
  expect(container.textContent).toContain("Недостаточно данных");
  expect(container.textContent).toContain("Нет квитанции текущего источника");
  await select("Лабораторный ПК", labId); await select("Компания раскатки", JSON.stringify(folderId));
  const group = container.querySelector('.helpnet-update-group input')!;
  await click(group);
  expect((button("Создать черновик раскатки") as HTMLButtonElement).disabled).toBe(true);
  await select("Пилотный ПК", pilotId);
  const groupCheck = container.querySelector('.helpnet-update-group input') as HTMLInputElement;
  if (!groupCheck.checked) await click(groupCheck);
  await submit(container.querySelector(".helpnet-update-new form")!);
  const body = writes()[0][1].body;
  expect(body).toMatchObject({ source_sha256: source, lab_device: labId, pilot_device: pilotId, company_id: folderId, group_devices: [groupId], operations: ["module.update"] });
  expect(body.request_id).toMatch(/^[a-f0-9]{32}$/);
  expect(writes()).toHaveLength(1);
  expect(writes()[0][0]).toBe("/api/helpnet/updates/rollouts");
  expect(button("Подготовить план текущего шага")).toBeDefined();
});

it("requires explicit plan apply and two result checks separated by fresh inventory", async () => {
  catalog.rollouts = [rollout()];
  const original = api.request.getMockImplementation()!;
  api.request.mockImplementation(async (path, options) => {
    const current = catalog.rollouts[0];
    if (path.endsWith("/prepare")) { catalog.rollouts[0] = { ...current, state: "planned", plan: { id: "maintenance-lab", device: labId, request_id: current.request_id, state: "planned", plan_sha: planSha,
      operations: ["module.update"], expires: now + 3600, inventory_revision: 1, package_sha256: source, actions: [{ operation: "module.update", action: "Обновить лабораторный модуль" }] } }; return catalog.rollouts[0]; }
    if (path.endsWith("/apply")) { catalog.rollouts[0] = { ...current, state: "running", can_advance: true, job: { id: "maintenance-lab", device: labId, request_id: current.request_id, state: "verified", plan_sha: planSha,
      operations: ["module.update"], download_kind: null, created: now, expires: now + 3600, lease_until: null, attempt: 1, receipts: [], error: null } }; return catalog.rollouts[0]; }
    if (path.endsWith("/advance")) { catalog.rollouts[0] = current.receipt_observed_at == null ? { ...current, receipt_observed_at: now, can_advance: false }
      : { ...rollout(), index: 1, current: rollout().targets[1] }; return catalog.rollouts[0]; }
    return original(path, options);
  });
  await mount("updates"); await click(button("Подготовить план текущего шага"));
  expect(writes()).toHaveLength(1); expect(writes()[0][0]).toMatch(/\/prepare$/);
  expect(container.textContent).toContain("Обновить лабораторный модуль");
  await click(button("Применить план на LAB-A"));
  expect(writes()[1][1].body).toEqual({ index: 0, plan_sha: planSha });
  expect(catalog.rollouts[0].index).toBe(0);
  await click(button("Проверить результат этапа"));
  expect(catalog.rollouts[0].index).toBe(0); expect(container.textContent).toContain("Ждём свежие сведения ПК после квитанции");
  expect((button("Завершить этап / следующий этап") as HTMLButtonElement).disabled).toBe(true);
  catalog.rollouts[0].can_advance = true; fleet.devices[0].maintenance.last_seen = now + 60;
  await click(container.querySelector('[aria-label="Обновить сводку"]')!);
  await click(button("Завершить этап / следующий этап"));
  expect(catalog.rollouts[0].index).toBe(1); expect(catalog.rollouts[0].state).toBe("ready");
  expect(writes().filter(([path]) => path.endsWith("/apply"))).toHaveLength(1);
});

it("preserves the draft request identity after an unknown result and never retries automatically", async () => {
  const original = api.request.getMockImplementation()!;
  api.request.mockImplementation(async (path, options) => { if (path === "/api/helpnet/updates/rollouts" && options?.method === "POST") throw new Error("Connection lost"); return original(path, options); });
  await mount("updates"); await select("Лабораторный ПК", labId);
  const form = container.querySelector(".helpnet-update-new form")!;
  await submit(form);
  expect(container.textContent).toContain("Результат действия не подтверждён");
  expect(writes()).toHaveLength(1);
  await click(container.querySelector('[aria-label="Обновить сводку"]')!);
  expect(writes()).toHaveLength(1);
  await submit(form);
  expect(writes()).toHaveLength(2);
  expect(writes()[1][1].body.request_id).toBe(writes()[0][1].body.request_id);
});

it("allows explicit reconciliation of an interrupted preparation without automatic repeat", async () => {
  catalog.rollouts = [rollout({ state: "preparing" })];
  const original = api.request.getMockImplementation()!;
  api.request.mockImplementation(async (path, options) => { if (path.endsWith("/prepare")) return catalog.rollouts[0]; return original(path, options); });
  await mount("updates");
  expect(writes()).toHaveLength(0);
  expect((button("Остановить раскатку") as HTMLButtonElement).disabled).toBe(false);
  await click(button("Проверить подготовку тем же запросом"));
  expect(writes()).toHaveLength(1);
  expect(writes()[0][1].body).toEqual({ index: 0 });
});

it("lets an operator reconcile an unconfirmed stop without reopening later rollout steps", async () => {
  catalog.rollouts = [rollout({ state: "stopped", job: { id: "maintenance-lab", device: labId, request_id: "1".repeat(32), state: "cancel_requested", plan_sha: planSha,
    operations: ["module.update"], download_kind: null, created: now, expires: now + 3600, lease_until: now + 60, attempt: 1, receipts: [], error: null } })];
  const original = api.request.getMockImplementation()!;
  api.request.mockImplementation(async (path, options) => { if (path.endsWith("/stop")) return catalog.rollouts[0]; return original(path, options); });
  await mount("updates");
  expect(container.textContent).toContain("Остановка текущего задания ПК ещё не подтверждена");
  expect(button("Подготовить план текущего шага")).toBeUndefined();
  expect(button("Проверить результат этапа")).toBeUndefined();
  expect(writes()).toHaveLength(0);
  await click(button("Повторить запрос остановки"));
  expect(writes()).toHaveLength(1); expect(writes()[0][0]).toMatch(/\/stop$/);
});

it("gives refresh feedback for unchanged data and remains usable after a read error", async () => {
  await mount("updates");
  const original = api.request.getMockImplementation()!;
  let resolve!: (value: FleetSnapshot) => void;
  api.request.mockImplementation((path, options) => path === "/api/helpnet/fleet"
    ? new Promise<FleetSnapshot>(done => { resolve = done; }) : original(path, options));
  const refresh = container.querySelector<HTMLButtonElement>('[aria-label="Обновить сводку"]')!;
  await click(refresh);
  expect(refresh.disabled).toBe(true);
  expect(refresh.textContent).toContain("Обновляем");
  expect(container.textContent).toContain("Получаем сохранённые сведения сервера");
  await act(async () => resolve(structuredClone(fleet)));
  expect(refresh.disabled).toBe(false);
  expect(container.textContent).toContain("Данные проверены");
  api.request.mockImplementation(async (path, options) => { if (path === "/api/helpnet/fleet") throw new Error("read failed"); return original(path, options); });
  await click(refresh);
  expect(refresh.disabled).toBe(false);
  expect(container.textContent).toContain("read failed");
  expect(container.textContent).toContain("Показан предыдущий снимок");
  expect(container.querySelectorAll(".helpnet-update-devices>details")).toHaveLength(3);
  expect(writes()).toHaveLength(0);
});

it("allows a read-only refresh during a pending rollout action without replaying that action", async () => {
  const original = api.request.getMockImplementation()!;
  let finish!: () => void;
  api.request.mockImplementation((path, options) => path === "/api/helpnet/updates/rollouts"
    ? new Promise<void>(resolve => { finish = resolve; }) : original(path, options));
  await mount("updates"); await select("Лабораторный ПК", labId);
  await submit(container.querySelector(".helpnet-update-new form")!);
  expect(writes()).toHaveLength(1);
  const refresh = container.querySelector<HTMLButtonElement>('[aria-label="Обновить сводку"]')!;
  expect(refresh.disabled).toBe(false);
  await click(refresh);
  expect(container.textContent).toContain("Данные проверены");
  expect(writes()).toHaveLength(1);
  await act(async () => finish());
  expect(writes()).toHaveLength(1);
});

it("keeps a completed rollout bound to its historical target and shows a later direct repair separately", async () => {
  const finished = { id: "maintenance-old", device: labId, request_id: "1".repeat(32), state: "verified" as const, plan_sha: planSha,
    operations: ["module.update" as const], download_kind: null, created: now - 100, expires: now + 3600, lease_until: null, attempt: 1,
    receipts: [{ operation: "module.update" as const, status: "verified" as const, code: "verified", evidence: {} }], error: null };
  const target = rollout().targets[0];
  catalog.rollouts = [rollout({ state: "completed", index: 1, total: 1, targets: [target], current: null,
    last_completed_target: target, last_completed_job: finished })];
  fleet.devices[0].maintenance.job = { ...finished, id: "maintenance-new", created: now, operations: ["ssh.repair", "vpn.repair"],
    receipts: [{ operation: "ssh.repair", status: "verified", code: "verified", evidence: {} }, { operation: "vpn.repair", status: "verified", code: "verified", evidence: {} }] };
  await mount("updates");
  const history = container.querySelector('[aria-label="Последний завершённый этап раскатки"]')!;
  expect(history.textContent).toContain("LAB-A");
  expect(history.textContent).toContain("Модуль обслуживания");
  expect(history.textContent).not.toContain("Доступ SSH");
  expect(history.textContent).toContain("Выполнение подтверждено");
  const direct = container.querySelector('[aria-label="Последнее обслуживание LAB-A"]')!;
  expect(direct.textContent).toContain("Доступ SSH, VPN");
  expect(direct.textContent).toContain("Учитывается отдельно от истории раскаток");
  expect(writes()).toHaveLength(0);
});

it("distinguishes healthy saved inventory from an unavailable vendor version catalog", async () => {
  fleet.devices[0].maintenance.components = [{ component: "rustdesk", status: "ok", ownership: "owned", version: "1.4", fingerprint: null }];
  catalog.devices[0].components.push({ component: "rustdesk", installed_version: "1.4", available_version: null, state: "unknown",
    comparison: "unavailable", reason: "Каталог новых версий не опубликован" });
  await mount("updates");
  const article = container.querySelector(".helpnet-update-devices>details")!;
  const row = [...article.querySelectorAll("tbody tr")].find(node => node.querySelector("th")?.textContent === "RustDesk")!;
  expect(row.textContent).toContain("Исправен");
  expect(row.textContent).toContain("Сравнение версий недоступно");
  expect(row.textContent).not.toContain("Недостаточно данных");
  expect(row.textContent).not.toContain("Актуально");
  const missing = [...container.querySelectorAll(".helpnet-update-devices>details")][1];
  expect(missing.textContent).toContain("Нет инвентаря; сравнение версий недоступно");
});

it("starts each update card collapsed and toggles devices independently without contacting a PC", async () => {
  await mount("updates");
  const cards = [...container.querySelectorAll<HTMLDetailsElement>(".helpnet-update-devices>details")];
  expect(cards).toHaveLength(3); expect(cards.every(card => !card.open)).toBe(true);
  const paths = api.request.mock.calls.map(([path]) => path);
  await click(cards[0].querySelector("summary")!);
  expect(cards.map(card => card.open)).toEqual([true, false, false]);
  await click(cards[1].querySelector("summary")!);
  expect(cards.map(card => card.open)).toEqual([true, true, false]);
  await click(cards[0].querySelector("summary")!);
  expect(cards.map(card => card.open)).toEqual([false, true, false]);
  expect(api.request.mock.calls.map(([path]) => path)).toEqual(paths);
  expect(writes()).toEqual([]); expect(openDevice).not.toHaveBeenCalled();
});

it("retains each native disclosure through refresh and preserves component and job evidence", async () => {
  fleet.devices[0].maintenance.job = { id: "maintenance-direct", device: labId, request_id: "1".repeat(32), state: "failed", plan_sha: planSha,
    operations: ["module.update"], download_kind: null, created: now, expires: now + 3600, lease_until: null, attempt: 1,
    receipts: [{ operation: "module.update", status: "failed", code: "native_failed", evidence: { native_exit_code: 1603 } }], error: "Fixture installer error" };
  await mount("updates");
  const cards = [...container.querySelectorAll<HTMLDetailsElement>(".helpnet-update-devices>details")];
  await click(cards[1].querySelector("summary")!);
  fleet.devices[0].maintenance.components = [{ component: "module", status: "broken", ownership: "owned", version: "1", fingerprint: null }];
  await click(container.querySelector('[aria-label="Обновить сводку"]')!);
  const refreshed = [...container.querySelectorAll<HTMLDetailsElement>(".helpnet-update-devices>details")];
  expect(refreshed[0]).toBe(cards[0]); expect(refreshed[1]).toBe(cards[1]);
  expect(refreshed.map(card => card.open)).toEqual([false, true, false]);
  await click(refreshed[0].querySelector("summary")!);
  expect(refreshed[0].textContent).toContain("Выполнение завершилось ошибкой");
  expect(refreshed[0].textContent).toContain("Fixture installer error");
  expect(refreshed[0].textContent).toContain("код установщика 1603");
  expect(refreshed[0].textContent).toContain("Неисправен");
  expect(refreshed[0].textContent).toContain("Нет квитанции текущего источника");
  expect(writes()).toEqual([]);
});

it("opens only the requested PC from a card summary without toggling that or another card", async () => {
  await mount("updates");
  const cards = [...container.querySelectorAll<HTMLDetailsElement>(".helpnet-update-devices>details")];
  await click(cards[1].querySelector("summary")!);
  const requests = api.request.mock.calls.length;
  await click(cards[0].querySelector("summary button")!);
  expect(openDevice).toHaveBeenCalledOnce(); expect(openDevice).toHaveBeenCalledWith(labId);
  expect(cards.map(card => card.open)).toEqual([false, true, false]);
  await click(cards[1].querySelector("summary button")!);
  expect(openDevice.mock.calls).toEqual([[labId], [pilotId]]);
  expect(cards.map(card => card.open)).toEqual([false, true, false]);
  expect(api.request.mock.calls).toHaveLength(requests); expect(writes()).toEqual([]);
});

it("starts the PC chat from a clean slate only after confirmation and never while Elira works", async () => {
  const original = api.request.getMockImplementation()!;
  api.request.mockImplementation(async (path, options) => path.endsWith("/fresh") && options?.method === "POST"
    ? { ok: true, event_id: 2 } : original(path, options));
  await act(async () => root.render(<HelpnetWorkspace/>));
  const transcripts = () => api.request.mock.calls.filter(([path]) => path.endsWith("/transcript")).length;
  const before = transcripts();
  await click(button("С чистого листа"));
  expect(container.querySelector('[role="alertdialog"]')?.textContent).toContain("Элира перестанет видеть всё, что выше");
  await click(button("Отмена"));
  expect(writes()).toEqual([]);
  await click(button("С чистого листа"));
  await click(button("Начать заново"));
  expect(writes().map(([path, options]) => [path, options.method])).toEqual([[`/api/helpnet/devices/${labId}/fresh`, "POST"]]);
  expect(transcripts()).toBeGreaterThan(before);
  expect(container.querySelector('[role="alertdialog"]')).toBeNull();

  api.request.mockImplementation(async (path, options) => path.endsWith("/agent")
    ? { running: true, resumable: false, run_id: "f".repeat(32), workflow_root: null } : original(path, options));
  await act(async () => root.unmount());
  root = createRoot(container);
  await act(async () => root.render(<HelpnetWorkspace/>));
  expect(button("С чистого листа").disabled).toBe(true);
});

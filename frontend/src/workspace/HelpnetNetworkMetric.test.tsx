// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { HelpnetNetworkMetric } from "./HelpnetNetworkMetric";
import { HelpnetMaintenance, type MaintenanceJob, type MaintenanceState } from "./HelpnetMaintenance";
import type { MetricInterface, NetworkMetricIntent } from "../api/helpnetNetworkMetric";

const mocks = vi.hoisted(() => ({ request: vi.fn() }));
vi.mock("../api/helpnet", () => ({ helpnetRequest: mocks.request }));
vi.mock("./HelpnetBootstrap", () => ({ HelpnetBootstrap: () => null }));
const guid = "35e55f31-3dda-4150-ace3-d4d4e65d147d";
const fingerprint = "b".repeat(64);
const change = "c".repeat(32);
const selected: MetricInterface = {interface_guid: guid, index: 4, name: "Ethernet", ipv4: ["192.168.1.2"], fingerprint,
  active: {automatic: "Enabled", metric: 25}, persistent: {automatic: "Enabled", metric: 25}, change_id: null, original: null};
const now = 1_800_000_000;
const state = (changes: Partial<MaintenanceState> = {}): MaintenanceState => ({protocol: 1, source_ready: true,
  source_manifest_sha256: "a".repeat(64), module_source_sha256: "a".repeat(64), credential_ready: true, state: "ready",
  last_seen: now, inventory_revision: 1, capabilities: ["network.metric.set", "network.metric.restore"], components: [], job: null,
  network_metric: {version: 1, interfaces: [selected]}, ...changes});
let container: HTMLDivElement, root: Root;
const onJob = vi.fn(), refresh = vi.fn(), bridge = vi.fn();
beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true); vi.useFakeTimers(); vi.setSystemTime(now * 1000);
  mocks.request.mockReset(); onJob.mockReset(); refresh.mockReset(); bridge.mockReset(); localStorage.clear();
  container = document.createElement("div"); document.body.append(container); root = createRoot(container);
});
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.useRealTimers(); vi.unstubAllGlobals(); });
const render = (value = state(), job: MaintenanceJob | null = null, deviceId = "client-a") => act(async () => root.render(<HelpnetNetworkMetric
  key={deviceId} deviceId={deviceId} state={value} job={job} disabled={false} onJobChange={onJob} refreshList={refresh} onBridge={bridge}/>));
const button = (text: string) => Array.from(container.querySelectorAll("button")).find(item => item.textContent === text)!;
async function choose(lan = "192.168.1.10") {
  await act(async () => { const select = container.querySelector("select")!; select.value = guid; select.dispatchEvent(new Event("change", {bubbles: true})); });
  await act(async () => {
    const input = container.querySelector("input")!;
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, lan);
    input.dispatchEvent(new Event("input", {bubbles: true}));
  });
}
const click = (text: string) => act(async () => button(text).click());
const plan = (parameters: NetworkMetricIntent, restoring = false) => ({id: "maintenance-a", device: "client-a", state: "planned",
  plan_sha: "d".repeat(64), operations: [restoring ? "network.metric.restore" : "network.metric.set"], expires: now + 3600,
  inventory_revision: 1, package_sha256: "e".repeat(64), actions: [], network_metric: parameters, network_metric_snapshot: selected});
const parameters: NetworkMetricIntent = {version: 1, interface_guid: guid, address_family: "IPv4", lan_server_ipv4: "192.168.1.10", target_metric: 1, expected_fingerprint: fingerprint};

it("requires an explicit physical interface and a literal LAN IPv4", async () => {
  await render();
  expect(button("Предпросмотр метрики 1").disabled).toBe(true);
  await choose("server.example"); expect(button("Предпросмотр метрики 1").disabled).toBe(true);
  await choose("127.0.0.1"); expect(button("Предпросмотр метрики 1").disabled).toBe(true);
  await choose(); expect(button("Предпросмотр метрики 1").disabled).toBe(false);
  expect(button("Предпросмотр возврата метрики").disabled).toBe(true);
  expect(container.textContent).toContain("живой маршрут ещё не проверен");
  expect(mocks.request).not.toHaveBeenCalled();
});

it("sends only a GUID-bound metric operation and requires a separate apply", async () => {
  mocks.request.mockResolvedValue(plan(parameters)); await render(); await choose();
  await click("Предпросмотр метрики 1");
  const [url, options] = mocks.request.mock.calls[0];
  expect(url).toBe("/api/helpnet/devices/client-a/maintenance/plan");
  expect(options.body.operations).toEqual(["network.metric.set"]);
  expect(options.body.network_metric).toEqual(parameters);
  expect(options.body.request_id).toMatch(/^[a-f0-9]{32}$/);
  expect(mocks.request).toHaveBeenCalledTimes(1);
  expect(container.querySelector('[aria-label="План сетевой метрики"]')?.textContent).toContain("192.168.1.10");
  mocks.request.mockResolvedValue({...plan(parameters), request_id: options.body.request_id, state: "queued"});
  await click("Применить сетевой план");
  expect(mocks.request.mock.calls[1][0]).toMatch(/\/apply$/);
  expect(mocks.request.mock.calls[1][1].body).toEqual({request_id: options.body.request_id, plan_sha: "d".repeat(64)});
  expect(onJob).toHaveBeenCalledWith(expect.objectContaining({state: "queued"}));
});

it("retains the same immutable request after a lost preview response and reload", async () => {
  mocks.request.mockRejectedValue(new Error("connection lost")); await render(); await choose(); await click("Предпросмотр метрики 1");
  const first = mocks.request.mock.calls[0][1].body;
  await act(async () => root.unmount()); root = createRoot(container);
  await render(); await choose(); mocks.request.mockResolvedValue(plan(parameters)); await click("Предпросмотр метрики 1");
  expect(mocks.request.mock.calls[1][1].body).toEqual(first);
});

it("does not display or apply a response for another PC or different intent", async () => {
  mocks.request.mockResolvedValue({...plan(parameters), device: "client-b"}); await render(); await choose(); await click("Предпросмотр метрики 1");
  expect(container.querySelector('[aria-label="План сетевой метрики"]')).toBeNull();
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("выбранному ПК");
  mocks.request.mockResolvedValue(plan({...parameters, lan_server_ipv4: "192.168.1.11"})); await click("Предпросмотр метрики 1");
  expect(container.querySelector('[aria-label="План сетевой метрики"]')).toBeNull();
  expect(onJob).not.toHaveBeenCalled();
});

it("bridges an old module separately and never mutates the metric through bridge", async () => {
  await render(state({module_source_sha256: "f".repeat(64), capabilities: ["module.update"]}));
  expect(container.textContent).toContain("Сначала обновите модуль");
  await click("Выбрать обновление модуля"); expect(bridge).toHaveBeenCalledOnce();
  expect(mocks.request).not.toHaveBeenCalled(); expect(button("Предпросмотр метрики 1").disabled).toBe(true);
});

it("permits undo only for an owned beforeimage and binds its exact change ID", async () => {
  const owned: MetricInterface = {...selected, change_id: change, original: {active: selected.active, persistent: selected.persistent}};
  const params = {...parameters, change_id: change};
  mocks.request.mockResolvedValue({...plan(params, true), network_metric_snapshot: owned});
  await render(state({network_metric: {version: 1, interfaces: [owned]}})); await choose();
  expect(button("Предпросмотр возврата метрики").disabled).toBe(false);
  await click("Предпросмотр возврата метрики");
  expect(mocks.request.mock.calls[0][1].body).toEqual(expect.objectContaining({operations: ["network.metric.restore"], network_metric: params}));
  expect(container.querySelector('[aria-label="План сетевой метрики"]')?.textContent).toContain("Вернуть:");
});

it("restores the server's planned job after reload and blocks a second job", async () => {
  const saved = {...plan(parameters), request_id: "1".repeat(32), download_kind: null, created: now, lease_until: null,
    attempt: 0, receipts: [], error: null} as MaintenanceJob;
  await render(state(), saved);
  expect(button("Предпросмотр метрики 1").disabled).toBe(true);
  expect(button("Применить сетевой план").disabled).toBe(false);
  expect(mocks.request).not.toHaveBeenCalled();
  await render(state(), {...saved, state: "unconfirmed"});
  expect(container.querySelector('[aria-label="План сетевой метрики"]')).toBeNull();
  expect(button("Предпросмотр метрики 1").disabled).toBe(true);
});

it("rejects an apply acknowledgement for a different job", async () => {
  mocks.request.mockResolvedValue(plan(parameters)); await render(); await choose(); await click("Предпросмотр метрики 1");
  mocks.request.mockResolvedValue({...plan(parameters), id: "maintenance-other", request_id: "1".repeat(32), state: "queued"});
  await click("Применить сетевой план");
  expect(onJob).not.toHaveBeenCalled(); expect(container.querySelector('[role="alert"]')?.textContent).toContain("исходному плану");
});

it("keeps both metric operations out of every generic repair selection", async () => {
  const legacy = ["registration.refresh", "ssh.repair", "vpn.repair", "rustdesk.repair", "endpoint.repair", "branding.repair", "module.update"] as const;
  const value = state({capabilities: [...legacy, "network.metric.set", "network.metric.restore"]});
  const device = {id: "client-a", vpn_removal: null, registration_state: "registered" as const, registration_active: true,
    can_reregister: false, reregister_mode: null, eligibility_reason: "active", package_sync_required: false, maintenance: value};
  await act(async () => root.render(<HelpnetMaintenance device={device} refreshList={refresh} expanded/>));
  const choices = container.querySelectorAll<HTMLInputElement>('.helpnet-maintenance-selection input[type="checkbox"]');
  expect(choices.length).toBe(7);
  expect(container.querySelector('[aria-label="Метрика физического LAN IPv4"]')).not.toBeNull();
  for (const choice of choices) await act(async () => choice.click());
  mocks.request.mockImplementation(async (_url, options) => ({...plan(parameters), operations: options.body.operations}));
  await click("Предпросмотр ремонта");
  expect(mocks.request.mock.calls[0][1].body.operations).toEqual([...legacy]);
  expect(mocks.request.mock.calls[0][1].body).not.toHaveProperty("network_metric");
});

it("shows actual persistent default without inventing a mode or numeric metric", async () => {
  const defaultRow: MetricInterface = {...selected, active: {automatic: "Enabled", metric: 15}, persistent: {automatic: null, metric: null}};
  mocks.request.mockResolvedValue({...plan(parameters), network_metric_snapshot: defaultRow});
  await render(state({network_metric: {version: 1, interfaces: [defaultRow]}})); await choose();
  expect(container.textContent).toContain("По умолчанию — явные значения не сохранены");
  expect(container.textContent).toContain("Автоматически (сейчас 15)");
  expect(container.textContent).not.toContain("Вручную: null");
  await click("Предпросмотр метрики 1");
  expect(container.querySelector('[aria-label="План сетевой метрики"]')?.textContent).toContain("сохранённое — По умолчанию");
});

it("does not present persistent auto's stored number as the live metric", async () => {
  const autoRow: MetricInterface = {...selected, active: {automatic: "Enabled", metric: 15}, persistent: {automatic: "Enabled", metric: 1}};
  await render(state({network_metric: {version: 1, interfaces: [autoRow]}})); await choose();
  expect(container.textContent).toContain("Автоматически (сейчас 15)");
  expect(container.textContent).not.toContain("(сейчас 1)");
  expect(Array.from(container.querySelectorAll("dd")).map(item => item.textContent)).toEqual(["Автоматически (сейчас 15)", "Автоматически"]);
});

it("explains undo of a saved default as restoring automatic mode", async () => {
  const owned: MetricInterface = {...selected, change_id: change, original: {
    active: {automatic: "Enabled", metric: 15}, persistent: {automatic: null, metric: null}}};
  const params = {...parameters, change_id: change};
  mocks.request.mockResolvedValue({...plan(params, true), network_metric_snapshot: owned});
  await render(state({network_metric: {version: 1, interfaces: [owned]}})); await choose();
  await click("Предпросмотр возврата метрики");
  const text = container.querySelector('[aria-label="План сетевой метрики"]')?.textContent;
  expect(text).toContain("По умолчанию — явные значения не сохранены");
  expect(text).toContain("Возвращается режим метрики");
  expect(text).not.toContain("Вручную: null");
});

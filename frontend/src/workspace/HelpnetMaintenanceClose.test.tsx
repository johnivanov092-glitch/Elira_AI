// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { HelpnetMaintenance, type MaintenanceJob, type MaintenanceState } from "./HelpnetMaintenance";

const mocks = vi.hoisted(() => ({ request: vi.fn() }));
vi.mock("../api/helpnet", () => ({ helpnetRequest: mocks.request }));
vi.mock("./HelpnetBootstrap", () => ({ HelpnetBootstrap: () => null }));
vi.mock("./HelpnetNetworkMetric", () => ({ HelpnetNetworkMetric: () => null }));
const now = 1_800_000_000;
const job = (changes: Partial<MaintenanceJob> = {}): MaintenanceJob => ({ id: "maintenance-a", device: "client-a", request_id: "1".repeat(32),
  state: "unconfirmed", plan_sha: "d".repeat(64), operations: ["registration.refresh", "module.update"], download_kind: "initial_patch",
  created: now - 7200, expires: now - 3600, lease_until: null, attempt: 0, receipts: [], error: "receipt_unconfirmed", ...changes });
const device = (value: MaintenanceJob | null) => {
  const maintenance: MaintenanceState = { protocol: 1, source_ready: true, credential_ready: false, state: "needs_initial_patch",
    last_seen: null, inventory_revision: 0, capabilities: [], components: [], job: value };
  return { id: "client-a", vpn_removal: null, registration_state: "registered" as const, registration_active: true,
    can_reregister: false, reregister_mode: null, eligibility_reason: "active", package_sync_required: false, maintenance };
};
let container: HTMLDivElement, root: Root;
const refresh = vi.fn();
beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true); vi.useFakeTimers(); vi.setSystemTime(now * 1000);
  mocks.request.mockReset(); refresh.mockReset();
  container = document.createElement("div"); document.body.append(container); root = createRoot(container);
});
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.useRealTimers(); vi.unstubAllGlobals(); });
const render = (value: MaintenanceJob | null) => act(async () => root.render(<HelpnetMaintenance device={device(value)} refreshList={refresh} expanded/>));
const button = (text: string) => Array.from(container.querySelectorAll("button")).find(item => item.textContent === text);
const click = (text: string) => act(async () => button(text)!.click());
const dialog = () => container.querySelector('[aria-label="Подтверждение закрытия задания"]');

it("closes an unconfirmed job only after a separate confirmation", async () => {
  await render(job());
  expect(container.textContent).toContain("Срок задания истёк, квитанция установщика не получена.");
  expect(button("Скачать начальный патч (UAC)")!.disabled).toBe(true);
  expect(dialog()).toBeNull();
  await click("Закрыть задание без результата");
  expect(dialog()?.textContent).toContain("установщик на этом ПК не запущен");
  expect(mocks.request).not.toHaveBeenCalled();
  await click("Не закрывать");
  expect(dialog()).toBeNull(); expect(mocks.request).not.toHaveBeenCalled();

  await click("Закрыть задание без результата");
  mocks.request.mockResolvedValue(job({ state: "failed", error: "operator_closed" }));
  await click("Подтвердить закрытие");
  expect(mocks.request).toHaveBeenCalledTimes(1);
  const [url, options] = mocks.request.mock.calls[0];
  expect(url).toBe("/api/helpnet/devices/client-a/maintenance/job/close");
  expect(options).toEqual({ method: "POST", body: { job_id: "maintenance-a" } });
  expect(container.textContent).toContain("Задание закрыто оператором");
  expect(container.textContent).toContain("Пакет и код этого задания больше не действуют.");
  expect(dialog()).toBeNull(); expect(button("Закрыть задание без результата")).toBeUndefined();
  expect(button("Скачать начальный патч (UAC)")!.disabled).toBe(false);
  expect(refresh).toHaveBeenCalled();
});

it("closes a cancelled job that the PC never took", async () => {
  await render(job({ state: "cancel_requested", error: null, expires: now + 3600, attempt: 0 }));
  expect(container.textContent).toContain("ПК это задание так и не взял");
  await click("Закрыть задание без результата");
  mocks.request.mockResolvedValue(job({ state: "failed", error: "operator_closed" }));
  await click("Подтвердить закрытие");
  expect(mocks.request.mock.calls[0][0]).toBe("/api/helpnet/devices/client-a/maintenance/job/close");
  expect(container.textContent).toContain("Задание закрыто оператором");
});

it("offers the close to no other job state", async () => {
  for (const state of ["planned", "queued", "running", "cancel_requested", "awaiting_receipt", "finalizing", "failed", "verified"] as const) {
    await render(job({ id: "maintenance-" + state, state, error: null, expires: now + 3600, attempt: 1 }));
    expect(button("Закрыть задание без результата")).toBeUndefined();
  }
  expect(mocks.request).not.toHaveBeenCalled();
});

it("keeps the job and shows the refusal when the server rejects the close", async () => {
  await render(job());
  await click("Закрыть задание без результата");
  mocks.request.mockRejectedValue(new Error("Задание ПК изменилось; закрывать нечего."));
  await click("Подтвердить закрытие");
  expect(container.querySelector('.helpnet-maintenance-body > [role="alert"]')?.textContent).toBe("Задание ПК изменилось; закрывать нечего.");
  expect(container.textContent).toContain("Результат не подтверждён");
  expect(refresh).toHaveBeenCalled();
});

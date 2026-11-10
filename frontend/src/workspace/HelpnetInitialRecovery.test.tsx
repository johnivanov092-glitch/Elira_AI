// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
const api = vi.hoisted(() => ({ request: vi.fn() }));
vi.mock("../api/helpnet", () => ({ helpnetRequest: api.request }));
import { HelpnetInitialRecovery } from "./HelpnetInitialRecovery";
import type { MaintenanceJob } from "./HelpnetMaintenance";

const device = "client-" + "a".repeat(24);
const job: MaintenanceJob = { id: "maintenance-" + "b".repeat(32), device, request_id: "c".repeat(32), state: "cancel_requested",
  plan_sha: "d".repeat(64), operations: ["registration.refresh", "module.update"], download_kind: "initial_patch",
  created: 100, expires: 200, lease_until: null, attempt: 0, receipts: [], error: null };
const report = { protocol: 3, origin: "operator_attestation", reason: "metadata_update_failed", hostname: "JAN-PC",
  job_id: job.id, request_id: job.request_id, observed_at: 150, native_exit_code: 1 };
let container: HTMLDivElement, root: Root;
const changed = vi.fn();
const render = async (id = device) => act(async () => { root.render(<HelpnetInitialRecovery device={id} hostname="JAN-PC" job={{ ...job, device: id }} onChanged={changed}/>); });
const upload = async (value: unknown, size = 100) => act(async () => {
  const input = container.querySelector<HTMLInputElement>('input[type="file"]')!;
  Object.defineProperty(input, "files", { configurable: true, value: [{ size, text: async () => JSON.stringify(value) }] });
  input.dispatchEvent(new Event("change", { bubbles: true }));
});
beforeEach(() => { vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true); container = document.createElement("div"); document.body.append(container); root = createRoot(container);
  api.request.mockReset().mockResolvedValue({ state: "failed", origin: "operator_attestation" }); changed.mockReset(); });
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); });

it("uploads only a selected matching report and requires explicit operator confirmation", async () => {
  await render(); await upload(report);
  const button = container.querySelector("button")!;
  expect(button.disabled).toBe(true); expect(api.request).not.toHaveBeenCalled();
  await act(async () => container.querySelector<HTMLInputElement>('input[type="checkbox"]')!.click());
  expect(button.disabled).toBe(false); await act(async () => button.click());
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/devices/${device}/maintenance/partial-initial-failure-resolution`, expect.objectContaining({ method: "POST", body: report }));
  expect(changed).toHaveBeenCalledTimes(1);
  expect(container.textContent).toContain("Неудачная попытка сохранена");
});

it("rejects other PCs, jobs and oversized reports before any mutation", async () => {
  await render();
  for (const candidate of [{ ...report, hostname: "OTHER" }, { ...report, job_id: "other" }, { ...report, native_exit_code: 0 }]) {
    await upload(candidate); expect(container.querySelector("button")!.disabled).toBe(true);
  }
  await upload(report, 65_537); expect(container.textContent).toContain("слишком большой");
  expect(api.request).not.toHaveBeenCalled();
});

it("always shows the disabled completion action with its missing-report reason", async () => {
  await render();
  expect(container.querySelector("button")!.textContent).toBe("Завершить неудачную попытку");
  expect(container.querySelector("button")!.disabled).toBe(true);
  expect(container.textContent).toContain("Сначала загрузите отчёт об отказе");
  expect(api.request).not.toHaveBeenCalled();
});

it("shows diagnostic stage and code without enabling attestation or making a request", async () => {
  await render();
  await upload({ protocol: 1, kind: "helpnet-recovery-diagnostic", hostname: "JAN-PC", device, stage: "prepared_journal", code: "file_missing",
    operator_attestation: false, installer_executed: false, network_requests: 0 });
  expect(container.textContent).toContain("этап prepared_journal, код file_missing");
  expect(container.textContent).toContain("Диагностический отчёт не разрешает новую установку");
  expect(container.querySelector("button")!.disabled).toBe(true);
  expect(container.querySelector('input[type="checkbox"]')).toBeNull();
  expect(api.request).not.toHaveBeenCalled();
});

it("discards an uploaded report when selecting another computer", async () => {
  await render(); await upload(report); expect(container.querySelector('input[type="checkbox"]')).not.toBeNull();
  await render("client-" + "f".repeat(24)); expect(container.querySelector('input[type="checkbox"]')).toBeNull();
  expect(api.request).not.toHaveBeenCalled();
});

it("requires confirmation and sends retry-preflight attestation only to its protocol4 route", async () => {
  const preflight = { ...report, protocol: 4, reason: "metadata_recovery_preflight_failed", phase: "prepared", previous_initial_request_id: "d".repeat(32) };
  api.request.mockResolvedValue({ protocol: 4, device, job_id: job.id, state: "failed", origin: "operator_attestation" });
  await render(); await upload(preflight);
  const button = container.querySelector("button")!;
  expect(button.disabled).toBe(true);
  expect(container.textContent).toContain("Прежний журнал и ключ сохраняются");
  await act(async () => container.querySelector<HTMLInputElement>('input[type="checkbox"]')!.click());
  await act(async () => button.click());
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/devices/${device}/maintenance/partial-initial-preflight-failure-resolution`,
    expect.objectContaining({ method: "POST", body: preflight }));
  expect(changed).toHaveBeenCalledTimes(1);
});

it("rejects protocol4 reports without a distinct valid previous request", async () => {
  await render();
  const preflight = { ...report, protocol: 4, reason: "metadata_recovery_preflight_failed", phase: "prepared" };
  for (const value of [preflight, { ...preflight, previous_initial_request_id: "bad" },
    { ...preflight, previous_initial_request_id: job.request_id }, { ...preflight, previous_initial_request_id: "d".repeat(32), phase: "verified" }]) {
    await upload(value);
    expect(container.querySelector("button")!.disabled).toBe(true);
    expect(container.querySelector('input[type="checkbox"]')).toBeNull();
  }
  expect(api.request).not.toHaveBeenCalled();
});

it("does not accept a protocol4 acknowledgement for another job", async () => {
  api.request.mockResolvedValue({ protocol: 4, device, job_id: "other", state: "failed", origin: "operator_attestation" });
  await render(); await upload({ ...report, protocol: 4, reason: "metadata_recovery_preflight_failed", phase: "prepared", previous_initial_request_id: "d".repeat(32) });
  await act(async () => container.querySelector<HTMLInputElement>('input[type="checkbox"]')!.click());
  await act(async () => container.querySelector("button")!.click());
  expect(changed).not.toHaveBeenCalled();
  expect(container.textContent).toContain("другому отчёту или заданию");
});

// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { MaintenanceJobStatus, type MaintenanceJob } from "./HelpnetMaintenance";

const now = 1_800_000_000;
let root: Root;
let container: HTMLDivElement;
const job = (overrides: Partial<MaintenanceJob> = {}): MaintenanceJob => ({
  id: "maintenance-a", device: "client-a", request_id: "request-a", state: "running", plan_sha: "a".repeat(64),
  operations: ["ssh.repair", "module.update"], download_kind: null, created: now - 30, expires: now + 3600,
  lease_until: now + 1000, attempt: 1, receipts: [], error: null, ...overrides,
});
const progress: NonNullable<MaintenanceJob["progress"]> = {
  version: 1, phase: "operation", ordinal: 2, operation: "module.update", total: 2,
  first_received_at: now - 25, phase_received_at: now - 20, last_received_at: now - 5,
  receipts: [{ operation: "ssh.repair", status: "verified", code: "verified", evidence: {} }],
};
beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.useFakeTimers(); vi.setSystemTime(now * 1000);
  container = document.createElement("div"); document.body.append(container); root = createRoot(container);
});
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.useRealTimers(); vi.unstubAllGlobals(); });
const render = async (value: MaintenanceJob) => act(async () => root.render(<MaintenanceJobStatus job={value}/>));

it("keeps a legacy running job honest when no step was reported", async () => {
  await render(job());
  expect(container.textContent).toContain("Модуль ещё не передал текущий шаг");
  expect(container.textContent).not.toContain("Модуль сообщил: шаг");
  expect(container.querySelector(".animate-spin")).toBeNull();
});

it("shows the reported operation, server contact and clearly labelled intermediate results", async () => {
  await render(job({ progress }));
  expect(container.textContent).toContain("Модуль сообщил: шаг 2 из 2 — Модуль обслуживания");
  expect(container.textContent).toContain("С момента сообщения о текущем шаге: 20 с");
  expect(container.textContent).toContain("Последний отклик модуля:");
  expect(container.querySelector('[aria-label="Промежуточные результаты модуля"]')?.textContent).toContain("модуль сообщил");
  expect(container.textContent).not.toMatch(/\d+%/);
  expect(container.querySelector(".animate-spin")).not.toBeNull();
});

it("shows package preparation without inventing an operation step", async () => {
  await render(job({ progress: { ...progress, phase: "package", ordinal: 0, operation: null, receipts: [] } }));
  expect(container.textContent).toContain("подготовка и проверка пакета");
  expect(container.textContent).not.toContain("шаг 0");
});

it("stops implying fresh activity when reports are stale or the lease expires", async () => {
  await render(job({ progress }));
  await act(async () => { await vi.advanceTimersByTimeAsync(86_000); });
  expect(container.textContent).toContain("Нет новых сообщений модуля более 90 с");
  expect(container.querySelector(".animate-spin")).toBeNull();
  await render(job({ progress, lease_until: now + 80 }));
  expect(container.textContent).toContain("Срок связи задания истёк");
  expect(container.querySelector(".animate-spin")).toBeNull();
});

it("lets terminal state and final receipts replace old progress", async () => {
  await render(job({ progress }));
  await render(job({ state: "failed", progress,
    receipts: [{ operation: "ssh.repair", status: "failed", code: "postcondition_failed", evidence: { native_exit_code: 3 } }] }));
  expect(container.textContent).toContain("Выполнение завершилось ошибкой");
  expect(container.textContent).toContain("код установщика 3");
  expect(container.querySelector('[aria-label="Промежуточные результаты модуля"]')).toBeNull();
  expect(container.querySelector('[aria-label="Ход по сообщениям модуля"]')).toBeNull();
  expect(container.querySelector('[aria-label="Итоговые результаты задания"]')).not.toBeNull();
});

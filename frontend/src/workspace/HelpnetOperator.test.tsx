// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const api = vi.hoisted(() => ({ request: vi.fn(), transport: { baseUrl: "http://127.0.0.1:8742" } }));
vi.mock("../api/helpnet", () => ({ helpnetRequest: api.request, HELPNET_TRANSPORT: api.transport }));
vi.mock("./HelpnetInitialRecovery", () => ({ HelpnetInitialRecovery: () => null }));
import { HelpnetPackageControls } from "./HelpnetPackageControls";
import { HelpnetDeviceAccess } from "./HelpnetDeviceAccess";
import type { HelpnetDevice } from "./HelpnetWorkspace";
import { ApiError } from "../api/client";

const device: HelpnetDevice = { id: "client-" + "a".repeat(24), label: "Lab", hostname: "LAB-A", display_name: "Lab",
  folder_id: null, company: "", revoked: null, vpn_removal: null, unread: 0, hostname_revision: 0, hostname_ack_revision: 0,
  previous_hostname: null, hostname_changed_at: null, last_receipt_at: null, rename_pending: false,
  registration_state: "registered", registration_active: true, can_reregister: false, reregister_mode: null,
  eligibility_reason: "active", package_sync_required: false, maintenance: { protocol: 1, source_ready: true,
    credential_ready: true, state: "ready", last_seen: null, inventory_revision: 1, capabilities: [], components: [], job: null } };
let root: Root, container: HTMLDivElement;
const changed = vi.fn();
const button = (text: string) => [...container.querySelectorAll("button")].find(node => node.textContent === text)!;
const click = async (node: Element) => act(async () => { node.dispatchEvent(new MouseEvent("click", { bubbles: true })); });
beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true); vi.useFakeTimers(); localStorage.clear();
  container = document.createElement("div"); document.body.append(container); root = createRoot(container);
  api.request.mockReset().mockResolvedValue({ ok: true, vpn_revoked: true }); changed.mockReset().mockResolvedValue(undefined);
});
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.useRealTimers(); vi.unstubAllGlobals(); });

it("requires target-specific confirmation and revokes only registration", async () => {
  await act(async () => root.render(<HelpnetDeviceAccess device={device} onChanged={changed}/>));
  expect(api.request).not.toHaveBeenCalled();
  await click(button("Отозвать регистрацию"));
  expect(container.querySelector('[role="alertdialog"]')?.textContent).toContain("LAB-A");
  expect(api.request).not.toHaveBeenCalled();
  await click(button("Подтвердить отзыв"));
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/devices/${device.id}`, expect.objectContaining({ method: "DELETE" }));
  expect(changed).toHaveBeenCalledTimes(1);
});

it("full revocation uses the VPN coordinator and reports local cleanup separately", async () => {
  await act(async () => root.render(<HelpnetDeviceAccess device={device} onChanged={changed}/>));
  await click(button("Отозвать регистрацию и ключ VPN")); await click(button("Подтвердить отзыв"));
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/devices/${device.id}/helpnet`, expect.objectContaining({ method: "DELETE" }));
  expect(container.textContent).toContain("Локальное удаление проверяется отдельно");
});

it("persists the full-package request before sending and polls only that request", async () => {
  api.request.mockImplementation(async (path: string, options?: { body?: { request_id: string } }) => ({
    request_id: options?.body?.request_id ?? path.split("/").at(-1), status: "running", message: "Сборка" }));
  await act(async () => root.render(<HelpnetPackageControls device={device} onChanged={changed}/>));
  await click(button("Выпустить полный пакет"));
  const saved = JSON.parse(localStorage.getItem(`helpnet.package-job:${device.id}`)!);
  expect(api.request).toHaveBeenNthCalledWith(1, `/api/helpnet/devices/${device.id}/package`, expect.objectContaining({
    method: "POST", body: { request_id: saved.request_id, target_family: "workstation", new_generation: false } }));
  await act(async () => vi.advanceTimersByTime(9000));
  expect(api.request.mock.calls.filter(([, options]) => options?.method === "POST")).toHaveLength(1);
  expect(api.request.mock.calls.slice(1).every(([path]) => path === `/api/helpnet/factory/packages/${saved.request_id}`)).toBe(true);
});

it("reload resumes status without replaying an unknown package build", async () => {
  const request = { request_id: "b".repeat(32), target_family: "server", new_generation: false };
  localStorage.setItem(`helpnet.package-job:${device.id}`, JSON.stringify(request));
  api.request.mockResolvedValue({ request_id: request.request_id, status: "unconfirmed", message: "Нужна проверка" });
  await act(async () => root.render(<HelpnetPackageControls device={device} onChanged={changed}/>));
  expect(api.request).toHaveBeenCalledTimes(1);
  expect((button("Выпустить полный пакет") as HTMLButtonElement).disabled).toBe(true);
  await act(async () => vi.advanceTimersByTime(600_000));
  expect(api.request).toHaveBeenCalledTimes(1);
});

it("reconciles a stopped factory without issuing a second package request", async () => {
  const intent = { request_id: "d".repeat(32), target_family: "workstation", new_generation: false };
  localStorage.setItem(`helpnet.package-job:${device.id}`, JSON.stringify(intent));
  api.request.mockImplementation(async (path: string) => ({ request_id: intent.request_id,
    status: path.endsWith("/recover") ? "failed" : "unconfirmed", message: "Проверка" }));
  await act(async () => root.render(<HelpnetPackageControls device={device} onChanged={changed}/>));
  await click(button("Проверить прерванную выдачу"));
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/factory/packages/${intent.request_id}/recover`, expect.objectContaining({ method: "POST" }));
  expect(api.request.mock.calls.some(([path]) => path === `/api/helpnet/devices/${device.id}/package`)).toBe(false);
});

it("lets the operator correct a rejected intent only after the server confirms it is absent", async () => {
  api.request.mockImplementation(async (_path: string, options?: { method?: string }) => {
    throw new ApiError(options?.method === "POST" ? "Для прежнего ПК используйте начальный патч" : "Запрос отсутствует",
      options?.method === "POST" ? 409 : 404);
  });
  await act(async () => root.render(<HelpnetPackageControls device={device} onChanged={changed}/>));
  await click(button("Выпустить полный пакет"));
  await click(button("Изменить параметры непринятого запроса"));
  expect(localStorage.getItem(`helpnet.package-job:${device.id}`)).toBeNull();
  expect((container.querySelector("select") as HTMLSelectElement).disabled).toBe(false);
  expect(api.request.mock.calls.filter(([, options]) => options?.method === "POST")).toHaveLength(1);
});

it("rejects another device result and downloads through the Helpnet transport", async () => {
  const request = { request_id: "c".repeat(32), target_family: "workstation", new_generation: false };
  localStorage.setItem(`helpnet.package-job:${device.id}`, JSON.stringify(request));
  api.request.mockResolvedValue({ request_id: request.request_id, status: "complete", message: "Готово", device: "client-" + "b".repeat(24), download_url: "/bad" });
  await act(async () => root.render(<HelpnetPackageControls device={device} onChanged={changed}/>));
  expect(container.querySelector("a")).toBeNull();
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("другому компьютеру");
  api.request.mockResolvedValue({ request_id: request.request_id, status: "complete", message: "Готово", device: device.id,
    download_url: `/api/helpnet/factory/packages/${request.request_id}/download` });
  await click(button("Проверить результат сборки"));
  expect(container.querySelector("a")?.href).toBe(`http://127.0.0.1:8742/api/helpnet/factory/packages/${request.request_id}/download`);
});

it("does not carry an access confirmation or package intent across a device change", async () => {
  await act(async () => root.render(<HelpnetDeviceAccess device={device} onChanged={changed}/>));
  await click(button("Отозвать регистрацию"));
  const beta = { ...device, id: "client-" + "b".repeat(24), hostname: "LAB-B" };
  await act(async () => root.render(<HelpnetDeviceAccess device={beta} onChanged={changed}/>));
  expect(container.querySelector('[role="alertdialog"]')).toBeNull();
  expect(api.request).not.toHaveBeenCalled();
});

it("requires an acknowledged revocation before showing success", async () => {
  api.request.mockResolvedValue({});
  await act(async () => root.render(<HelpnetDeviceAccess device={device} onChanged={changed}/>));
  await click(button("Отозвать регистрацию и ключ VPN")); await click(button("Подтвердить отзыв"));
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("не подтвердил отзыв");
  expect(container.textContent).not.toContain("Регистрация и ключ VPN отозваны на сервере");
});

it("resends only the saved request after a lost acknowledgement and status404", async () => {
  const intent = { request_id: "d".repeat(32), target_family: "server", new_generation: false };
  localStorage.setItem(`helpnet.package-job:${device.id}`, JSON.stringify(intent));
  api.request.mockImplementation(async (_path, options) => {
    if (!options?.method) throw new ApiError("not found", 404);
    return { request_id: intent.request_id, status: "running", message: "Сборка", device: device.id };
  });
  await act(async () => root.render(<HelpnetPackageControls device={device} onChanged={changed}/>));
  expect((container.querySelector('select') as HTMLSelectElement).value).toBe("server");
  expect((container.querySelector('select') as HTMLSelectElement).disabled).toBe(true);
  await click(button("Повторить отправку сохранённого запроса"));
  expect(api.request.mock.calls.find(([, options]) => options?.method === "POST")).toEqual([
    `/api/helpnet/devices/${device.id}/package`, expect.objectContaining({ body: intent }),
  ]);
});

it("rejects another device in the POST acknowledgement before exposing a download", async () => {
  api.request.mockImplementation(async (_path, options) => ({ request_id: options?.body?.request_id,
    status: "complete", message: "Готово", device: "client-" + "b".repeat(24), download_url: "/bad" }));
  await act(async () => root.render(<HelpnetPackageControls device={device} onChanged={changed}/>));
  await click(button("Выпустить полный пакет"));
  expect(container.querySelector("a")).toBeNull();
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("другому компьютеру");
});

it("unlocks a saved completed intent after confirmed retire only for an explicit new generation", async () => {
  const intent = { request_id: "e".repeat(32), target_family: "workstation", new_generation: false };
  localStorage.setItem(`helpnet.package-job:${device.id}`, JSON.stringify(intent));
  api.request.mockResolvedValue({ request_id: intent.request_id, status: "complete", message: "Готово", device: device.id,
    download_url: `/api/helpnet/factory/packages/${intent.request_id}/download` });
  await act(async () => root.render(<HelpnetPackageControls device={device} onChanged={changed}/>));
  expect(container.querySelector("a")).not.toBeNull();
  const retired = { ...device, revoked: 1, vpn_removal: "confirmed", registration_active: false, registration_state: "revoked" as const };
  api.request.mockResolvedValue({ request_id: intent.request_id, status: "unconfirmed", retired_complete: true,
    message: "Прежний ПК полностью отозван", device: device.id });
  await act(async () => root.render(<HelpnetPackageControls device={retired} onChanged={changed}/>));
  await click(button("Проверить результат сборки"));
  expect(container.querySelector("a")).toBeNull();
  expect(button("Проверить прерванную выдачу")).toBeUndefined();
  const checkbox = container.querySelector<HTMLInputElement>('input[type="checkbox"]')!;
  expect(checkbox.disabled).toBe(false);
  expect((button("Выпустить полный пакет") as HTMLButtonElement).disabled).toBe(true);
  await click(checkbox);
  expect((button("Выпустить полный пакет") as HTMLButtonElement).disabled).toBe(false);
  api.request.mockImplementation(async (_path, options) => ({ request_id: options?.body?.request_id ?? intent.request_id,
    status: "running", message: "Новая выдача", device: device.id }));
  await click(button("Выпустить полный пакет"));
  const posts = api.request.mock.calls.filter(([, options]) => options?.method === "POST");
  expect(posts).toHaveLength(1);
  expect(posts[0]).toEqual([`/api/helpnet/devices/${device.id}/package`, expect.objectContaining({ body: {
    request_id: expect.not.stringMatching(intent.request_id), target_family: "workstation", new_generation: true } })]);
});

it("allows the same named retired completion in the global form without changing its name", async () => {
  const intent = { request_id: "e".repeat(32), name: "Lab", target_family: "workstation", new_generation: false };
  localStorage.setItem("helpnet.package-job:new", JSON.stringify(intent));
  api.request.mockResolvedValue({ request_id: intent.request_id, status: "unconfirmed", retired_complete: true, message: "Отозван",
    device: device.id, name: "Lab" });
  await act(async () => root.render(<HelpnetPackageControls onChanged={changed}/>));
  expect(container.querySelector<HTMLInputElement>('[aria-label="Название нового ПК"]')?.disabled).toBe(true);
  expect(container.querySelector<HTMLInputElement>('input[type="checkbox"]')?.disabled).toBe(false);
  expect((button("Выпустить полный пакет") as HTMLButtonElement).disabled).toBe(true);
});

it.each([
  { retired_complete: true, status: "unconfirmed", device: "client-" + "b".repeat(24) },
  { retired_complete: true, status: "unconfirmed", device: device.id, download_url: "/unexpected" },
  { retired_complete: true, status: "failed", device: device.id },
])("rejects a mismatched retired-completion acknowledgement %#", async (reply) => {
  const intent = { request_id: "e".repeat(32), target_family: "workstation", new_generation: false };
  localStorage.setItem(`helpnet.package-job:${device.id}`, JSON.stringify(intent));
  api.request.mockResolvedValue({ request_id: intent.request_id, message: "Отозван", ...reply });
  const retired = { ...device, vpn_removal: "confirmed", registration_active: false, registration_state: "revoked" as const };
  await act(async () => root.render(<HelpnetPackageControls device={retired} onChanged={changed}/>));
  expect(container.querySelector('[role="alert"]')).not.toBeNull();
  expect((button("Выпустить полный пакет") as HTMLButtonElement).disabled).toBe(true);
  expect(container.querySelector("a")).toBeNull();
  expect(api.request.mock.calls.some(([, options]) => options?.method === "POST")).toBe(false);
});

it("removes a previous download when the refreshed retired proof is invalid", async () => {
  const intent = { request_id: "e".repeat(32), target_family: "workstation", new_generation: false };
  localStorage.setItem(`helpnet.package-job:${device.id}`, JSON.stringify(intent));
  api.request.mockResolvedValue({ request_id: intent.request_id, status: "complete", message: "Готово", device: device.id,
    download_url: `/api/helpnet/factory/packages/${intent.request_id}/download` });
  await act(async () => root.render(<HelpnetPackageControls device={device} onChanged={changed}/>));
  expect(container.querySelector("a")).not.toBeNull();
  api.request.mockResolvedValue({ request_id: intent.request_id, status: "unconfirmed", retired_complete: true, message: "Неверный ответ",
    device: device.id, download_url: "/unexpected" });
  await click(button("Проверить результат сборки"));
  expect(container.querySelector("a")).toBeNull();
  expect((button("Выпустить полный пакет") as HTMLButtonElement).disabled).toBe(true);
});

it("clears only a proven retired global intent to add another PC without replay", async () => {
  const intent = { request_id: "e".repeat(32), name: "Lab", target_family: "server", new_generation: false };
  localStorage.setItem("helpnet.package-job:new", JSON.stringify(intent));
  api.request.mockResolvedValue({ request_id: intent.request_id, status: "unconfirmed", message: "Исход неизвестен", name: "Lab" });
  await act(async () => root.render(<HelpnetPackageControls onChanged={changed}/>));
  expect(button("Добавить другой ПК")).toBeUndefined();
  expect(container.querySelector<HTMLInputElement>('[aria-label="Название нового ПК"]')?.disabled).toBe(true);
  api.request.mockResolvedValue({ request_id: intent.request_id, status: "unconfirmed", retired_complete: true,
    message: "Отозван", name: "Lab", device: device.id });
  await click(button("Проверить результат сборки"));
  await click(button("Добавить другой ПК"));
  expect(localStorage.getItem("helpnet.package-job:new")).toBeNull();
  expect(api.request.mock.calls.some(([, options]) => options?.method === "POST")).toBe(false);
  const input = container.querySelector<HTMLInputElement>('[aria-label="Название нового ПК"]')!;
  expect(input.value).toBe(""); expect(input.disabled).toBe(false);
  expect(container.querySelector('select')?.value).toBe("workstation");
  expect(container.querySelector('input[type="checkbox"]')).toBeNull();
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "Other PC");
    input.dispatchEvent(new Event("input", {bubbles: true}));
  });
  let fresh = "";
  api.request.mockImplementation(async (_path, options) => {
    fresh = options?.body?.request_id ?? fresh;
    return {request_id: fresh, status: "running", message: "Сборка", name: "Other PC"};
  });
  await click(button("Выпустить полный пакет"));
  const posts = api.request.mock.calls.filter(([, options]) => options?.method === "POST");
  expect(posts).toHaveLength(1);
  expect(posts[0][1].body).toEqual({request_id: fresh, name: "Other PC", target_family: "workstation", new_generation: false});
  expect(fresh).not.toBe(intent.request_id);
});

async function typeName(value: string) {
  const input = container.querySelector<HTMLInputElement>('[aria-label="Название нового ПК"]')!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value);
    input.dispatchEvent(new Event("input", {bubbles: true}));
  });
}

it("offers a new generation by the name alone when that PC was fully revoked, without browser memory", async () => {
  const archive = [{ label: "Lab", vpn_removal: "confirmed" }, { label: "Lab", vpn_removal: "confirmed" }, { label: "Office", vpn_removal: null }];
  await act(async () => root.render(<HelpnetPackageControls existing={archive} onChanged={changed}/>));
  expect(container.querySelector('input[type="checkbox"]')).toBeNull();
  await typeName(" lab ");
  expect(container.textContent).toContain("уже был в Helpnet и полностью отключён");
  const box = container.querySelector<HTMLInputElement>('input[type="checkbox"]')!;
  expect(box.checked).toBe(true); expect(box.disabled).toBe(true);
  let sent = "";
  api.request.mockImplementation(async (_path, options) => {
    sent = options?.body?.request_id ?? sent;
    return {request_id: sent, status: "running", message: "Сборка", name: "lab"};
  });
  await click(button("Выпустить полный пакет"));
  const posts = api.request.mock.calls.filter(([, options]) => options?.method === "POST");
  expect(posts).toHaveLength(1);
  expect(posts[0][0]).toBe("/api/helpnet/factory/packages");
  expect(posts[0][1].body).toEqual({request_id: sent, name: "lab", target_family: "workstation", new_generation: true});
});

it("explains a name that belongs to a connected PC and keeps an ordinary new name plain", async () => {
  const known = [{ label: "Lab", vpn_removal: "confirmed" }, { label: "Lab", vpn_removal: null }];
  await act(async () => root.render(<HelpnetPackageControls existing={known} onChanged={changed}/>));
  await typeName("Lab");
  expect(container.textContent).toContain("ПК с таким названием уже есть в списке");
  expect(container.textContent).not.toContain("полностью отключён");
  expect(container.querySelector('input[type="checkbox"]')).toBeNull();
  await typeName("Reception");
  expect(container.textContent).not.toContain("уже есть в списке");
  let sent = "";
  api.request.mockImplementation(async (_path, options) => {
    sent = options?.body?.request_id ?? sent;
    return {request_id: sent, status: "running", message: "Сборка", name: "Reception"};
  });
  await click(button("Выпустить полный пакет"));
  expect(api.request.mock.calls.find(([, options]) => options?.method === "POST")![1].body.new_generation).toBe(false);
});

it("names the files the package really contains", async () => {
  await act(async () => root.render(<HelpnetDeviceAccess device={device} onChanged={changed}/>));
  expect(container.textContent).toContain("«Установить Helpnet.cmd»");
  expect(container.textContent).toContain("«Удалить подключение Helpnet»");
  expect(container.textContent).not.toContain("Install-Helpnet.cmd");
  expect(container.textContent).not.toContain("Remove-Helpnet.cmd");
  expect(container.textContent).not.toContain("ПК ещё не зарегистрирован");
  const waiting = { ...device, registration_active: false, registration_state: "issued" as const, hostname: null };
  await act(async () => root.render(<HelpnetDeviceAccess device={waiting} onChanged={changed}/>));
  expect(container.textContent).toContain("ПК ещё не зарегистрирован");
});

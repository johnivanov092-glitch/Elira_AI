// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { ComputerInventory, InventorySection } from "../api/helpnetInventory";
import type { MaintenanceState } from "./HelpnetMaintenance";

const api = vi.hoisted(() => ({ request: vi.fn() }));
vi.mock("../api/helpnet", () => ({ helpnetRequest: api.request }));
import { HelpnetInventory } from "./HelpnetInventory";

const now = 1_800_000_000;
const id = "client-" + "a".repeat(24);
const otherId = "client-" + "b".repeat(24);
const gib = 1024 ** 3;
const section = <T,>(rows: T[], extra: Partial<InventorySection<T>> = {}): InventorySection<T> => ({ status: "available", collected_at: now - 60, error_code: null, truncated: false, total_count: rows.length, rows, ...extra });
const computer = (): ComputerInventory => ({ version: 1, collected_at: now - 60, sections: {
  system: section([{ hostname: "INVENTORY-A", manufacturer: "Example manufacturer", model: "Model A", serial: "SYSTEM-SERIAL", domain: "WORKGROUP", domain_joined: false }]),
  os: section([{ caption: "Windows 11 Pro", edition: "Professional", version: "10.0.26100", build: "26100", ubr: 0, display_version: "24H2", architecture: "64-bit", installed_at: now - 86400, boot_at: now - 3600, uptime_seconds: 3600 }]),
  cpu: section([{ name: "Example CPU", manufacturer: "CPU vendor", socket: "Socket 0", cores: 8, threads: 16, max_clock_mhz: 4200, current_clock_mhz: 0 }]),
  memory: section([{ installed_bytes: 32 * gib, total_visible_bytes: 31.75 * gib, used_bytes: 31.75 * gib, available_bytes: 0 }]),
  memory_modules: section([{ slot: "DIMM-A1", manufacturer: "RAM vendor", part_number: "RAM-PART", serial: "RAM-SERIAL", type: "DDR5", speed_mhz: 5600, configured_speed_mhz: 5200, capacity_bytes: 32 * gib }]),
  baseboard: section([{ manufacturer: "Board vendor", product: "Board model", version: "1.0", serial: "BOARD-SERIAL" }]),
  bios: section([{ manufacturer: "BIOS vendor", version: "BIOS 2", serial: "BIOS-SERIAL", released_at: now - 86400 }]),
  gpu: section([{ name: "Example GPU", processor: "GPU processor", driver_version: "32.1", memory_bytes: null, status: "OK" }]),
  physical_disks: section([{ index: 0, model: "SSD A", serial: "DISK-A", media_type: "SSD", bus: "NVMe", size_bytes: 512 * gib, status: "OK" }, { index: 1, model: "HDD B", serial: "DISK-B", media_type: "HDD", bus: "SATA", size_bytes: 1024 * gib, status: "OK" }]),
  volumes: section(["C:\\", "D:\\", "E:\\"].map(mount => ({ name: mount, mount, label: null, filesystem: "NTFS", capacity_bytes: 100 * gib, used_bytes: 100 * gib, free_bytes: 0, status: "OK" }))),
  adapters: section([{ name: "Ethernet", description: "Adapter", mac: "00:11:22:33:44:55", addresses: ["192.0.2.12", "2001:db8::1"], link_speed_bps: 1_000_000_000, status: "Up" }]),
  software: section([{ name: "Example App", version: "1.2", publisher: "Example publisher", install_date: "2026-11-01", architecture: "x64" }]),
  updates: section([{ hotfix_id: "KB1234567", description: "Security update", installed_at: now - 3600 }]),
  antivirus: section([{ name: "Windows Defender", enabled: false, up_to_date: null, provider_state: 0 }]),
  firewall: section([{ profile: "Domain", enabled: false, default_inbound: "Block", default_outbound: "Allow" }]),
  bitlocker: section([{ mount: "C:", protection_status: "Off", volume_status: "FullyDecrypted", encryption_percentage: 0 }]),
} });
let state: MaintenanceState;
let container: HTMLDivElement;
let root: Root;
let manage: ReturnType<typeof vi.fn>;

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.spyOn(Date, "now").mockReturnValue(now * 1000);
  state = { protocol: 1, source_ready: true, credential_ready: true, state: "ready", last_seen: now, inventory_revision: 2, capabilities: [], components: [], job: null, computer: computer(), computer_received_at: now - 30 };
  api.request.mockReset().mockImplementation(async () => structuredClone(state));
  manage = vi.fn(); container = document.createElement("div"); document.body.append(container); root = createRoot(container);
});
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });
const mount = async (deviceId = id) => act(async () => root.render(<HelpnetInventory deviceId={deviceId} onMaintenance={manage}/>));
const click = async (element: Element) => act(async () => { element.dispatchEvent(new MouseEvent("click", { bubbles: true })); });
const detail = (title: string) => [...container.querySelectorAll(".helpnet-inventory-section")].find(node => node.querySelector("summary strong")?.textContent === title)!;
const fact = (within: Element, title: string) => [...within.querySelectorAll("dl>div")].find(node => node.querySelector("dt")?.textContent === title)?.querySelector("dd")?.textContent;
const input = async (value: string) => act(async () => { const node = container.querySelector<HTMLInputElement>('input[type="search"]')!;
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(node, value); node.dispatchEvent(new Event("input", { bubbles: true })); });

it("shows only measured fields, separate physical disk and volume counts, and coherent binary memory units", async () => {
  await mount();
  expect([...container.querySelectorAll(".helpnet-inventory-overview>div")].find(node => node.querySelector("dt")?.textContent === "Физические диски")?.querySelector("dd>span")?.textContent).toBe("2");
  expect(fact(container.querySelector(".helpnet-inventory-overview")!, "Материнская плата")).toContain("Board model");
  expect(fact(container.querySelector(".helpnet-inventory-overview")!, "Оперативная память")).toContain("Доступно Windows: 0 ГиБ");
  expect(fact(container.querySelector(".helpnet-inventory-overview")!, "Место на томах")).toContain("Занято: 300 ГиБСвободно: 0 ГиБ");
  expect(detail("Физические диски").querySelector("summary")?.textContent).toContain("2 объектов");
  expect(detail("Тома и свободное место").querySelector("summary")?.textContent).toContain("3 объектов");
  expect(fact(detail("Оперативная память"), "Установлено физически")).toBe("32 ГиБ");
  expect(fact(detail("Оперативная память"), "Видно Windows")).toContain("31");
  expect(fact(detail("Оперативная память"), "Доступно Windows")).toBe("0 ГиБ");
  expect(fact(detail("Тома и свободное место"), "Свободно")).toBe("0 ГиБ");
  expect(fact(detail("Процессоры"), "Частота при замере")).toBe("0 МГц");
  expect(fact(detail("Видеокарты"), "Видеопамять по данным Windows")).toBe("Нет данных");
  expect(fact(detail("Брандмауэр Windows"), "Включён")).toBe("Нет");
  expect(fact(detail("Антивирус"), "Базы актуальны по данным поставщика")).toBe("Нет данных");
  expect(detail("Windows и загрузка").textContent).toContain("26100.0");
  for (const value of ["DDR5", "BOARD-SERIAL", "BIOS 2", "192.0.2.12", "KB1234567", "Example App"]) expect(container.textContent).toContain(value);
  expect(api.request).toHaveBeenCalledOnce();
  expect(api.request.mock.calls[0][0]).toBe(`/api/helpnet/devices/${id}/maintenance`);
});

it("explains old modules without fabricating hardware or absent devices", async () => {
  delete state.computer; delete state.computer_received_at;
  await mount();
  expect(container.textContent).toContain("Прежняя версия модуля");
  expect(container.querySelector(".helpnet-inventory-overview")).toBeNull();
  expect(container.querySelectorAll(".helpnet-inventory-section")).toHaveLength(0);
  await click([...container.querySelectorAll("button")].find(node => node.textContent?.includes("Открыть компоненты"))!);
  expect(manage).toHaveBeenCalledOnce();
});

it("does not turn unknown or duplicated volume usage into a complete free-space total", async () => {
  const first = state.computer!.sections.volumes.rows[0];
  state.computer!.sections.volumes = section([first, { ...first }, { ...first, name: "D:\\", mount: "D:\\", free_bytes: null }], { status: "partial", total_count: 5, truncated: true });
  await mount();
  const overview = fact(container.querySelector(".helpnet-inventory-overview")!, "Место на томах")!;
  expect(overview).toContain("Занято: 100 ГиБСвободно: 0 ГиБ");
  expect(overview).toContain("1 томов с обоими значениями из 3 строк снимка · частичные данные (всего 5)");
});

it("distinguishes unavailable, partial, empty and stale measurements from a fresh module contact", async () => {
  state.computer!.collected_at = now - 172800;
  for (const value of Object.values(state.computer!.sections)) value.collected_at = now - 172800;
  state.computer!.sections.gpu = section([], { status: "unavailable", total_count: null, error_code: "provider_missing", collected_at: now - 172800 });
  state.computer!.sections.antivirus = section([]);
  state.computer!.sections.physical_disks = section(state.computer!.sections.physical_disks.rows.slice(0, 1), { status: "partial", truncated: true, total_count: 7, error_code: "size_limit" });
  await mount();
  expect(container.textContent).toContain("Инвентарь старше суток");
  expect(container.textContent).toContain("Последний контакт модуля:");
  expect(container.textContent).toContain(new Date(now * 1000).toLocaleString());
  expect(detail("Видеокарты").textContent).toContain("Отсутствие объекта не подтверждено");
  expect(detail("Видеокарты").querySelector("summary")?.textContent).not.toContain("0");
  expect(detail("Антивирус").textContent).toContain("Объектов не обнаружено при этом замере");
  expect(detail("Физические диски").textContent).toContain("вошли 1 из 7 объектов");
});

it("bounds searchable software DOM to 25 rows and resets paging after filtering", async () => {
  state.computer!.sections.software = section(Array.from({ length: 70 }, (_, i) => ({ name: `App ${i.toString().padStart(2, "0")}`, version: `${i}`, publisher: "Vendor", install_date: null, architecture: "x64" as const })), { status: "partial", truncated: true, total_count: 900 });
  await mount();
  const software = detail("Установленное ПО");
  expect(software.querySelectorAll("tbody tr")).toHaveLength(25);
  await click([...software.querySelectorAll("button")].find(node => node.textContent === "Далее")!);
  expect(software.textContent).toContain("Страница 2 из 3");
  await input("App 69");
  expect(software.querySelectorAll("tbody tr")).toHaveLength(1);
  expect(software.textContent).toContain("App 69");
  expect(software.querySelector("nav")).toBeNull();
  expect(api.request).toHaveBeenCalledOnce();
});

it("reads every ten minutes and retains the last measured snapshot on a read failure", async () => {
  vi.useFakeTimers(); await mount();
  await act(async () => { await vi.advanceTimersByTimeAsync(599_999); }); expect(api.request).toHaveBeenCalledOnce();
  api.request.mockRejectedValueOnce(new Error("fixture read failure"));
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(api.request).toHaveBeenCalledTimes(2);
  expect(container.textContent).toContain("fixture read failure");
  expect(container.textContent).toContain("INVENTORY-A");
  expect(container.textContent).toContain("Показан предыдущий ответ сервера");
  expect(api.request.mock.calls.every(([, options]) => !options.method)).toBe(true);
});

it("never shows a previous device snapshot while a new selected device is loading", async () => {
  await mount(); expect(container.textContent).toContain("INVENTORY-A");
  let resolve!: (value: MaintenanceState) => void;
  api.request.mockImplementationOnce(() => new Promise<MaintenanceState>(done => { resolve = done; }));
  await mount(otherId);
  expect(container.textContent).not.toContain("INVENTORY-A");
  const next = structuredClone(state); next.computer!.sections.system.rows[0].hostname = "INVENTORY-B";
  await act(async () => { resolve(next); });
  expect(container.textContent).toContain("INVENTORY-B"); expect(container.textContent).not.toContain("INVENTORY-A");
  expect(api.request.mock.calls.at(-1)?.[0]).toBe(`/api/helpnet/devices/${otherId}/maintenance`);
});

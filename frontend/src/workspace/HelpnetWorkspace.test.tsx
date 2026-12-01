// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const api = vi.hoisted(() => ({ request: vi.fn(), stream: vi.fn(), cancel: vi.fn(), resume: vi.fn(),
  transport: Object.freeze({ baseUrl: "http://127.0.0.1:8742" }) }));
vi.mock("../api/helpnet", () => ({ helpnetRequest: api.request,
  fetchHelpnetBootstrap: (device: string) => api.request(`/api/helpnet/devices/${device}/maintenance/bootstrap-code`),
  issueHelpnetBootstrap: vi.fn(), replaceHelpnetBootstrap: vi.fn(), revokeHelpnetBootstrap: vi.fn(), downloadHelpnetBootstrapInstaller: vi.fn(),
  fetchHelpnetHistory: (device: string) => api.request(`/api/helpnet/devices/${device}/transcript`),
  HELPNET_ORIGIN: "http://127.0.0.1:8742", HELPNET_TRANSPORT: api.transport }));
vi.mock("../api/codeAgent", () => ({ streamCodeAgent: api.stream, cancelCodeAgent: api.cancel, resumeCodeAgent: api.resume }));
vi.mock("./WorkflowRequestCard", () => ({ WorkflowRequestTray: () => null }));
vi.mock("./HelpnetDeviceAccess", () => ({ HelpnetDeviceAccess: () => <div data-testid="device-access"/> }));
vi.mock("./HelpnetPackageControls", () => ({ HelpnetPackageControls: () => <div data-testid="full-package-controls"/> }));
vi.mock("./HelpnetCodeUpdate", () => ({ HelpnetCodeUpdate: () => null }));

import { HelpnetWorkspace, type CatalogSyncState } from "./HelpnetWorkspace";
import { ApiError } from "../api/client";
import type { CodeAgentStreamEvent } from "../api/codeAgent";
import type { HelpnetHistoryProjection } from "../api/helpnet";
import type { MaintenanceDeviceFields, MaintenanceJob } from "./HelpnetMaintenance";

let pcA = "client-" + "a".repeat(24);
let pcB = "client-" + "b".repeat(24);
let fixtureSequence = 0;
const rootFolder = "folder-" + "a".repeat(32);
const childFolder = "folder-" + "b".repeat(32);
const literalFolder = "folder-" + "c".repeat(32);
const newFolder = "folder-" + "d".repeat(32);
const hostnameMetadata = {hostname_revision:0,hostname_ack_revision:0,previous_hostname:null as string | null,
  hostname_changed_at:null as number | null,last_receipt_at:1 as number | null,rename_pending:false};
const maintenanceMetadata: MaintenanceDeviceFields = {registration_state:"registered",registration_active:true,can_reregister:false,reregister_mode:null,
  eligibility_reason:"active",package_sync_required:false,maintenance:{protocol:1,source_ready:true,credential_ready:true,state:"ready",last_seen:1,
    inventory_revision:2,capabilities:["registration.refresh","ssh.repair","vpn.repair","rustdesk.repair","endpoint.repair","branding.repair","module.update"],components:[],job:null}};
const baseDevices = [
  { ...hostnameMetadata, ...maintenanceMetadata, id: pcA, hostname: "LAB-A" as string | null, display_name: "", folder_id: rootFolder as string | null, label: "Lab Alpha", company: "Example", revoked: null as number | null, vpn_removal: null as string | null, unread: 0 },
  { ...hostnameMetadata, ...maintenanceMetadata, id: pcB, hostname: "LAB-B" as string | null, display_name: "", folder_id: childFolder as string | null, label: "Lab Beta", company: "Example / Accounts", revoked: null as number | null, vpn_removal: null as string | null, unread: 0 },
];
let devices: typeof baseDevices;
let folders: { id: string; name: string; parent_id: string | null }[];
let root: Root;
let container: HTMLDivElement;
let agent: { run_id: string | null; running: boolean; resumable: boolean; workflow_root: string | null };
let finishStream: (() => void) | undefined;
let watch: { state:string; profile?:string; applications?:string[]; service?:string; repair?:boolean; until?:number; last_ok?:number; error?:string };
let catalog: CatalogSyncState;

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  container = document.createElement("div"); document.body.append(container); root = createRoot(container);
  localStorage.clear();
  fixtureSequence++;
  pcA = "client-" + (fixtureSequence * 2).toString(16).padStart(24,"0");
  pcB = "client-" + (fixtureSequence * 2 + 1).toString(16).padStart(24,"0");
  devices = baseDevices.map((device,index) => ({...device,id:index === 0 ? pcA : pcB,maintenance:{...device.maintenance}}));
  folders = [{id:rootFolder,name:"Example",parent_id:null}, {id:childFolder,name:"Accounts",parent_id:rootFolder},
    {id:literalFolder,name:"Client / literal",parent_id:null}];
  agent = { run_id: null, running: false, resumable: false, workflow_root: null };
  watch = { state:"idle" };
  catalog = {state:"synced",source_ready:true,projection_sha256:"a".repeat(64),attempts:0,max_attempts:3,retry_available:false,last_applied:"2026-11-06T14:00:00Z",error:null};
  api.request.mockReset().mockImplementation(async (path: string, options?: {method?:string;body?:Record<string,unknown>}) => {
    if (path.endsWith("/maintenance/bootstrap-code")) return {protocol:1,issue:null};
    if (path === "/api/helpnet/maintenance/devices") return devices;
    if (path === "/api/helpnet/directory/sync") return {...catalog};
    if (path === "/api/helpnet/folders" && !options?.method) return folders;
    if (path === "/api/helpnet/folders" && options?.method === "POST") {
      const folder = {id:newFolder,name:options.body!.name as string,parent_id:options.body!.parent_id as string | null};
      folders = [...folders,folder]; return folder;
    }
    if (path.startsWith("/api/helpnet/folders/") && options?.method) {
      const id = path.split("/").at(-1)!;
      folders = options.method === "DELETE" ? folders.filter(folder => folder.id !== id)
        : folders.map(folder => folder.id === id ? {...folder,...options.body} : folder);
      return {ok:true};
    }
    if (path.endsWith("/hostname/ack") && options?.method === "PUT") {
      const id = path.split("/").at(-3)!;
      devices = devices.map(device => device.id === id ? {...device,hostname_ack_revision:options.body!.revision as number,rename_pending:false} : device);
      return {ok:true};
    }
    if (options?.method === "PUT" && (path.endsWith("/name") || path.endsWith("/folder"))) {
      const id = path.split("/").at(-2)!;
      devices = devices.map(device => device.id === id ? {...device,...options.body} : device);
      return {ok:true,...(path.endsWith("/name") ? {catalog_sync:{...catalog}} : {})};
    }
    if (path.endsWith("/agent")) return { ...agent };
    if (path.endsWith("/transcript")) return {device:path.split("/").at(-2),events:await api.request(path.replace(/\/transcript$/, "/events")),runs:[]};
    if (path.endsWith("/watch")) {
      if (options?.method === "POST") watch = { state:"active", profile:options.body!.profile as string,
        applications:options.body!.applications as string[] | undefined, service:options.body!.service as string | undefined,
        repair:options.body!.start_once as boolean | undefined, until:9999999999 };
      if (options?.method === "DELETE") watch = {...watch,state:"stopped"};
      return {...watch};
    }
    if (path.includes("/diagnostics/")) return {hostname:"LAB-A",events:[],limited:false};
    if (path.endsWith("/events")) return [{ id: 1, kind: "assistant", body: path.includes(pcA) ? "Alpha history" : "Beta history", created: 1 }];
    throw new Error("Unexpected support endpoint: " + path);
  });
  api.stream.mockReset().mockImplementation(async args => {
    args.onRunId?.(args.runId);
    args.onEvent({type:"final_response",text:"Fixture reply"});
    args.onEvent({type:"done",ok:true,stop_reason:"answer",run_id:args.runId});
  });
  api.cancel.mockReset(); api.resume.mockReset(); finishStream = undefined;
});
afterEach(async () => { await act(async () => { finishStream?.(); root.unmount(); }); container.remove(); vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });
const mount = async () => { await act(async () => { root.render(<HelpnetWorkspace/>); }); };
const click = async (button: Element) => { await act(async () => { button.dispatchEvent(new MouseEvent("click", { bubbles: true })); }); };
async function input(node: HTMLInputElement | HTMLTextAreaElement, value: string) {
  const prototype = node instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  await act(async () => { Object.getOwnPropertyDescriptor(prototype, "value")!.set!.call(node, value); node.dispatchEvent(new Event("input", { bubbles: true })); });
}
async function select(node: HTMLSelectElement, value: string) {
  await act(async () => { node.value = value; node.dispatchEvent(new Event("change", {bubbles:true})); });
}
const button = (label: string) => [...container.querySelectorAll("button")].find(node => node.textContent?.trim() === label)!;
const openMaintenance = async () => click(container.querySelector(".helpnet-maintenance>summary")!);
const chooseComponent = async (label: string) => click([...container.querySelectorAll(".helpnet-maintenance-selection label")].find(node => node.textContent === label)!.querySelector("input")!);
const maintenanceJob = (state: MaintenanceJob["state"], overrides: Partial<MaintenanceJob> = {}): MaintenanceJob => ({
  id:"maintenance-" + "a".repeat(32),device:pcA,request_id:"1".repeat(32),state,plan_sha:"2".repeat(64),operations:["ssh.repair"],
  download_kind:null,
  created:1,expires:9999999999,lease_until:null,attempt:0,receipts:[],error:null,...overrides,
});

it("refreshes the full maintenance job, frees terminal controls and reports a failed refresh", async () => {
  devices[0].maintenance.job = maintenanceJob("running");
  await mount(); await openMaintenance();
  expect(container.textContent).toContain("Выполняется на ПК");
  expect((button("Предпросмотр ремонта") as HTMLButtonElement).disabled).toBe(true);
  devices[0] = { ...devices[0], maintenance: { ...devices[0].maintenance, job: maintenanceJob("verified",
    { receipts: [{ operation: "ssh.repair", status: "verified", code: "verified", evidence: {} }] }) } };
  const refresh = button("Обновить состояние") as HTMLButtonElement;
  expect(refresh.disabled).toBe(false);
  await click(refresh);
  expect(container.textContent).toContain("Выполнение подтверждено");
  expect(container.textContent).not.toContain("Выполняется на ПК");
  expect(container.textContent).toContain("Состояние проверено");
  await chooseComponent("VPN");
  expect((button("Предпросмотр ремонта") as HTMLButtonElement).disabled).toBe(false);
  const original = api.request.getMockImplementation()!;
  api.request.mockImplementation(async (path, options) => { if (path === "/api/helpnet/maintenance/devices") throw new Error("inventory read failed"); return original(path, options); });
  await click(button("Обновить состояние"));
  expect((button("Обновить состояние") as HTMLButtonElement).disabled).toBe(false);
  expect(container.textContent).toContain("inventory read failed");
  expect(container.textContent).toContain("Обновление не удалось; показаны предыдущие сведения");
  expect(container.textContent).toContain("Выполнение подтверждено");
  expect(api.request.mock.calls.some(([path, options]) => path.includes("/maintenance/") && options?.method === "POST")).toBe(false);
});

it("keeps factory-only inventory separate from Windows identity and never mounts its legacy chat or diagnostics", async () => {
  devices[0] = {...devices[0],hostname:"",registration_state:"issued",registration_active:false,can_reregister:true,reregister_mode:"package",
    eligibility_reason:"fresh_registration_required",maintenance:{...devices[0].maintenance,credential_ready:false,state:"needs_initial_patch"}};
  await mount(); await openMaintenance();
  expect(container.querySelector(".helpnet-client-title strong")?.textContent).toBe("Имя Windows не получено");
  expect(container.querySelector(".helpnet-client-title span")?.textContent).toBe("Lab Alpha");
  expect(container.textContent).toContain("Ожидается первая регистрация");
  expect(container.querySelector('[aria-label="Сообщение"]')).toBeNull();
  expect(api.request.mock.calls.some(([path]) => ["/events","/watch","/agent"].some(suffix => path.endsWith(suffix)))).toBe(false);
  expect(button("Скачать пакет регистрации (UAC)")).toBeDefined();
  expect(button("Подготовить повторную регистрацию")).toBeUndefined();
  expect(button("Ручное восстановление (UAC)")).toBeUndefined();
  expect(api.request.mock.calls.some(([,options]) => options?.method)).toBe(false);
});

it("renders and searches a real null hostname without treating the factory label as a Windows hostname", async () => {
  devices[0] = {...devices[0],hostname:null,registration_state:"issued",registration_active:false,can_reregister:true,reregister_mode:"package",
    maintenance:{...devices[0].maintenance,credential_ready:false,state:"needs_initial_patch"}};
  await mount();
  expect(container.querySelector(".helpnet-client-title strong")?.textContent).toBe("Имя Windows не получено");
  expect(container.querySelector(".helpnet-client-title span")?.textContent).toBe("Lab Alpha");
  await input(container.querySelector('[aria-label="Найти компьютер"]')!,"Alpha");
  expect(container.querySelectorAll(".helpnet-device")).toHaveLength(1);
  expect(container.querySelector(".helpnet-device strong")?.textContent).toBe("Имя Windows не получено");
  expect(container.querySelector('[aria-label="Сообщение"]')).toBeNull();
  expect(api.request.mock.calls.some(([path]) => ["/events","/watch","/agent"].some(suffix => path.endsWith(suffix)))).toBe(false);
});

it("preserves active offline registration and package-sync warning without offering re-registration", async () => {
  devices[0] = {...devices[0],package_sync_required:true,maintenance:{...devices[0].maintenance,state:"offline"}};
  await mount(); await openMaintenance();
  expect(container.textContent).toContain("Регистрация активна");
  expect(container.textContent).toContain("Требуется синхронизация пакета у оператора");
  expect(button("Подготовить повторную регистрацию")).toBeUndefined();
  expect(button("Скачать пакет регистрации (UAC)")).toBeUndefined();
  expect((button("Предпросмотр ремонта") as HTMLButtonElement).disabled).toBe(true);
  await chooseComponent("VPN");
  expect((button("Ручное восстановление (UAC)") as HTMLButtonElement).disabled).toBe(false);
  expect(api.request.mock.calls.some(([,options]) => options?.method === "POST")).toBe(false);
});

it("disables maintenance before canonical sources are ready and forbids old access recovery after full retirement", async () => {
  devices[0] = {...devices[0],maintenance:{...devices[0].maintenance,source_ready:false,credential_ready:false,state:"needs_initial_patch"}};
  await mount(); await openMaintenance(); await chooseComponent("VPN");
  expect((button("Ручное восстановление (UAC)") as HTMLButtonElement).disabled).toBe(true);
  expect((button("Скачать начальный патч (UAC)") as HTMLButtonElement).disabled).toBe(true);
  expect(container.textContent).toContain("исходники фабрики ещё не подтверждены");
  devices[0] = {...devices[0],registration_active:false,registration_state:"revoked",revoked:1,vpn_removal:"confirmed",can_reregister:false};
  await click(button("Обновить состояние"));
  await click(button("Архив"));
  expect(container.textContent).toContain("Нужна новая выдача");
  expect(button("Ручное восстановление (UAC)")).toBeUndefined();
});

it("previews selected fixed operations and applies only the same explicit plan while retaining the chat draft", async () => {
  const original = api.request.getMockImplementation()!;
  let requestId = "";
  api.request.mockImplementation(async (path, options) => {
    if (path.endsWith("/maintenance/plan")) {
      requestId = options.body.request_id;
      const job = maintenanceJob("planned",{request_id:requestId,operations:options.body.operations});
      devices[0] = {...devices[0],maintenance:{...devices[0].maintenance,job}};
      return {...job,inventory_revision:2,package_sha256:"3".repeat(64),actions:[{operation:"ssh.repair",action:"repair"}]};
    }
    if (path.endsWith("/maintenance/apply")) {
      const job = maintenanceJob("queued",{request_id:requestId});
      devices[0] = {...devices[0],maintenance:{...devices[0].maintenance,job}}; return job;
    }
    return original(path,options);
  });
  await mount(); await input(container.querySelector('[aria-label="Сообщение"]')!,"Keep same-PC draft");
  await openMaintenance(); await chooseComponent("Доступ SSH");
  await click(button("Предпросмотр ремонта"));
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/devices/${pcA}/maintenance/plan`,{method:"POST",timeoutMs:240_000,body:{request_id:expect.stringMatching(/^[a-f0-9]{32}$/),operations:["ssh.repair"]}});
  expect(api.request.mock.calls.some(([path]) => path.endsWith("/maintenance/apply"))).toBe(false);
  expect(container.querySelector('[aria-label="План обслуживания"]')?.textContent).toContain("2".repeat(64));
  expect(container.querySelector('[aria-label="План обслуживания"]')?.textContent).toContain("используя сохранённые ключи подключения");
  const technical = container.querySelector<HTMLDetailsElement>(".helpnet-maintenance-technical")!;
  expect(technical.open).toBe(false);
  await click(technical.querySelector("summary")!);
  expect(technical.open).toBe(true);
  expect(technical.textContent).toContain("2".repeat(64));
  await click(button("Применить этот план"));
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/devices/${pcA}/maintenance/apply`,{method:"POST",body:{request_id:requestId,plan_sha:"2".repeat(64)}});
  expect(container.querySelector('[aria-label="Задание обслуживания"]')?.textContent).toContain("Ожидает модуль на ПК");
  expect((container.querySelector('[aria-label="Сообщение"]') as HTMLTextAreaElement).value).toBe("Keep same-PC draft");
  expect(container.textContent).toContain("Alpha history");
});

it("reports actual cancellation, unconfirmed, awaiting-registration and finalization states without retrying the client", async () => {
  devices[0].maintenance = {...devices[0].maintenance,job:maintenanceJob("running")};
  const original = api.request.getMockImplementation()!;
  api.request.mockImplementation(async (path,options) => {
    if (path.endsWith("/maintenance/job")) {
      const job = maintenanceJob("cancel_requested"); devices[0] = {...devices[0],maintenance:{...devices[0].maintenance,job}}; return job;
    }
    if (path.endsWith("/maintenance/finalize")) {
      const job = maintenanceJob("verified"); devices[0] = {...devices[0],maintenance:{...devices[0].maintenance,job}}; return job;
    }
    return original(path,options);
  });
  await mount(); await openMaintenance(); await click(button("Остановить после текущего шага"));
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/devices/${pcA}/maintenance/job`,{method:"DELETE"});
  expect(container.querySelector('[aria-label="Задание обслуживания"]')?.textContent).toContain("текущий шаг может продолжаться");
  expect(container.querySelector('[aria-label="Задание обслуживания"]')?.textContent).not.toContain("Выполнение подтверждено");
  for (const state of ["unconfirmed","awaiting_receipt","awaiting_registration","finalizing"] as const) {
    devices[0] = {...devices[0],maintenance:{...devices[0].maintenance,job:maintenanceJob(state)}};
    await click(button("Обновить состояние"));
    expect((button("Предпросмотр ремонта") as HTMLButtonElement).disabled).toBe(true);
    expect((button("Ручное восстановление (UAC)") as HTMLButtonElement).disabled).toBe(true);
  }
  await click(button("Завершить учёт пакета"));
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/devices/${pcA}/maintenance/finalize`,{method:"POST",timeoutMs:450_000,body:{request_id:"1".repeat(32),plan_sha:"2".repeat(64)}});
  expect(api.request.mock.calls.some(([path]) => path.endsWith("/maintenance/apply") || path.endsWith("/maintenance/plan"))).toBe(false);
  expect(container.querySelector('[aria-label="Задание обслуживания"]')?.textContent).toContain("Выполнение подтверждено");
});

it("posts a bounded recovery ZIP download for selected operations and truthfully requires a local UAC launch", async () => {
  vi.useFakeTimers();
  const objectUrl = vi.fn(() => "blob:helpnet-package");
  vi.stubGlobal("URL",class extends URL { static createObjectURL = objectUrl; static revokeObjectURL = vi.fn(); });
  const anchorClick = vi.spyOn(HTMLAnchorElement.prototype,"click").mockImplementation(() => {});
  const original = api.request.getMockImplementation()!;
  api.request.mockImplementation(async(path,options) => path.endsWith("/maintenance/package-download")
    ? new Response(new Blob(["synthetic ZIP"],{type:"application/zip"}),{status:200}) : original(path,options));
  await mount(); await openMaintenance(); await chooseComponent("VPN");
  await click(button("Ручное восстановление (UAC)"));
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/devices/${pcA}/maintenance/package-download`,{method:"POST",raw:true,timeoutMs:240_000,body:{request_id:expect.any(String),kind:"recovery",operations:["vpn.repair"]}});
  expect(objectUrl).toHaveBeenCalledOnce(); expect(anchorClick).toHaveBeenCalledOnce();
  expect(container.textContent).toContain("Установка и регистрация ещё не подтверждены");
  expect(api.request.mock.calls.some(([path]) => path.endsWith("/maintenance/apply"))).toBe(false);
  await act(async () => { vi.advanceTimersByTime(4000); });
  expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:helpnet-package");
});

it("keeps a stale apply failure visible and requires another explicit action instead of claiming success", async () => {
  devices[0].maintenance = {...devices[0].maintenance,job:maintenanceJob("planned")};
  const original = api.request.getMockImplementation()!;
  api.request.mockImplementation(async(path,options) => {
    if (path.endsWith("/maintenance/apply")) throw new ApiError("Сведения о компонентах изменились. План не применён.",409);
    return original(path,options);
  });
  await mount(); await openMaintenance();
  expect(api.request.mock.calls.some(([path]) => path.endsWith("/maintenance/apply"))).toBe(false);
  await click(button("Применить этот план"));
  expect(container.querySelector(".helpnet-maintenance [role=alert]")?.textContent).toContain("План не применён");
  expect(container.querySelector('[aria-label="Задание обслуживания"]')?.textContent).toContain("ещё не запущен");
  expect(api.request.mock.calls.filter(([path]) => path.endsWith("/maintenance/apply"))).toHaveLength(1);
});

it("allows only an explicit registration plan for an eligible revoked installation and restores a planned job after reload", async () => {
  devices[0] = {...devices[0],registration_active:false,registration_state:"revoked",can_reregister:true,reregister_mode:"reenroll",revoked:1,
    maintenance:{...devices[0].maintenance,state:"blocked",job:maintenanceJob("planned",{operations:["registration.refresh"]})}};
  await mount(); await click(button("Архив")); await openMaintenance();
  expect([...container.querySelectorAll(".helpnet-maintenance-selection label")].map(node => node.textContent)).toEqual(["Регистрация"]);
  expect(button("Применить этот план")).toBeDefined();
  expect(api.request.mock.calls.some(([,options]) => options?.method === "POST")).toBe(false);
  expect(container.querySelector('[aria-label="Задание обслуживания"]')?.textContent).toContain("Регистрация");
});

it("downloads only the bootstrap operations and uses a fresh explicit request after an expired package response", async () => {
  devices[0] = {...devices[0],registration_active:false,registration_state:"missing",hostname:"",can_reregister:true,reregister_mode:"package",
    maintenance:{...devices[0].maintenance,credential_ready:false,state:"needs_initial_patch"}};
  const original = api.request.getMockImplementation()!;
  api.request.mockImplementation(async(path,options) => {
    if (path.endsWith("/maintenance/package-download")) throw new ApiError("Срок пакета истёк; создайте новый запрос.",410);
    return original(path,options);
  });
  await mount(); await openMaintenance(); await click(button("Скачать пакет регистрации (UAC)"));
  expect(container.querySelector(".helpnet-maintenance [role=alert]")?.textContent).toContain("Срок пакета истёк");
  expect(api.request.mock.calls.filter(([path]) => path.endsWith("/maintenance/package-download"))).toHaveLength(1);
  await click(button("Скачать пакет регистрации (UAC)"));
  const calls = api.request.mock.calls.filter(([path]) => path.endsWith("/maintenance/package-download"));
  expect(calls).toHaveLength(2);
  expect(calls[0][1].body.operations).toEqual(["registration.refresh","module.update"]);
  expect(calls[0][1].body.kind).toBe("initial_patch");
  expect(calls[1][1].body.request_id).not.toBe(calls[0][1].body.request_id);
  expect(api.stream).not.toHaveBeenCalled();
});

it("retains the same request after a timed-out plan and does not retry automatically", async () => {
  const original = api.request.getMockImplementation()!;
  api.request.mockImplementation(async(path,options) => {
    if (path.endsWith("/maintenance/plan")) throw new DOMException("Timed out", "AbortError");
    return original(path,options);
  });
  await mount(); await openMaintenance(); await chooseComponent("Доступ SSH");
  await click(button("Предпросмотр ремонта"));
  expect(container.querySelector(".helpnet-maintenance [role=alert]")?.textContent).toContain("Результат операции не подтверждён");
  expect(api.request.mock.calls.filter(([path]) => path.endsWith("/maintenance/plan"))).toHaveLength(1);
  await click(button("Предпросмотр ремонта"));
  const calls = api.request.mock.calls.filter(([path]) => path.endsWith("/maintenance/plan"));
  expect(calls).toHaveLength(2);
  expect(calls[1][1].body.request_id).toBe(calls[0][1].body.request_id);
  expect(api.request.mock.calls.some(([path]) => path.endsWith("/maintenance/apply"))).toBe(false);
});

it("requests cancellation of a local package without pretending that an unknown installer was undone", async () => {
  devices[0].maintenance = {...devices[0].maintenance,job:maintenanceJob("awaiting_receipt")};
  const original = api.request.getMockImplementation()!;
  api.request.mockImplementation(async(path,options) => {
    if (path.endsWith("/maintenance/job")) {
      const job = maintenanceJob("unconfirmed",{error:"local_outcome_unknown"});
      devices[0] = {...devices[0],maintenance:{...devices[0].maintenance,job}}; return job;
    }
    return original(path,options);
  });
  await mount(); await openMaintenance();
  expect(container.querySelector('[aria-label="Задание обслуживания"]')?.textContent).toContain("Ожидается квитанция локального установщика");
  await click(button("Запросить остановку локального задания"));
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/devices/${pcA}/maintenance/job`,{method:"DELETE"});
  expect(container.querySelector('[aria-label="Задание обслуживания"]')?.textContent).toContain("Результат не подтверждён");
  expect(container.querySelector('[aria-label="Задание обслуживания"]')?.textContent).not.toContain("Задание отменено");
  expect((button("Предпросмотр ремонта") as HTMLButtonElement).disabled).toBe(true);
  expect((button("Ручное восстановление (UAC)") as HTMLButtonElement).disabled).toBe(true);
});

it("keeps a saved PC description when catalog publication is unconfirmed and retries publication only explicitly", async () => {
  const original = api.request.getMockImplementation()!;
  api.request.mockImplementation(async(path,options) => {
    if (path.endsWith("/name") && options?.method === "PUT") catalog={...catalog,state:"unconfirmed",attempts:3,retry_available:true,error:"publication_unconfirmed"};
    if (path === "/api/helpnet/directory/sync" && options?.method === "POST") catalog={...catalog,state:"pending",attempts:0,error:null};
    return original(path,options);
  });
  await mount();
  await input(container.querySelector('[aria-label="Описание ПК"]')!,"Стол Марины");
  await click(button("Сохранить описание"));
  expect(container.querySelector(".helpnet-client-title strong")?.textContent).toBe("LAB-A");
  expect(container.querySelector(".helpnet-client-title span")?.textContent).toBe("Стол Марины");
  expect(container.querySelector(".helpnet-directory-sync")?.textContent).toContain("Описания в Helpnet сохранены");
  expect(container.querySelector(".helpnet-directory-sync")?.textContent).toContain("3 из 3");
  expect(container.querySelector('.helpnet-connection-error[role="alert"]')).toBeNull();
  expect(api.request.mock.calls.some(([path,options]) => path === "/api/helpnet/directory/sync" && options?.method === "POST")).toBe(false);
  await click(button("Повторить обновление каталога"));
  expect(api.request).toHaveBeenCalledWith("/api/helpnet/directory/sync",{method:"POST"});
  expect(container.querySelector(".helpnet-directory-sync")?.textContent).toContain("ожидает обновления");
  expect(container.querySelector(".helpnet-directory-sync")?.textContent).not.toContain("Каталог описаний обновлён");
});

it("retains inventory and chat when catalog status fails and never silently claims publication succeeded", async () => {
  const original = api.request.getMockImplementation()!;
  api.request.mockImplementation(async(path,options) => {
    if (path === "/api/helpnet/directory/sync") throw new Error("catalog status unavailable");
    return original(path,options);
  });
  await mount();
  expect(container.querySelector(".helpnet-client-title strong")?.textContent).toBe("LAB-A");
  expect(container.textContent).toContain("Alpha history");
  expect(container.querySelector('.helpnet-directory-sync[role="alert"]')?.textContent).toContain("Не удалось проверить публикацию");
  expect(button("Обновить статус каталога")).toBeDefined();
  expect(button("Повторить обновление каталога")).toBeUndefined();
  expect(container.querySelector(".helpnet-directory-sync")?.textContent).not.toContain("Каталог описаний обновлён");
});

it("does not submit a catalog retry when the reviewed publisher source is unavailable", async () => {
  catalog={...catalog,state:"unavailable",source_ready:false,retry_available:false,error:"source_not_ready"};
  await mount();
  expect(container.querySelector(".helpnet-directory-sync")?.textContent).toContain("ещё не подготовлена");
  expect(button("Повторить обновление каталога")).toBeUndefined();
  expect(api.request.mock.calls.some(([,options]) => options?.method === "POST")).toBe(false);
});

it("redelivers an existing offline package using its exact server kind, request and scope after UI reload", async () => {
  vi.useFakeTimers();
  devices[0].maintenance = {...devices[0].maintenance,job:maintenanceJob("awaiting_receipt",{download_kind:"recovery",operations:["ssh.repair","vpn.repair"]})};
  vi.stubGlobal("URL",class extends URL { static createObjectURL = vi.fn(() => "blob:same-package"); static revokeObjectURL = vi.fn(); });
  vi.spyOn(HTMLAnchorElement.prototype,"click").mockImplementation(() => {});
  const original = api.request.getMockImplementation()!;
  api.request.mockImplementation(async(path,options) => path.endsWith("/maintenance/package-download")
    ? new Response(new Blob(["same synthetic ZIP"],{type:"application/zip"}),{status:200}) : original(path,options));
  await mount(); await openMaintenance();
  expect((button("Ручное восстановление (UAC)") as HTMLButtonElement).disabled).toBe(true);
  await click(button("Повторно скачать тот же пакет"));
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/devices/${pcA}/maintenance/package-download`,{method:"POST",raw:true,timeoutMs:240_000,
    body:{request_id:"1".repeat(32),kind:"recovery",operations:["ssh.repair","vpn.repair"]}});
  expect(api.request.mock.calls.filter(([path]) => path.endsWith("/maintenance/package-download"))).toHaveLength(1);
  expect(container.querySelector('[aria-label="Задание обслуживания"]')?.textContent).toContain("Ожидается квитанция");
  expect(api.request.mock.calls.some(([path]) => path.endsWith("/maintenance/apply") || path.endsWith("/maintenance/plan"))).toBe(false);
  await act(async () => { vi.advanceTimersByTime(4000); });
  expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:same-package");
});

it("does not redeliver an expired offline package or infer a missing download mode", async () => {
  devices[0].maintenance = {...devices[0].maintenance,job:maintenanceJob("awaiting_receipt",{download_kind:"initial_patch",expires:1})};
  await mount(); await openMaintenance();
  expect((button("Повторно скачать тот же пакет") as HTMLButtonElement).disabled).toBe(true);
  devices[0] = {...devices[0],maintenance:{...devices[0].maintenance,job:maintenanceJob("awaiting_receipt",{download_kind:null})}};
  await click(button("Обновить состояние"));
  expect(button("Повторно скачать тот же пакет")).toBeUndefined();
  expect(api.request.mock.calls.some(([path]) => path.endsWith("/maintenance/package-download"))).toBe(false);
});

it("previews active registration settings as a current-grant receipt without exposing a re-registration action", async () => {
  const original = api.request.getMockImplementation()!;
  api.request.mockImplementation(async(path,options) => {
    if (path.endsWith("/maintenance/plan")) {
      const job = maintenanceJob("planned",{request_id:options.body.request_id,operations:options.body.operations});
      devices[0] = {...devices[0],maintenance:{...devices[0].maintenance,job}};
      return {...job,inventory_revision:2,package_sha256:"3".repeat(64),actions:[{operation:"registration.refresh",action:"refresh"}]};
    }
    return original(path,options);
  });
  await mount(); await openMaintenance();
  expect(button("Подготовить повторную регистрацию")).toBeUndefined();
  await chooseComponent("Настройки регистрации"); await click(button("Предпросмотр ремонта"));
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/devices/${pcA}/maintenance/plan`,{method:"POST",timeoutMs:240_000,
    body:{request_id:expect.any(String),operations:["registration.refresh"]}});
  const preview=container.querySelector('[aria-label="План обслуживания"]')!;
  expect(preview.textContent).toContain("обычную квитанцию с текущим допуском");
  expect(preview.textContent).toContain("ID, установка и ключи сохраняются");
  expect(preview.textContent).not.toContain("Повторно зарегистрировать");
  expect(api.request.mock.calls.some(([path]) => path.endsWith("/maintenance/apply"))).toBe(false);
});

it("requests active configuration recovery plus the lost module only when both fixed operations are explicitly selected", async () => {
  vi.useFakeTimers();
  devices[0] = {...devices[0],maintenance:{...devices[0].maintenance,state:"offline",credential_ready:false}};
  vi.stubGlobal("URL",class extends URL { static createObjectURL = vi.fn(() => "blob:owned-config"); static revokeObjectURL = vi.fn(); });
  vi.spyOn(HTMLAnchorElement.prototype,"click").mockImplementation(() => {});
  const original=api.request.getMockImplementation()!;
  api.request.mockImplementation(async(path,options) => path.endsWith("/maintenance/package-download")
    ? new Response(new Blob(["fixture config recovery"],{type:"application/zip"}),{status:200}) : original(path,options));
  await mount(); await openMaintenance();
  expect(button("Подготовить повторную регистрацию")).toBeUndefined();
  await chooseComponent("Настройки регистрации"); await chooseComponent("Модуль обслуживания");
  await click(button("Ручное восстановление (UAC)"));
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/devices/${pcA}/maintenance/package-download`,{method:"POST",raw:true,timeoutMs:240_000,
    body:{request_id:expect.any(String),kind:"recovery",operations:["registration.refresh","module.update"]}});
  expect(container.textContent).toContain("Регистрация активна");
  expect(api.request.mock.calls.some(([path]) => path.endsWith("/maintenance/apply"))).toBe(false);
  await act(async () => { vi.advanceTimersByTime(4000); });
  expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:owned-config");
});

it("pins the initially selected device across inventory reordering and preserves its draft", async () => {
  vi.useFakeTimers();
  await mount();
  await input(container.querySelector('[aria-label="Сообщение"]')!, "Draft for Alpha");
  devices = [devices[1],devices[0]];
  await act(async () => { vi.advanceTimersByTime(600_000); });
  expect(container.querySelector(".helpnet-client-title strong")?.textContent).toBe("LAB-A");
  expect((container.querySelector('[aria-label="Сообщение"]') as HTMLTextAreaElement).value).toBe("Draft for Alpha");
  expect(container.textContent).toContain("Alpha history");
  expect(container.textContent).not.toContain("Beta history");
});

it("keeps selected-PC controls in preview and preserves the chat while collapsing either panel", async () => {
  await mount();
  const sidebar = container.querySelector(".helpnet-sidebar")!;
  expect(sidebar.querySelector(".helpnet-section-nav")).toBeNull();
  expect(sidebar.querySelector(".helpnet-installer-download")).toBeNull();
  expect(container.querySelector(".helpnet-device-preview .helpnet-maintenance")).not.toBeNull();
  expect(container.querySelector(".helpnet-device-preview .helpnet-tools")).not.toBeNull();
  expect(container.querySelector(".helpnet-chat-pane .helpnet-tools")).toBeNull();
  expect(container.querySelector(".helpnet-preview-heading strong")?.textContent).toBe("LAB-A");
  await input(container.querySelector('[aria-label="Сообщение"]')!, "Keep my draft");
  await click(container.querySelector('[aria-label="Скрыть превью ПК"]')!);
  expect((container.querySelector(".helpnet-device-preview") as HTMLElement).hidden).toBe(true);
  await click(container.querySelector('[aria-label="Скрыть список ПК"]')!);
  expect((sidebar as HTMLElement).hidden).toBe(true);
  await click(container.querySelector('[aria-label="Показать список ПК"]')!);
  await click(container.querySelector('[aria-label="Показать превью ПК"]')!);
  expect((container.querySelector('[aria-label="Сообщение"]') as HTMLTextAreaElement).value).toBe("Keep my draft");
  await click([...container.querySelectorAll(".helpnet-device")].find(node => node.textContent?.includes("LAB-B"))!);
  expect(container.querySelector(".helpnet-preview-heading strong")?.textContent).toBe("LAB-B");
  expect(container.querySelector(".helpnet-device-preview")?.textContent).not.toContain("LAB-A");
});

it("refreshes saved PC state once per ten minutes", async () => {
  vi.useFakeTimers();
  await mount();
  const inventoryReads = () => api.request.mock.calls.filter(([path]) => path === "/api/helpnet/maintenance/devices").length;
  expect(inventoryReads()).toBe(1);
  await act(async () => { vi.advanceTimersByTime(599_999); });
  expect(inventoryReads()).toBe(1);
  await act(async () => { vi.advanceTimersByTime(1); });
  expect(inventoryReads()).toBe(2);
});

async function measurePreview(width: number, viewport = 1920) {
  vi.stubGlobal("innerWidth", viewport);
  const layout = container.querySelector<HTMLDivElement>(".helpnet-device-layout")!;
  vi.spyOn(layout, "getBoundingClientRect").mockReturnValue(new DOMRect(0, 0, width, 700));
  await act(async () => { window.dispatchEvent(new Event("resize")); });
  return layout;
}

it("resizes the selected PC preview by keyboard within the available chat width and persists it", async () => {
  await mount();
  const layout = await measurePreview(1000);
  const separator = container.querySelector<HTMLElement>('[role="separator"]')!;
  expect(separator.getAttribute("aria-disabled")).toBe("false");
  expect(separator.getAttribute("aria-valuenow")).toBe("420");
  expect(separator.getAttribute("aria-valuemax")).toBe("672");
  const key = async (value: string) => act(async () => { separator.dispatchEvent(new KeyboardEvent("keydown", { key: value, bubbles: true })); });
  await key("ArrowLeft");
  expect(separator.getAttribute("aria-valuenow")).toBe("440");
  await key("ArrowRight");
  expect(separator.getAttribute("aria-valuenow")).toBe("420");
  await key("Home");
  expect(separator.getAttribute("aria-valuenow")).toBe("320");
  await key("End");
  expect(separator.getAttribute("aria-valuenow")).toBe("672");
  expect(layout.style.getPropertyValue("--helpnet-preview-width")).toBe("672px");
  expect(localStorage.getItem("helpnet:preview-width")).toBe("672");
  await click([...container.querySelectorAll(".helpnet-device")].find(node => node.textContent?.includes("LAB-B"))!);
  expect((container.querySelector(".helpnet-device-layout") as HTMLElement).style.getPropertyValue("--helpnet-preview-width")).toBe("672px");
  await act(async () => { root.unmount(); root = createRoot(container); });
  await mount();
  expect((container.querySelector(".helpnet-device-layout") as HTMLElement).style.getPropertyValue("--helpnet-preview-width")).toBe("672px");
});

it("captures the pointer and dragging right narrows the preview without remounting the chat", async () => {
  await mount();
  await input(container.querySelector('[aria-label="Сообщение"]')!, "Draft survives resizing");
  await measurePreview(1200);
  const separator = container.querySelector<HTMLDivElement>('[role="separator"]')!;
  const capture = vi.fn(), release = vi.fn();
  Object.assign(separator, { setPointerCapture: capture, hasPointerCapture: () => true, releasePointerCapture: release });
  async function pointer(type: string, x: number) {
    await act(async () => {
      const event = new MouseEvent(type, { button: 0, clientX: x, bubbles: true });
      Object.defineProperty(event, "pointerId", { value: 7 });
      separator.dispatchEvent(event);
    });
  }
  await pointer("pointerdown", 800);
  expect(capture).toHaveBeenCalledWith(7);
  await pointer("pointermove", 900);
  expect(separator.getAttribute("aria-valuenow")).toBe("320");
  await pointer("pointermove", 600);
  expect(separator.getAttribute("aria-valuenow")).toBe("620");
  expect(localStorage.getItem("helpnet:preview-width")).toBeNull();
  await pointer("pointerup", 600);
  expect(release).toHaveBeenCalledWith(7);
  expect(localStorage.getItem("helpnet:preview-width")).toBe("620");
  expect((container.querySelector('[aria-label="Сообщение"]') as HTMLTextAreaElement).value).toBe("Draft survives resizing");
});

it("disables resizing for the narrow overlay and contains corrupt saved preferences", async () => {
  localStorage.setItem("helpnet:preview-width", "invalid");
  await mount();
  const layout = await measurePreview(900, 900);
  const separator = container.querySelector<HTMLElement>('[role="separator"]')!;
  expect(separator.getAttribute("aria-disabled")).toBe("true");
  expect(separator.tabIndex).toBe(-1);
  await act(async () => { separator.dispatchEvent(new KeyboardEvent("keydown", { key: "End", bubbles: true })); });
  expect(layout.style.getPropertyValue("--helpnet-preview-width")).toBe("420px");
});

it("starts only an explicit app profile and passes the same normalized scope to one-off diagnostics", async () => {
  await mount();
  expect(api.request.mock.calls.some(([,options]) => options?.method === "POST")).toBe(false);
  expect((container.querySelector('[aria-label="Профиль наблюдения"]') as HTMLSelectElement).value).toBe("apps");
  await input(container.querySelector('[aria-label="Программы для наблюдения"]')!, " EXCEL.EXE; chrome.exe,excel.exe ");
  await click(button("Журнал: Программы"));
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/devices/${pcA}/diagnostics/events`, {method:"POST",body:{profile:"apps",applications:["chrome.exe","excel.exe"]}});
  await click(button("Начать наблюдение"));
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/devices/${pcA}/watch`, {method:"POST",body:{minutes:30,profile:"apps",applications:["chrome.exe","excel.exe"]}});
  expect(container.querySelector('[aria-label="Профиль наблюдения"]')).toBeNull();
  expect(container.querySelector(".helpnet-watch-status")?.textContent).toContain("chrome.exe, excel.exe");
  await click(button("Остановить наблюдение"));
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/devices/${pcA}/watch`, {method:"DELETE",body:undefined});
  expect(container.querySelector('[aria-label="Профиль наблюдения"]')).not.toBeNull();
});

it("does not leak app filters or a service repair permit into the system profile", async () => {
  await mount();
  await input(container.querySelector('[aria-label="Программы для наблюдения"]')!, "chrome.exe");
  await select(container.querySelector('[aria-label="Профиль наблюдения"]')!, "service");
  await input(container.querySelector('[aria-label="Служба Windows"]')!, "Spooler");
  await click(container.querySelector('.helpnet-watch-repair input')!);
  await select(container.querySelector('[aria-label="Профиль наблюдения"]')!, "system");
  await click(button("Журнал: Система Windows"));
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/devices/${pcA}/diagnostics/events`, {method:"POST",body:{profile:"system"}});
  await click(button("Начать наблюдение"));
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/devices/${pcA}/watch`, {method:"POST",body:{minutes:30,profile:"system"}});
});

it("requires an exact service and keeps the once-start permit explicit", async () => {
  await mount();
  await select(container.querySelector('[aria-label="Профиль наблюдения"]')!, "service");
  expect((button("Начать наблюдение") as HTMLButtonElement).disabled).toBe(true);
  expect(button("Журнал: Программы")).toBeUndefined();
  await input(container.querySelector('[aria-label="Служба Windows"]')!, "Spooler");
  await click(container.querySelector('.helpnet-watch-repair input')!);
  await click(button("Начать наблюдение"));
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/devices/${pcA}/watch`, {method:"POST",body:{minutes:30,profile:"service",service:"Spooler",start_once:true}});
  expect(container.querySelector(".helpnet-watch-status")?.textContent).toContain("разрешён один запуск службы");
});

it("keeps an existing legacy watch visible and unchanged until an explicit stop", async () => {
  watch = {state:"active",profile:"legacy",until:9999999999,last_ok:1,error:"Source unavailable"};
  await mount();
  expect(container.querySelector(".helpnet-watch-status")?.textContent).toContain("Проводник и Excel");
  expect(container.querySelector('[aria-label="Профиль наблюдения"]')).toBeNull();
  expect(container.textContent).toContain("Source unavailable");
  expect(container.textContent).toContain("Последняя подтверждённая проверка");
  await click(button("Журнал: Проводник и Excel"));
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/devices/${pcA}/diagnostics/events`, {method:"POST",body:{profile:"legacy"}});
  expect(api.request.mock.calls.some(([path,options]) => path.endsWith("/watch") && options?.method === "POST")).toBe(false);
});

it("rejects path-shaped app filters before starting an observation", async () => {
  await mount();
  await input(container.querySelector('[aria-label="Программы для наблюдения"]')!, "C:/Apps/app.exe");
  expect((button("Начать наблюдение") as HTMLButtonElement).disabled).toBe(true);
  expect((button("Журнал: Программы") as HTMLButtonElement).disabled).toBe(true);
  expect(container.textContent).toContain("без пути и специальных знаков");
});

it("shows grouped existing devices, filters the list and changes only the selected PC history", async () => {
  await mount();
  expect(container.textContent).toContain("Регистрация активна");
  expect(container.textContent).toContain("Alpha history");
  const beta = [...container.querySelectorAll(".helpnet-device")].find(node => node.textContent?.includes("LAB-B"))!;
  await click(beta);
  expect(container.textContent).toContain("Beta history");
  expect(container.textContent).not.toContain("Alpha history");
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/devices/${pcB}/events`);
  await input(container.querySelector('[aria-label="Найти компьютер"]')!, "Beta");
  expect(container.querySelectorAll(".helpnet-device")).toHaveLength(1);
  expect(container.querySelector(".helpnet-device")?.textContent).toContain("LAB-B");
});

it("renders folder IDs as a real hierarchy and keeps a legacy slash name literal", async () => {
  devices[0].display_name = "Рабочее место Марины";
  await mount();
  expect(container.querySelector(`[data-folder-id="${rootFolder}"] [data-folder-id="${childFolder}"]`)).not.toBeNull();
  expect(container.querySelector(`[data-folder-id="${literalFolder}"] .helpnet-folder-toggle`)?.textContent).toBe("Client / literal");
  expect(container.querySelectorAll('[data-folder-id]')).toHaveLength(4);
  expect(container.querySelector(".helpnet-client-title strong")?.textContent).toBe("LAB-A");
  expect(container.querySelector(".helpnet-client-title span")?.textContent).toBe("Рабочее место Марины");
  await input(container.querySelector('[aria-label="Найти компьютер"]')!, "Марины");
  expect(container.querySelectorAll(".helpnet-device")).toHaveLength(1);
});

it("creates, renames, moves and deletes an empty folder without resetting the selected PC chat draft", async () => {
  await mount();
  await input(container.querySelector('[aria-label="Сообщение"]')!, "Keep this draft");
  await click(button("Новая папка"));
  expect(document.activeElement).toBe(container.querySelector('[aria-label="Название папки"]'));
  await input(container.querySelector('[aria-label="Название папки"]')!, "Finance");
  await click(button("Сохранить папку"));
  expect(api.request).toHaveBeenCalledWith("/api/helpnet/folders", {method:"POST",body:{name:"Finance",parent_id:null}});
  await click(container.querySelector('[aria-label="Изменить папку Finance"]')!);
  await input(container.querySelector('[aria-label="Название папки"]')!, "Finance renamed");
  expect(container.querySelector(`[aria-label="Родительская папка"] option[value="${newFolder}"]`)).toBeNull();
  await select(container.querySelector('[aria-label="Родительская папка"]')!, childFolder);
  await click(button("Сохранить папку"));
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/folders/${newFolder}`, {method:"PATCH",body:{name:"Finance renamed",parent_id:childFolder}});
  expect(container.querySelector(`[data-folder-id="${childFolder}"] [data-folder-id="${newFolder}"]`)).not.toBeNull();
  await click(container.querySelector('[aria-label="Удалить папку Finance renamed"]')!);
  await click(button("Удалить папку"));
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/folders/${newFolder}`, {method:"DELETE"});
  expect(container.querySelector(`[data-folder-id="${newFolder}"]`)).toBeNull();
  expect(container.textContent).toContain("Alpha history");
  expect((container.querySelector('[aria-label="Сообщение"]') as HTMLTextAreaElement).value).toBe("Keep this draft");
});

it("creates a child in its explicit parent and exposes server conflicts without losing the editor", async () => {
  await mount();
  expect((container.querySelector('[aria-label="Удалить папку Example"]') as HTMLButtonElement).disabled).toBe(true);
  expect((container.querySelector('[aria-label="Удалить папку Accounts"]') as HTMLButtonElement).disabled).toBe(true);
  await click(container.querySelector('[aria-label="Создать подпапку в Accounts"]')!);
  expect((container.querySelector('[aria-label="Родительская папка"]') as HTMLSelectElement).value).toBe(childFolder);
  await input(container.querySelector('[aria-label="Название папки"]')!, "Duplicate");
  const original = api.request.getMockImplementation()!;
  api.request.mockImplementation(async (path, options) => {
    if (path === "/api/helpnet/folders" && options?.method === "POST" && options.body.name === "Duplicate") throw new Error("Папка с таким именем уже существует.");
    return original(path, options);
  });
  await click(button("Сохранить папку"));
  expect(api.request).toHaveBeenCalledWith("/api/helpnet/folders", {method:"POST",body:{name:"Duplicate",parent_id:childFolder}});
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("Папка с таким именем уже существует.");
  expect((container.querySelector('[aria-label="Название папки"]') as HTMLInputElement).value).toBe("Duplicate");
  await input(container.querySelector('[aria-label="Название папки"]')!, "Payroll");
  await click(button("Сохранить папку"));
  expect(container.querySelector(`[data-folder-id="${childFolder}"] [data-folder-id="${newFolder}"]`)).not.toBeNull();
  expect(container.querySelector('[role="alert"]')).toBeNull();
  await click(button("Новая папка"));
  await act(async () => { container.querySelector('[aria-label="Название папки"]')!.dispatchEvent(new KeyboardEvent("keydown", {key:"Escape",bubbles:true})); });
  expect(container.querySelector('[aria-label="Создание папки"]')).toBeNull();
});

it("moves the selected PC by opaque folder ID and nested drag/drop sends only one mutation", async () => {
  await mount();
  await click([...container.querySelectorAll(".helpnet-device")].find(node => node.textContent?.includes("LAB-B"))!);
  await input(container.querySelector('[aria-label="Сообщение"]')!, "Beta draft");
  await click(container.querySelector(".helpnet-device-organization>summary")!);
  await select(container.querySelector('[aria-label="Папка ПК"]')!, literalFolder);
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/devices/${pcB}/folder`, {method:"PUT",body:{folder_id:literalFolder}});
  const dropOn = async (target: Element) => {
    const event = new Event("drop", {bubbles:true,cancelable:true});
    Object.defineProperty(event, "dataTransfer", {value:{getData:(kind:string) => kind === "text/helpnet-device" ? pcB : ""}});
    await act(async () => { target.dispatchEvent(event); });
  };
  api.request.mockClear();
  await dropOn(container.querySelector(`[data-folder-id="${childFolder}"]`)!);
  const moves = api.request.mock.calls.filter(([path, options]) => path.endsWith("/folder") && options?.method === "PUT");
  expect(moves).toHaveLength(1);
  expect(moves[0]).toEqual([`/api/helpnet/devices/${pcB}/folder`, {method:"PUT",body:{folder_id:childFolder}}]);
  await dropOn(container.querySelector('[data-folder-id="unfiled"]')!);
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/devices/${pcB}/folder`, {method:"PUT",body:{folder_id:null}});
  expect(container.textContent).toContain("Beta history");
  expect(container.textContent).not.toContain("Alpha history");
  expect((container.querySelector('[aria-label="Сообщение"]') as HTMLTextAreaElement).value).toBe("Beta draft");
  expect(container.querySelector<HTMLDetailsElement>(".helpnet-device-organization")?.open).toBe(true);
});

it("edits and resets the description beneath the Windows hostname while retaining the canonical selected device", async () => {
  await mount();
  await click([...container.querySelectorAll(".helpnet-device")].find(node => node.textContent?.includes("LAB-B"))!);
  await input(container.querySelector('[aria-label="Сообщение"]')!, "Check this PC");
  await click(container.querySelector(".helpnet-device-organization>summary")!);
  await input(container.querySelector('[aria-label="Описание ПК"]')!, "Марина");
  await click(button("Сохранить описание"));
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/devices/${pcB}/name`, {method:"PUT",body:{display_name:"Марина"}});
  expect(container.querySelector(".helpnet-client-title strong")?.textContent).toBe("LAB-B");
  expect(container.querySelector(".helpnet-client-title span")?.textContent).toBe("Марина");
  expect(container.textContent).toContain("Beta history");
  await click(container.querySelector('[aria-label="Отправить"]')!);
  expect(api.stream).toHaveBeenCalledWith(expect.objectContaining({helpnetDevice:pcB,message:"Check this PC",transport:api.transport}));
  await click(button("Сбросить описание"));
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/devices/${pcB}/name`, {method:"PUT",body:{display_name:""}});
  expect(container.querySelector(".helpnet-client-title strong")?.textContent).toBe("LAB-B");
  expect(container.querySelector(".helpnet-client-title span")?.textContent).toBe("Lab Beta");
});

it("distinguishes identical Windows hostnames using descriptions without changing the device binding", async () => {
  devices = devices.map((device,index) => ({...device,hostname:"REPRO-PC001",display_name:index === 0 ? "Марина" : "Тима"}));
  await mount();
  const rows=[...container.querySelectorAll(".helpnet-device")];
  expect(rows.map(row => row.querySelector("strong")?.textContent)).toEqual(["REPRO-PC001","REPRO-PC001"]);
  expect(rows.map(row => row.querySelector("small")?.textContent)).toEqual(["Марина","Тима"]);
  await click(rows.find(row => row.querySelector("small")?.textContent === "Тима")!);
  expect(container.querySelector(".helpnet-client-title strong")?.textContent).toBe("REPRO-PC001");
  expect(container.querySelector(".helpnet-client-title span")?.textContent).toBe("Тима");
  expect(container.textContent).toContain("Beta history");
  await input(container.querySelector('[aria-label="Сообщение"]')!, "Check Tima");
  await click(container.querySelector('[aria-label="Отправить"]')!);
  expect(api.stream).toHaveBeenCalledWith(expect.objectContaining({helpnetDevice:pcB,message:"Check Tima"}));
});

it("keeps a server rename badge across reload and clears it only after explicit acknowledgement of its revision", async () => {
  devices[0]={...devices[0],hostname:"LAB-A-NEW",previous_hostname:"LAB-A",hostname_revision:1,rename_pending:true,hostname_changed_at:2,last_receipt_at:3};
  await mount();
  expect(container.querySelector(".helpnet-rename-notice")?.textContent).toContain("LAB-A → LAB-A-NEW");
  expect(container.querySelector(".helpnet-rename-notice time")?.getAttribute("datetime")).toBe(new Date(2000).toISOString());
  expect(api.request.mock.calls.some(([path]) => path.endsWith("/hostname/ack"))).toBe(false);
  await act(async () => {root.unmount();root=createRoot(container);});
  await mount();
  expect(container.querySelector(".helpnet-rename-notice")).not.toBeNull();
  await input(container.querySelector('[aria-label="Сообщение"]')!, "Keep rename draft");
  await click(container.querySelector('[aria-label="Подтвердить переименование LAB-A-NEW"]')!);
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/devices/${pcA}/hostname/ack`,{method:"PUT",body:{revision:1}});
  expect(container.querySelector(".helpnet-rename-notice")).toBeNull();
  expect(container.querySelector(".helpnet-rename-indicator")).toBeNull();
  expect(container.textContent).toContain("Alpha history");
  expect((container.querySelector('[aria-label="Сообщение"]') as HTMLTextAreaElement).value).toBe("Keep rename draft");
});

it("refreshes a stale acknowledgement conflict and leaves the newer rename pending with the same chat draft", async () => {
  devices[0]={...devices[0],hostname:"LAB-A-NEW",previous_hostname:"LAB-A",hostname_revision:1,rename_pending:true,hostname_changed_at:2};
  const original=api.request.getMockImplementation()!;
  api.request.mockImplementation(async(path,options) => {
    if(path.endsWith("/hostname/ack")){
      devices[0]={...devices[0],hostname:"LAB-A-NEWER",previous_hostname:"LAB-A-NEW",hostname_revision:2,hostname_changed_at:4};
      throw new Error("Имя ПК изменилось снова. Подтвердите актуальное имя.");
    }
    return original(path,options);
  });
  await mount();
  await input(container.querySelector('[aria-label="Сообщение"]')!, "Draft belongs to Alpha");
  await click(container.querySelector('[aria-label="Подтвердить переименование LAB-A-NEW"]')!);
  expect(api.request).toHaveBeenCalledWith(`/api/helpnet/devices/${pcA}/hostname/ack`,{method:"PUT",body:{revision:1}});
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("изменилось снова");
  expect(container.querySelector(".helpnet-rename-notice")?.textContent).toContain("LAB-A-NEW → LAB-A-NEWER");
  expect(container.querySelector('[aria-label="Подтвердить переименование LAB-A-NEWER"]')).not.toBeNull();
  expect(api.request.mock.calls.filter(([path]) => path.endsWith("/hostname/ack"))).toHaveLength(1);
  expect(container.textContent).toContain("Alpha history");
  expect((container.querySelector('[aria-label="Сообщение"]') as HTMLTextAreaElement).value).toBe("Draft belongs to Alpha");
});

it("does not offer descendant parents or a ninth level and protects folders containing archived PCs", async () => {
  for (let depth = 3; depth <= 8; depth++) folders.push({
    id:"folder-" + String(depth).padStart(32,"0"), name:"Уровень " + depth,
    parent_id:depth === 3 ? childFolder : "folder-" + String(depth-1).padStart(32,"0"),
  });
  devices = devices.map(device => device.id === pcB ? {...device,revoked:1} : device);
  await mount();
  expect((container.querySelector('[aria-label="Создать подпапку в Уровень 8"]') as HTMLButtonElement).disabled).toBe(true);
  expect((container.querySelector('[aria-label="Удалить папку Accounts"]') as HTMLButtonElement).disabled).toBe(true);
  await click(container.querySelector('[aria-label="Изменить папку Example"]')!);
  const parents = container.querySelector('[aria-label="Родительская папка"]')!;
  expect(parents.querySelector(`option[value="${rootFolder}"]`)).toBeNull();
  expect(parents.querySelector(`option[value="${childFolder}"]`)).toBeNull();
  expect(parents.querySelector(`option[value="${literalFolder}"]`)).not.toBeNull();
});

it("reports an unavailable operator instead of presenting an empty main-backend device list", async () => {
  api.request.mockRejectedValue(new Error("operator unavailable"));
  await mount();
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("operator unavailable");
  expect(container.textContent).toContain("Сервер поддержки недоступен");
  expect(container.textContent).not.toContain("Пока нет зарегистрированных ПК");
  expect(container.querySelectorAll(".helpnet-device")).toHaveLength(0);
});

it("previews real diagnostic JSON with the shared code renderer and keeps notices and user text intact", async () => {
  const original = api.request.getMockImplementation()!;
  const snapshot = { hostname: "LAB-A", free_bytes: 12345, processes: [{ ProcessName: "EXCEL", Id: 42 }], note: "<script>never execute</script>" };
  api.request.mockImplementation(async (path: string) => path.endsWith("/events") ? [
    { id: 1, kind: "observation", body: JSON.stringify(snapshot), created: 1 },
    { id: 2, kind: "watch", body: "Наблюдение остановлено оператором.", created: 2 },
    { id: 3, kind: "user", body: '{"keep":"my message"}', created: 3 },
  ] : original(path));
  await mount();
  expect(container.querySelectorAll(".helpnet-observation")).toHaveLength(1);
  const preview = container.querySelector<HTMLDetailsElement>(".helpnet-observation")!;
  await click(preview.querySelector("summary")!);
  expect(preview.open).toBe(true);
  expect(preview.querySelector(".md-code-pre code")?.textContent).toBe(JSON.stringify(snapshot, null, 2));
  expect(preview.querySelector('button[title="Копировать"]')).not.toBeNull();
  expect(container.querySelector("script")).toBeNull();
  expect(container.querySelector(".helpnet-observation-text")?.textContent).toBe("Наблюдение остановлено оператором.");
  const user = [...container.querySelectorAll(".whitespace-pre-wrap")].find(node => node.textContent === '{"keep":"my message"}');
  expect(user).toBeDefined(); expect(user?.querySelector("code")).toBeNull();
});

it("sends and stops the selected PC on its operator and keeps project permission preferences separate", async () => {
  localStorage.setItem("elira.permissionMode", "bypass");
  const runId = "1".repeat(32);
  api.stream.mockImplementation(args => {
    agent = { run_id: runId, running: true, resumable: false, workflow_root: "root-1" };
    args.onRunId(runId);
    return new Promise<void>(resolve => { finishStream = () => { args.onEvent({ type: "done", ok: true }); resolve(); }; });
  });
  api.cancel.mockImplementation(async () => { agent.running = false; finishStream?.(); return { ok: true, state: "stopped", run_id: runId }; });
  await mount();
  const beta = [...container.querySelectorAll(".helpnet-device")].find(node => node.textContent?.includes("LAB-B"))!;
  await click(beta);
  expect(container.querySelector('[aria-label="Права доступа: Спрашивать"]')).not.toBeNull();
  await input(container.querySelector('[aria-label="Сообщение"]')!, "Check Beta");
  await click(container.querySelector('[aria-label="Отправить"]')!);
  expect(api.stream).toHaveBeenCalledWith(expect.objectContaining({ message: "Check Beta", helpnetDevice: pcB,
    projectRoot: "", autoRemember: false, permissionMode: "ask", transport: api.transport }));
  const stop = container.querySelector('[aria-label="Остановить"]')!;
  await click(stop);
  expect(api.cancel).toHaveBeenCalledWith(runId, pcB, api.transport);
  expect(localStorage.getItem("elira.permissionMode")).toBe("bypass");
});

it("renders the shared live transcript and measured metrics while PC switches retain only their own background run", async () => {
  vi.useFakeTimers();
  let saved: HelpnetHistoryProjection | null = null;
  const originalRequest = api.request.getMockImplementation()!;
  api.request.mockImplementation((path: string, options?: unknown) => path === `/api/helpnet/devices/${pcA}/transcript` && saved
    ? Promise.resolve(saved) : originalRequest(path, options));
  let feed: (event: CodeAgentStreamEvent) => void = () => {};
  let runId = "";
  let signal: AbortSignal | undefined;
  api.stream.mockImplementation(args => {
    runId = args.runId; signal = args.signal; feed = args.onEvent;
    args.onRunId(runId);
    return new Promise<void>(resolve => { finishStream = resolve; });
  });
  api.cancel.mockImplementation(async () => ({ok:true,state:"stopped",run_id:runId}));
  await mount();
  await input(container.querySelector('[aria-label="Сообщение"]')!, "Проверь Alpha");
  await click(container.querySelector('[aria-label="Отправить"]')!);
  expect(container.textContent).toContain("Думает…");
  expect(container.textContent).not.toContain("TTFT");
  expect(container.textContent).not.toContain("токенов");
  await act(async () => feed({type:"reasoning_delta",step:1,text:"internal reasoning must stay hidden"}));
  expect(container.textContent).toContain("Рассуждаю");
  expect(container.textContent).not.toContain("internal reasoning must stay hidden");
  await act(async () => {
    feed({type:"step_note",step:1,note_id:"note-alpha",text:"Проверяю доступ к Alpha"});
    feed({type:"tool_started",step:1,tool:"ssh_run_ps",arguments:{host:"Alpha"}});
    feed({type:"tool_call",step:1,tool:"ssh_run_ps",arguments:{host:"Alpha"},result:"Alpha bounded output",ok:true,exit_code:0});
    feed({type:"delta",step:1,text:"Промежуточный ответ Alpha",answer_state:"draft"});
    feed({type:"usage",step:1,prompt_tokens:80,cached_prompt_tokens:40,completion_tokens:20,total_tokens:100,tokens_per_second:12.5,ttft_ms:250});
  });
  expect(container.textContent).toContain("Проверяю доступ к Alpha");
  expect(container.textContent).toContain("Промежуточный ответ Alpha");
  expect(container.textContent).toContain("Ответ формируется…");
  expect(container.textContent).toContain("12.5 т/с");
  expect(container.textContent).toContain("cache 50.0%");
  expect(container.textContent).toContain("TTFT 0.25 с");
  const beta = [...container.querySelectorAll(".helpnet-device")].find(node => node.textContent?.includes("LAB-B"))!;
  await click(beta);
  expect(container.textContent).toContain("Beta history");
  expect(container.textContent).not.toContain("Промежуточный ответ Alpha");
  expect(signal?.aborted).toBe(false);
  expect(api.stream).toHaveBeenCalledTimes(1);
  await act(async () => feed({type:"delta",step:1,text:" — работа продолжилась"}));
  expect(container.textContent).not.toContain("работа продолжилась");
  const alpha = [...container.querySelectorAll(".helpnet-device")].find(node => node.textContent?.includes("LAB-A"))!;
  await click(alpha);
  expect(container.textContent).toContain("Промежуточный ответ Alpha — работа продолжилась");
  expect(api.stream).toHaveBeenCalledTimes(1);
  await click(container.querySelector('[aria-label="Остановить"]')!);
  expect(api.cancel).toHaveBeenCalledWith(runId, pcA, api.transport);
  expect(container.textContent).toContain("Остановка подтверждена");
  expect(container.textContent).toContain("Промежуточный ответ Alpha — работа продолжилась");
  expect(container.textContent).not.toContain("готово");
  await act(async () => feed({type:"delta",step:1,text:"late forbidden output"}));
  expect(container.textContent).not.toContain("late forbidden output");
  saved = {device:pcA,events:[
    {id:1,kind:"assistant",body:"Alpha history",created:1},
    {id:2,kind:"user",body:"Проверь Alpha",created:2},
    {id:3,kind:"evidence",body:"server-linked journal",created:3},
  ],runs:[{run_id:runId,question:"Проверь Alpha",started:2,finished:3,available:true,resumable:true,event_ids:[2,3],events:[
    {type:"run_started",run_id:runId},
    {type:"step_started",step:1},
    {type:"step_note",step:1,note_id:"note-alpha",text:"Проверяю доступ к Alpha"},
    {type:"tool_call",step:1,tool:"ssh_run_ps",arguments:{host:"Alpha"},result:"Alpha bounded output",ok:true,exit_code:0},
    {type:"delta",step:1,text:"Промежуточный ответ Alpha — работа продолжилась",answer_state:"draft"},
    {type:"usage",step:1,prompt_tokens:80,cached_prompt_tokens:40,completion_tokens:20,total_tokens:100,tokens_per_second:12.5,ttft_ms:250},
    {type:"done",ok:false,steps:1,stop_reason:"cancelled",error:null,run_id:runId,resumable:true,completion_status:"partial"},
  ]}]};
  await act(async () => { vi.advanceTimersByTime(600_001); });
  expect(container.textContent).toContain("Задачи чата");
  expect(container.textContent).not.toContain("готово");
  expect(container.textContent!.match(/Проверь Alpha/g)).toHaveLength(2); // user bubble and task label
  expect(container.textContent!.match(/Промежуточный ответ Alpha — работа продолжилась/g)).toHaveLength(1);
  await act(async () => { root.unmount(); root = createRoot(container); });
  await mount();
  expect(container.textContent!.match(/Промежуточный ответ Alpha — работа продолжилась/g)).toHaveLength(1);
  expect(container.textContent).toContain("TTFT 0.25 с");
  expect(container.textContent).not.toContain("готово");
  expect(api.stream).toHaveBeenCalledTimes(1);
});

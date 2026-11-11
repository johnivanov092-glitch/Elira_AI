import { useEffect, useRef, useState } from "react";
import { Loader2, RefreshCw } from "lucide-react";
import { ApiError, normalizeError, parseResponse } from "../api/client";
import { helpnetRequest as request } from "../api/helpnet";
import { HelpnetBootstrap } from "./HelpnetBootstrap";
import type { ComputerInventory } from "../api/helpnetInventory";
import type { MetricInterface, NetworkMetricEvidence, NetworkMetricIntent, NetworkMetricInventory, NetworkMetricOperation } from "../api/helpnetNetworkMetric";
import { HelpnetNetworkMetric } from "./HelpnetNetworkMetric";

const operations = ["registration.refresh", "ssh.repair", "vpn.repair", "rustdesk.repair", "endpoint.repair", "branding.repair", "module.update"] as const;
type Operation = typeof operations[number] | NetworkMetricOperation;
const operationLabels: Record<Operation, string> = {
  "registration.refresh": "Регистрация", "ssh.repair": "Доступ SSH", "vpn.repair": "VPN",
  "rustdesk.repair": "RustDesk", "endpoint.repair": "Обновление адреса", "branding.repair": "Оформление Helpnet", "module.update": "Модуль обслуживания",
  "network.metric.set": "LAN IPv4: метрика 1", "network.metric.restore": "Вернуть прежнюю метрику LAN IPv4",
};
const operationDescriptions: Record<Operation, string> = {
  "registration.refresh": "Повторно зарегистрировать эту установку в Helpnet, сохранив ID ПК и параметры подключения. Имя Windows не меняется.",
  "ssh.repair": "Восстановить принадлежащие Helpnet службу SSH и диагностическую учётную запись, используя сохранённые ключи подключения. Пересоздание отсутствующей учётной записи допускается только при подтверждённом отсутствии.",
  "vpn.repair": "Восстановить собственный туннель и службу WireGuard Helpnet с прежними ключами и конфигурацией подключения.",
  "rustdesk.repair": "Восстановить службу RustDesk Helpnet с сохранением настроек подключения, ID и пароля.",
  "endpoint.repair": "Восстановить задачу обновления адреса VPN Helpnet, сохранив привязку к этому ПК и его туннелю.",
  "branding.repair": "Восстановить принадлежащие Helpnet оформление и ярлыки. Настройки доступа не перевыпускаются.",
  "module.update": "Обновить модуль обслуживания Helpnet и его задачу SYSTEM проверенным персональным пакетом. Ключи подключения не перевыпускаются.",
  "network.metric.set": "Установить метрику 1 на выбранном физическом LAN-интерфейсе IPv4.",
  "network.metric.restore": "Вернуть собственное сохранённое состояние метрики выбранного LAN-интерфейса IPv4.",
};
type JobState = "planned" | "queued" | "running" | "cancel_requested" | "verified" | "failed" | "unconfirmed" | "cancelled" | "expired" | "awaiting_receipt" | "awaiting_registration" | "finalizing";
type MaintenanceReceipt = {operation: Operation; status: "verified" | "failed" | "skipped"; code: string; evidence: {native_exit_code?: number; network_metric?: NetworkMetricEvidence}};
export type MaintenanceProgress = {
  version: 1; phase: "package" | "operation"; ordinal: number; operation: Operation | null; total: number;
  first_received_at: number; phase_received_at: number; last_received_at: number; receipts: MaintenanceReceipt[];
};
// The operator may end a job the server no longer expects anything from: its result never came, or it was
// cancelled before the PC took it.
const closable = (job: MaintenanceJob) => job.state === "unconfirmed" || job.state === "cancel_requested" && job.attempt === 0;
export type MaintenanceJob = {
  id: string; device: string; request_id: string; state: JobState; plan_sha: string; operations: Operation[];
  download_kind: "initial_patch" | "recovery" | null;
  created: number; expires: number; lease_until: number | null; attempt: number;
  receipts: MaintenanceReceipt[];
  progress?: MaintenanceProgress;
  error: string | null;
  network_metric?: NetworkMetricIntent;
  network_metric_snapshot?: MetricInterface;
};
export type MaintenanceState = {
  protocol: number; source_ready: boolean; credential_ready: boolean; state: "needs_initial_patch" | "ready" | "offline" | "blocked";
  last_seen: number | null; inventory_revision: number; capabilities: Operation[];
  module_source_sha256?: string;
  source_manifest_sha256?: string | null;
  network_metric?: NetworkMetricInventory | null;
  computer?: ComputerInventory | null;
  computer_received_at?: number | null;
  components: {component: string; status: string; ownership: string; version: string; fingerprint: string | null}[];
  job: MaintenanceJob | null;
};
export type MaintenanceDeviceFields = {
  registration_state: "missing" | "issued" | "registered" | "revoked"; registration_active: boolean;
  can_reregister: boolean; reregister_mode: "complete" | "reenroll" | "package" | null; eligibility_reason: string;
  package_sync_required: boolean; maintenance: MaintenanceState;
};
export type MaintenancePlan = {id: string; device: string; state: JobState; plan_sha: string; operations: Operation[]; expires: number;
  inventory_revision: number; package_sha256: string; actions: {operation: Operation; action: string}[]};
const jobLabels: Record<JobState, string> = {
  planned: "План подготовлен — ещё не запущен", queued: "Ожидает модуль на ПК", running: "Выполняется на ПК",
  cancel_requested: "Остановка запрошена — текущий шаг может продолжаться", verified: "Выполнение подтверждено",
  failed: "Выполнение завершилось ошибкой", unconfirmed: "Результат не подтверждён — повторный запуск заблокирован",
  cancelled: "Задание отменено", expired: "Срок задания истёк", awaiting_registration: "Ожидается настоящая регистрация ПК",
  awaiting_receipt: "Ожидается квитанция локального установщика",
  finalizing: "ПК ответил — требуется завершить учёт пакета у оператора",
};
const receiptLabels: Record<string, string> = {
  verified: "Проверено", already_current: "Уже актуально", component_missing: "Компонент отсутствует", foreign_owner: "Чужой компонент",
  precondition_changed: "Условия изменились", package_invalid: "Пакет не прошёл проверку", permission_denied: "Недостаточно прав",
  native_failed: "Ошибка установщика", postcondition_failed: "Проверка результата не пройдена", reboot_required: "Требуется перезагрузка (автоматически не выполняется)",
  cancelled: "Отменено", interrupted: "Прервано", recovery_required: "Требуется ручное восстановление",
};
const errorLabels: Record<string, string> = {
  operator_closed: "Закрыто оператором без результата с ПК. Пакет и код этого задания больше не действуют.",
  receipt_unconfirmed: "Срок задания истёк, квитанция установщика не получена.",
  lease_expired: "Модуль перестал отвечать во время выполнения.",
};
const terminalStates: JobState[] = ["verified", "failed", "cancelled", "expired"];
const newRequestId = () => crypto.randomUUID().replaceAll("-", "");
const date = (value: number) => new Date(value * 1000).toLocaleString();

function ReceiptList({ receipts, reported = false }: { receipts: MaintenanceReceipt[]; reported?: boolean }) {
  return receipts.length > 0 && <ul aria-label={reported ? "Промежуточные результаты модуля" : "Итоговые результаты задания"}>{receipts.map(receipt => <li key={receipt.operation}>
    {operationLabels[receipt.operation]}: {reported ? "модуль сообщил — " : ""}{({verified:"Подтверждено",failed:"Ошибка",skipped:"Пропущено"})[receipt.status]} — {receiptLabels[receipt.code] ?? receipt.code}
    {receipt.evidence.native_exit_code !== undefined && ` (код установщика ${receipt.evidence.native_exit_code})`}
    {receipt.evidence.network_metric && <p>{({applied:"Метрика применена",already_applied:"Наше изменение уже применено",
      already_configured_not_adopted:"Метрика уже равна 1; чужая настройка не принята на учёт",restored:"Сохранённая метрика возвращена"})[receipt.evidence.network_metric.status]}.
      {` Текущее: ${receipt.evidence.network_metric.active.automatic === "Enabled" ? "автоматически" : receipt.evidence.network_metric.active.metric}; сохранённое: ${receipt.evidence.network_metric.persistent.automatic === null ? "По умолчанию — явные значения не сохранены" : receipt.evidence.network_metric.persistent.automatic === "Enabled" ? "автоматически" : receipt.evidence.network_metric.persistent.metric}.`}</p>}</li>)}</ul>;
}

export function MaintenanceJobStatus({ job }: { job: MaintenanceJob }) {
  const [now, setNow] = useState(() => Date.now() / 1000);
  const final = terminalStates.includes(job.state) || job.state === "finalizing";
  const progress = !final && job.progress?.version === 1 ? job.progress : null;
  const executing = job.state === "running" || job.state === "cancel_requested";
  useEffect(() => {
    setNow(Date.now() / 1000);
    if (!executing && !progress) return;
    const timer = window.setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => window.clearInterval(timer);
  }, [executing, progress?.last_received_at, job.id]);
  const leaseExpired = executing && job.lease_until != null && now >= job.lease_until;
  const stale = progress && now - progress.last_received_at >= 90;
  const waiting = executing && progress && !stale && !leaseExpired;
  const elapsed = progress ? Math.max(0, Math.floor(now - progress.phase_received_at)) : 0;
  return <div className="helpnet-job-status">
    <strong>{job.state === "failed" && job.error === "operator_closed" ? "Задание закрыто оператором" : jobLabels[job.state] ?? "Неизвестное состояние — требуется проверка"}</strong>
    <p>{job.operations.map(operation => operationLabels[operation]).join(", ")}</p>
    {progress ? <div className="helpnet-job-progress" aria-label="Ход по сообщениям модуля">
      <p>{waiting && <Loader2 size={14} className="animate-spin" aria-hidden="true"/>}{progress.phase === "operation"
        ? `Модуль сообщил: шаг ${progress.ordinal} из ${progress.total} — ${progress.operation ? operationLabels[progress.operation] : "Действие"}`
        : `Модуль сообщил: подготовка и проверка пакета · действий в плане: ${progress.total}`}</p>
      <p>Последний отклик модуля: {date(progress.last_received_at)}</p>
      <p>С момента сообщения о текущем шаге: {elapsed < 60 ? `${elapsed} с` : `${Math.floor(elapsed / 60)} мин ${elapsed % 60} с`}. Это время ожидания, а не оценка готовности.</p>
      <ReceiptList receipts={progress.receipts} reported/>
      {stale && !leaseExpired && <p className="helpnet-job-stale">Нет новых сообщений модуля более 90 с. Текущее выполнение не подтверждено.</p>}
    </div> : executing && <p className="helpnet-maintenance-muted">Модуль ещё не передал текущий шаг. Подробный ход доступен после обновления модуля.</p>}
    {leaseExpired && <p className="helpnet-job-stale">Срок связи задания истёк. Последний шаг сохранён; текущее выполнение не подтверждено.</p>}
    {job.error && <p role="alert">{errorLabels[job.error] ?? job.error}</p>}
    <ReceiptList receipts={job.receipts}/>
  </div>;
}

export function HelpnetMaintenance({ device, refreshList, refreshing = false, refreshedAt = null, refreshError = "", expanded = false }: {
  device: MaintenanceDeviceFields & {id: string; vpn_removal: string | null}; refreshList: () => Promise<boolean> | void;
  refreshing?: boolean; refreshedAt?: Date | null; refreshError?: string; expanded?: boolean;
}) {
  const state = device.maintenance;
  const [selected, setSelected] = useState<Operation[]>(device.registration_active ? [] : ["registration.refresh"]);
  const [plan, setPlan] = useState<(MaintenancePlan & {request_id: string}) | null>(null);
  const [job, setJob] = useState(state.job);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [closing, setClosing] = useState(false);
  const requestIds = useRef(new Map<string, string>());
  const inFlight = useRef(false);
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  useEffect(() => { if (!inFlight.current) setJob(state.job); }, [state.job]);
  useEffect(() => {
    if (job && terminalStates.includes(job.state)) { requestIds.current.clear(); setPlan(null); }
    setClosing(false);
  }, [job?.id, job?.state]);
  const base = `/api/helpnet/devices/${device.id}/maintenance`;
  const retired = device.vpn_removal !== null;
  const allowed = !retired && (device.registration_active || device.can_reregister);
  const ready = state.protocol === 1 && state.source_ready;
  const blocked = Boolean(job && !terminalStates.includes(job.state));
  const preview = plan ?? (job?.state === "planned" && !job.network_metric ? job : null);
  const previewCurrent = preview && (!job || job.id === preview.id && job.state === "planned");
  const expired = Boolean(preview && preview.expires <= Date.now() / 1000);
  const canPlan = allowed && ready && state.credential_ready &&
    (device.registration_active ? state.state === "ready" : device.can_reregister && device.reregister_mode !== "package");
  const choices = device.registration_active ? operations : ["registration.refresh"] as Operation[];
  const selectedOperations = operations.filter(op => selected.includes(op) && choices.includes(op));
  const operationLabel = (operation: Operation) => operation === "registration.refresh" && device.registration_active ? "Настройки регистрации" : operationLabels[operation];

  function requestId(key: string) {
    if (!requestIds.current.has(key)) requestIds.current.set(key, newRequestId());
    return requestIds.current.get(key)!;
  }
  async function action(work: () => Promise<void>) {
    if (inFlight.current) return;
    inFlight.current = true; setBusy(true); setError(""); setNotice("");
    try { await work(); }
    catch (e) {
      if (mounted.current) {
        setError(e !== null && typeof e === "object" && "name" in e && e.name === "AbortError"
          ? "Ответ не получен в срок. Результат операции не подтверждён; обновите состояние. Повтор использует тот же идентификатор запроса."
          : e instanceof Error ? e.message : String(e));
        // An expired cached package needs a new explicit request, never a silent extension.
        if (e instanceof ApiError && e.status === 410) requestIds.current.clear();
      }
    } finally {
      inFlight.current = false;
      if (mounted.current) { setBusy(false); refreshList(); }
    }
  }
  async function prepare() {
    const request_id = requestId("plan:" + selectedOperations.join(","));
    const result = await request<MaintenancePlan>(base + "/plan", {method:"POST",timeoutMs:240_000,body:{request_id,operations:selectedOperations}});
    if (mounted.current) setPlan({...result,request_id});
  }
  async function updateJob(path: string, method: string, body?: object) {
    const result = await request<MaintenanceJob | null>(base + path, {method,...(path === "/finalize" ? {timeoutMs:450_000} : {}),...(body ? {body} : {})});
    if (mounted.current) { setJob(result); setPlan(null); }
  }
  async function download(kind: "initial_patch" | "recovery", existing?: MaintenanceJob) {
    const scope: Operation[] = existing?.operations ?? (kind === "initial_patch" ? ["registration.refresh", "module.update"] : selectedOperations);
    const request_id = existing?.request_id ?? requestId(kind + ":" + scope.join(","));
    const response = await request<Response>(base + "/package-download", {method:"POST",raw:true,timeoutMs:240_000,body:{request_id,kind,operations:scope}});
    if (!response.ok) throw new ApiError(normalizeError(await parseResponse(response), response.status), response.status);
    const blob = await response.blob();
    if (!mounted.current) return;
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url; anchor.download = `Helpnet-${device.id}-${kind}.zip`;
    document.body.appendChild(anchor); anchor.click(); anchor.remove();
    setTimeout(() => URL.revokeObjectURL(url), 4000);
    setNotice("Скачивание пакета начато. Требуется локальный запуск от администратора (UAC). Установка и регистрация ещё не подтверждены.");
  }

  return <details className="helpnet-maintenance" open={expanded || undefined}>
    <summary>Компоненты и восстановление <span>{state.state === "ready" ? "Модуль на связи" : state.state === "offline" ? "Модуль не на связи" : state.credential_ready ? "Действия ограничены" : "Нужен начальный патч"}</span></summary>
    <div className="helpnet-maintenance-body">
      {device.package_sync_required && <p role="status">Требуется синхронизация пакета у оператора.{device.registration_active ? " Действующая регистрация ПК сохраняется." : ""}</p>}
      {!ready && <p role="status">Обслуживание недоступно: исходники фабрики ещё не подтверждены.</p>}
      {!retired && !device.registration_active && device.registration_state === "issued" && <p role="status">ПК ещё не зарегистрирован. Обычный путь — «Доступ» → «Выпустить полный пакет» и запуск «Установить Helpnet.cmd» на этом ПК; повторный запуск того же пакета продолжает прерванную установку. Пакет регистрации ниже нужен, только если Helpnet на ПК уже установлен, а регистрации нет.</p>}
      {retired ? <p>Подключение полностью отозвано. Нужна новая выдача; старый пакет не восстанавливает доступ.</p>
        : !allowed && <p>Личность или исходная выдача не подтверждена. Требуется проверка оператором ({device.eligibility_reason}).</p>}
      {state.last_seen !== null && <p className="helpnet-maintenance-muted">Последние сведения модуля: {date(state.last_seen)}. Это не подтверждение текущей доступности ПК.</p>}
      {state.components.length > 0 && <ul className="helpnet-components">{state.components.map(component => <li key={component.component}>
        <strong>{component.component === "network" ? "LAN IPv4: метрика" : operationLabels[operations.find(op => op.split(".")[0] === component.component)!] ?? component.component}</strong>
        <span>{({ok:"Исправен",missing:"Отсутствует",broken:"Неисправен",unknown:"Не проверен"} as Record<string,string>)[component.status] ?? component.status}</span>
        <span>{({owned:"Компонент Helpnet",absent:"Нет компонента",foreign:"Чужой компонент — без замены",unknown:"Владение не подтверждено"} as Record<string,string>)[component.ownership] ?? component.ownership}</span>
        {component.version && <small>{component.version}</small>}</li>)}</ul>}
      <HelpnetBootstrap device={device} job={job} refreshList={refreshList}/>
      {allowed && <>
        <fieldset disabled={busy || blocked} className="helpnet-maintenance-selection"><legend>Выбранные действия</legend>
          {choices.map(operation => <label key={operation}><input type="checkbox" checked={selected.includes(operation)}
            onChange={event => { setSelected(previous => event.target.checked ? [...previous,operation] : previous.filter(item => item !== operation)); setPlan(null); }}/>{operationLabel(operation)}</label>)}
        </fieldset>
        <div className="helpnet-maintenance-actions">
          {(device.registration_active || device.reregister_mode !== "package") && <button disabled={busy || blocked || !canPlan || !selectedOperations.length} onClick={() => void action(prepare)}>
            {device.registration_active ? "Предпросмотр ремонта" : "Подготовить повторную регистрацию"}</button>}
          {!state.credential_ready && <button disabled={busy || blocked || !ready || device.registration_state === "revoked" && !selectedOperations.length}
            onClick={() => void action(() => download(device.registration_state === "revoked" ? "recovery" : "initial_patch"))}>{device.registration_active ? "Скачать начальный патч (UAC)" : "Скачать пакет регистрации (UAC)"}</button>}
          {(device.registration_active || device.reregister_mode !== "package") && <button disabled={busy || blocked || !ready || !selectedOperations.length} onClick={() => void action(() => download("recovery"))}>Ручное восстановление (UAC)</button>}
        </div>
        {!state.credential_ready && device.registration_state !== "revoked" && <p className="helpnet-maintenance-muted">Начальный патч включает только регистрацию и модуль обслуживания. Остальные выбранные компоненты в него не входят.</p>}
        <p className="helpnet-maintenance-muted">План запускается отдельным подтверждением. Ручное восстановление требует локального запуска выбранных действий от администратора (UAC), в том числе с помощью администратора через RustDesk. Само подключение по RustDesk не подтверждает повышение прав.</p>
      </>}
      {allowed && device.registration_active && <HelpnetNetworkMetric key={device.id} deviceId={device.id} state={state} job={job}
        disabled={busy || !canPlan} refreshList={refreshList} onJobChange={value => { setJob(value); setPlan(null); }}
        onBridge={() => { setSelected(["module.update"]); setPlan(null); }} onBusyChange={setBusy}/>}
      {preview && previewCurrent && <section className="helpnet-maintenance-plan" aria-label="План обслуживания">
        <strong>Проверьте план</strong>
        <ul>{preview.operations.map(operation => <li key={operation}><strong>{operationLabel(operation)}</strong><p>{operation === "registration.refresh" && device.registration_active
          ? "Восстановить собственные настройки регистрации этой установки и отправить обычную квитанцию с текущим допуском. ID, установка и ключи сохраняются. Для восстановления утраченного модуля отметьте «Модуль обслуживания» отдельно."
          : operationDescriptions[operation]}</p></li>)}</ul>
        <p>Действует до {date(preview.expires)}{expired ? " — срок истёк" : ""}</p>
        <p className="helpnet-maintenance-muted">Результат будет подтверждён отдельно после выполнения и проверки на ПК. Другие компоненты в этот план не входят.</p>
        <details className="helpnet-maintenance-technical"><summary>Технические сведения</summary>
          <code>SHA-256 плана: {preview.plan_sha}</code>
          {"package_sha256" in preview && <code>SHA-256 пакета: {preview.package_sha256}</code>}
        </details>
        <button disabled={busy || !ready || !allowed || expired} onClick={() => void action(() => updateJob("/apply", "POST", {request_id:preview.request_id,plan_sha:preview.plan_sha}))}>Применить этот план</button>
      </section>}
      {job && <section className="helpnet-maintenance-job" aria-label="Задание обслуживания" aria-live="polite">
        <MaintenanceJobStatus job={job}/>
        {job.state === "awaiting_registration" && <p>Локальный пакет ещё должен получить квитанцию сервера. Скачивание и запуск не равны подтверждённой регистрации.</p>}
        {job.state === "awaiting_receipt" && <p>Пакет предназначен для локального запуска с UAC. Сервер ещё не получил подтверждение установки и проверок; скачивание не означает успех.</p>}
        {job.state === "awaiting_receipt" && job.download_kind && <button disabled={busy || !ready || !allowed || job.expires <= Date.now() / 1000}
          onClick={() => void action(() => download(job.download_kind!,job))}>Повторно скачать тот же пакет</button>}
        {closable(job) && <>
          <p>{job.state === "unconfirmed"
            ? "Сервер не получил результат этого задания. Если установщик на ПК уже не работает, закройте задание: его пакет и код перестанут действовать, и можно будет выдать новые."
            : "Остановка запрошена, а ПК это задание так и не взял. Пока оно не закрыто, модуль обслуживания не установить и новый пакет не выдать. Если пакет на ПК не запущен, закройте задание: его пакет и код перестанут действовать."}</p>
          {!closing && <button disabled={busy} onClick={() => setClosing(true)}>Закрыть задание без результата</button>}
        </>}
        {closing && closable(job) && <div role="alertdialog" aria-label="Подтверждение закрытия задания">
          <p>Закрыть задание без результата с ПК? Убедитесь, что установщик на этом ПК не запущен. Вернуть задание нельзя: этот пакет и его код больше не сработают.</p>
          <button disabled={busy} onClick={() => void action(() => updateJob("/job/close", "POST", {job_id:job.id}))}>Подтвердить закрытие</button>
          <button disabled={busy} onClick={() => setClosing(false)}>Не закрывать</button>
        </div>}
        {["planned","queued","running"].includes(job.state) && <button disabled={busy} onClick={() => void action(() => updateJob("/job", "DELETE"))}>{job.state === "running" ? "Остановить после текущего шага" : "Отменить задание"}</button>}
        {job.state === "awaiting_receipt" && <button disabled={busy} onClick={() => void action(() => updateJob("/job", "DELETE"))}>Запросить остановку локального задания</button>}
        {job.state === "finalizing" && <button disabled={busy || !ready} onClick={() => void action(() => updateJob("/finalize", "POST", {request_id:job.request_id,plan_sha:job.plan_sha}))}>Завершить учёт пакета</button>}
      </section>}
      {busy && <p role="status">Ожидаем ответ сервера…</p>}
      {error && <p role="alert">{error}</p>}
      {notice && <p role="status">{notice}</p>}
      <div className="helpnet-refresh-status">
        <button className="helpnet-refresh-button" disabled={refreshing} onClick={() => void refreshList()} aria-busy={refreshing}>
          <RefreshCw size={14} className={refreshing ? "animate-spin" : ""}/>{refreshing ? "Обновляем состояние…" : "Обновить состояние"}</button>
        <span role="status">{refreshing ? "Получаем сохранённые сведения сервера…" : refreshError ? "Обновление не удалось; показаны предыдущие сведения." : refreshedAt ? `Состояние проверено ${refreshedAt.toLocaleTimeString()}` : ""}</span>
      </div>
    </div>
  </details>;
}

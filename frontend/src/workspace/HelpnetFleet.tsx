import { useCallback, useEffect, useRef, useState } from "react";
import { AlertTriangle, Building2, ChevronRight, Clock3, Download, Loader2, Monitor, RefreshCw, Search, ShieldCheck } from "lucide-react";
import { ApiError } from "../api/client";
import { clearFleetWindow, createRollout, fetchFleet, fetchUpdateCatalog, rolloutAction, setFleetWindow,
  type FleetCompany, type FleetDevice, type FleetSnapshot, type UpdateCatalog, type UpdateOperation, type UpdateRollout } from "../api/helpnetFleet";
import { MaintenanceJobStatus } from "./HelpnetMaintenance";
import { useHelpnetRefresh } from "./useHelpnetRefresh";
import { HelpnetInventory } from "./HelpnetInventory";
import "./HelpnetFleet.css";

const date = (value: number | null | undefined) => value != null && Number.isFinite(value) ? new Date(value * 1000).toLocaleString() : "Нет данных";
const companyKey = (id: string | null) => JSON.stringify(id);
const deviceName = (device: FleetDevice) => device.hostname || "Имя Windows не получено";
const errorText = (error: unknown) => error instanceof Error ? error.message : String(error);
const operationLabels: Record<UpdateOperation, string> = { "module.update": "Модуль обслуживания", "branding.repair": "Оформление Helpnet" };
const stageLabels = { lab: "Лаборатория", pilot: "Пилот", company: "Группа компании" };
const rolloutLabels: Record<UpdateRollout["state"], string> = {
  ready: "Готов к подготовке", planned: "План подготовлен", running: "Ожидается результат ПК", blocked: "Переход заблокирован",
  stopped: "Раскатка остановлена", completed: "Все этапы подтверждены", preparing: "План готовится", applying: "Применение запрашивается",
};
const componentLabels: Record<string, string> = { module: "Модуль обслуживания", branding: "Оформление Helpnet", wireguard: "WireGuard", rustdesk: "RustDesk", endpoint: "Обновление адреса", ssh: "Доступ SSH" };
const updateLabels = { current: "Актуально", update_available: "Доступно обновление", unknown: "Недостаточно данных", repair_needed: "Нужен ремонт" };
const healthLabels: Record<string, string> = { ok: "Исправен", missing: "Отсутствует", broken: "Неисправен", unknown: "Не проверен" };
const isStale = (device: FleetDevice) => device.issues.some(issue => issue.code === "contact_stale");

function freeSpace(bytes: number) {
  if (!Number.isFinite(bytes) || bytes < 0) return "Нет данных";
  return `${(bytes / 1024 ** 3).toLocaleString(undefined, { maximumFractionDigits: 1 })} ГиБ свободно`;
}

function WindowEditor({ scope, id, until, busy, run }: {
  scope: "device" | "company"; id: string | null; until: number | null; busy: boolean;
  run: (work: () => Promise<unknown>) => Promise<void>;
}) {
  const [minutes, setMinutes] = useState(60);
  const [reason, setReason] = useState("");
  return <details className="helpnet-fleet-window"><summary><Clock3 size={13}/>{until ? `Окно до ${date(until)}` : "Окно обслуживания"}</summary>
    <form onSubmit={event => { event.preventDefault(); void run(() => setFleetWindow(scope, id, minutes, reason.trim())); }}>
      <p>На время окна счётчики оповещений приостановлены. Проблемы и непрочитанная история сохраняются.</p>
      <label>Длительность<select aria-label="Длительность окна" value={minutes} disabled={busy} onChange={event => setMinutes(Number(event.target.value))}>
        {[30, 60, 120].map(value => <option key={value} value={value}>{value} минут</option>)}
      </select></label>
      <input aria-label="Причина окна" maxLength={160} placeholder="Причина (необязательно)" value={reason} disabled={busy} onChange={event => setReason(event.target.value)}/>
      <div><button disabled={busy} type="submit">Установить окно</button>{until && <button disabled={busy} type="button" onClick={() => void run(() => clearFleetWindow(scope, id))}>Снять окно</button>}</div>
    </form>
  </details>;
}

function DeviceCard({ device, busy, run, openDevice }: {
  device: FleetDevice; busy: boolean; run: (work: () => Promise<unknown>) => Promise<void>; openDevice: (id: string) => void;
}) {
  const contact = device.last_contact;
  const maintenanceLabel = ({ ready: "Есть сохранённый контакт модуля", offline: "Контакт модуля устарел", blocked: "Обслуживание ограничено", needs_initial_patch: "Нужен начальный патч" })[device.maintenance.state];
  return <article className="helpnet-fleet-device">
    <header><Monitor size={18}/><div><button className="helpnet-fleet-device-name" onClick={() => openDevice(device.id)}>{deviceName(device)}</button>
      {device.description && <p>{device.description}</p>}<small>{device.company_path || device.company_name}</small></div>
      <span className="helpnet-fleet-badge">{device.notify_unread} оповещений</span></header>
    <dl><div><dt>Последний контакт</dt><dd>{date(contact?.at)}{contact && <small>{({ registration: "Регистрация", maintenance: "Модуль обслуживания", watch: "Наблюдение" })[contact.source]}</small>}</dd></div>
      <div><dt>Свободное место</dt><dd>{device.disk ? freeSpace(device.disk.free_bytes) : "Нет данных"}{device.disk && <small>Измерено {date(device.disk.observed_at)}</small>}</dd></div>
      <div><dt>Обслуживание</dt><dd>{maintenanceLabel}<small>Инвентарь: {date(device.maintenance.last_seen)}</small></dd></div>
      <div><dt>Наблюдение</dt><dd>{device.watch?.state === "active" ? `Назначено до ${date(device.watch.until)}` : "Нет активного поручения"}
        {device.watch?.last_ok != null && <small>Последняя проверка {date(device.watch.last_ok)}</small>}</dd></div></dl>
    {device.issues.length > 0 && <ul className="helpnet-fleet-issues">{device.issues.map((issue, index) => <li key={`${issue.code}:${index}`} data-severity={issue.severity}><AlertTriangle size={13}/>{issue.message}</li>)}</ul>}
    {device.maintenance_window && <p className="helpnet-fleet-window-note">{device.maintenance_window.scope === "company" ? "Окно компании" : "Окно ПК"}: оповещения приостановлены до {date(device.maintenance_window.until)}{device.maintenance_window.reason ? ` · ${device.maintenance_window.reason}` : ""}</p>}
    <footer><button onClick={() => openDevice(device.id)}>Открыть чат и обслуживание</button><span>Непрочитано: {device.unread}</span>
      <WindowEditor scope="device" id={device.id} until={device.device_window?.until ?? null} busy={busy} run={run}/></footer>
  </article>;
}

function DeviceStatus({ device }: { device: FleetDevice }) {
  const maintenance = ({ ready: "Контакт модуля сохранён", offline: "Контакт модуля устарел", blocked: "Обслуживание ограничено", needs_initial_patch: "Нужен начальный патч" })[device.maintenance.state];
  return <section className="helpnet-device-brief" aria-label="Контакт и состояние этого ПК">
    <p><span>Последний контакт</span><strong>{date(device.last_contact?.at)}</strong></p>
    <p><span>Обслуживание</span><strong>{maintenance}</strong></p>
    <p><span>Наблюдение</span><strong>{device.watch?.state === "active" ? `До ${date(device.watch.until)}` : "Нет активного поручения"}</strong></p>
    {device.issues.length > 0 && <ul className="helpnet-fleet-issues">{device.issues.map((issue, index) => <li key={`${issue.code}:${index}`} data-severity={issue.severity}><AlertTriangle size={13}/>{issue.message}</li>)}</ul>}
  </section>;
}

function Summary({ fleet, busy, run, openDevice }: {
  fleet: FleetSnapshot; busy: boolean; run: (work: () => Promise<unknown>) => Promise<void>; openDevice: (id: string) => void;
}) {
  const [company, setCompany] = useState("");
  const [search, setSearch] = useState("");
  const [filter, setFilter] = useState("all");
  const query = search.trim().toLocaleLowerCase();
  const devices = fleet.devices.filter(device => (!company || companyKey(device.company_id) === company)
    && (!query || [device.hostname, device.description, device.company_path].some(value => value?.toLocaleLowerCase().includes(query)))
    && (filter === "all" || filter === "issues" && device.issues.length > 0 || filter === "unknown" && !device.last_contact || filter === "stale" && isStale(device)));
  return <>
    <div className="helpnet-fleet-stats"><span><strong>{fleet.devices.length}</strong> компьютеров</span>
      <span><strong>{fleet.devices.filter(device => device.issues.length > 0).length}</strong> требуют внимания</span>
      <span><strong>{fleet.devices.reduce((sum, device) => sum + device.notify_unread, 0)}</strong> оповещений</span>
      <span><strong>{fleet.devices.filter(device => !device.last_contact).length}</strong> без данных о контакте</span></div>
    <section aria-label="Компании" className="helpnet-fleet-companies">{fleet.companies.map(item => <article key={companyKey(item.id)}>
      <button aria-pressed={company === companyKey(item.id)} onClick={() => setCompany(current => current === companyKey(item.id) ? "" : companyKey(item.id))}><Building2 size={17}/><strong>{item.name}</strong></button>
      <p>{item.device_count} ПК · {item.attention_count} требуют внимания</p><small>{item.stale_count} с устаревшим контактом · {item.notify_unread} оповещений</small>
      <WindowEditor scope="company" id={item.id} until={item.window_until} busy={busy} run={run}/>
    </article>)}</section>
    <div className="helpnet-fleet-filters"><label className="helpnet-fleet-search"><Search size={15}/><input aria-label="Поиск по сводке" placeholder="Имя, описание или компания" value={search} onChange={event => setSearch(event.target.value)}/></label>
      <select aria-label="Компания в сводке" value={company} onChange={event => setCompany(event.target.value)}><option value="">Все компании</option>{fleet.companies.map(item => <option key={companyKey(item.id)} value={companyKey(item.id)}>{item.name}</option>)}</select>
      <select aria-label="Фильтр состояния" value={filter} onChange={event => setFilter(event.target.value)}><option value="all">Все состояния</option><option value="issues">Есть проблемы</option><option value="stale">Устаревший контакт</option><option value="unknown">Контакт неизвестен</option></select>
    </div>
    <section aria-label="Состояние компьютеров" className="helpnet-fleet-devices">{devices.map(device => <DeviceCard key={device.id} device={device} busy={busy} run={run} openDevice={openDevice}/>)}</section>
    {!devices.length && <p className="helpnet-fleet-empty">По выбранным условиям компьютеров нет.</p>}
  </>;
}

function RolloutCard({ rollout, devices, busy, run, openDevice }: {
  rollout: UpdateRollout; devices: FleetDevice[]; busy: boolean; run: (work: () => Promise<unknown>) => Promise<void>; openDevice: (id: string) => void;
}) {
  const current = rollout.current;
  const device = devices.find(item => item.id === current?.device);
  const lastTarget = rollout.last_completed_target ?? (rollout.state === "completed" ? rollout.targets.at(-1) : null);
  const lastDevice = devices.find(item => item.id === lastTarget?.device);
  const terminal = rollout.state === "stopped" || rollout.state === "completed";
  const stopUnconfirmed = rollout.state === "stopped" && rollout.job && ["planned", "queued", "running", "cancel_requested"].includes(rollout.job.state);
  const expired = rollout.plan && rollout.plan.expires <= Date.now() / 1000;
  return <article className="helpnet-update-rollout" aria-label={`Раскатка ${rollout.id}`}>
    <header><div><strong>{rolloutLabels[rollout.state]}</strong><p>Шаг {Math.min(rollout.index + 1, rollout.total)} из {rollout.total} · создано {date(rollout.created)}</p></div>
      {(!terminal || stopUnconfirmed) && <button disabled={busy} onClick={() => void run(() => rolloutAction(rollout.id, "stop", {}))}>{stopUnconfirmed ? "Повторить запрос остановки" : "Остановить раскатку"}</button>}</header>
    {stopUnconfirmed && <p className="helpnet-fleet-error">Следующие шаги остановлены. Остановка текущего задания ПК ещё не подтверждена.</p>}
    <p className="helpnet-fleet-hash">Исходники: <code>{rollout.source_sha256}</code></p>
    {current && <p className="helpnet-update-current"><strong>{stageLabels[current.stage]}</strong><button onClick={() => openDevice(current.device)}>{device ? deviceName(device) : current.device}</button><span>{current.operations.map(operation => operationLabels[operation]).join(", ")}</span></p>}
    {rollout.error && <p role="alert" className="helpnet-fleet-error">{rollout.error}</p>}
    {rollout.plan && <section className="helpnet-update-plan" aria-label="Подготовленный план"><strong>Предпросмотр изменений</strong>
      <ul>{rollout.plan.actions.map((action, index) => <li key={index}>{operationLabels[action.operation]}: {({ update: "обновить из закреплённой поставки", repair: "применить оформление закреплённой поставки" } as Record<string, string>)[action.action] ?? action.action}</li>)}</ul>
      <p>Инвентарь #{rollout.plan.inventory_revision} · план действует до {date(rollout.plan.expires)}</p>
      <p className="helpnet-fleet-hash">SHA плана: <code>{rollout.plan.plan_sha}</code></p>
      <p className="helpnet-fleet-hash">SHA пакета: <code>{rollout.plan.package_sha256}</code></p>
      {expired && <p role="alert">Срок плана истёк. Применение недоступно.</p>}
    </section>}
    {rollout.job && <div className="helpnet-update-job"><MaintenanceJobStatus job={rollout.job}/></div>}
    {lastTarget && <section className="helpnet-update-last-step" aria-label="Последний завершённый этап раскатки">
      <p className="helpnet-update-current"><strong>Последний завершённый этап · {stageLabels[lastTarget.stage]}</strong>
        <button onClick={() => openDevice(lastTarget.device)}>{lastDevice ? deviceName(lastDevice) : lastTarget.device}</button>
        <span>{lastTarget.operations.map(operation => operationLabels[operation]).join(", ")}</span></p>
      {rollout.last_completed_job ? <MaintenanceJobStatus job={rollout.last_completed_job}/>
        : <p>Квитанция этого этапа недоступна в сохранённой истории.</p>}
    </section>}
    {!terminal && <div className="helpnet-update-actions">
      {rollout.state === "ready" && <button disabled={busy} onClick={() => void run(() => rolloutAction(rollout.id, "prepare", { index: rollout.index }))}>Подготовить план текущего шага</button>}
      {rollout.state === "preparing" && <button disabled={busy} onClick={() => void run(() => rolloutAction(rollout.id, "prepare", { index: rollout.index }))}>Проверить подготовку тем же запросом</button>}
      {rollout.state === "planned" && rollout.plan && <button disabled={busy || Boolean(expired)} onClick={() => void run(() => rolloutAction(rollout.id, "apply", { index: rollout.index, plan_sha: rollout.plan!.plan_sha }))}>Применить план на {device ? deviceName(device) : current?.device}</button>}
      <button disabled={busy || !rollout.can_advance} onClick={() => void run(() => rolloutAction(rollout.id, "advance", { index: rollout.index }))}>{rollout.receipt_observed_at == null ? "Проверить результат этапа" : "Завершить этап / следующий этап"}</button>
      {!rollout.can_advance && <small>{rollout.receipt_observed_at != null ? "Ждём свежие сведения ПК после квитанции." : "Проверка откроется после подтверждённого задания ПК."}</small>}
    </div>}
    <details className="helpnet-update-targets"><summary>Все шаги ({rollout.total})</summary><ol>{rollout.targets.map((target, index) => <li key={`${index}:${target.device}`} aria-current={index === rollout.index ? "step" : undefined}>
      {stageLabels[target.stage]} · {devices.find(item => item.id === target.device)?.hostname || target.device} · {target.operations.map(operation => operationLabels[operation]).join(", ")}</li>)}</ol></details>
  </article>;
}

function RolloutForm({ catalog, devices, companies, busy, run }: {
  catalog: UpdateCatalog; devices: FleetDevice[]; companies: FleetCompany[]; busy: boolean; run: (work: () => Promise<unknown>) => Promise<void>;
}) {
  const [lab, setLab] = useState("");
  const [pilot, setPilot] = useState("");
  const [company, setCompany] = useState("");
  const [group, setGroup] = useState<string[]>([]);
  const [operations, setOperations] = useState<UpdateOperation[]>(["module.update"]);
  const requestIds = useRef(new Map<string, string>());
  const groupChoices = devices.filter(device => companyKey(device.company_id) === company && device.id !== lab && device.id !== pilot);
  const selectedGroup = group.filter(id => groupChoices.some(device => device.id === id));
  const pilotValid = !pilot || pilot !== lab;
  const allowed = catalog.source_ready && catalog.source_sha256 && lab && operations.length > 0 && pilotValid && (!selectedGroup.length || pilot && company);
  const availableOperations = catalog.components.flatMap(component => component.operation ? [component.operation] : []);
  async function submit() {
    if (!allowed) return;
    const input = { source_sha256: catalog.source_sha256!, lab_device: lab, pilot_device: pilot || null,
      company_id: company ? JSON.parse(company) as string | null : null, group_devices: selectedGroup, operations };
    const key = JSON.stringify(input);
    if (!requestIds.current.has(key)) requestIds.current.set(key, crypto.randomUUID().replaceAll("-", ""));
    await run(() => createRollout({ ...input, request_id: requestIds.current.get(key)! }));
  }
  return <details className="helpnet-update-new"><summary><Download size={15}/> Новая поэтапная раскатка</summary>
    <form onSubmit={event => { event.preventDefault(); void submit(); }}>
      <p>Черновик последовательно проходит лабораторию, отдельный пилот и выбранную группу. Каждый шаг требует своего предпросмотра и применения.</p>
      <div className="helpnet-update-operations">{(["module.update", "branding.repair"] as UpdateOperation[]).map(operation => <label key={operation}><input type="checkbox" checked={operations.includes(operation)} disabled={busy || !availableOperations.includes(operation)} onChange={event => setOperations(previous => event.target.checked ? [...previous, operation] : previous.filter(value => value !== operation))}/>{operationLabels[operation]}</label>)}</div>
      <div className="helpnet-update-fields"><label>Лабораторный ПК<select aria-label="Лабораторный ПК" value={lab} disabled={busy} required onChange={event => setLab(event.target.value)}><option value="">Выберите ПК</option>{devices.map(device => <option key={device.id} value={device.id}>{deviceName(device)} · {device.company_name}</option>)}</select></label>
        <label>Пилотный ПК<select aria-label="Пилотный ПК" value={pilot} disabled={busy} onChange={event => setPilot(event.target.value)}><option value="">Без пилота (только лаборатория)</option>{devices.filter(device => device.id !== lab).map(device => <option key={device.id} value={device.id}>{deviceName(device)} · {device.company_name}</option>)}</select></label>
        <label>Компания группы<select aria-label="Компания раскатки" value={company} disabled={busy} onChange={event => { setCompany(event.target.value); setGroup([]); }}><option value="">Группа не выбрана</option>{companies.filter(item => item.id !== null).map(item => <option key={companyKey(item.id)} value={companyKey(item.id)}>{item.name}</option>)}</select></label></div>
      {company && <fieldset disabled={busy} className="helpnet-update-group"><legend>ПК группы · выбрано {selectedGroup.length} из 100</legend>{groupChoices.map(device => <label key={device.id}><input type="checkbox" checked={selectedGroup.includes(device.id)} disabled={!selectedGroup.includes(device.id) && selectedGroup.length >= 100} onChange={event => setGroup(previous => event.target.checked ? [...previous, device.id] : previous.filter(id => id !== device.id))}/>{deviceName(device)}</label>)}{!groupChoices.length && <p>В этой компании нет других ПК.</p>}</fieldset>}
      <p className="helpnet-update-policy">Модуль обновляется отдельным шагом перед оформлением. Обновление WireGuard и RustDesk по номеру версии здесь недоступно; ремонт открывается в карточке ПК.</p>
      {!pilotValid && <p role="alert">Лабораторный и пилотный ПК должны различаться.</p>}
      {selectedGroup.length > 0 && !pilot && <p role="alert">Для группы требуется отдельный пилотный ПК.</p>}
      <button disabled={busy || !allowed} type="submit">Создать черновик раскатки</button>
    </form>
  </details>;
}

function Updates({ catalog, fleet, busy, run, openDevice, scoped = false }: {
  catalog: UpdateCatalog; fleet: FleetSnapshot; busy: boolean; run: (work: () => Promise<unknown>) => Promise<void>; openDevice: (id: string) => void; scoped?: boolean;
}) {
  const [company, setCompany] = useState("");
  const [onlyUpdates, setOnlyUpdates] = useState(false);
  const devices = fleet.devices.filter(device => !company || companyKey(device.company_id) === company);
  return <>
    {!scoped && <><section className="helpnet-update-source"><ShieldCheck size={20}/><div><strong>{catalog.source_ready ? "Проверенные исходники доступны" : "Исходники не подтверждены — раскатка недоступна"}</strong>
      <p>Итог задания, исправность компонента и сравнение доступных версий показаны отдельно. Модуль сверяется по подтверждённому источнику, оформление — по сохранённой версии.</p>
      <p className="helpnet-fleet-hash">SHA-256: <code>{catalog.source_sha256 ?? "Нет данных"}</code></p>
      <ul>{catalog.release_notes.map((note, index) => <li key={index}>{note}</li>)}</ul></div></section>
    <section aria-label="Каталог компонентов" className="helpnet-update-catalog">{catalog.components.map(component => <article key={component.component}><strong>{component.title}</strong><p>{component.description}</p><small>Доступная версия: {component.available_version || "Нет данных"} · {component.comparison === "source" ? "Сверка источника" : component.comparison === "version" ? "Сверка версии" : "Сравнение недоступно"}</small></article>)}</section>
    <RolloutForm catalog={catalog} devices={fleet.devices} companies={fleet.companies} busy={busy} run={run}/>
    <section aria-label="Поэтапные раскатки" className="helpnet-update-rollouts">{catalog.rollouts.map(rollout => <RolloutCard key={rollout.id} rollout={rollout} devices={fleet.devices} busy={busy} run={run} openDevice={openDevice}/>)}</section>
    <div className="helpnet-fleet-filters"><select aria-label="Компания обновлений" value={company} onChange={event => setCompany(event.target.value)}><option value="">Все компании</option>{fleet.companies.map(item => <option key={companyKey(item.id)} value={companyKey(item.id)}>{item.name}</option>)}</select>
      <label><input type="checkbox" checked={onlyUpdates} onChange={event => setOnlyUpdates(event.target.checked)}/> Только требующие внимания</label></div></>}
    <section aria-label="Версии на компьютерах" className="helpnet-update-devices">{devices.map(device => {
      const status = catalog.devices.find(item => item.device === device.id);
      if (onlyUpdates && status?.components.every(component => component.state === "current")) return null;
      return <details key={device.id} className="helpnet-update-device" open={scoped || undefined}>
        <summary className="helpnet-update-device-summary"><ChevronRight size={15} aria-hidden="true"/>
          <strong>{deviceName(device)}</strong><span>{device.company_path || device.company_name}</span>
          <button type="button" onClick={event => { event.preventDefault(); event.stopPropagation(); openDevice(device.id); }}>Открыть ПК / ремонт</button>
        </summary>
        {device.maintenance.job && <section className="helpnet-update-direct-job" aria-label={`Последнее обслуживание ${deviceName(device)}`}>
          <p>Последнее задание обслуживания этого ПК · создано {date(device.maintenance.job.created)}. Учитывается отдельно от истории раскаток.</p>
          <MaintenanceJobStatus job={device.maintenance.job}/>
        </section>}
        <div className="helpnet-update-table-wrap"><table><thead><tr><th>Компонент</th><th>Установлено</th><th>Доступно</th><th>Исправность</th><th>Сравнение версий</th></tr></thead><tbody>{catalog.components.map(component => {
          const item = status?.components.find(value => value.component === component.component);
          const installed = device.maintenance.components.find(value => value.component === component.component);
          const comparison = item?.comparison ?? component.comparison;
          const comparisonLabel = comparison === "unavailable"
            ? installed && installed.status !== "unknown" ? "Сравнение версий недоступно" : "Нет инвентаря; сравнение версий недоступно"
            : item ? updateLabels[item.state] : "Нет данных для сравнения";
          return <tr key={component.component}><th scope="row">{component.title || componentLabels[component.component] || component.component}</th><td>{item?.installed_version || installed?.version || "Нет данных"}</td><td>{item?.available_version || "Нет данных"}</td>
            <td>{installed ? healthLabels[installed.status] ?? installed.status : "Нет инвентаря"}<small>{installed ? `Сведения модуля: ${date(device.maintenance.last_seen)}` : "Модуль ещё не передал сведения о компоненте"}</small></td>
            <td data-state={item?.state ?? "unknown"}>{comparisonLabel}{item?.reason && <small>{item.reason}</small>}</td></tr>;
        })}</tbody></table></div></details>;
    })}</section>
  </>;
}

export function HelpnetFleet({ mode, openDevice, deviceId }: { mode: "summary" | "updates"; openDevice: (id: string) => void; deviceId?: string }) {
  const [fleet, setFleet] = useState<FleetSnapshot | null>(null);
  const [catalog, setCatalog] = useState<UpdateCatalog | null>(null);
  const [actionError, setActionError] = useState("");
  const [busy, setBusy] = useState(false);
  const mounted = useRef(false);
  const inFlight = useRef(false);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const load = useCallback(async (signal: AbortSignal) => {
    const [nextFleet, nextCatalog] = await Promise.all([fetchFleet({ signal }), mode === "updates" ? fetchUpdateCatalog({ signal }) : Promise.resolve(null)]);
    if (!deviceId) return { fleet: nextFleet, catalog: nextCatalog };
    return { fleet: { ...nextFleet, devices: nextFleet.devices.filter(device => device.id === deviceId), companies: [] },
      catalog: nextCatalog ? { ...nextCatalog, devices: nextCatalog.devices.filter(device => device.device === deviceId), rollouts: [] } : null };
  }, [mode, deviceId]);
  const { data, refreshing, error: refreshError, refreshedAt, refresh } = useHelpnetRefresh(load, 600_000);
  const error = refreshError ? "Не удалось обновить сохранённые данные. " + refreshError : "";
  const loading = !data && refreshing;
  useEffect(() => { if (data) { setFleet(data.fleet); setCatalog(data.catalog); } }, [data]);
  async function run(work: () => Promise<unknown>) {
    if (inFlight.current) return;
    inFlight.current = true; setBusy(true); setActionError("");
    try { await work(); }
    catch (cause) {
      if (mounted.current) setActionError(cause instanceof ApiError && cause.status < 500
        ? "Действие отклонено. " + errorText(cause)
        : "Результат действия не подтверждён. Обновите состояние перед следующим действием. " + errorText(cause));
    } finally {
      inFlight.current = false;
      if (mounted.current) { setBusy(false); void refresh(); }
    }
  }
  return <div className="helpnet-fleet">
    <header className="helpnet-fleet-heading"><div><h2>{deviceId ? mode === "summary" ? "Сводка этого ПК" : "Обновления этого ПК" : mode === "summary" ? "Сводка по компаниям" : "Центр обновлений"}</h2><p>Сохранённые данные на {date(mode === "updates" ? catalog?.as_of : fleet?.as_of)}. Автообновление — раз в 10 минут.</p></div>
      <div className="helpnet-refresh-status"><button className="helpnet-refresh-button" disabled={refreshing} onClick={() => void refresh()} aria-label="Обновить сводку" aria-busy={refreshing}><RefreshCw size={15} className={refreshing ? "animate-spin" : ""}/> {refreshing ? "Обновляем…" : "Обновить"}</button>
        <span role="status">{refreshing ? "Получаем сохранённые сведения сервера…" : refreshError ? "Обновление не удалось." : refreshedAt ? `Данные проверены ${refreshedAt.toLocaleTimeString()}` : ""}</span></div></header>
    {error && <p role="alert" className="helpnet-fleet-error">{error}{fleet && " Показан предыдущий снимок."}</p>}
    {actionError && <p role="alert" className="helpnet-fleet-error">{actionError}</p>}
    {busy && <p role="status"><Loader2 size={14} className="animate-spin"/> Выполняем запрос…</p>}
    {loading && !fleet && <p role="status"><Loader2 size={16} className="animate-spin"/> Загружаем сохранённые данные…</p>}
    {mode === "summary" && deviceId && <div key={deviceId}>{fleet?.devices.filter(device => device.id === deviceId).map(device => <DeviceStatus key={device.id} device={device}/>)}
      <HelpnetInventory deviceId={deviceId} onMaintenance={() => openDevice(deviceId)}/></div>}
    {fleet && (mode === "summary" ? !deviceId && <Summary fleet={fleet} busy={busy} run={run} openDevice={openDevice}/>
      : catalog && <Updates catalog={catalog} fleet={fleet} busy={busy} run={run} openDevice={openDevice} scoped={Boolean(deviceId)}/>)}
    {deviceId && fleet && !fleet.devices.length && <p>Сохранённый статус контакта этого ПК пока недоступен.</p>}
  </div>;
}

import { useEffect, useRef, useState } from "react";
import { helpnetRequest as request } from "../api/helpnet";
import { ApiError } from "../api/client";
import type { MetricInterface, MetricStore, NetworkMetricIntent, NetworkMetricOperation } from "../api/helpnetNetworkMetric";
import type { MaintenanceJob, MaintenancePlan, MaintenanceState } from "./HelpnetMaintenance";
import "./HelpnetNetworkMetric.css";

type MetricPlan = MaintenancePlan & {request_id: string; network_metric: NetworkMetricIntent; network_metric_snapshot: MetricInterface};
const terminal = ["verified", "failed", "cancelled", "expired"];
const metricOperations = ["network.metric.set", "network.metric.restore"] as const;
const hash = /^[a-f0-9]{64}$/;
const explainStore = (store: MetricStore, active = false) => store.automatic === null ? "По умолчанию — явные значения не сохранены"
  : store.automatic === "Enabled" ? active ? `Автоматически (сейчас ${store.metric})` : "Автоматически" : `Вручную: ${store.metric}`;
const date = (value: number) => new Date(value * 1000).toLocaleString();
function validLan(value: string) {
  if (!/^(?:0|[1-9]\d{0,2})(?:\.(?:0|[1-9]\d{0,2})){3}$/.test(value)) return false;
  const parts = value.split(".").map(Number);
  return parts.every(part => part <= 255) && parts[0] > 0 && parts[0] !== 127 && parts[0] < 224;
}
const sameIntent = (a: NetworkMetricIntent | undefined, b: NetworkMetricIntent) => a &&
  a.version === b.version && a.interface_guid === b.interface_guid && a.address_family === b.address_family &&
  a.lan_server_ipv4 === b.lan_server_ipv4 && a.target_metric === 1 && a.expected_fingerprint === b.expected_fingerprint && a.change_id === b.change_id;

export function HelpnetNetworkMetric({ deviceId, state, job, disabled, refreshList, onJobChange, onBridge, onBusyChange }: {
  deviceId: string; state: MaintenanceState; job: MaintenanceJob | null; disabled: boolean;
  refreshList: () => Promise<boolean> | void; onJobChange: (job: MaintenanceJob) => void; onBridge: () => void;
  onBusyChange?: (busy: boolean) => void;
}) {
  const rows = state.network_metric?.version === 1 ? state.network_metric.interfaces : [];
  const [guid, setGuid] = useState("");
  const [lan, setLan] = useState("");
  const [plan, setPlan] = useState<MetricPlan | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const flight = useRef(false);
  const mounted = useRef(true);
  const requests = useRef(new Map<string, string>());
  const storageKey = `helpnet:network-metric:requests:${deviceId}`;
  useEffect(() => {
    mounted.current = true;
    try {
      const values: unknown = JSON.parse(localStorage.getItem(storageKey) ?? "[]");
      if (Array.isArray(values) && values.length <= 32) for (const entry of values) {
        if (Array.isArray(entry) && entry.length === 2 && typeof entry[0] === "string" && entry[0].length < 1024 && /^[a-f0-9]{32}$/.test(entry[1])) requests.current.set(entry[0], entry[1]);
      }
    } catch { /* Storage is optional; server request identity remains immutable. */ }
    return () => { mounted.current = false; };
  }, [storageKey]);
  useEffect(() => {
    if (!flight.current && job && terminal.includes(job.state)) {
      setPlan(null); requests.current.clear();
      try { localStorage.removeItem(storageKey); } catch { /* Optional local persistence. */ }
    }
  }, [job?.id, job?.state, storageKey]);
  const selected = rows.find(row => row.interface_guid === guid);
  const ownJob = job?.network_metric && job.operations.length === 1 && metricOperations.some(operation => operation === job.operations[0]) ? job : null;
  const recoveredPlan = ownJob?.state === "planned" && ownJob.network_metric_snapshot ? ownJob : null;
  const preview = plan ?? recoveredPlan;
  const blocked = Boolean(job && !terminal.includes(job.state));
  const sourceConfirmed = state.source_ready && Boolean(state.source_manifest_sha256 && hash.test(state.source_manifest_sha256) &&
    state.module_source_sha256 === state.source_manifest_sha256);
  const supported = metricOperations.every(operation => state.capabilities.includes(operation));
  const usable = sourceConfirmed && supported && rows.length > 0;
  const locked = disabled || busy || blocked;
  const canPreview = !locked && usable && selected && validLan(lan.trim());
  const previewCurrent = preview && (!job || job.id === preview.id && job.state === "planned" || terminal.includes(job.state));
  const expired = Boolean(preview && preview.expires <= Date.now() / 1000);

  async function action(work: () => Promise<void>) {
    if (flight.current) return;
    flight.current = true; setBusy(true); setError(""); onBusyChange?.(true);
    try { await work(); }
    catch (value) {
      if (mounted.current) setError(value instanceof Error && value.name === "AbortError"
        ? "Ответ не получен. Обновите состояние; повтор предпросмотра использует тот же запрос, применение не повторяется автоматически."
        : value instanceof Error ? value.message : String(value));
      if (value instanceof ApiError && value.status === 410) {
        requests.current.clear();
        try { localStorage.removeItem(storageKey); } catch { /* Optional local persistence. */ }
      }
    } finally {
      flight.current = false;
      if (mounted.current) { setBusy(false); onBusyChange?.(false); void refreshList(); }
    }
  }
  async function prepare(operation: NetworkMetricOperation) {
    if (!selected) return;
    const parameters: NetworkMetricIntent = {version: 1, interface_guid: selected.interface_guid, address_family: "IPv4",
      lan_server_ipv4: lan.trim(), target_metric: 1, expected_fingerprint: selected.fingerprint,
      ...(operation === "network.metric.restore" && selected.change_id ? {change_id: selected.change_id} : {})};
    const key = JSON.stringify([operation, parameters]);
    let request_id = requests.current.get(key);
    if (!request_id) {
      request_id = crypto.randomUUID().replaceAll("-", "");
      requests.current.set(key, request_id);
      if (requests.current.size > 32) requests.current.delete(requests.current.keys().next().value!);
      try { localStorage.setItem(storageKey, JSON.stringify([...requests.current])); } catch { /* Optional local persistence. */ }
    }
    const result = await request<MetricPlan>(`/api/helpnet/devices/${deviceId}/maintenance/plan`, {method: "POST", timeoutMs: 240_000,
      body: {request_id, operations: [operation], network_metric: parameters}});
    if (result.device !== deviceId || result.operations.length !== 1 || result.operations[0] !== operation ||
        !sameIntent(result.network_metric, parameters) || result.network_metric_snapshot?.interface_guid !== selected.interface_guid ||
        !hash.test(result.plan_sha) || !Number.isFinite(result.expires)) throw new Error("Ответ не соответствует выбранному ПК и сетевому действию.");
    if (mounted.current) setPlan({...result, request_id});
  }
  async function apply() {
    if (!preview?.network_metric) return;
    const result = await request<MaintenanceJob>(`/api/helpnet/devices/${deviceId}/maintenance/apply`, {method: "POST",
      body: {request_id: preview.request_id, plan_sha: preview.plan_sha}});
    if (result.device !== deviceId || result.id !== preview.id || result.request_id !== preview.request_id ||
        !sameIntent(result.network_metric, preview.network_metric)) throw new Error("Результат применения не соответствует исходному плану.");
    if (mounted.current) { setPlan(null); onJobChange(result); }
  }

  return <section className="helpnet-network-metric" aria-label="Метрика физического LAN IPv4">
    <h4>Метрика физического LAN IPv4</h4>
    <p>Отдельное действие SYSTEM: метрика 1 только выбранного LAN-интерфейса IPv4, в текущем и сохранённом состоянии Windows.</p>
    {!sourceConfirmed || !supported ? <div role="status">
      <p>Сначала обновите модуль обслуживания и дождитесь свежего подтверждения исходника и LAN-интерфейсов от этого ПК.</p>
      <button type="button" disabled={locked || !state.credential_ready || !state.source_ready} onClick={onBridge}>Выбрать обновление модуля</button>
      <p className="helpnet-maintenance-muted">После выбора подготовьте и подтвердите обычный план обновления модуля выше. Это ещё не изменяет сетевую метрику.</p>
    </div> : rows.length === 0 && <p role="status">Модуль пока не подтвердил физические LAN-интерфейсы. Обновите состояние.</p>}
    <label>Физический LAN-интерфейс<select aria-label="Физический LAN-интерфейс" value={guid} disabled={locked || !usable} onChange={event => {setGuid(event.target.value); setPlan(null);}}>
      <option value="">Выберите интерфейс</option>{rows.map(row => <option value={row.interface_guid} key={row.interface_guid}>{row.name} · {row.ipv4.join(", ") || "IPv4 не назначен"}</option>)}
    </select></label>
    <label>IPv4 сервера в LAN<input aria-label="IPv4 сервера в LAN" value={lan} placeholder="Например, 192.168.1.10" disabled={locked || !usable}
      onChange={event => {setLan(event.target.value); setPlan(null);}} inputMode="decimal" autoComplete="off"/></label>
    {selected && <dl><dt>Текущее состояние</dt><dd>{explainStore(selected.active, true)}</dd><dt>Сохранённое состояние</dt><dd>{explainStore(selected.persistent)}</dd>
      {selected.original && <><dt>Сохранённое состояние до нашего изменения</dt><dd>Текущее: {explainStore(selected.original.active, true)}; постоянное: {explainStore(selected.original.persistent)}</dd></>}</dl>}
    <p className="helpnet-maintenance-muted">Модуль заново проверит маршрут к этому IPv4 перед записью. Показаны последние сведения ПК; живой маршрут ещё не проверен.</p>
    <div className="helpnet-maintenance-actions">
      <button type="button" disabled={!canPreview} onClick={() => void action(() => prepare("network.metric.set"))}>Предпросмотр метрики 1</button>
      <button type="button" disabled={!canPreview || !selected?.change_id || !selected.original} onClick={() => void action(() => prepare("network.metric.restore"))}>Предпросмотр возврата метрики</button>
    </div>
    {preview && previewCurrent && preview.network_metric && preview.network_metric_snapshot && <section className="helpnet-maintenance-plan" aria-label="План сетевой метрики">
      <strong>{preview.operations[0] === "network.metric.restore" ? "Вернуть прежнюю метрику" : "Установить метрику 1"}</strong>
      <p>Интерфейс: {preview.network_metric_snapshot.name} · {preview.network_metric_snapshot.ipv4.join(", ")}</p>
      <p>LAN-сервер: {preview.network_metric.lan_server_ipv4}; только IPv4.</p>
      <p>До изменения: текущее — {explainStore(preview.network_metric_snapshot.active, true)}; сохранённое — {explainStore(preview.network_metric_snapshot.persistent)}.</p>
      {preview.operations[0] === "network.metric.restore" && preview.network_metric_snapshot.original && <p>Вернуть: текущее — {explainStore(preview.network_metric_snapshot.original.active, true)}; сохранённое — {explainStore(preview.network_metric_snapshot.original.persistent)}. Возвращается режим метрики; Windows может сохранить явную автоматическую настройку.</p>}
      <p>Действует до {date(preview.expires)}{expired ? " — срок истёк" : ""}.</p>
      <button type="button" disabled={busy || disabled || !usable || !previewCurrent || expired} onClick={() => void action(apply)}>Применить сетевой план</button>
    </section>}
    {busy && <p role="status">Ожидаем ответ сервера…</p>}
    {error && <p role="alert">{error}</p>}
  </section>;
}

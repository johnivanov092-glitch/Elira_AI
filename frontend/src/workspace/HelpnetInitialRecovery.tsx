import { useEffect, useRef, useState } from "react";
import { normalizeError } from "../api/client";
import { helpnetRequest } from "../api/helpnet";
import type { MaintenanceJob } from "./HelpnetMaintenance";

type RecoveryReport = Record<string, unknown> & {
  protocol: 3 | 4; origin: "operator_attestation"; hostname: string;
  job_id: string; request_id: string; observed_at: number; native_exit_code: number;
  previous_initial_request_id?: string;
};

export function HelpnetInitialRecovery({ device, hostname, job, onChanged }: {
  device: string; hostname: string; job: MaintenanceJob | null; onChanged: () => void;
}) {
  const [report, setReport] = useState<RecoveryReport | null>(null);
  const [diagnostic, setDiagnostic] = useState<{ stage: string; code: string } | null>(null);
  const [confirmed, setConfirmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const generation = useRef(0);
  useEffect(() => { generation.current++; setReport(null); setDiagnostic(null); setConfirmed(false); setMessage(""); setBusy(false); }, [device, job?.id]);
  const eligible = job?.download_kind === "initial_patch" && job.attempt === 0 && job.receipts.length === 0
    && ["awaiting_receipt", "cancel_requested", "unconfirmed"].includes(job.state);
  if (!eligible || !job) return null;
  const selectedJob = job;

  async function read(file: File | undefined) {
    const current = generation.current;
    setReport(null); setDiagnostic(null); setConfirmed(false); setMessage("");
    if (!file) return;
    try {
      if (file.size > 65_536) throw new Error("Отчёт Helpnet слишком большой.");
      const value: unknown = JSON.parse(await file.text());
      if (generation.current !== current) return;
      if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("Неверный формат отчёта Helpnet.");
      const candidate = value as Record<string, unknown>;
      if (candidate.protocol === 1 && candidate.kind === "helpnet-recovery-diagnostic") {
        if (typeof candidate.hostname !== "string" || candidate.hostname.toLocaleLowerCase() !== hostname.toLocaleLowerCase()
          || candidate.device !== device && candidate.device !== null
          || candidate.operator_attestation !== false || candidate.installer_executed !== false || candidate.network_requests !== 0
          || typeof candidate.stage !== "string" || !/^[a-z_]{1,48}$/.test(candidate.stage)
          || typeof candidate.code !== "string" || !/^[a-z_]{1,48}$/.test(candidate.code)) {
          throw new Error("Диагностический отчёт не соответствует выбранному ПК или безопасному формату.");
        }
        setDiagnostic({ stage: candidate.stage, code: candidate.code });
        return;
      }
      const partial = candidate.protocol === 3 && candidate.reason === "metadata_update_failed";
      const preflight = candidate.protocol === 4 && candidate.reason === "metadata_recovery_preflight_failed" && candidate.phase === "prepared"
        && typeof candidate.previous_initial_request_id === "string" && /^[a-f0-9]{32}$/.test(candidate.previous_initial_request_id)
        && candidate.previous_initial_request_id !== selectedJob.request_id;
      if ((!partial && !preflight) || candidate.origin !== "operator_attestation"
        || candidate.job_id !== selectedJob.id || candidate.request_id !== selectedJob.request_id
        || typeof candidate.hostname !== "string" || candidate.hostname.toLocaleLowerCase() !== hostname.toLocaleLowerCase()
        || typeof candidate.native_exit_code !== "number" || !Number.isInteger(candidate.native_exit_code) || candidate.native_exit_code === 0
        || typeof candidate.observed_at !== "number" || !Number.isFinite(candidate.observed_at)) {
        throw new Error("Отчёт относится к другому ПК, заданию или виду отказа.");
      }
      setReport(candidate as RecoveryReport);
    } catch (error) { if (generation.current === current) setMessage(error instanceof Error ? error.message : normalizeError(error, 0)); }
  }

  async function finish() {
    if (!report || !confirmed || busy) return;
    const current = generation.current;
    setBusy(true); setMessage("");
    try {
      const route = report.protocol === 4 ? "partial-initial-preflight-failure-resolution" : "partial-initial-failure-resolution";
      const result = await helpnetRequest<{ protocol?: number; device?: string; job_id?: string; state: string; origin: string }>(`/api/helpnet/devices/${device}/maintenance/${route}`, {
        method: "POST", body: report, timeoutMs: 30_000,
      });
      if (generation.current !== current) return;
      if (result.state !== "failed" || result.origin !== "operator_attestation") throw new Error("Завершение попытки не подтверждено сервером.");
      if (report.protocol === 4 && (result.protocol !== 4 || result.device !== device || result.job_id !== selectedJob.id)) throw new Error("Ответ сервера относится к другому отчёту или заданию.");
      setMessage("Неудачная попытка сохранена. Для следующей установки нужна отдельная выдача исправленного пакета.");
      setReport(null); setConfirmed(false); onChanged();
    } catch (error) { if (generation.current === current) setMessage(error instanceof Error ? error.message : normalizeError(error, 0)); }
    finally { if (generation.current === current) setBusy(false); }
  }

  return <details className="helpnet-maintenance">
    <summary>Восстановление попытки</summary>
    <p>Если установщик завершился ошибкой на этапе метаданных, откройте новый Helpnet-Setup.exe на этом ПК и нажмите «Сохранить отчёт об отказе». Ввод кода и повтор установки для отчёта не нужны.</p>
    <label>Отчёт этого ПК <input type="file" accept=".json,application/json" disabled={busy}
      onChange={event => { void read(event.target.files?.[0]); event.target.value = ""; }}/></label>
    {report && <>
      <p>{report.hostname} · проверено {new Date(report.observed_at * 1000).toLocaleString()} · код процесса {report.native_exit_code}</p>
      {report.protocol === 4 && <p>Отказ предварительной проверки повторного обновления. Прежний журнал и ключ сохраняются; установка не подтверждена.</p>}
      <label><input type="checkbox" checked={confirmed} disabled={busy} onChange={event => setConfirmed(event.target.checked)}/>
        Подтверждаю завершение этой попытки с ошибкой по загруженному отчёту</label>
    </>}
    {diagnostic && <p role="status">Диагностика: этап {diagnostic.stage}, код {diagnostic.code}. Диагностический отчёт не разрешает новую установку.</p>}
    <div className="helpnet-maintenance-actions"><button disabled={!report || !confirmed || busy} onClick={() => void finish()}>
      {busy ? "Проверяю отчёт…" : "Завершить неудачную попытку"}</button></div>
    {!report && <p className="helpnet-maintenance-muted">Сначала загрузите отчёт об отказе из Helpnet-Setup.exe для этого ПК и задания.</p>}
    {report && !confirmed && <p className="helpnet-maintenance-muted">Подтвердите завершение попытки по загруженному отчёту.</p>}
    <p className="helpnet-maintenance-muted">Сервер сверяет исходный пакет и задание. Отчёт оператора сохраняется отдельно от клиентской квитанции; успешная установка им не подтверждается.</p>
    {message && <p role="status">{message}</p>}
  </details>;
}

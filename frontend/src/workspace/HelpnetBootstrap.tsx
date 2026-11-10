import { useCallback, useEffect, useRef, useState } from "react";
import { Download } from "lucide-react";
import {
  HELPNET_TRANSPORT, fetchHelpnetBootstrap, issueHelpnetBootstrap,
  replaceHelpnetBootstrap, revokeHelpnetBootstrap,
  type HelpnetBootstrapIssue, type HelpnetBootstrapResult, type HelpnetBootstrapState,
} from "../api/helpnet";
import { DownloadLink } from "../components/DownloadLink";
import type { MaintenanceDeviceFields, MaintenanceJob } from "./HelpnetMaintenance";
import { useHelpnetRefresh } from "./useHelpnetRefresh";

const newRequestId = () => crypto.randomUUID().replaceAll("-", "");
const date = (value: number) => new Date(value * 1000).toLocaleString();
const codePattern = /^[0-7][0-9A-HJKMNP-TV-Z]{4}(?:-[0-9A-HJKMNP-TV-Z]{5}){3}-[0-9A-HJKMNP-TV-Z]{6}$/;
const terminalJobs = ["verified", "failed", "cancelled", "expired"];
const scopeLabels: Record<string, string> = { "registration.refresh": "Регистрация", "module.update": "Модуль обслуживания" };
const issueLabels: Record<HelpnetBootstrapIssue["state"], string> = {
  issued: "Код выдан — установка ещё не началась",
  claimed: "Код принят установщиком — результат ещё не подтверждён",
  expired: "Срок кода истёк",
  revoked: "Код отозван — доступ к ПК не удалён",
};
const errorText = (error: unknown) => error instanceof Error ? error.message : String(error);

export function HelpnetInstallerDownload() {
  return <div className="helpnet-installer-download">
    <DownloadLink name="Helpnet-Setup.exe" url="/api/helpnet/maintenance/bootstrap-installer"
      transport={HELPNET_TRANSPORT} aria-label="Скачать Helpnet-Setup.exe">
      <Download size={15}/>Скачать патч Helpnet (Helpnet-Setup.exe)
    </DownloadLink>
  </div>;
}

export function HelpnetBootstrap({ device, job, refreshList }: {
  device: MaintenanceDeviceFields & { id: string; vpn_removal: string | null; hostname?: string | null; display_name?: string; label?: string };
  job: MaintenanceJob | null; refreshList: () => Promise<boolean> | void;
}) {
  const allowed = device.registration_active && device.vpn_removal === null;
  const mutationEpoch = useRef(0);
  const pending = useRef(false);
  const mounted = useRef(true);
  const requestIds = useRef(new Map<string, string>());
  const [metadata, setMetadata] = useState<HelpnetBootstrapState | null>(null);
  const [secret, setSecret] = useState<{ issue: string; code: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [now, setNow] = useState(() => Date.now() / 1000);
  const load = useCallback(async (signal: AbortSignal) => {
    const epoch = mutationEpoch.current;
    return { state: await fetchHelpnetBootstrap(device.id, signal), epoch };
  }, [device.id]);
  const snapshot = useHelpnetRefresh(load, 600_000, allowed);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  useEffect(() => {
    if (snapshot.data && snapshot.data.epoch === mutationEpoch.current && !pending.current) setMetadata(snapshot.data.state);
  }, [snapshot.data]);
  const issue = metadata?.issue ?? null;
  const expired = issue?.state === "issued" && now >= issue.expires_at;
  const matchingJob = issue && job?.id === issue.job_id ? job : null;
  const unresolved = Boolean(job && !terminalJobs.includes(job.state));
  const ready = device.maintenance.protocol === 1 && device.maintenance.source_ready;
  const expectedScope = device.maintenance.credential_ready ? ["module.update"] : ["registration.refresh", "module.update"];
  const reusableJob = !issue && job?.device === device.id && job.state === "awaiting_receipt" && job.attempt === 0
    && job.expires > now && job.receipts.length === 0 && /^[a-f0-9]{32}$/.test(job.request_id)
    && job.download_kind === (device.maintenance.credential_ready ? "recovery" : "initial_patch")
    && job.operations.join(",") === expectedScope.join(",");
  useEffect(() => {
    setNow(Date.now() / 1000);
    if (issue?.state !== "issued") return;
    const timer = window.setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => window.clearInterval(timer);
  }, [issue?.id, issue?.state]);
  useEffect(() => {
    if (!allowed || !issue || issue.state !== "issued" || expired || secret?.issue !== issue.id) setSecret(null);
  }, [allowed, issue?.id, issue?.state, expired, secret?.issue]);

  function requestId(key: string) {
    if (!requestIds.current.has(key)) requestIds.current.set(key, newRequestId());
    return requestIds.current.get(key)!;
  }
  async function action(work: () => Promise<HelpnetBootstrapResult>) {
    if (pending.current) return;
    pending.current = true; mutationEpoch.current++; setBusy(true); setError(""); setNotice(""); setSecret(null);
    try {
      const result = await work();
      if (!mounted.current) return;
      setMetadata({ protocol: result.protocol, issue: result.issue });
      if (result.code !== undefined) {
        if (!result.issue || !codePattern.test(result.code)) throw new Error("Сервер вернул некорректный код. Обновите состояние и замените неиспользованный код.");
        setSecret({ issue: result.issue.id, code: result.code });
      } else {
        setSecret(null);
        if (result.issue?.state === "issued") setNotice("Код уже выдан и повторно не показывается. При необходимости замените неиспользованный код для того же пакета.");
      }
    } catch (cause) {
      if (mounted.current) setError(cause !== null && typeof cause === "object" && "name" in cause && cause.name === "AbortError"
        ? "Ответ не получен в срок. Выдача кода не подтверждена; обновите состояние. Автоматического повтора нет."
        : errorText(cause));
    } finally {
      pending.current = false;
      if (mounted.current) { setBusy(false); void snapshot.refresh(); void refreshList(); }
    }
  }
  async function copy() {
    if (!secret || !issue || secret.issue !== issue.id || expired || issue.state !== "issued") return;
    setNotice(""); setError("");
    try { await navigator.clipboard.writeText(secret.code); if (mounted.current) setNotice("Код скопирован."); }
    catch { if (mounted.current) setError("Не удалось скопировать код. Выделите и скопируйте его вручную."); }
  }
  // With the module on line every repair runs remotely; the code is the fallback for a PC whose module is absent or
  // silent (owner's decision 11.11.2026). A live code or a prepared package keeps the block visible.
  const liveIssue = Boolean(issue && (issue.state === "claimed" || issue.state === "issued" && !expired));
  if (!allowed || device.maintenance.state === "ready" && !liveIssue && !reusableJob) return null;
  const target = device.hostname || device.display_name || device.label || device.id;
  const completed = matchingJob && terminalJobs.includes(matchingJob.state);
  const unclaimedJob = matchingJob?.state === "awaiting_receipt" && matchingJob.attempt === 0;
  const issueBlocks = issue && !completed && (issue.state === "claimed" || issue.state === "issued" && !expired);
  const status = matchingJob?.state === "verified" ? "Установка подтверждена сервером"
    : matchingJob?.state === "failed" ? matchingJob.error === "operator_closed" ? "Задание закрыто оператором — можно выдать новый код" : "Установка завершилась ошибкой"
    : matchingJob?.state === "unconfirmed" ? "Результат установки не подтверждён — повторный запуск заблокирован"
    : issue ? expired ? issueLabels.expired : issueLabels[issue.state] : "";
  return <section className="helpnet-bootstrap helpnet-maintenance-plan" aria-label="Одноразовый код установки">
    <strong>Патч подключённого ПК по одноразовому коду</strong>
    <p>ПК: {target}.</p>
    {issue && <p className="helpnet-bootstrap-issued-scope">Выданный код: {issue.kind === "initial_patch" ? "начальный патч" : "восстановление"}. Действия: {issue.operations.map(operation => scopeLabels[operation] ?? operation).join(", ")}. VPN и RustDesk сохраняются.</p>}
    <p className="helpnet-maintenance-muted helpnet-bootstrap-next-scope">Состав следующего патча сервер определит по сохранённому состоянию ПК. После выдачи кода здесь появится точный список действий.</p>
    <p className="helpnet-maintenance-muted">На этом ПК уже должен работать VPN Helpnet. Запустите Helpnet-Setup.exe от администратора (UAC) и введите код. Код действует до 15 минут; выдача и ввод кода ещё не подтверждают установку.</p>
    {reusableJob && <p>Код будет выдан для уже подготовленного пакета. Задание, пакет и срок действия сохраняются.</p>}
    <button disabled={busy || snapshot.refreshing || !metadata || !ready || unresolved && !reusableJob || Boolean(issueBlocks)}
      onClick={() => void action(() => issueHelpnetBootstrap(device.id, reusableJob ? job!.request_id : requestId("issue:" + (job?.id ?? "new"))))}>Выдать одноразовый код</button>
    {issue && <>
      <p role="status">{status}</p>
      <p className="helpnet-maintenance-muted">Код действует до {date(issue.expires_at)}. Пакет действует до {date(issue.package_expires_at)}.</p>
      {secret?.issue === issue.id && !expired && issue.state === "issued" ? <>
        <input className="helpnet-bootstrap-code" aria-label="Одноразовый код" readOnly autoComplete="off" spellCheck={false} value={secret.code}/>
        <div className="helpnet-maintenance-actions"><button disabled={busy} onClick={() => void copy()}>Скопировать код</button>
          <button onClick={() => { setSecret(null); setNotice("Код скрыт и повторно не показывается."); }}>Скрыть код</button></div>
      </> : issue.state === "issued" && !expired && <p className="helpnet-maintenance-muted">Код повторно не показывается. Можно заменить неиспользованный код для того же пакета.</p>}
      <div className="helpnet-maintenance-actions">
        {issue.can_replace && <button disabled={busy || !ready || !unclaimedJob} onClick={() => void action(() => replaceHelpnetBootstrap(device.id, issue.id, requestId("replace:" + issue.id)))}>Заменить неиспользованный код</button>}
        {issue.can_revoke && <button disabled={busy || !unclaimedJob} onClick={() => void action(() => revokeHelpnetBootstrap(device.id, issue.id))}>Отозвать неиспользованный код</button>}
      </div>
      {issue.can_replace && <p className="helpnet-maintenance-muted">Замена отзывает прежний код и сохраняет тот же пакет и срок пакета. Повторное задание не создаётся.</p>}
      {matchingJob && ["failed", "unconfirmed", "cancel_requested"].includes(matchingJob.state) && <p>Состояние задания показано ниже. Новый код не запускает проверку результата заново.</p>}
    </>}
    {busy && <p role="status">Ожидаем ответ сервера…</p>}
    {(error || snapshot.error) && <p role="alert">{error || snapshot.error}</p>}
    {notice && <p role="status">{notice}</p>}
    <button disabled={busy || snapshot.refreshing} onClick={() => void snapshot.refresh()}>Обновить состояние кода</button>
  </section>;
}

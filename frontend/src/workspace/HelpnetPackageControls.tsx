import { useEffect, useRef, useState } from "react";
import { HELPNET_TRANSPORT, helpnetRequest } from "../api/helpnet";
import { ApiError } from "../api/client";
import { DownloadLink } from "../components/DownloadLink";
import type { HelpnetDevice } from "./HelpnetWorkspace";

type Intent = { request_id: string; name?: string; target_family: "workstation" | "server"; new_generation: boolean };
type PackageJob = { request_id: string; status: "running" | "complete" | "failed" | "unconfirmed";
  message: string; device?: string; download_url?: string; name?: string; retired_complete?: true };

function savedIntent(key: string): Intent | null {
  try {
    const value = JSON.parse(localStorage.getItem(key) ?? "null") as Intent | null;
    return value && /^[a-f0-9]{32}$/.test(value.request_id) && ["workstation", "server"].includes(value.target_family)
      && typeof value.new_generation === "boolean" ? value : null;
  } catch { return null; }
}

type PackageControlProps = {
  device?: HelpnetDevice; onChanged: () => Promise<void>;
  /** Known PCs: the new-client form recognises a name that is taken or was fully revoked, without browser memory. */
  existing?: Pick<HelpnetDevice, "label" | "vpn_removal">[];
};

export function HelpnetPackageControls(props: PackageControlProps) {
  return <BoundPackageControls key={props.device?.id ?? "new"} {...props}/>;
}

function BoundPackageControls({ device, onChanged, existing = [] }: PackageControlProps) {
  const key = `helpnet.package-job:${device?.id ?? "new"}`;
  const [intent, setIntent] = useState<Intent | null>(() => savedIntent(key));
  const [name, setName] = useState(intent?.name ?? "");
  const [family, setFamily] = useState<Intent["target_family"]>(intent?.target_family ?? "workstation");
  const [newGeneration, setNewGeneration] = useState(intent?.new_generation ?? false);
  const [job, setJob] = useState<PackageJob | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [definiteRejection, setDefiniteRejection] = useState(false);
  const [missingRequest, setMissingRequest] = useState(false);
  const pending = useRef(false);
  const mounted = useRef(true);
  const onChangedRef = useRef(onChanged);
  onChangedRef.current = onChanged;
  const binding = device?.id;
  function checkedResult(value: PackageJob, expected: Intent): PackageJob {
    if (!value || value.request_id !== expected.request_id || !["running", "complete", "failed", "unconfirmed"].includes(value.status)
      || typeof value.message !== "string" || binding && !expected.new_generation && value.device && value.device !== binding)
      throw new Error("Результат сборки относится к другому компьютеру или запросу.");
    if (value.status === "complete" && (typeof value.device !== "string" || !/^client-[a-f0-9]{24}$/.test(value.device)
      || binding && expected.new_generation && value.device === binding
      || value.download_url !== `/api/helpnet/factory/packages/${expected.request_id}/download`))
      throw new Error("Сервер не подтвердил персональный файл пакета. Обновите результат сборки.");
    if (value.retired_complete !== undefined && (value.retired_complete !== true || value.status !== "unconfirmed"
      || typeof value.device !== "string" || !/^client-[a-f0-9]{24}$/.test(value.device) || value.download_url !== undefined
      || !binding && value.name !== expected.name))
      throw new Error("Сервер не подтвердил завершённую выдачу и полный отзыв этого ПК.");
    return value;
  }
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  useEffect(() => {
    if (!intent) return;
    let disposed = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const controller = new AbortController();
    async function read() {
      try {
        const value = await helpnetRequest<PackageJob>(`/api/helpnet/factory/packages/${intent!.request_id}`,
          { signal: controller.signal, cache: "no-store" });
        if (disposed) return;
        const result = checkedResult(value, intent!);
        setJob(result); setError(""); setMissingRequest(false);
        if (!binding && result.retired_complete && intent!.name) setName(intent!.name);
        if (result.status === "running") timer = setTimeout(() => void read(), 3000);
        else if (result.status === "complete") void onChangedRef.current().catch(() => {
          if (!disposed) setError("Пакет готов, но список ПК не обновился. Проверьте состояние перед следующим действием.");
        });
      } catch (cause) {
        if (!disposed) {
          if (cause instanceof ApiError && cause.status === 404) {
            setMissingRequest(true);
            setJob({ request_id: intent!.request_id, status: "failed", message: "Сервер не нашёл сохранённый запрос. Можно повторить его отправку с тем же идентификатором." });
          }
          else { setJob(null); setError(cause instanceof Error ? cause.message : String(cause)); }
        }
      }
    }
    void read();
    return () => { disposed = true; controller.abort(); clearTimeout(timer); };
  }, [intent, binding]);

  async function create() {
    if (pending.current || retiredReady && !generation) return;
    const next: Intent = missingRequest && intent ? intent : { request_id: crypto.randomUUID().replaceAll("-", ""),
      ...(!device ? { name: name.trim().normalize("NFC") } : {}), target_family: family, new_generation: generation };
    // Retain the request before sending: a lost response cannot silently start another build.
    try { localStorage.setItem(key, JSON.stringify(next)); }
    catch { setError("Не удалось сохранить запрос. Разрешите локальное хранилище и повторите."); return; }
    pending.current = true; setBusy(true); setError(""); setMissingRequest(false); setJob(null); setDefiniteRejection(false);
    try {
      const value = await helpnetRequest<PackageJob>(device ? `/api/helpnet/devices/${device.id}/package` : "/api/helpnet/factory/packages",
        { method: "POST", body: next, timeoutMs: 30_000, cache: "no-store" });
      const result = checkedResult(value, next);
      if (mounted.current) { setJob(result); setIntent({ ...next }); }
    } catch (cause) {
      if (mounted.current) {
        if (cause instanceof ApiError && cause.status >= 400 && cause.status < 500 && ![408, 425, 429].includes(cause.status))
          setDefiniteRejection(true);
        setIntent({ ...next });
        setError(`Ответ сборки не получен. Проверяется сохранённый запрос; новая сборка автоматически не запускается. ${cause instanceof Error ? cause.message : String(cause)}`);
      }
    } finally { pending.current = false; if (mounted.current) setBusy(false); }
  }

  async function recover() {
    if (!intent || pending.current) return;
    pending.current = true; setBusy(true); setError("");
    try {
      const value = await helpnetRequest<PackageJob>(`/api/helpnet/factory/packages/${intent.request_id}/recover`,
        { method: "POST", timeoutMs: 30_000, cache: "no-store" });
      const result = checkedResult(value, intent);
      if (mounted.current) { setJob(result); setIntent({ ...intent }); if (!binding && result.retired_complete && intent.name) setName(intent.name); }
    } catch (cause) {
      if (mounted.current) setError(cause instanceof Error ? cause.message : String(cause));
    } finally { pending.current = false; if (mounted.current) setBusy(false); }
  }

  const retiredReady = job?.retired_complete === true && (!binding || job.device === binding);
  const resolved = job && (["complete", "failed"].includes(job.status) || retiredReady);
  const immutable = Boolean(intent && (!resolved || missingRequest));
  const normalizedName = name.trim().normalize("NFC");
  // A hint only: the server remains the authority on names and generations.
  const sameName = device || !normalizedName ? [] : existing.filter(item => item.label.normalize("NFC").toLocaleLowerCase() === normalizedName.toLocaleLowerCase());
  const nameLive = sameName.some(item => item.vpn_removal !== "confirmed");
  const nameRetired = sameName.length > 0 && !nameLive;
  const generation = newGeneration || nameRetired;
  const validName = normalizedName.length >= 1 && normalizedName.length <= 64 && !/[<>:"/\\|?*\x00-\x1f\x7f]/.test(normalizedName)
    && !/[. ]$/.test(normalizedName) && !/^(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?$/i.test(normalizedName);
  return <section className="helpnet-maintenance-plan" aria-label={device ? "Полный пакет выбранного ПК" : "Добавить клиента"}>
    <strong>{device ? "Полный установочный пакет" : "Добавить клиента"}</strong>
    {device ? <p>ПК: {device.hostname || device.display_name || device.label}. Пакет привязан к этому подключению.</p>
      : <label>Название компании и компьютера<input aria-label="Название нового ПК" maxLength={64} value={name} disabled={busy || immutable || retiredReady} onChange={event => setName(event.target.value)}/></label>}
    {!device && name && !validName && <p role="alert">Название: 1–64 символа без служебных символов Windows и точки в конце.</p>}
    <label>Тип компьютера<select aria-label="Тип компьютера для полного пакета" value={family} disabled={busy || immutable}
      onChange={event => setFamily(event.target.value as Intent["target_family"])}>
      <option value="workstation">Рабочая станция Windows 10/11</option>
      <option value="server">Windows Server 2019/2022 Desktop Experience</option>
    </select></label>
    {!intent && nameRetired && <p role="status">ПК «{normalizedName}» уже был в Helpnet и полностью отключён. Будет создано новое подключение: новые ключи и отдельная запись в списке.</p>}
    {!intent && nameLive && <p role="status">ПК с таким названием уже есть в списке. Пакет будет выпущен для него же, с прежними ключами — как в его карточке: «Доступ» → «Полный установочный пакет».</p>}
    {(device?.vpn_removal === "confirmed" || retiredReady || nameRetired) && <label><input type="checkbox" checked={generation}
      disabled={busy || immutable || nameRetired} onChange={event => setNewGeneration(event.target.checked)}/>
      Новая выдача после полного отзыва: новые ключи и отдельная запись ПК</label>}
    <p className="helpnet-maintenance-muted">Пакет содержит установку, регистрацию, модуль обслуживания и штатное удаление. Передайте его только этому ПК, распакуйте и запустите «Установить Helpnet.cmd» (двойной щелчок, затем «Да» на запрос Windows). Установка идёт до 15 минут; если она прервалась, запустите тот же файл ещё раз — она продолжится.</p>
    <button disabled={busy || Boolean(intent && !resolved) || !device && !validName || Boolean(device?.vpn_removal && !newGeneration) || retiredReady && !generation}
      onClick={() => void create()}>{busy ? "Запуск сборки…" : missingRequest ? "Повторить отправку сохранённого запроса" : job?.status === "failed" ? "Повторить сборку" : "Выпустить полный пакет"}</button>
    {job && <p role="status">{job.message || ({ running: "Собирается пакет…", complete: "Пакет подготовлен", failed: "Сборка завершилась ошибкой", unconfirmed: "Результат сборки не подтверждён" })[job.status]}</p>}
    {job?.retired_complete && !retiredReady && <p>Для новой выдачи откройте последнюю отозванную запись этого компьютера.</p>}
    {job?.status === "complete" && job.download_url && <DownloadLink name="Helpnet-Windows-x64.zip" url={job.download_url} transport={HELPNET_TRANSPORT}>Скачать полный пакет</DownloadLink>}
    {intent && <button disabled={busy} onClick={() => setIntent({ ...intent })}>Проверить результат сборки</button>}
    {!device && retiredReady && <button disabled={busy} onClick={() => {
      try { localStorage.removeItem(key); }
      catch { setError("Не удалось удалить локальный запрос. Повторите после восстановления хранилища."); return; }
      setIntent(null); setJob(null); setName(""); setFamily("workstation"); setNewGeneration(false);
      setError(""); setMissingRequest(false); setDefiniteRejection(false);
    }}>Добавить другой ПК</button>}
    {missingRequest && definiteRejection && <button disabled={busy} onClick={() => {
      try { localStorage.removeItem(key); }
      catch { setError("Не удалось удалить локальный запрос. Повторите после восстановления хранилища."); return; }
      setIntent(null); setJob(null); setError(""); setMissingRequest(false); setDefiniteRejection(false);
    }}>Изменить параметры непринятого запроса</button>}
    {job?.status === "unconfirmed" && !job.retired_complete && <button disabled={busy} onClick={() => void recover()}>Проверить прерванную выдачу</button>}
    {error && <p role="alert">{error}</p>}
  </section>;
}

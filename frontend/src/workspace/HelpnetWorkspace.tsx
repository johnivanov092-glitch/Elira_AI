import { useCallback, useEffect, useRef, useState, useSyncExternalStore, type CSSProperties, type DragEvent, type PointerEvent as ReactPointerEvent, type ReactNode } from "react";
import { ArrowLeft, Archive, ChevronRight, Eraser, Folder, FolderPlus, Loader2, Monitor, PanelLeft, PanelRight, Pencil, Search, Trash2 } from "lucide-react";
import { HELPNET_TRANSPORT, fetchHelpnetHistory, helpnetRequest as request, type HelpnetHistoryProjection } from "../api/helpnet";
import type { CodeAgentMode, PermissionMode, ReasoningEffort } from "../api/codeAgent";
import type { ResourceAttachment } from "../api/resources";
import { Composer } from "./Composer";
import { Transcript } from "./Transcript";
import { ChatTasks } from "./sharedChatTasks";
import { getHelpnetSnapshot, helpnetTranscript, hydrateHelpnetRun, resumeHelpnetRun, sendHelpnetRun, stopHelpnetRun, subscribeHelpnetRun } from "./helpnetRunState";
import type { Turn } from "./types";
import { WorkflowRequestTray } from "./WorkflowRequestCard";
import MarkdownRenderer from "../components/MarkdownRenderer";
import { HelpnetMaintenance, type MaintenanceDeviceFields } from "./HelpnetMaintenance";
import { HelpnetFleet } from "./HelpnetFleet";
import { HelpnetDeviceFiles } from "./HelpnetDeviceFiles";
import { HelpnetDeviceAccess } from "./HelpnetDeviceAccess";
import { HelpnetPackageControls } from "./HelpnetPackageControls";
import { useHelpnetRefresh } from "./useHelpnetRefresh";
import { HelpnetCodeUpdate } from "./HelpnetCodeUpdate";
import helpnetIcon from "../assets/helpnet-mark.svg";
import "./HelpnetWorkspace.css";

export type HelpnetDevice = MaintenanceDeviceFields & { id: string; label: string; hostname: string | null; display_name: string; folder_id: string | null; company: string; revoked: number | null; vpn_removal: string | null; unread:number;
  hostname_revision: number; hostname_ack_revision: number; previous_hostname: string | null; hostname_changed_at: number | null; last_receipt_at: number | null; rename_pending: boolean };
type Device = HelpnetDevice;
type PreviewTab = "summary" | "diagnostics" | "maintenance" | "updates" | "files" | "access";
type ClientFolder = { id: string; name: string; parent_id: string | null };
type FolderEdit = { id: string | null; name: string; parent_id: string | null };
export type CatalogSyncState = {state:"synced" | "pending" | "unconfirmed" | "waiting" | "unavailable";source_ready:boolean;
  projection_sha256:string | null;attempts:number;max_attempts:number;retry_available:boolean;last_applied:string | null;error:string | null};
type AgentState = { run_id: string | null; running: boolean; resumable: boolean; workflow_root: string | null };
type WatchProfile = "legacy" | "apps" | "system" | "service";
type WatchState = { state: string; profile?: WatchProfile; applications?: string[]; service?: string | null; repair?: boolean; until?: number; last_ok?: number | null; error?: string | null };
type WatchRequest = { minutes: number; profile: WatchProfile; applications?: string[]; service?: string; start_once?: boolean };
const watchLabels: Record<WatchProfile, string> = { legacy: "Проводник и Excel", apps: "Программы", system: "Система Windows", service: "Служба" };
const endpoint = "/api/helpnet/devices";
const foldersEndpoint = "/api/helpnet/folders";
const directoryEndpoint = "/api/helpnet/directory/sync";
const errorText = (e: unknown) => e instanceof Error ? e.message : String(e);
const deviceName = (device: Device) => device.hostname || "Имя Windows не получено";
const deviceDescription = (device: Device) => device.display_name || device.label;
const previewWidthKey = "helpnet:preview-width";
const clampPreviewWidth = (width: number, maximum = 768) => Math.max(320, Math.min(maximum, Math.round(width)));

function savedPreviewWidth() {
  try {
    const saved = localStorage.getItem(previewWidthKey);
    const value = saved === null ? 420 : Number(saved);
    return Number.isFinite(value) ? clampPreviewWidth(value) : 420;
  } catch { return 420; }
}

function HelpnetPreviewSeparator({ open, width, onChange }: {
  open: boolean; width: number; onChange: (width: number, persist: boolean) => void;
}) {
  const separator = useRef<HTMLDivElement>(null);
  const drag = useRef<{ id: number; x: number; startWidth: number; width: number } | null>(null);
  const [layoutWidth, setLayoutWidth] = useState(0);
  const [wide, setWide] = useState(() => window.innerWidth > 1100);
  const [resizing, setResizing] = useState(false);
  const maximum = Math.max(320, Math.min(768, Math.floor(layoutWidth * .7), Math.floor(layoutWidth) - 328));
  const currentWidth = clampPreviewWidth(width, maximum);
  const enabled = open && wide && layoutWidth >= 648;

  useEffect(() => {
    const layout = separator.current?.parentElement;
    if (!layout) return;
    const measure = () => { setLayoutWidth(layout.getBoundingClientRect().width); setWide(window.innerWidth > 1100); };
    measure();
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(measure);
    observer?.observe(layout);
    window.addEventListener("resize", measure);
    return () => { observer?.disconnect(); window.removeEventListener("resize", measure); };
  }, []);
  useEffect(() => () => { if (drag.current) onChange(drag.current.width, true); }, [onChange]);

  function finish() {
    const current = drag.current;
    if (!current) return;
    drag.current = null;
    if (separator.current?.hasPointerCapture(current.id)) separator.current.releasePointerCapture(current.id);
    setResizing(false); onChange(current.width, true);
  }
  useEffect(() => { if (!enabled) finish(); }, [enabled]);

  function start(event: ReactPointerEvent<HTMLDivElement>) {
    if (!enabled || event.button !== 0) return;
    event.preventDefault();
    event.currentTarget.setPointerCapture(event.pointerId);
    drag.current = { id: event.pointerId, x: event.clientX, startWidth: currentWidth, width: currentWidth };
    setResizing(true);
  }
  function move(event: ReactPointerEvent<HTMLDivElement>) {
    const current = drag.current;
    if (!current || current.id !== event.pointerId) return;
    current.width = clampPreviewWidth(current.startWidth + current.x - event.clientX, maximum);
    onChange(current.width, false);
  }

  return <div ref={separator} role="separator" aria-label="Изменить ширину превью ПК" aria-orientation="vertical"
    aria-controls="helpnet-device-preview" aria-valuemin={320} aria-valuemax={maximum} aria-valuenow={currentWidth}
    aria-valuetext={`${currentWidth} пикселей`} aria-disabled={!enabled} tabIndex={enabled ? 0 : -1} hidden={!open}
    className={"helpnet-preview-separator" + (resizing ? " is-resizing" : "")}
    title="Перетащите границу. Стрелки — изменить ширину; Home / End — минимум / максимум."
    onPointerDown={start} onPointerMove={move}
    onPointerUp={event => { if (drag.current?.id === event.pointerId) finish(); }}
    onPointerCancel={event => { if (drag.current?.id === event.pointerId) finish(); }} onLostPointerCapture={finish}
    onKeyDown={event => {
      if (!enabled) return;
      const next = event.key === "ArrowLeft" ? currentWidth + 20 : event.key === "ArrowRight" ? currentWidth - 20
        : event.key === "Home" ? 320 : event.key === "End" ? maximum : null;
      if (next !== null) { event.preventDefault(); onChange(clampPreviewWidth(next, maximum), true); }
    }}/>;
}

function folderAncestry(folder: ClientFolder, folders: ClientFolder[]): ClientFolder[] {
  const path: ClientFolder[] = [];
  let current: ClientFolder | undefined = folder;
  while (current && path.length < 8 && !path.some(item => item.id === current!.id)) {
    path.unshift(current);
    current = folders.find(item => item.id === current!.parent_id);
  }
  return path;
}

const folderPath = (folder: ClientFolder, folders: ClientFolder[]) => folderAncestry(folder, folders).map(item => item.name).join(" / ");

function Observation({ body }: { body: string }) {
  let data: unknown;
  try { data = JSON.parse(body); } catch { /* Existing textual notices remain plain text. */ }
  if (data === null || typeof data !== "object") return <p className="helpnet-observation-text">{body}</p>;
  return <details className="helpnet-observation">
    <summary>Данные диагностики <span>JSON</span></summary>
    <MarkdownRenderer content={"```json\n" + JSON.stringify(data, null, 2) + "\n```"} apiTransport={HELPNET_TRANSPORT}/>
  </details>;
}

export function HelpnetWorkspace({ onBack }: { onBack?: () => void }) {
  const [sidebarOpen, setSidebarOpen] = useState(() => localStorage.getItem("helpnet:sidebar") !== "closed");
  const [previewOpen, setPreviewOpen] = useState(() => localStorage.getItem("helpnet:preview") !== "closed");
  const [previewWidth, setPreviewWidth] = useState(savedPreviewWidth);
  const changePreviewWidth = useCallback((value: number, persist: boolean) => {
    const next = clampPreviewWidth(value);
    setPreviewWidth(next);
    if (persist) { try { localStorage.setItem(previewWidthKey, String(next)); } catch { /* Keep resizing usable when preference storage is unavailable. */ } }
  }, []);
  const [devices, setDevices] = useState<Device[]>([]);
  const [folders, setFolders] = useState<ClientFolder[]>([]);
  const [selected, setSelected] = useState("");
  const [archive, setArchive] = useState(false);
  const [addingClient, setAddingClient] = useState(false);
  const [folderEdit, setFolderEdit] = useState<FolderEdit | null>(null);
  const [deleting, setDeleting] = useState<ClientFolder | null>(null);
  const [collapsed, setCollapsed] = useState<Set<string>>(new Set());
  const [mutating, setMutating] = useState(false);
  const [actionError, setActionError] = useState("");
  const [notice, setNotice] = useState("");
  const [search, setSearch] = useState("");
  const [catalog, setCatalog] = useState<CatalogSyncState | null>(null);
  const [catalogError, setCatalogError] = useState("");
  const [catalogBusy, setCatalogBusy] = useState(false);
  const catalogRevision = useRef(0);
  const catalogInFlight = useRef(false);
  const visible = devices.filter(d => (d.revoked !== null) === archive);
  const active = visible.find(d => d.id === selected) ?? visible[0];
  const query = search.trim().toLocaleLowerCase();
  const matching = visible.filter(d => [d.hostname, deviceDescription(d), d.label, d.company].some(value => (value ?? "").toLocaleLowerCase().includes(query)));
  const sortedFolders = [...folders].sort((a, b) => a.name.localeCompare(b.name));

  useEffect(() => {
    setSelected(current => visible.some(device => device.id === current) ? current : visible[0]?.id ?? "");
  }, [devices, archive]);

  const loadInventory = useCallback(async (signal: AbortSignal) => {
    const generation = catalogRevision.current;
    const [inventory, directory] = await Promise.allSettled([
      Promise.all([request<Device[]>("/api/helpnet/maintenance/devices", {signal}), request<ClientFolder[]>(foldersEndpoint, {signal})]),
      request<CatalogSyncState>(directoryEndpoint, {signal}),
    ]);
    if (inventory.status === "rejected") throw inventory.reason;
    return { inventory: inventory.value, directory, generation };
  }, []);
  const { data: snapshot, refreshing, error: refreshError, refreshedAt: updatedAt, refresh: refreshList } = useHelpnetRefresh(loadInventory, 600_000);
  const error = refreshError ? "Не удалось обновить данные Helpnet. " + refreshError : "";
  const loading = !snapshot && refreshing;
  useEffect(() => {
    if (!snapshot) return;
    setDevices(snapshot.inventory[0]); setFolders(snapshot.inventory[1]);
    if (snapshot.generation === catalogRevision.current) {
      if (snapshot.directory.status === "fulfilled") { setCatalog(snapshot.directory.value); setCatalogError(""); }
      else { setCatalog(null); setCatalogError("Не удалось проверить публикацию каталога. " + errorText(snapshot.directory.reason)); }
    }
  }, [snapshot]);

  async function change(path: string, method: string, body?: object): Promise<boolean> {
    if (mutating) return false;
    setMutating(true); setActionError("");
    try {
      const result = await request<{catalog_sync?:CatalogSyncState}>(path, { method, ...(body === undefined ? {} : { body }) });
      if (result?.catalog_sync) { catalogRevision.current++; setCatalog(result.catalog_sync); setCatalogError(""); }
      void refreshList();
      return true;
    } catch (e) { setActionError(errorText(e)); return false; }
    finally { setMutating(false); }
  }

  async function retryCatalog() {
    if (catalogInFlight.current) return;
    catalogInFlight.current = true; setCatalogBusy(true); setCatalogError("");
    try {
      const result = await request<CatalogSyncState>(directoryEndpoint, {method:"POST"});
      catalogRevision.current++; setCatalog(result); void refreshList();
    } catch (e) { setCatalogError("Публикация каталога не подтверждена. " + errorText(e)); }
    finally { catalogInFlight.current = false; setCatalogBusy(false); }
  }

  async function move(id: string, folder_id: string | null) {
    if (!devices.some(d => d.id === id && d.registration_active)) return false;
    return change(endpoint + "/" + id + "/folder", "PUT", { folder_id });
  }

  async function acknowledgeRename(device: Device) {
    const saved = await change(endpoint + "/" + device.id + "/hostname/ack", "PUT", {revision:device.hostname_revision});
    if (!saved) void refreshList();
  }

  function drop(event: DragEvent, folderId: string | null) {
    event.preventDefault(); event.stopPropagation();
    if (!archive) void move(event.dataTransfer.getData("text/helpnet-device"), folderId);
  }

  function renderDevices(folderId: string | null) {
    return matching.filter(d => (d.folder_id ?? null) === folderId).map(d => <button key={d.id} draggable={!archive && d.registration_active}
      onDragStart={e => e.dataTransfer.setData("text/helpnet-device", d.id)} onClick={() => setSelected(d.id)}
      aria-pressed={d.id === active?.id} className="helpnet-device">
      <Monitor size={16}/><span><strong>{deviceName(d)}</strong><small>{deviceDescription(d)}</small>
        {d.rename_pending && <small className="helpnet-rename-indicator">ПК переименован</small>}</span>{d.unread > 0 && <b aria-label="Новые оповещения">{d.unread}</b>}</button>);
  }

  function renderFolder(folder: ClientFolder, depth = 1): ReactNode {
    const children = sortedFolders.filter(item => item.parent_id === folder.id);
    const open = Boolean(query) || !collapsed.has(folder.id);
    const empty = !children.length && !devices.some(d => d.folder_id === folder.id);
    return <section key={folder.id} className="helpnet-folder" data-folder-id={folder.id}
      onDragOver={e => { e.preventDefault(); e.stopPropagation(); }} onDrop={e => drop(e, folder.id)}>
      <div className="helpnet-folder-heading">
        <button className="helpnet-folder-toggle" aria-label={`Папка ${folder.name}`} aria-expanded={open}
          title={folderPath(folder, folders)} onClick={() => setCollapsed(previous => {
            const next = new Set(previous); if (next.has(folder.id)) next.delete(folder.id); else next.add(folder.id); return next;
          })}><ChevronRight size={12}/><Folder size={13}/><span>{folder.name}</span></button>
        {!archive && <div className="helpnet-folder-actions">
          <button disabled={mutating || depth >= 8} aria-label={`Создать подпапку в ${folder.name}`} title="Новая подпапка"
            onClick={() => setFolderEdit({ id: null, name: "", parent_id: folder.id })}><FolderPlus size={13}/></button>
          <button disabled={mutating} aria-label={`Изменить папку ${folder.name}`} title="Имя и расположение папки"
            onClick={() => setFolderEdit({ ...folder })}><Pencil size={12}/></button>
          <button disabled={mutating || !empty} aria-label={`Удалить папку ${folder.name}`} title={empty ? "Удалить пустую папку" : "Сначала переместите ПК и подпапки"}
            onClick={() => setDeleting(folder)}><Trash2 size={12}/></button>
        </div>}
      </div>
      {open && <div className="helpnet-folder-content">{renderDevices(folder.id)}{depth < 8 && children.map(child => renderFolder(child, depth + 1))}</div>}
    </section>;
  }

  function toggleSidebar() {
    setSidebarOpen(previous => { const next = !previous; localStorage.setItem("helpnet:sidebar", next ? "open" : "closed"); return next; });
  }
  function togglePreview() {
    setPreviewOpen(previous => { const next = !previous; localStorage.setItem("helpnet:preview", next ? "open" : "closed"); return next; });
  }

  return <div className={"helpnet-workspace" + (sidebarOpen ? "" : " is-sidebar-collapsed")}>
    <aside className="helpnet-sidebar" aria-label="Компьютеры Helpnet" hidden={!sidebarOpen}>
      {onBack && <button onClick={onBack} className="helpnet-back"><ArrowLeft size={15}/> Проекты Элиры</button>}
      <div className="helpnet-brand"><img src={helpnetIcon} alt=""/><div><h1>Helpnet</h1><p>Удалённая поддержка</p></div>
        <button className="helpnet-panel-toggle" aria-label="Скрыть список ПК" title="Скрыть список ПК" onClick={toggleSidebar}><PanelLeft size={18}/></button></div>
      <div className="helpnet-tabs" aria-label="Список компьютеров">
        <button aria-pressed={!archive} onClick={() => setArchive(false)}>Компьютеры <span>{devices.filter(d => d.revoked === null).length}</span></button>
        <button aria-pressed={archive} onClick={() => setArchive(true)}><Archive size={13}/> Архив</button>
      </div>
      <button className="helpnet-new-folder" onClick={() => setAddingClient(true)}><Monitor size={14}/> Добавить клиента</button>
      <label className="helpnet-search"><Search size={14}/><input aria-label="Найти компьютер" placeholder="Найти компьютер" value={search} onChange={e => setSearch(e.target.value)}/></label>
      {!archive && <button className="helpnet-new-folder" disabled={mutating} onClick={() => setFolderEdit({id:null,name:"",parent_id:null})}><FolderPlus size={14}/> Новая папка</button>}
      {folderEdit && !archive && <form className="helpnet-folder-editor" aria-label={folderEdit.id ? "Изменение папки" : "Создание папки"}
        onKeyDown={e => { if (e.key === "Escape" && !mutating) setFolderEdit(null); }}
        onSubmit={e => { e.preventDefault(); void (async () => {
          const saved = await change(folderEdit.id ? foldersEndpoint + "/" + folderEdit.id : foldersEndpoint, folderEdit.id ? "PATCH" : "POST",
            { name: folderEdit.name.trim(), parent_id: folderEdit.parent_id });
          if (saved) { setCollapsed(new Set()); setFolderEdit(null); }
        })(); }}>
        <input autoFocus aria-label="Название папки" placeholder="Название папки" maxLength={120} required disabled={mutating}
          value={folderEdit.name} onChange={e => setFolderEdit({...folderEdit,name:e.target.value})}/>
        <select aria-label="Родительская папка" disabled={mutating} value={folderEdit.parent_id ?? ""}
          onChange={e => setFolderEdit({...folderEdit,parent_id:e.target.value || null})}>
          <option value="">Верхний уровень</option>
          {sortedFolders.filter(folder => folderAncestry(folder, folders).length < 8 && !folderAncestry(folder, folders).some(item => item.id === folderEdit.id))
            .map(folder => <option key={folder.id} value={folder.id}>{folderPath(folder, folders)}</option>)}
        </select>
        <div><button disabled={mutating || !folderEdit.name.trim()}>Сохранить папку</button><button type="button" disabled={mutating} onClick={() => setFolderEdit(null)}>Отмена</button></div>
      </form>}
      {deleting && <div className="helpnet-folder-editor" role="alertdialog" aria-label="Удаление папки">
        <p>Удалить пустую папку «{deleting.name}»?</p><div>
          <button disabled={mutating} onClick={() => void (async () => { if (await change(foldersEndpoint + "/" + deleting.id, "DELETE")) setDeleting(null); })()}>Удалить папку</button>
          <button disabled={mutating} onClick={() => setDeleting(null)}>Отмена</button>
        </div></div>}
      <div className="helpnet-device-list">
      {loading && <p className="helpnet-empty"><Loader2 size={14} className="animate-spin"/> Загружаем компьютеры…</p>}
      <section className="helpnet-folder" data-folder-id="unfiled" onDragOver={e => e.preventDefault()} onDrop={e => drop(e, null)}>
        <h2><Folder size={13}/>Новые ПК<span>{matching.filter(d => !d.folder_id).length}</span></h2>{renderDevices(null)}
      </section>
      {sortedFolders.filter(folder => folder.parent_id === null).map(folder => renderFolder(folder))}
      {!loading && query && !matching.length && <p className="helpnet-empty">Компьютеры не найдены.</p>}
      </div>
      <p className="helpnet-sidebar-note">{updatedAt ? `Обновлено ${updatedAt.toLocaleTimeString([], {hour:"2-digit", minute:"2-digit"})}` : "Ожидаем сервер поддержки"}</p>
    </aside>
    <main className="helpnet-main">
      {!sidebarOpen && !active && <div className="helpnet-client-header"><button className="helpnet-panel-toggle" aria-label="Показать список ПК" onClick={toggleSidebar}><PanelLeft size={18}/></button></div>}
      <HelpnetCodeUpdate/>
      {error && <div role="alert" className="helpnet-connection-error"><span>{error}</span><button disabled={refreshing} onClick={() => void refreshList()}>Повторить</button></div>}
      {actionError && <div role="alert" className="helpnet-connection-error"><span>{actionError}</span><button onClick={() => setActionError("")}>Скрыть</button></div>}
      {notice && <div role="status" className="flex justify-between gap-3 border-b border-line p-3 text-sm">
        <span>{notice}</span><button aria-label="Скрыть уведомление" onClick={() => setNotice("")}>×</button></div>}
      {(catalog || catalogError) && <div className={"helpnet-directory-sync" + (catalog?.state === "synced" && !catalogError ? " is-synced" : "")} role={catalogError ? "alert" : "status"}>
        <div>{catalogError ? <p>{catalogError}</p> : catalog && <>
          <p>{({synced:"Каталог описаний обновлён.",pending:"Каталог подключений ожидает обновления.",waiting:"Обновление каталога ожидает освобождения фабрики.",
            unconfirmed:"Публикация каталога не подтверждена. Описания в Helpnet сохранены.",unavailable:"Обновление каталога сейчас недоступно."})[catalog.state]}</p>
          {catalog.state !== "synced" && catalog.error && <p>{({source_not_ready:"Публикация ещё не подготовлена на рабочем месте оператора.",publication_unconfirmed:"Нет подтверждённой квитанции публикации.",
            catalog_unavailable:"Не удалось проверить каталог.",publisher_busy:"Фабрика занята; ожидаем очередь."} as Record<string,string>)[catalog.error] ?? "Статус публикации требует проверки."}</p>}
          {catalog.state !== "synced" && catalog.attempts > 0 && <small>Попыток: {catalog.attempts} из {catalog.max_attempts}.</small>}
        </>}</div>
        {catalogError ? <button disabled={catalogBusy || refreshing} onClick={() => void refreshList()}>Обновить статус каталога</button>
          : catalog?.retry_available && <button disabled={catalogBusy || !catalog.source_ready} onClick={() => void retryCatalog()}>{catalogBusy ? "Запрашиваем обновление…" : "Повторить обновление каталога"}</button>}
      </div>}
      {active ? <>
        <header className="helpnet-client-header">
          {!sidebarOpen && <button className="helpnet-panel-toggle" aria-label="Показать список ПК" title="Показать список ПК" onClick={toggleSidebar}><PanelLeft size={18}/></button>}
          <div className="helpnet-client-title"><Monitor size={19}/><div><strong>{deviceName(active)}</strong><span>{deviceDescription(active)}</span></div></div>
          <span className={"helpnet-registration-state" + (!active.registration_active ? " is-revoked" : "")}>{active.registration_active ? "Регистрация активна" : active.vpn_removal === "confirmed" ? "Полностью отключён" : active.registration_state === "revoked" ? "Регистрация отозвана" : active.registration_state === "issued" ? "Ожидается первая регистрация" : "Регистрация отсутствует"}</span>
          {!archive && active.registration_active && <DeviceOrganization key={active.id} device={active} folders={sortedFolders} disabled={mutating}
            onName={name => change(endpoint + "/" + active.id + "/name", "PUT", {display_name:name})} onMove={folder => move(active.id, folder)}/>}
          <button className="helpnet-panel-toggle helpnet-preview-toggle" aria-label={previewOpen ? "Скрыть превью ПК" : "Показать превью ПК"}
            title={previewOpen ? "Скрыть превью ПК" : "Показать превью ПК"} aria-expanded={previewOpen} onClick={togglePreview}><PanelRight size={18}/></button>
        </header>
        {active.rename_pending && <div className="helpnet-rename-notice" role="status"><div>
          <strong>ПК переименован</strong>
          <span>{active.previous_hostname ? active.previous_hostname + " → " + active.hostname : "Новое имя: " + active.hostname}</span>
          {active.hostname_changed_at != null && <time dateTime={new Date(active.hostname_changed_at * 1000).toISOString()}>{new Date(active.hostname_changed_at * 1000).toLocaleString()}</time>}
        </div>{active.revoked === null && <button disabled={mutating || !Number.isInteger(active.hostname_revision) || active.hostname_revision < 1}
          aria-label={`Подтвердить переименование ${active.hostname}`} onClick={() => void acknowledgeRename(active)}>ОК</button>}</div>}
        <HelpnetChat key={`chat:${active.id}`} device={active} refreshList={refreshList} onNotice={setNotice}
          previewOpen={previewOpen} previewWidth={previewWidth} onPreviewWidth={changePreviewWidth} refreshing={refreshing} refreshedAt={updatedAt} refreshError={refreshError}/>
      </> : <div className="helpnet-welcome"><Monitor size={32}/><h2>{loading ? "Загружаем компьютеры" : error ? "Сервер поддержки недоступен" : archive ? "Архив пуст" : "Пока нет зарегистрированных ПК"}</h2><p>{loading || error ? "Список появится после соединения с Helpnet." : archive ? "Здесь сохраняется история отозванных компьютеров." : "После установки Helpnet компьютер и его чат появятся здесь автоматически."}</p></div>}
    </main>
    {addingClient && <div className="helpnet-client-dialog-backdrop"><section className="helpnet-client-dialog" role="dialog" aria-modal="true" aria-label="Добавить клиента">
      <header><h2>Добавить клиента</h2><button className="helpnet-panel-toggle" aria-label="Закрыть добавление клиента" onClick={() => setAddingClient(false)}>×</button></header>
      <HelpnetPackageControls existing={devices} onChanged={async () => { await refreshList(); }}/>
    </section></div>}
  </div>;
}

function DeviceOrganization({ device, folders, disabled, onName, onMove }: {
  device: Device; folders: ClientFolder[]; disabled: boolean;
  onName: (name: string) => Promise<boolean>; onMove: (folder: string | null) => Promise<boolean>;
}) {
  const [name, setName] = useState(device.display_name);
  useEffect(() => { setName(device.display_name); }, [device.display_name]);
  return <details className="helpnet-device-organization"><summary>Описание и папка</summary><div>
    <form onSubmit={e => { e.preventDefault(); void onName(name.trim()); }}>
      <input aria-label="Описание ПК" placeholder={device.label || "Описание ПК"} maxLength={120} value={name} disabled={disabled} onChange={e => setName(e.target.value)}/>
      <button disabled={disabled || name.trim() === device.display_name}>Сохранить описание</button>
      <button type="button" disabled={disabled || !device.display_name} onClick={() => void onName("")}>Сбросить описание</button>
    </form>
    <label>Папка ПК<select aria-label="Папка ПК" disabled={disabled} value={device.folder_id ?? ""} onChange={e => void onMove(e.target.value || null)}>
      <option value="">Новые ПК</option>{folders.map(folder => <option key={folder.id} value={folder.id}>{folderPath(folder, folders)}</option>)}
    </select></label>
  </div></details>;
}

function HelpnetChat({ device, refreshList, previewOpen, previewWidth, onPreviewWidth, refreshing, refreshedAt, refreshError }: {
  device: Device; refreshList: () => Promise<boolean>; onNotice:(value:string)=>void; previewOpen:boolean;
  previewWidth:number; onPreviewWidth:(width:number,persist:boolean)=>void;
  refreshing:boolean; refreshedAt:Date | null; refreshError:string;
}) {
  const [previewTab, setPreviewTab] = useState<PreviewTab>("maintenance");
  const [projection, setProjection] = useState<HelpnetHistoryProjection>({ device: device.id, events: [], runs: [] });
  const run = useSyncExternalStore(
    useCallback(listener => subscribeHelpnetRun(device.id, listener), [device.id]),
    useCallback(() => getHelpnetSnapshot(device.id), [device.id]),
  );
  const [draft, setDraft] = useState("");
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  const [minutes, setMinutes] = useState(30);
  const [watch, setWatch] = useState<WatchState>({ state: "idle" });
  const [profile, setProfile] = useState<Exclude<WatchProfile, "legacy">>("apps");
  const [applications, setApplications] = useState("");
  const [service, setService] = useState("");
  const [repair, setRepair] = useState(false);
  const [checking, setChecking] = useState(false);
  const [freshAsk, setFreshAsk] = useState(false);
  const [agent, setAgent] = useState<AgentState>({ run_id: null, running: false, resumable: false, workflow_root: null });
  const [loading, setLoading] = useState(true);
  const history = useRef<HTMLDivElement>(null);
  const followHistory = useRef(true);
  const terminalRemoteRun = run.turns.some(turn => turn.kind === "agent" && turn.runId === agent.run_id && !turn.running
    && Boolean(turn.stopReason || turn.answerState === "accepted" || turn.runControlState === "stopped"));
  const remoteRunning = agent.running && !terminalRemoteRun;
  const busy = run.running || remoteRunning;
  const timeline = helpnetTranscript(device.id, projection, run.turns);
  const historyGroups: ({kind:"turns";turns:Turn[]} | Extract<(typeof timeline)[number], {kind:"event"}>)[] = [];
  for (const row of timeline) {
    const previous = historyGroups[historyGroups.length - 1];
    if (row.kind === "turn") {
      if (previous?.kind === "turns") previous.turns.push(row.turn);
      else historyGroups.push({kind:"turns",turns:[row.turn]});
    } else historyGroups.push(row);
  }
  const url = endpoint + "/" + device.id;
  const applicationNames = [...new Set(applications.split(/[,;\n]/).map(name => name.trim().toLowerCase()).filter(Boolean))].sort();
  const validApplications = applicationNames.length <= 8 && applicationNames.every(name => /^[a-z\d][a-z\d_. -]{0,75}\.exe$/i.test(name));
  const validScope = profile === "apps" ? validApplications : profile !== "service" || /^[a-z\d_.-]{1,80}$/i.test(service);
  const activeProfile = watch.profile ?? (watch.service ? "service" : "legacy");
  const journalProfile = watch.state === "active" ? activeProfile : profile;
  const journalApplications = watch.state === "active" ? watch.applications ?? [] : applicationNames;
  const hasHistory = device.registration_active || device.registration_state === "revoked";
  useEffect(() => {
    if (!hasHistory) { setLoading(false); return; }
    let current = true;
    let busy = false;
    async function refresh() {
      if (busy) return;
      busy = true;
      try {
        const [result, watch, agentState] = await Promise.all([fetchHelpnetHistory(device.id), request<WatchState>(url + "/watch"), request<AgentState>(url + "/agent")]);
        if (current) {
          setProjection(result); hydrateHelpnetRun(device.id, result); setWatch(watch); setAgent(agentState);
          if (device.unread && result.events.length && document.visibilityState === "visible") {
            await request(url + "/seen/" + result.events[result.events.length-1].id, {method:"PUT"});
          }
        }
      }
      catch (e) { if (current) setError(errorText(e)); }
      finally { busy = false; if (current) setLoading(false); }
    }
    void refresh(); const timer = window.setInterval(refresh, 600_000);
    return () => {current = false; window.clearInterval(timer);};
  }, [url, revision, device.unread, hasHistory]);
  useEffect(() => {
    if (followHistory.current && history.current) history.current.scrollTop = history.current.scrollHeight;
  }, [projection, run.turns]);

  async function send(text: string, mode: CodeAgentMode, _resources?: ResourceAttachment[], permissionMode: PermissionMode = "ask", reasoningEffort: ReasoningEffort = "none"): Promise<boolean> {
    if (busy || !text.trim()) return false;
    setError("");
    try {
      return sendHelpnetRun(device.id, text.trim(), mode, permissionMode, reasoningEffort);
    } catch (e) { setError(errorText(e)); return false; }
  }

  async function stopAgent() {
    try {
      await stopHelpnetRun(device.id, agent.run_id ?? undefined); setRevision(v => v+1);
    } catch (e) { setError(errorText(e)); }
  }

  function resumeAgent(turnId: string, runId: string) {
    if (busy) return;
    setError("");
    try { resumeHelpnetRun(device.id, turnId, runId); }
    catch (e) { setError(errorText(e)); }
  }

  async function action(path: string, method: string, body?: WatchRequest | { profile: WatchProfile; applications?: string[] }) {
    setError(""); setChecking(true);
    try { await request(url + path, {method, body}); }
    catch (e) { setError(errorText(e)); }
    finally { setChecking(false); setRevision(v => v+1); }
  }

  return <div className={"helpnet-device-layout" + (previewOpen ? " has-preview" : "")}
    style={{"--helpnet-preview-width":`${previewWidth}px`} as CSSProperties}><section className="helpnet-chat-pane" aria-label="Чат ПК">
    <div ref={history} className="helpnet-history" aria-label="История ПК" onScroll={() => {
      const node = history.current;
      if (node) followHistory.current = node.scrollHeight - node.scrollTop - node.clientHeight < 80;
    }}>
      {loading && <p className="helpnet-empty"><Loader2 size={14} className="animate-spin"/> Загружаем историю…</p>}
      {!hasHistory && <div className="helpnet-welcome"><h2>ПК ещё не зарегистрирован</h2><p>История, диагностика и чат появятся после настоящей регистрации этой установки.</p></div>}
      {hasHistory && !loading && !timeline.length && <p className="helpnet-empty">История этого компьютера пока пуста.</p>}
      {historyGroups.map(group => group.kind === "turns"
        ? <Transcript key={group.turns[0].id} turns={group.turns} onResume={resumeAgent} apiTransport={HELPNET_TRANSPORT} showStreamingDraft/>
        : <article key={`event:${group.event.id}`} className="helpnet-system-entry">
          <div className="helpnet-message helpnet-message-system">
            <div className="mb-1 text-xs text-mut">Helpnet · {new Date(group.event.created * 1000).toLocaleString()}</div>
            <Observation body={group.event.body}/>
          </div>
        </article>)}
      <ChatTasks ledger={run.taskLedger} turns={timeline.flatMap(row => row.kind === "turn" ? [row.turn] : [])}/>
    </div>
    {error && <p role="alert" className="px-5 text-danger">{error}</p>}
    {agent.workflow_root && <WorkflowRequestTray connected={true} runPrefix={agent.workflow_root}
      helpnetDevice={device.id} codeAgentRunId={agent.run_id ?? undefined} transport={HELPNET_TRANSPORT}/>}
    {remoteRunning && !run.running && <p role="status" className="px-5 text-sm text-t2">Задача этого ПК выполняется на сервере.</p>}
    {device.registration_active && <div className="helpnet-composer">
      <Composer scope="helpnet" allowSteering={false} sessionId={`helpnet:${device.id}`} value={draft}
        onChange={setDraft} onSend={send} running={busy} runControlState={run.runControlState} cancelError={run.cancelError}
        onStop={() => void stopAgent()} contextUsage={run.contextUsage}/>
      {!busy && agent.resumable && agent.run_id && !run.turns.some(turn => turn.kind === "agent" && turn.runId === agent.run_id && turn.resumable)
        && <button type="button" className="helpnet-resume" onClick={() => resumeAgent("", agent.run_id!)}>Продолжить</button>}
      {freshAsk ? <div role="alertdialog" aria-label="Подтверждение начала с чистого листа" className="helpnet-fresh-confirm">
        <p>Элира перестанет видеть всё, что выше в этом чате. Вы по-прежнему видите всю историю.</p>
        <button type="button" disabled={busy || checking} onClick={() => { setFreshAsk(false); void action("/fresh", "POST"); }}>Начать заново</button>
        <button type="button" onClick={() => setFreshAsk(false)}>Отмена</button>
      </div> : <button type="button" className="helpnet-fresh" disabled={busy || checking} onClick={() => setFreshAsk(true)}
        title="Элира не будет видеть сообщения выше; вы видите всю историю"><Eraser size={13}/> С чистого листа</button>}
    </div>}
    {device.vpn_removal === "unconfirmed" && <p role="status" className="p-3 text-sm">Регистрация закрыта. Отзыв VPN ещё не подтверждён.</p>}

    </section>
    <HelpnetPreviewSeparator open={previewOpen} width={previewWidth} onChange={onPreviewWidth}/>
    <aside id="helpnet-device-preview" className="helpnet-device-preview" aria-label="Превью ПК" hidden={!previewOpen}>
      <header className="helpnet-preview-heading"><strong>{deviceName(device)}</strong><span>Только этот компьютер</span></header>
      <div className="helpnet-preview-tabs" role="tablist" aria-label="Превью компьютера">
        {([["summary", "Сводка"], ["diagnostics", "Диагностика"], ["maintenance", "Компоненты"], ["updates", "Обновления"], ["files", "Файлы / патчи"], ["access", "Доступ"]] as const).map(([tab, label]) =>
          <button key={tab} role="tab" id={`helpnet-tab-${tab}`} aria-selected={previewTab === tab} aria-controls={`helpnet-panel-${tab}`} onClick={() => setPreviewTab(tab)}>{label}</button>)}
      </div>
      <div className="helpnet-preview-content">
        <div role="tabpanel" id="helpnet-panel-summary" aria-labelledby="helpnet-tab-summary" hidden={previewTab !== "summary"}>
          {previewTab === "summary" && <HelpnetFleet mode="summary" deviceId={device.id} openDevice={() => setPreviewTab("maintenance")}/>}
        </div>
        <div role="tabpanel" id="helpnet-panel-maintenance" aria-labelledby="helpnet-tab-maintenance" hidden={previewTab !== "maintenance"}>
          <HelpnetMaintenance device={device} refreshList={refreshList} refreshing={refreshing} refreshedAt={refreshedAt} refreshError={refreshError} expanded/>
        </div>
        <div role="tabpanel" id="helpnet-panel-diagnostics" aria-labelledby="helpnet-tab-diagnostics" hidden={previewTab !== "diagnostics"}>
    {device.registration_active && <div className="helpnet-compose-area">
      <details className="helpnet-tools"><summary>Диагностика и наблюдение{watch.state === "active" && <span>Наблюдение активно · {watchLabels[activeProfile]}</span>}</summary>
      <div className="helpnet-tool-controls">
        <button disabled={checking} onClick={() => void action("/diagnostics/snapshot", "POST")}>Состояние ПК</button>
        {journalProfile !== "service" && <button disabled={checking || (watch.state !== "active" && !validScope)}
          onClick={() => void action("/diagnostics/events", "POST", journalProfile === "apps" ? {profile:"apps",applications:journalApplications} : {profile:journalProfile})}>
          Журнал: {watchLabels[journalProfile]}</button>}
        {watch.state === "active" ? <div className="helpnet-watch-status" role="status">
          <p>{watchLabels[activeProfile]}{watch.service ? ": " + watch.service : watch.applications?.length ? ": " + watch.applications.join(", ") : activeProfile === "apps" ? ": все программы" : ""}
            {watch.until ? " · до " + new Date(watch.until * 1000).toLocaleTimeString() : ""}
            {watch.repair ? " · разрешён один запуск службы" : " · только чтение"}</p>
          <button disabled={checking} onClick={() => void action("/watch", "DELETE")}>Остановить наблюдение</button>
        </div> : <div className="helpnet-watch-form">
          <div className="helpnet-watch-fields">
            <label>Профиль<select aria-label="Профиль наблюдения" value={profile} disabled={checking}
              onChange={e => { setProfile(e.target.value as Exclude<WatchProfile, "legacy">); setRepair(false); }}>
              <option value="apps">Программы</option><option value="system">Система Windows</option><option value="service">Служба</option>
            </select></label>
            <label>Минуты<input aria-label="Длительность наблюдения в минутах" type="number" min={1} max={240} value={minutes} disabled={checking}
              onChange={e => setMinutes(Number(e.target.value))}/></label>
          </div>
          {profile === "apps" && <label>Программы через запятую<input aria-label="Программы для наблюдения" placeholder="chrome.exe, 1cv8.exe — пусто для всех" maxLength={648}
            value={applications} disabled={checking} onChange={e => setApplications(e.target.value)}/></label>}
          {profile === "apps" && <p>Сбои и зависания программ в журнале Application. До 8 имён .exe латиницей; пусто — все программы.</p>}
          {profile === "apps" && !validApplications && <p role="alert">Укажите до 8 имён .exe латиницей, без пути и специальных знаков.</p>}
          {profile === "system" && <p>Критические события, ошибки System и события запланированных перезагрузок.</p>}
          {profile === "service" && <>
            <label>Системное имя службы<input aria-label="Служба Windows" placeholder="Например, Spooler" maxLength={80} value={service} disabled={checking}
              onChange={e => {setService(e.target.value); setRepair(false);}}/></label>
            <label className="helpnet-watch-repair"><input type="checkbox" checked={repair} disabled={checking || !service}
              onChange={e => setRepair(e.target.checked)}/> При остановке запустить один раз</label>
          </>}
          <div className="helpnet-watch-start"><span>{profile === "service" && repair ? "Одна попытка запуска, затем проверка результата." : "Только чтение. Интервал проверок — 1 минута."}</span>
            <button disabled={checking || !Number.isInteger(minutes) || minutes<1 || minutes>240 || !validScope}
              onClick={() => void action("/watch", "POST", profile === "service" ? {minutes,profile,service,start_once:repair}
                : profile === "apps" ? {minutes,profile,applications:applicationNames} : {minutes,profile})}>Начать наблюдение</button></div>
        </div>}
        {watch.last_ok != null && <p className="helpnet-watch-last">Последняя подтверждённая проверка: {new Date(watch.last_ok * 1000).toLocaleString()}</p>}
        {watch.error && <p role="alert" className="helpnet-watch-error">Проверка не подтверждена: {watch.error}</p>}
      </div></details>
    </div>}
        </div>
        <div role="tabpanel" id="helpnet-panel-updates" aria-labelledby="helpnet-tab-updates" hidden={previewTab !== "updates"}>
          {previewTab === "updates" && <HelpnetFleet mode="updates" deviceId={device.id} openDevice={() => setPreviewTab("maintenance")}/>}
        </div>
        <div role="tabpanel" id="helpnet-panel-files" aria-labelledby="helpnet-tab-files" hidden={previewTab !== "files"}>
          {previewTab === "files" && <HelpnetDeviceFiles deviceId={device.id} onManage={() => setPreviewTab("access")}/>}
        </div>
        <div role="tabpanel" id="helpnet-panel-access" aria-labelledby="helpnet-tab-access" hidden={previewTab !== "access"}>
          <HelpnetDeviceAccess device={device} onChanged={async () => { await refreshList(); }}/>
        </div>
      </div>
    </aside>
  </div>;
}

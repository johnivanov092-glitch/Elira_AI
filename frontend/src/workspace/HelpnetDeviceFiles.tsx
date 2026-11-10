import { useCallback } from "react";
import { FileDown, RefreshCw } from "lucide-react";
import { HELPNET_TRANSPORT, helpnetRequest } from "../api/helpnet";
import { DownloadLink } from "../components/DownloadLink";
import { useHelpnetRefresh } from "./useHelpnetRefresh";
import { HelpnetInstallerDownload } from "./HelpnetBootstrap";

export type HelpnetFilesSnapshot = {
  workspace: string | null;
  files: { id: string; name: string; size: number; modified: number; url: string; kind: string }[];
};

export function HelpnetDeviceFiles({ deviceId, onManage }: { deviceId: string; onManage?: () => void }) {
  const load = useCallback((signal: AbortSignal) => helpnetRequest<HelpnetFilesSnapshot>(
    `/api/helpnet/devices/${encodeURIComponent(deviceId)}/files`, { signal }), [deviceId]);
  const { data, refreshing, error, refresh } = useHelpnetRefresh(load, 600_000);
  return <section className="helpnet-device-files" aria-label="Файлы и патчи этого ПК">
    <header><h2>Файлы / патчи</h2><button disabled={refreshing} onClick={() => void refresh()} aria-label="Обновить файлы ПК"><RefreshCw size={14}/> Обновить</button></header>
    <p className="helpnet-maintenance-muted">Документы и пакеты из рабочего пространства этого компьютера.</p>
    <HelpnetInstallerDownload/>
    <p className="helpnet-maintenance-muted">Патч предназначен для уже подключённого ПК. Полный пакет создаётся через «Добавить клиента».</p>
    {onManage && <button className="helpnet-refresh-button" onClick={onManage}>Подготовить пакет / патч</button>}
    {data?.workspace && <p className="helpnet-workspace-path" title={data.workspace}>{data.workspace}</p>}
    {error && <p role="alert">Не удалось получить файлы. {error}</p>}
    {refreshing && !data && <p role="status">Загружаем файлы…</p>}
    {data && !data.files.length && <p>Файлов пока нет. Созданные Элирой документы и подготовленные пакеты появятся здесь.</p>}
    <ul>{data?.files.map(file => <li key={file.id}>
      <DownloadLink name={file.name} url={file.url} transport={HELPNET_TRANSPORT}><FileDown size={16}/><span>{file.name}</span></DownloadLink>
      <small>{file.kind === "full-archived" ? "Архивный полный пакет — для штатного удаления; для подключения нужна новая выдача."
        : file.kind === "full" ? "Полный персональный пакет" : file.kind === "patch" ? "Персональный патч — перед запуском проверьте задание и срок в «Компонентах»." : "Документ этого ПК"}</small>
      <small>{(file.size / 1024).toLocaleString(undefined, { maximumFractionDigits: 1 })} КБ · {new Date(file.modified * 1000).toLocaleString()}</small>
    </li>)}</ul>
  </section>;
}

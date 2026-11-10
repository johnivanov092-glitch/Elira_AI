import { ChevronDown, Folder, PanelLeft, PanelRight, Settings } from "lucide-react";
import { useEffect, useState } from "react";
import { helpnetRequest } from "../api/helpnet";
import helpnetMark from "../assets/helpnet-mark.svg";
import { IconButton } from "../ui/Button";
import { ContextLibraryChip } from "./ContextLibraryChip";
import { DriftChip } from "./DriftChip";
import { ReleaseUpdateChip } from "./ReleaseUpdateChip";

type TopbarProps = {
  project: string;
  onPickProject: () => void;
  onSupport: () => void;
  onSettings: () => void;
  previewOpen: boolean;
  onTogglePreview: () => void;
  onExpandSidebar?: () => void;
};

/** Minimal Workflow topbar: project, runtime status, settings and artifacts. */
export function Topbar({
  project, onPickProject, onSupport, onSettings, previewOpen, onTogglePreview, onExpandSidebar,
}: TopbarProps) {
  const [unread, setUnread] = useState(0);
  const [available, setAvailable] = useState<boolean | null>(null);
  useEffect(() => {
    let current = true;
    async function refresh() {
      try {
        const result = await helpnetRequest<{unread:number}>("/api/helpnet/alerts", {timeoutMs:4000});
        if (!Number.isSafeInteger(result.unread) || result.unread < 0) throw new Error("Некорректный ответ Helpnet.");
        if (current) {
          setUnread(result.unread);
          setAvailable(true);
        }
      } catch {
        if (current) { setUnread(0); setAvailable(false); }
      }
    }
    void refresh();
    const timer = window.setInterval(refresh, 10000);
    return () => { current = false; window.clearInterval(timer); };
  }, []);
  return (
    <header className="flex items-center gap-3 border-b border-line px-3 py-2">
      {onExpandSidebar && <IconButton onClick={onExpandSidebar} title="Показать список чатов" aria-label="Показать список чатов"
        aria-controls="elira-sidebar" aria-expanded="false">
        <PanelLeft size={16} />
      </IconButton>}
      <button
        type="button"
        onClick={onPickProject}
        title={project ? `Папка проекта: ${project}` : "Выбрать папку проекта"}
        className="flex shrink-0 items-center gap-2 rounded-lg border border-line bg-surface px-2.5 py-1.5 text-[11.5px] text-t2 transition-colors hover:bg-hover hover:text-tx"
      >
        <Folder size={14} className="shrink-0 text-ac" />
        <span>Папка</span>
        <ChevronDown size={13} className="shrink-0 text-mut" />
      </button>
      <button type="button" onClick={onSupport}
        title={available === false ? "Helpnet недоступен — откройте окно для подробностей" : available ? "Клиенты Helpnet" : "Проверяем соединение Helpnet"}
        className="flex shrink-0 items-center gap-2 rounded-lg border border-line bg-surface px-2.5 py-1.5 text-xs text-t2 transition-colors hover:bg-hover hover:text-tx">
        <img src={helpnetMark} alt="" aria-hidden="true" className="h-[18px] w-[18px] shrink-0" />
        <span>Helpnet</span>
        {available === false && <span className="h-1.5 w-1.5 rounded-full bg-amber-400" aria-label="Helpnet недоступен" />}
        {unread > 0 && <span className="text-ac" aria-label="Новые оповещения">{unread}</span>}
      </button>

      <div className="ml-auto flex gap-2">
        <ReleaseUpdateChip />
        <DriftChip />
        <ContextLibraryChip />
        <IconButton onClick={onSettings} title="Настройки" aria-label="Настройки">
          <Settings size={16} />
        </IconButton>
        <IconButton onClick={onTogglePreview} active={previewOpen} title="Превью" aria-label="Превью">
          <PanelRight size={16} />
        </IconButton>
      </div>
    </header>
  );
}

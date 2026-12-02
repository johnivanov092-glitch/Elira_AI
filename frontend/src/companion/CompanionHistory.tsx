// Past companion conversations right in the companion (John 2026-12-02), without the main window.
import { useEffect, useState } from "react";
import { History, Loader2, X } from "lucide-react";
import { listCodeSessions, type CodeSessionMeta } from "../api/codeAgent";
import { historyLabel, isCompanionChat, shortTime } from "./companionState";

const HISTORY_LIMIT = 12;

export function CompanionHistory({ currentId, onPick, onClose }: {
  currentId: string | null;
  onPick: (id: string) => void;
  onClose: () => void;
}) {
  const [chats, setChats] = useState<CodeSessionMeta[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    listCodeSessions()
      .then((sessions) => {
        if (!alive) return;
        setChats(sessions
          .filter((session) => isCompanionChat(session.title) && session.id !== currentId)
          .sort((a, b) => b.updated_at - a.updated_at)
          .slice(0, HISTORY_LIMIT));
      })
      .catch((reason: unknown) => { if (alive) setError(reason instanceof Error ? reason.message : String(reason)); });
    return () => { alive = false; };
  }, [currentId]);

  return (
    <div className="cmp-panel cmp-history" data-hit="history" onKeyDown={(event) => { if (event.key === "Escape") onClose(); }}>
      <div className="cmp-panel-head">
        <span><History size={13} /> Прошлые разговоры</span>
        <button type="button" className="cmp-icon" aria-label="Закрыть список разговоров" onClick={onClose}><X size={15} /></button>
      </div>
      {error ? <p className="cmp-panel-note">Не получилось загрузить список: {error}</p>
        : chats === null ? <p className="cmp-panel-note"><Loader2 size={12} className="cmp-spin" /> Загружаю…</p>
          : chats.length === 0 ? <p className="cmp-panel-note">Прошлых разговоров пока нет.</p>
            : (
              <ul className="cmp-history-list">
                {chats.map((chat) => (
                  <li key={chat.id}>
                    <button type="button" onClick={() => onPick(chat.id)} title={chat.title}>
                      <span>{historyLabel(chat.title)}</span>
                      <time>{shortTime(chat.updated_at)}</time>
                    </button>
                  </li>
                ))}
              </ul>
            )}
    </div>
  );
}

import { useCallback, useEffect, useRef, useState } from "react";
import { AlertTriangle, CheckCircle2, Loader2, RefreshCw } from "lucide-react";
import { fetchHelpnetRuntimeCode, restartHelpnetOperator, type HelpnetRestartOutcome, type HelpnetRuntimeCode } from "../api/helpnet";

// Owner 2026-12-01: a button instead of restarting the Helpnet operator by hand. It shows only when
// the operator's backend code changed since it started (UI changes are served from disk and never
// need it) and runs the separate restart task, which checks that the PC chats are quiet first.
const POLL_MS = 60_000;
const RESTART_POLL_MS = 2_000;
const RESTART_TIMEOUT_MS = 180_000;

/** The restart script reports in English; the operator reads Russian. */
export function restartReason(reason?: string): string {
  const text = reason ?? "";
  if (/not quiet/i.test(text)) return "в чатах ПК идёт работа — попробуйте, когда она закончится";
  if (/enrollment lock/i.test(text)) return "идёт выдача пакета клиенту — попробуйте позже";
  if (/do not import cleanly|is missing|not a Git/i.test(text)) return "код в папке не загружается — оператор остался на прежнем коде";
  if (/not both running/i.test(text)) return "задачи Helpnet запущены не обе — перезапуск отменён";
  if (/device list|source catalog/i.test(text)) return "после перезапуска не сошёлся список ПК — вернул прежние настройки";
  if (/task did not start/i.test(text)) return "планировщик Windows не запустил задачу перезапуска (две попытки) — нажмите ещё раз";
  return text || "причина не указана";
}

type Phase =
  | { kind: "idle" }
  | { kind: "restarting"; since: number }
  | { kind: "done"; commit: string | null }
  | { kind: "failed"; message: string };

function finishedBadly(last: HelpnetRestartOutcome | null): last is HelpnetRestartOutcome {
  return Boolean(last && (last.status === "refused" || last.status === "failed"));
}

export function HelpnetCodeUpdate({
  load = fetchHelpnetRuntimeCode, restart = restartHelpnetOperator, pollMs = POLL_MS,
  restartPollMs = RESTART_POLL_MS, timeoutMs = RESTART_TIMEOUT_MS, now = Date.now,
}: {
  load?: () => Promise<HelpnetRuntimeCode>;
  restart?: () => Promise<HelpnetRestartOutcome>;
  pollMs?: number;
  restartPollMs?: number;
  timeoutMs?: number;
  now?: () => number;
}) {
  const [code, setCode] = useState<HelpnetRuntimeCode | null>(null);
  const [phase, setPhase] = useState<Phase>({ kind: "idle" });
  const [busy, setBusy] = useState(false);
  const phaseRef = useRef(phase);
  phaseRef.current = phase;

  const refresh = useCallback(async () => {
    const current = phaseRef.current;
    try {
      const next = await load();
      setCode(next);
      if (current.kind !== "restarting") return;
      // A new process (started after the request) on the working tree's code is the success proof.
      if (next.started_at * 1000 > current.since && !next.stale) setPhase({ kind: "done", commit: next.loaded_commit });
      else if (finishedBadly(next.restart.last)) setPhase({ kind: "failed", message: restartReason(next.restart.last.reason) });
      else if (now() - current.since > timeoutMs) setPhase({ kind: "failed", message: "перезапуск не подтвердился за 3 минуты — проверьте оператора" });
    } catch {
      // While restarting the operator is briefly away; otherwise keep the last known state quietly.
      if (current.kind === "restarting" && now() - current.since > timeoutMs) {
        setPhase({ kind: "failed", message: "оператор не отвечает после перезапуска" });
      }
    }
  }, [load, now, timeoutMs]);

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => void refresh(), phase.kind === "restarting" ? restartPollMs : pollMs);
    const onFocus = () => void refresh();
    window.addEventListener("focus", onFocus);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener("focus", onFocus);
    };
  }, [refresh, phase.kind, pollMs, restartPollMs]);

  useEffect(() => {
    if (phase.kind !== "done") return;
    const timer = window.setTimeout(() => setPhase({ kind: "idle" }), 15_000);
    return () => window.clearTimeout(timer);
  }, [phase]);

  async function start() {
    if (busy) return;
    setBusy(true);
    try {
      await restart();
      setPhase({ kind: "restarting", since: now() });
    } catch (error) {
      setPhase({ kind: "failed", message: error instanceof Error ? error.message : String(error) });
    } finally {
      setBusy(false);
    }
  }

  if (phase.kind === "restarting") return (
    <div role="status" className="helpnet-code-update" data-code-update="restarting">
      <span><Loader2 size={14} className="shrink-0 animate-spin" aria-hidden /> Перезапускаю оператор Helpnet — чаты ПК недоступны несколько секунд…</span>
    </div>
  );
  if (phase.kind === "done") return (
    <div role="status" className="helpnet-code-update" data-code-update="done">
      <span><CheckCircle2 size={14} className="shrink-0 text-success" aria-hidden /> Оператор перезапущен{phase.commit ? ` на ${phase.commit}` : ""}.</span>
    </div>
  );
  if (phase.kind === "failed") return (
    <div role="alert" className="helpnet-code-update is-failed" data-code-update="failed">
      <span><AlertTriangle size={14} className="shrink-0" aria-hidden /> Перезапуск не выполнен: {phase.message}</span>
      <button type="button" onClick={() => setPhase({ kind: "idle" })}>Скрыть</button>
    </div>
  );
  if (!code?.stale) return null;
  const versions = code.loaded_commit && code.current_commit && code.loaded_commit !== code.current_commit
    ? `: оператор работает на ${code.loaded_commit}, в папке ${code.current_commit}` : "";
  return (
    <div className="helpnet-code-update" data-code-update="stale">
      <span><RefreshCw size={14} className="shrink-0" aria-hidden /> Код Helpnet обновлён{versions}. Изменения дойдут до чатов ПК после перезапуска.</span>
      {code.uncommitted
        ? <span className="helpnet-code-update-note">В папке незакоммиченные правки бэкенда ({code.uncommitted}) — сначала закоммитьте их.</span>
        : !code.restart.task_installed
          ? <span className="helpnet-code-update-note">Задача перезапуска не установлена.</span>
          : <button type="button" disabled={busy} onClick={() => void start()}>{busy ? "Запускаю…" : "Перезапустить"}</button>}
    </div>
  );
}

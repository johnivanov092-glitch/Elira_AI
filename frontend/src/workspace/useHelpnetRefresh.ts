import { useCallback, useEffect, useRef, useState } from "react";

/** Read-only snapshots: one bounded request, with no replay of maintenance actions. */
export function useHelpnetRefresh<T>(load: (signal: AbortSignal) => Promise<T>, intervalMs: number, enabled = true) {
  const [data, setData] = useState<T | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState("");
  const [refreshedAt, setRefreshedAt] = useState<Date | null>(null);
  const generation = useRef(0);
  const pending = useRef<AbortController | null>(null);

  const refresh = useCallback(async (): Promise<boolean> => {
    if (!enabled) return false;
    const current = ++generation.current;
    pending.current?.abort();
    const controller = new AbortController();
    pending.current = controller;
    setRefreshing(true); setError("");
    let timedOut = false;
    const timer = window.setTimeout(() => { timedOut = true; controller.abort(); }, 15_000);
    let abort: (() => void) | undefined;
    try {
      // The API client skips its timeout for caller-owned signals. Bound the whole
      // read (including the response body), even when a transport ignores abort.
      const result = await new Promise<T>((resolve, reject) => {
        abort = () => reject(new DOMException("Snapshot request aborted", "AbortError"));
        controller.signal.addEventListener("abort", abort, { once: true });
        Promise.resolve().then(() => load(controller.signal)).then(resolve, reject);
      });
      if (current !== generation.current) return false;
      setData(result); setRefreshedAt(new Date());
      return true;
    } catch (cause) {
      if (current === generation.current) setError(timedOut
        ? "Сервер не ответил за 15 с. Попробуйте обновить ещё раз."
        : cause instanceof Error ? cause.message : String(cause));
      return false;
    } finally {
      window.clearTimeout(timer);
      if (abort) controller.signal.removeEventListener("abort", abort);
      if (current === generation.current) { pending.current = null; setRefreshing(false); }
    }
  }, [enabled, load]);

  useEffect(() => {
    if (!enabled) { setRefreshing(false); return; }
    void refresh();
    const timer = window.setInterval(() => { if (!pending.current) void refresh(); }, intervalMs);
    return () => {
      ++generation.current;
      pending.current?.abort(); pending.current = null;
      window.clearInterval(timer);
    };
  }, [enabled, intervalMs, refresh]);

  return { data, refreshing, error, refreshedAt, refresh };
}

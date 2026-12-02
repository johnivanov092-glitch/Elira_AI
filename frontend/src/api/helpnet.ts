import { invoke, isTauri } from "@tauri-apps/api/core";
import { request, type ApiRequestOptions, type ApiTransport } from "./client";
import type { CodeAgentStreamEvent } from "./codeAgent";

export const HELPNET_ORIGIN = "http://127.0.0.1:8742";
export const HELPNET_PAGE_URL = `${HELPNET_ORIGIN}/?view=helpnet`;
/** The existing operator owns Helpnet data, runs and the private TLS registrar. */
export const HELPNET_TRANSPORT: ApiTransport = Object.freeze({ baseUrl: HELPNET_ORIGIN });

export function helpnetRequest<T = unknown>(path: string, options?: ApiRequestOptions): Promise<T> {
  return request<T>(path, options, HELPNET_TRANSPORT);
}

/** Outcome the restart task writes (operator-restart.json), only its non-sensitive fields. */
export type HelpnetRestartOutcome = {
  status: "requested" | "running" | "done" | "failed" | "refused";
  reason?: string; operation?: string; requested_at?: string; started?: string; finished?: string;
};
/** Whether the operator still runs the backend code it started with (operator-only route). */
export type HelpnetRuntimeCode = {
  stale: boolean; loaded_commit: string | null; current_commit: string | null; uncommitted: number | null;
  started_at: number; restart: { task_installed: boolean; last: HelpnetRestartOutcome | null };
};

export function fetchHelpnetRuntimeCode(signal?: AbortSignal): Promise<HelpnetRuntimeCode> {
  return helpnetRequest<HelpnetRuntimeCode>("/api/helpnet/runtime/code", { signal });
}

export function restartHelpnetOperator(): Promise<HelpnetRestartOutcome> {
  return helpnetRequest<HelpnetRestartOutcome>("/api/helpnet/runtime/restart", { method: "POST" });
}

export type HelpnetBootstrapIssue = {
  id: string; device: string; request_id: string; package_request_id: string; job_id: string;
  kind: "initial_patch" | "recovery"; operations: string[];
  package_sha256: string; manifest_sha256: string; request_sha256: string; source_manifest_sha256: string;
  created_at: number; expires_at: number; package_expires_at: number;
  state: "issued" | "claimed" | "expired" | "revoked"; claimed_at: number | null;
  can_replace: boolean; can_revoke: boolean;
};
export type HelpnetBootstrapState = { protocol: 1; issue: HelpnetBootstrapIssue | null };
export type HelpnetBootstrapResult = HelpnetBootstrapState & { code?: string };

function bootstrapPath(device: string) {
  if (!/^client-[a-f0-9]{24}$/.test(device)) throw new Error("Invalid Helpnet device.");
  return `/api/helpnet/devices/${device}/maintenance/bootstrap-code`;
}

export async function fetchHelpnetBootstrap(device: string, signal?: AbortSignal): Promise<HelpnetBootstrapState> {
  const result = await helpnetRequest<HelpnetBootstrapState>(bootstrapPath(device), { signal, cache: "no-store" });
  // Metadata reads must never retain a secret, even if an unexpected field is returned.
  return { protocol: result.protocol, issue: result.issue };
}

export function issueHelpnetBootstrap(device: string, requestId: string): Promise<HelpnetBootstrapResult> {
  return helpnetRequest(bootstrapPath(device), { method: "POST", body: { request_id: requestId }, cache: "no-store", timeoutMs: 240_000 });
}

export function replaceHelpnetBootstrap(device: string, issue: string, requestId: string): Promise<HelpnetBootstrapResult> {
  return helpnetRequest(bootstrapPath(device) + `/${encodeURIComponent(issue)}/replace`, {
    method: "POST", body: { request_id: requestId }, cache: "no-store", timeoutMs: 240_000,
  });
}

export function revokeHelpnetBootstrap(device: string, issue: string): Promise<HelpnetBootstrapState> {
  return helpnetRequest(bootstrapPath(device) + `/${encodeURIComponent(issue)}`, { method: "DELETE", cache: "no-store" });
}

export function downloadHelpnetBootstrapInstaller(): Promise<Blob> {
  return helpnetRequest("/api/helpnet/maintenance/bootstrap-installer", { responseType: "blob", cache: "no-store" });
}

export type HelpnetChatEvent = { id: number; kind: string; body: string; created: number };
export type HelpnetJournalRun = {
  run_id: string; question: string; started: number; finished: number | null;
  event_ids: number[]; events: CodeAgentStreamEvent[]; available: boolean; resumable: boolean;
};
export type HelpnetHistoryProjection = { device: string; events: HelpnetChatEvent[]; runs: HelpnetJournalRun[] };

export function fetchHelpnetHistory(device: string): Promise<HelpnetHistoryProjection> {
  if (!/^client-[a-f0-9]{24}$/.test(device)) throw new Error("Invalid Helpnet device.");
  return helpnetRequest<HelpnetHistoryProjection>(`/api/helpnet/devices/${device}/transcript`);
}

export async function openHelpnetWorkspace(): Promise<void> {
  if (isTauri()) {
    await invoke("open_helpnet_window");
    return;
  }
  window.location.assign(HELPNET_PAGE_URL);
}

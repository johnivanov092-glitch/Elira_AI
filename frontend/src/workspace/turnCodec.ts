import type { CodeAgentToolCall } from "../api/codeAgent";
import type { Turn } from "./types";

type StoredToolCall = CodeAgentToolCall & {
  old_content_from_previous?: true;
  task_outcome?: unknown;
  command_progress?: unknown;
  runtime_activation?: unknown;
};

function fileWritePath(call: CodeAgentToolCall): string | undefined {
  return call?.tool === "write_file" || call?.tool === "edit_file" ? call.touched_path || undefined : undefined;
}

function rememberFileWrite(files: Map<string, string>, path: string, call: CodeAgentToolCall): void {
  if (typeof call.new_content === "string") files.set(path, call.new_content);
  else files.delete(path);
}

/** Keep display data and tool receipts, dropping repeated runtime checkpoints. */
export function serializeTurns(turns: Turn[]): unknown[] {
  const files = new Map<string, string>();
  let latestFileWrite: CodeAgentToolCall | undefined;
  for (const turn of turns) {
    if (turn.kind !== "agent" || !Array.isArray(turn.toolCalls)) continue;
    for (const call of turn.toolCalls) if (fileWritePath(call)) latestFileWrite = call;
  }
  return turns.map((t) => {
    if (t.kind === "agent") {
      return {
        ...t,
        running: false,
        activeTool: undefined,
        toolCalls: Array.isArray(t.toolCalls) ? t.toolCalls.map((call: StoredToolCall) => {
          if (!call || typeof call !== "object") return call;
          const { task_outcome, command_progress, runtime_activation, ...stored } = call;
          const path = fileWritePath(call);
          if (!path) return stored;
          const previous = files.get(path);
          rememberFileWrite(files, path, call);
          // Keep the current Preview legible to older clients. Reuse exact
          // previous file bytes only where the reference costs less to store.
          if (call !== latestFileWrite && typeof call.old_content === "string"
            && call.old_content.length > 32 && call.old_content === previous) {
            return { ...stored, old_content: undefined, old_content_from_previous: true };
          }
          return stored;
        }) : t.toolCalls,
      };
    }
    if (t.kind === "files") return { ...t, files: t.files.map((f) => ({ ...f, url: undefined })) };
    return t;
  });
}

/** Parse stored turns back into the live shape; tolerant of legacy/unknown rows. */
export function deserializeTurns(raw: unknown[]): Turn[] {
  if (!Array.isArray(raw)) return [];
  const out: Turn[] = [];
  const files = new Map<string, string>();
  for (const x of raw) {
    if (!x || typeof x !== "object" || !("kind" in x)) continue;
    const t = x as Turn;
    if (t.kind === "user" || t.kind === "files") out.push(t);
    else if (t.kind === "agent") {
      out.push({
        ...t,
        running: false,
        activeTool: undefined,
        toolCalls: Array.isArray(t.toolCalls) ? t.toolCalls.map((call: StoredToolCall) => {
          if (!call || typeof call !== "object") return call;
          const path = fileWritePath(call);
          if (!path) return call;
          const previous = files.get(path);
          rememberFileWrite(files, path, call);
          if (call.old_content_from_previous !== true) return call;
          const { old_content_from_previous, ...restored } = call;
          return previous !== undefined && restored.old_content === undefined
            ? { ...restored, old_content: previous }
            : restored;
        }) : t.toolCalls,
      });
    }
  }
  return out;
}

import { useMemo, useState } from "react";
import { Loader2 } from "lucide-react";
import type { CodeAgentToolCall } from "../api/codeAgent";
import type { AgentTurnData } from "./types";
import { toolIcon } from "./toolIcon";
import { cn } from "../ui/cn";
import "./ToolCallGroup.css";

// Owner's choice 2026-12-01 (variant A, "Лента"): the work of a turn is a vertical line. Every
// visible step note is a dot on it, the tools of that step are short chips under the note, and a
// chip opens its arguments and result. Only the centre column changes; the reply still collapses
// all of this into "Ход работы" once the answer is accepted (AgentTurn).

// The single meaningful bit of an args object, flattened + capped.
function shortArg(args: Record<string, unknown>): string {
  // math carries one MATH request object: show its operation and expression.
  const request = args.request;
  if (request && typeof request === "object") {
    const fields = request as Record<string, unknown>;
    const flat = [fields.operation, fields.expression].filter((v) => typeof v === "string" && v).join(" ");
    if (flat) return flat.length > 72 ? flat.slice(0, 72) + "…" : flat;
  }
  for (const key of ["path", "command", "query", "pattern", "url", "task", "code", "host", "action", "text"]) {
    const value = args[key];
    if (typeof value === "string" && value) {
      const flat = value.replace(/\s+/g, " ").trim();
      return flat.length > 72 ? flat.slice(0, 72) + "…" : flat;
    }
  }
  return "";
}

// Terminal conditions remain visible at the step where the run stopped.
const FAILED_STOP_LABELS: Record<string, string> = {
  timeout: "таймаут",
  context_limit: "переполнен контекст",
  error: "ошибка",
  cancelled: "остановлено",
};

// Presentation of actual tool_started events, not a timer or inferred progress.
const ACTIVE_LABELS: Record<string, string> = {
  read_file: "Читаю файл",
  write_file: "Записываю файл",
  edit_file: "Изменяю файл",
  glob: "Ищу файлы в проекте",
  grep: "Ищу в проекте",
  run_bash: "Выполняю команду",
  web_search: "Ищу в интернете",
  web_fetch: "Читаю страницу",
  browser: "Работаю в браузере",
  computer: "Работаю с приложением",
  recall: "Ищу по индексу проекта",
  memory: "Работаю с памятью",
  library: "Читаю Библиотеку",
  todo_update: "Обновляю план",
  delegate_task: "Передаю задачу агенту",
  capability_load: "Подключаю инструменты",
  mcp: "Работаю с MCP",
  runtime_control: "Работаю с MCP",
  telegram: "Работаю с Telegram",
  itops_registry: "Смотрю цели IT Ops",
  ssh_read: "Читаю файл на сервере",
  ssh_write: "Записываю файл на сервере",
  ssh_run: "Выполняю команду на сервере",
  ssh_list_hosts: "Проверяю доступные серверы",
  resource_publish: "Подготавливаю файл для скачивания",
  math: "Считаю",
  calc: "Считаю",
  finance_calc: "Считаю смету",
  unit_convert: "Перевожу единицы",
  csv: "Считаю по таблице",
};

function activeLabel(tool: string): string {
  // Workflow step events already carry their own human-readable label.
  if (tool.startsWith("Шаг ")) return tool;
  return ACTIVE_LABELS[tool] ?? "Вызываю инструмент";
}

const FILE_TOOLS = new Set(["read_file", "write_file", "edit_file", "ssh_read", "ssh_write"]);
// Chips shown before "+ ещё N" on one step.
const CHIP_LIMIT = 8;
// Consecutive calls of one tool from this length on share one "×N" chip.
const GROUP_FROM = 3;

function compactPath(path: string): string {
  const tail = path.replace(/\\/g, "/").split("/").filter(Boolean).slice(-2).join("/");
  return tail.length > 40 ? "…" + tail.slice(-39) : tail;
}

function lines(value: unknown): string[] {
  return typeof value === "string" && value ? value.replace(/\r\n/g, "\n").split("\n") : [];
}

/** Lines an edit or write changed, from its own arguments. An edit's identical leading and trailing
 *  lines (context the model repeats) are not counted; a write counts every line it wrote. */
export function lineStat(call: CodeAgentToolCall): { added: number; removed: number } | undefined {
  if (call.ok === false) return undefined;
  if (call.tool === "write_file") {
    const added = lines(call.arguments.content).length;
    return added ? { added, removed: 0 } : undefined;
  }
  if (call.tool !== "edit_file") return undefined;
  const before = lines(call.arguments.old_string);
  const after = lines(call.arguments.new_string);
  let head = 0;
  while (head < before.length && head < after.length && before[head] === after[head]) head++;
  let tail = 0;
  while (tail < before.length - head && tail < after.length - head
    && before[before.length - 1 - tail] === after[after.length - 1 - tail]) tail++;
  const removed = before.length - head - tail;
  const added = after.length - head - tail;
  return added || removed ? { added, removed } : undefined;
}

function chipText(call: CodeAgentToolCall): { label: string; title: string } {
  if (call.tool === "runtime_control" && call.arguments.operation === "skill_load") {
    const state = call.ok === false ? "Ошибка загрузки навыка" : call.skill ? "Навык загружен" : "Загрузка навыка";
    const detail = [call.skill?.title ?? String(call.arguments.name ?? ""), call.skill?.reason].filter(Boolean).join(" · ");
    const label = detail ? `${state} · ${detail}` : state;
    return { label, title: label };
  }
  if (call.tool === "runtime_control" && call.arguments.operation === "skill_list") {
    return { label: "Каталог навыков", title: "Каталог навыков" };
  }
  const path = call.arguments.path;
  if (FILE_TOOLS.has(call.tool) && typeof path === "string" && path) {
    return { label: compactPath(path), title: `${call.tool} ${path}` };
  }
  const gist = shortArg(call.arguments);
  const short = gist.length > 36 ? gist.slice(0, 36) + "…" : gist;
  return { label: short ? `${call.tool} ${short}` : call.tool, title: gist ? `${call.tool} ${gist}` : call.tool };
}

type Indexed = { call: CodeAgentToolCall; idx: number };
type Segment = { key: string; note?: NonNullable<AgentTurnData["stepNotes"]>[number]; calls: Indexed[] };
type Entry = { kind: "call"; item: Indexed } | { kind: "group"; first: number; items: Indexed[] };

function buildSegments(calls: CodeAgentToolCall[], notes: NonNullable<AgentTurnData["stepNotes"]>): Segment[] {
  const indexed = calls.map((call, idx) => ({ call, idx }));
  if (!notes.length) return [{ key: "calls", calls: indexed }];
  // Step numbers restart on Resume/delivery. Anchor notes to the append-only
  // tool log instead, preserving the exact chronology across continuations.
  const segments: Segment[] = [];
  const before = indexed.slice(0, notes[0].toolCallIndex);
  if (before.length) segments.push({ key: "before-notes", calls: before });
  notes.forEach((note, index) => {
    const end = notes[index + 1]?.toolCallIndex ?? calls.length;
    segments.push({ key: note.id, note, calls: indexed.slice(note.toolCallIndex, end) });
  });
  return segments;
}

function buildEntries(calls: Indexed[]): Entry[] {
  const entries: Entry[] = [];
  let index = 0;
  while (index < calls.length) {
    let end = index + 1;
    while (end < calls.length && calls[end].call.tool === calls[index].call.tool) end++;
    const run = calls.slice(index, end);
    if (run.length >= GROUP_FROM) entries.push({ kind: "group", first: run[0].idx, items: run });
    else run.forEach((item) => entries.push({ kind: "call", item }));
    index = end;
  }
  return entries;
}

const CHIP = "inline-flex max-w-full items-center gap-1.5 rounded-md border px-1.5 py-0.5 text-[11.5px] transition-colors";
const DANGER_BORDER = { borderColor: "color-mix(in srgb, var(--color-danger) 55%, transparent)" };

function CallChip({ call, selected, onSelect }: { call: CodeAgentToolCall; selected: boolean; onSelect: () => void }) {
  const Icon = toolIcon(call.tool);
  const err = call.ok === false;
  const { label, title } = chipText(call);
  const stat = lineStat(call);
  return (
    <button
      type="button"
      onClick={onSelect}
      aria-pressed={selected}
      title={title}
      data-tool-chip={call.tool}
      className={cn(CHIP, "bg-surface hover:bg-hover",
        err ? "text-danger" : selected ? "border-acl text-tx" : "border-line text-t2 hover:text-tx")}
      style={err ? DANGER_BORDER : undefined}
    >
      <Icon size={12} className="shrink-0" aria-hidden />
      <span className="min-w-0 truncate font-mono">{label}</span>
      {stat && (
        <span className="shrink-0 font-mono tabular-nums">
          {stat.added > 0 && <span className="text-success">+{stat.added}</span>}
          {stat.added > 0 && stat.removed > 0 && " "}
          {stat.removed > 0 && <span className="text-danger">−{stat.removed}</span>}
        </span>
      )}
    </button>
  );
}

function GroupChip({ tool, items, open, onToggle }: { tool: string; items: Indexed[]; open: boolean; onToggle: () => void }) {
  const Icon = toolIcon(tool);
  const err = items.some(({ call }) => call.ok === false);
  return (
    <button
      type="button"
      onClick={onToggle}
      aria-expanded={open}
      data-tool-group={tool}
      className={cn(CHIP, "bg-surface hover:bg-hover", err ? "text-danger" : "border-line text-t2 hover:text-tx")}
      style={err ? DANGER_BORDER : undefined}
    >
      <Icon size={12} className="shrink-0" aria-hidden />
      <span className="font-mono">{tool}</span>
      <span className="rounded border border-line bg-card px-1 text-[10.5px] text-mut">×{items.length}</span>
    </button>
  );
}

// Heavy arguments and results mount only for the chip that was opened.
function CallDetail({ call }: { call: CodeAgentToolCall }) {
  return (
    <div className="mt-2 min-w-0 space-y-2 rounded-lg border border-line bg-surface p-3 text-[11.5px]" data-tool-detail>
      <div className="flex flex-wrap gap-x-3 gap-y-1 text-mut">
        <span>Инструмент: {call.tool}</span>
        <span>Шаг {call.step}</span>
        {call.exit_code != null && <span>Код выхода: {call.exit_code}</span>}
        {call.auto_verifier && <span className="rounded border border-line px-1 text-[10px] text-t2" title="Проверка выполнена средой исполнения">runtime</span>}
      </div>
      <div>
        <div className="mb-1 text-t2">Аргументы</div>
        <pre className="max-h-60 overflow-auto whitespace-pre-wrap break-words rounded-lg border border-line bg-card p-3 font-mono text-t2">{JSON.stringify(call.arguments, null, 2)}</pre>
      </div>
      <div>
        <div className="mb-1 text-t2">Результат</div>
        <pre className={cn("max-h-60 overflow-auto whitespace-pre-wrap break-words rounded-lg border border-line bg-card p-3 font-mono", call.ok === false ? "text-danger" : "text-t2")}>{call.result || "Пустой результат"}</pre>
      </div>
    </div>
  );
}

function TimelineNode({ segment, activeTool, stopReason, reasoning }: {
  segment: Segment;
  activeTool?: string;
  stopReason?: string;
  reasoning?: boolean;
}) {
  const [selected, setSelected] = useState<number | null>(null);
  const [showAll, setShowAll] = useState(false);
  const [openGroups, setOpenGroups] = useState<ReadonlySet<number>>(() => new Set());
  const entries = useMemo(() => buildEntries(segment.calls), [segment.calls]);
  // Stop live animation at a terminal event; the turn owns the overall answer status.
  const failedLabel = stopReason ? FAILED_STOP_LABELS[stopReason] : undefined;
  const liveTool = failedLabel ? undefined : activeTool;
  const live = Boolean(liveTool || (!failedLabel && reasoning));
  const failed = Boolean(failedLabel) || segment.calls.some(({ call }) => call.ok === false);
  // Only an explicit receipt confirms success; legacy/unknown results stay neutral.
  const confirmed = segment.calls.length > 0 && segment.calls.every(({ call }) => call.ok === true);
  const visible = showAll ? entries : entries.slice(0, CHIP_LIMIT);
  const hidden = entries.length - visible.length;
  const chosen = selected === null ? undefined : segment.calls.find(({ idx }) => idx === selected)?.call;
  const select = (idx: number) => setSelected((current) => (current === idx ? null : idx));
  const toggleGroup = (first: number) => setOpenGroups((current) => {
    const next = new Set(current);
    if (next.has(first)) next.delete(first);
    else next.add(first);
    return next;
  });

  return (
    <li className="activity-node" data-activity-node={segment.key}>
      <span
        className={cn("activity-dot", live ? "activity-dot-live" : failed ? "bg-danger" : confirmed ? "bg-success" : "bg-mut")}
        aria-hidden
      />
      {segment.note && (
        <p data-step-note={segment.note.id} className="whitespace-pre-wrap break-words text-[12.5px] leading-relaxed text-t2">{segment.note.text}</p>
      )}
      {entries.length > 0 && (
        <div className="mt-1 flex flex-wrap gap-1">
          {visible.map((entry) => entry.kind === "call"
            ? <CallChip key={entry.item.idx} call={entry.item.call} selected={selected === entry.item.idx} onSelect={() => select(entry.item.idx)} />
            : <span key={`g${entry.first}`} className="contents">
                <GroupChip tool={entry.items[0].call.tool} items={entry.items} open={openGroups.has(entry.first)} onToggle={() => toggleGroup(entry.first)} />
                {openGroups.has(entry.first) && entry.items.map(({ call, idx }) => (
                  <CallChip key={idx} call={call} selected={selected === idx} onSelect={() => select(idx)} />
                ))}
              </span>)}
          {hidden > 0 && (
            <button type="button" onClick={() => setShowAll(true)} className={cn(CHIP, "border-line text-mut hover:bg-hover hover:text-tx")}>
              + ещё {hidden}
            </button>
          )}
        </div>
      )}
      {chosen && <CallDetail call={chosen} />}
      {live && (
        <span role="status" aria-live="polite" aria-atomic="true" className="mt-1.5 flex min-w-0 items-center gap-2 text-[12.5px] text-t2">
          <Loader2 size={13} className="tool-activity-spinner shrink-0" aria-hidden />
          <span className="tool-activity-live break-words">{reasoning ? "Рассуждаю" : activeLabel(liveTool ?? "")}</span>
        </span>
      )}
      {failedLabel && <div className="mt-1 text-[11.5px] text-danger">{failedLabel} · задача не завершена</div>}
    </li>
  );
}

/** The work of one turn as a line of steps: notes stay visible, each step's tools are chips. */
export function ToolActivity({ calls, notes = [], activeTool, stopReason, reasoning }: {
  calls: CodeAgentToolCall[];
  notes?: AgentTurnData["stepNotes"];
  activeTool?: string;
  stopReason?: string;
  reasoning?: boolean;
}) {
  const segments = useMemo(() => buildSegments(calls, notes), [calls, notes]);
  if (!notes.length && calls.length === 0 && !activeTool) return reasoning ? (
    <span role="status" className="my-2.5 inline-flex items-center gap-2 text-[12.5px] text-mut">
      <Loader2 size={13} className="tool-activity-spinner shrink-0" aria-hidden /> Рассуждаю
    </span>
  ) : null;
  return (
    <ol className="activity-timeline my-2.5 min-w-0" data-activity-timeline>
      {segments.map((segment, index) => {
        const last = index === segments.length - 1;
        return <TimelineNode key={segment.key} segment={segment}
          activeTool={last ? activeTool : undefined} stopReason={last ? stopReason : undefined} reasoning={last && reasoning} />;
      })}
    </ol>
  );
}

/** One step without a note: kept for callers and tests that render a bare tool list. */
export function ToolCallGroup({ calls, activeTool, stopReason, reasoning }: { calls: CodeAgentToolCall[]; activeTool?: string; stopReason?: string; reasoning?: boolean }) {
  return <ToolActivity calls={calls} activeTool={activeTool} stopReason={stopReason} reasoning={reasoning} />;
}

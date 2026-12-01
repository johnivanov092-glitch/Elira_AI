import { CheckCircle2, ChevronDown, ChevronRight, Download, Loader2, RotateCcw, Volume2 } from "lucide-react";
import { memo, useEffect, useMemo, useRef, useState } from "react";
import MarkdownRenderer, { SourceCitationLink } from "../components/MarkdownRenderer";
import { DownloadLink } from "../components/DownloadLink";
import { ExternalBrowserLink } from "../components/ExternalLink";
import { sourceFootnotes, sourceNumbers, type SourceNumbers } from "../components/sourceFootnotes";
import { AnswerMediaGallery } from "./AnswerMediaGallery";
import { ToolActivity } from "./ToolCallGroup";
import type { AnswerMediaItem, SourceCitation, CompletionStatus, CriterionState } from "../api/codeAgent";
import type { ApiTransport } from "../api/client";
import type { AgentTurnData } from "./types";
import { deriveArtifacts } from "./artifacts";
import { getAutoSpeak, speak, stop as stopSpeech } from "./voice";
import { isAcceptedAnswer } from "./answerLifecycle";
import { taskCompletionStatus } from "./taskHistory";
import { cn } from "../ui/cn";

function splitAnswerIntro(text: string): [string, string] {
  const blocks: string[] = [];
  let current: string[] = [];
  let fence = "";
  for (const line of text.trim().split("\n")) {
    const marker = line.trim().match(/^(```|~~~)/)?.[1] ?? "";
    if (marker) fence = fence ? (marker === fence ? "" : fence) : marker;
    if (!fence && !line.trim()) {
      if (current.length) {
        blocks.push(current.join("\n"));
        current = [];
      }
      continue;
    }
    current.push(line);
  }
  if (current.length) blocks.push(current.join("\n"));
  if (blocks.length < 2) return [text, ""];
  const introBlocks = /^#{1,6}\s/.test(blocks[0]) && blocks.length > 2 ? 2 : 1;
  return [blocks.slice(0, introBlocks).join("\n\n"), blocks.slice(introBlocks).join("\n\n")];
}

function AnswerWithMedia({ text, media, citations, apiTransport, numbers }: { text: string; media: AnswerMediaItem[]; citations?: SourceCitation[]; apiTransport?: ApiTransport; numbers?: SourceNumbers }) {
  const [intro, details] = splitAnswerIntro(text);
  return (
    <>
      <MarkdownRenderer content={intro} citations={citations} apiTransport={apiTransport} sourceNumbers={numbers} />
      <AnswerMediaGallery media={media} apiTransport={apiTransport} />
      {details && <MarkdownRenderer content={details} citations={citations} apiTransport={apiTransport} sourceNumbers={numbers} />}
    </>
  );
}

// Memoized (FIX-23): a streaming delta rebuilds the turns array but keeps the
// reference of every UNCHANGED turn, so memo skips re-rendering all the finished
// turns on each token (callbacks from useAgentRun are stable useCallbacks).
export const AgentTurnView = memo(function AgentTurnView({ turn, onResume, apiTransport, showStreamingDraft = false }: { turn: AgentTurnData; onResume?: (turnId: string, runId: string) => void; apiTransport?: ApiTransport; showStreamingDraft?: boolean }) {
  const liveDraft = showStreamingDraft && turn.running && turn.answerState === "draft";
  const visibleText = turn.answerState === "draft" && !liveDraft ? "" : turn.text;
  const idle = turn.running && !visibleText && !turn.reasoning && !turn.brainPhase && turn.toolCalls.length === 0 && !turn.activeTool;
  const sourceDetails: SourceCitation[] = [...(turn.citations ?? [])];
  const listed = new Set(sourceDetails.map(item => item.source_id));
  for (const source of turn.sources ?? []) {
    if (source.attestation === "skill" && source.status === "excerpt" && source.presented
        && source.quote_verified && !listed.has(source.id)) {
      sourceDetails.push({ source_id: source.id, status: "matched", claim_support: "not_assessed", source });
      listed.add(source.id);
    }
  }
  const downloads = deriveArtifacts([turn]).downloads;
  // Owner 2026-12-01: each cited page once under the answer, small numbers in the text.
  const footnotes = useMemo(() => sourceFootnotes(visibleText), [visibleText]);
  const numbers = useMemo(() => sourceNumbers(footnotes), [footnotes]);
  const activity = <ToolActivity calls={turn.toolCalls} notes={turn.stepNotes} activeTool={turn.running ? turn.activeTool : undefined} stopReason={turn.running ? undefined : turn.stopReason} reasoning={turn.running && turn.reasoningActive} />;
  const collapseActivity = isAcceptedAnswer(turn) && Boolean(turn.stepNotes?.length || turn.toolCalls.length);
  const [speaking, setSpeaking] = useState(false);

  // Auto-speak: only when this turn transitions running -> done while mounted
  // (a live reply), never for already-finished turns rendered from history.
  const wasRunning = useRef(turn.running);
  useEffect(() => {
    if (wasRunning.current && isAcceptedAnswer(turn) && turn.text && getAutoSpeak()) {
      void onSpeak();
    }
    wasRunning.current = turn.running;
  }, [turn.running, turn.text, turn.answerState, turn.stopReason, turn.error, apiTransport]);

  async function onSpeak() {
    if (speaking) { stopSpeech(); setSpeaking(false); return; }
    if (!isAcceptedAnswer(turn)) return;
    if (!turn.text) return;
    setSpeaking(true);
    try {
      await speak(turn.text, apiTransport);
    } finally {
      setSpeaking(false);
    }
  }

  return (
    <div className="my-2 mb-6">
      {collapseActivity ? (
        <details className="tool-activity-disclosure my-2.5 min-w-0" data-turn-activity>
          <summary className="flex cursor-pointer items-center gap-2 rounded-lg py-1.5 text-[12.5px] text-mut hover:text-t2">
            <ChevronRight size={13} className="tool-activity-chevron shrink-0" aria-hidden />
            <span>Ход работы</span>
          </summary>
          {activity}
        </details>
      ) : activity}

      {turn.running && turn.brainPhase && (
        <div className="my-2 flex items-center gap-2 text-[12.5px] text-mut">
          <Loader2 size={14} className="animate-spin" />
          {turn.brainPhase === "planning"
            ? "Строит план…"
            : turn.brainPhase === "verification"
              ? "Проверяет выводы…"
              : "Выполняет задачу…"}
        </div>
      )}

      {idle && (
        <div className="flex items-center gap-2 text-[12.5px] text-mut">
          <Loader2 size={14} className="animate-spin" /> Думает…
        </div>
      )}

      {visibleText && (
        <div className="text-[13.8px] leading-relaxed">
          {liveDraft && <div className="mb-1 text-[11px] text-mut">Ответ формируется…</div>}
          {turn.media?.length
            ? <AnswerWithMedia text={turn.text} media={turn.media} citations={turn.answerState === "draft" ? undefined : turn.citations} apiTransport={apiTransport} numbers={numbers} />
            : <MarkdownRenderer content={turn.text} citations={turn.answerState === "draft" ? undefined : turn.citations} apiTransport={apiTransport} sourceNumbers={numbers} />}
          {footnotes.length > 0 && (
            <div className="mt-1.5 flex flex-wrap gap-x-3 gap-y-0.5 text-[11.5px] text-mut" data-answer-sources>
              {footnotes.map((item) => (
                <span key={item.url} className="min-w-0">
                  <span className="text-ac">{item.n}</span>{" — "}
                  <ExternalBrowserLink href={item.url} className="hover:text-tx" title={item.url}>{item.label}</ExternalBrowserLink>
                </span>
              ))}
            </div>
          )}
        </div>
      )}

      {turn.text && turn.answerState === "interrupted" && <div className="text-[11px] text-mut">Черновик · ответ прерван</div>}
      {isAcceptedAnswer(turn) && Boolean(sourceDetails.length) && (
        <details className="mt-2 text-[12px] text-mut">
          <summary className="cursor-pointer">Источники ({sourceDetails.length})</summary>
          <p>Показаны полученные фрагменты. Соответствие вывода источнику автоматически не оценивалось.</p>
          {sourceDetails.map(citation => <div key={citation.source_id} className="mt-2">
            <SourceCitationLink citation={citation} />
            {citation.source?.attestation === "skill" &&
              <p>Получено и проверено навыком. Приложение сверило целостность квитанции.</p>}
            {citation.status === "matched" && citation.source &&
              <blockquote className="whitespace-pre-wrap break-words">{citation.source.quote}</blockquote>}
          </div>)}
        </details>
      )}

      {!turn.text && turn.media && turn.media.length > 0 && <AnswerMediaGallery media={turn.media} apiTransport={apiTransport} />}

      {/* John 2026-10-13: a degraded status is for the log (task ledger), not the chat.
          John 2026-10-14: so are pages that did not open (they stay in the run's sources). */}
      {!turn.running && turn.answerStatus === "needs_input" && (
        <div className="mt-2 text-[11.5px] text-mut">Статус: нужен ответ пользователя</div>
      )}

      {!turn.running && (turn.text || downloads.length > 0) && (
        <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
          {turn.text && isAcceptedAnswer(turn) && (
            <button
              type="button"
              onClick={() => void onSpeak()}
              title={speaking ? "Остановить озвучку" : "Озвучить голосом Elira"}
              aria-label={speaking ? "Остановить озвучку" : "Озвучить"}
              className="inline-flex items-center gap-1.5 rounded-lg border border-line px-2 py-1 text-[11px] text-mut transition-colors hover:bg-hover hover:text-tx disabled:opacity-60"
            >
              <Volume2 size={12} className={speaking ? "animate-pulse text-ac" : ""} /> {speaking ? "Остановить озвучку" : "Озвучить"}
            </button>
          )}
          {downloads.length > 0 && <span className="ml-0.5 text-[11px] text-mut">Файлы:</span>}
          {downloads.map((download) => (
            <DownloadLink
              key={download.key}
              data-download-chip={download.key}
              url={download.url}
              name={download.name}
              transport={apiTransport}
              title={`Скачать ${download.name}`}
              aria-label={`Скачать ${download.name}`}
              className="inline-flex max-w-full items-center gap-1.5 rounded-xl border border-acl bg-card px-2.5 py-1.5 text-[11px] font-medium text-ac transition-colors hover:bg-acs"
            >
              <Download size={12} className="shrink-0" />
              <span className="max-w-[260px] truncate">{download.name}</span>
              {download.documentQa?.status === "passed" && (
                <span
                  data-document-qa="passed"
                  className="inline-flex shrink-0 items-center gap-1 border-l border-acl pl-1.5 text-[10px] text-success"
                >
                  <CheckCircle2 size={11} />
                  {download.documentQa.page_count ? `${download.documentQa.page_count} стр.` : "Проверено"}
                </span>
              )}
            </DownloadLink>
          ))}
        </div>
      )}

      {(turn.genTokens ?? 0) > 0 && (
        <div className="mt-1.5 flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-[11px] text-mut">
          {turn.running && <Loader2 size={11} className="animate-spin" />}
          <span className="font-mono tabular-nums">{turn.genTokens!.toLocaleString("ru-RU")}</span>
          <span>токенов</span>
          {turn.tokensPerSecond ? (
            <span className="text-[10.5px]">· {turn.tokensPerSecond.toFixed(1)} т/с</span>
          ) : null}
          {turn.promptTokensPerSecond ? (
            <span className="text-[10.5px]">· prompt {turn.promptTokensPerSecond.toFixed(1)} т/с</span>
          ) : null}
          {turn.promptTokens && turn.cacheHitRatio !== undefined ? (
            <span
              className="text-[10.5px]"
              title={`${(turn.cachedPromptTokens ?? 0).toLocaleString("ru-RU")} из ${turn.promptTokens.toLocaleString("ru-RU")} prompt-токенов взято из кэша`}
            >
              · cache {(turn.cacheHitRatio * 100).toFixed(1)}%
            </span>
          ) : null}
          {turn.ttftMs ? (
            <span className="text-[10.5px]">· TTFT {(turn.ttftMs / 1000).toFixed(2)} с</span>
          ) : null}
        </div>
      )}

      {!turn.running && turn.criteria && turn.criteria.length > 0 && (
        <CriteriaPanel criteria={turn.criteria} status={taskCompletionStatus(turn)} />
      )}

      {turn.error && (
        <div className="mt-2 rounded-lg border border-line bg-surface px-3 py-2 text-[12.5px] text-t2">
          Ошибка: {turn.error}
        </div>
      )}

      {!turn.running && !turn.text && !turn.error && turn.stopReason && turn.stopReason !== "answer" && (
        <div className="mt-2 text-[12px] text-mut">Остановлено: {turn.stopReason}</div>
      )}

      {!turn.running && turn.resumable && turn.runId && (
        <button
          type="button"
          onClick={() => onResume?.(turn.id, turn.runId!)}
          className="mt-2 inline-flex items-center gap-1.5 rounded-lg border border-acl px-2.5 py-1.5 text-[12px] text-ac transition-colors hover:bg-acs"
        >
          <RotateCcw size={12} /> Продолжить
        </button>
      )}
    </div>
  );
});

/** Task status and evidence from the same terminal outcome as the task list. */
const COMPLETION_LABEL: Record<CompletionStatus, { text: string; cls: string } | undefined> = {
  confirmed: { text: "подтверждено", cls: "text-success" },
  partial: { text: "частично подтверждено", cls: "text-mut" },
  unverified: { text: "не подтверждено", cls: "text-mut" },
  failed: { text: "проверка НЕ пройдена", cls: "text-danger" },
  none: undefined,
};

/** Evidence longer than this is truncated in the list and revealed by a per-row
 *  toggle — so a huge rendered-DOM verdict never floods the chat. */
const CRITERION_EVIDENCE_MAX = 220;

function CriterionRow({ c, duplicate }: { c: CriterionState; duplicate?: boolean }) {
  const [showEvidence, setShowEvidence] = useState(false);
  const evidence = c.evidence ?? "";
  // Evidence is hidden by default (reveal on click) and always capped, so a rendered-
  // DOM verdict never floods the chat even when shown.
  const shown =
    evidence.length > CRITERION_EVIDENCE_MAX ? `${evidence.slice(0, CRITERION_EVIDENCE_MAX).trimEnd()}…` : evidence;
  return (
    <li className="flex items-start gap-2">
      <span
        className={cn(
          "mt-[5px] h-[7px] w-[7px] shrink-0 rounded-full",
          c.status === "confirmed" ? "bg-success" : c.status === "failed" ? "bg-danger" : "bg-mut",
        )}
        aria-hidden
      />
      <span className="min-w-0">
        <span className={cn(c.status === "failed" && "text-danger", c.status === "skipped" && "text-mut")}>{c.text}</span>
        {c.status === "skipped" && <span className="ml-1 text-[10.5px] text-mut">— n/a (условный)</span>}
        {/* Retained for saved turns with a runtime check. */}
        {c.auto_verified && (
          <span className="ml-1 text-[10.5px] text-mut" title="Проверку выполнила Элира автоматически">
            ⚙ runtime
          </span>
        )}
        {/* Same evidence shared across criteria (e.g. one rendered-DOM verdict covering
            several dom_contains checks) is shown once — later rows just point back. */}
        {evidence && duplicate && <span className="ml-1 text-[10.5px] text-mut">— те же данные, см. выше</span>}
        {evidence && !duplicate && (
          <>
            <button
              type="button"
              onClick={() => setShowEvidence((v) => !v)}
              className="ml-1 shrink-0 text-[10.5px] text-mut underline decoration-dotted underline-offset-2 hover:text-tx"
            >
              {showEvidence ? "скрыть результат проверки" : "показать результат проверки"}
            </button>
            {showEvidence && <span className="mt-0.5 block break-words text-[11px] text-mut">{shown}</span>}
          </>
        )}
      </span>
    </li>
  );
}

/** Collapsed by default, one line in the chat. The header carries the whole summary
 *  (status · X/Y confirmed · failed/unverified counts); the full per-criterion list
 *  + evidence stays available for audit on expand. */
function CriteriaPanel({ criteria, status }: { criteria: CriterionState[]; status?: CompletionStatus }) {
  const [open, setOpen] = useState(false);
  const badge = status ? COMPLETION_LABEL[status] : undefined;
  const total = criteria.length;
  const confirmed = criteria.filter((c) => c.status === "confirmed").length;
  const failed = criteria.filter((c) => c.status === "failed").length;
  const skipped = criteria.filter((c) => c.status === "skipped").length;
  const unconfirmed = total - confirmed - failed - skipped;
  // conditional (n/a) criteria are excluded from the mandatory denominator
  const mandatory = total - skipped;
  return (
    <div className="mt-2 rounded-xl border border-line bg-surface text-[12.5px]">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        className="flex w-full items-center gap-x-2 px-3 py-2 text-left text-[12px] transition-colors hover:text-tx"
      >
        <span className="font-medium text-t2">Готовность задачи</span>
        {badge && <span className={cn("text-[11.5px] font-medium", badge.cls)}>· {badge.text}</span>}
        <span className="text-[11.5px] text-mut">· {confirmed}/{mandatory}</span>
        {failed > 0 && <span className="text-[11.5px] font-medium text-danger">· провалено: {failed}</span>}
        {unconfirmed > 0 && <span className="text-[11.5px] text-mut">· не подтв.: {unconfirmed}</span>}
        {skipped > 0 && <span className="text-[11.5px] text-mut">· n/a: {skipped}</span>}
        <ChevronDown size={12} className={cn("ml-auto shrink-0 text-mut transition-transform", open ? "" : "-rotate-90")} />
      </button>
      {open && (
        <ul className="space-y-1 border-t border-line px-3 py-2">
          {(() => {
            const seen = new Set<string>();
            return criteria.map((c, i) => {
              const ev = c.evidence ?? "";
              const duplicate = ev !== "" && seen.has(ev);
              if (ev !== "") seen.add(ev);
              return <CriterionRow key={i} c={c} duplicate={duplicate} />;
            });
          })()}
        </ul>
      )}
    </div>
  );
}

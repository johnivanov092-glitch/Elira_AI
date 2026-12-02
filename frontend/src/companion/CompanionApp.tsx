// Desktop companion: a round Elira spark at the screen edge in a small transparent window
// (John 2026-11-30: only the round companion, the full-body figure is gone). A click opens a
// question box, Ctrl+Shift+E (or the eye button) explains the window the user is looking at.
// The bubble keeps the last exchanges with a reply box, so the conversation goes on; everything
// runs in the same agent, in its own chat «Компаньон: <первый вопрос>». «Новый разговор» starts
// another such chat (John 2026-12-02); earlier ones stay in the main window's chat list.
// Also from 2026-12-02: past companion chats in the companion itself, a file dropped on the spark,
// a microphone question, the spark lit when a long task of the main window or Helpnet alerts come
// in, and Ctrl+Shift+Q for the text selected in any program.
import { useCallback, useEffect, useRef, useState, type ClipboardEvent as ReactClipboardEvent, type DragEvent as ReactDragEvent, type PointerEvent as ReactPointerEvent } from "react";
import { Copy, Eye, FileText, History, Image as ImageIcon, Loader2, MessageSquare, MessageSquarePlus, Mic, ScanEye, Send, Square, Volume2, X } from "lucide-react";
import { helpnetRequest } from "../api/helpnet";
import { useVoiceInput, type VoiceFailure } from "../workspace/useVoiceInput";
import { CompanionHistory } from "./CompanionHistory";
import { CompanionSelection } from "./CompanionSelection";
import { readSignal, SIGNAL_KEY, signalText, type CompanionSignal } from "./companionSignal";
import MarkdownRenderer from "../components/MarkdownRenderer";
import { createCodeSession, getCodeSession, patchCodeSession, type ReasoningEffort } from "../api/codeAgent";
import { uploadResource, type ResourceAttachment } from "../api/resources";
import type { PermissionMode } from "../api/workflows";
import * as bg from "../workspace/backgroundRuns";
import { deserializeTurns, serializeTurns } from "../workspace/turnCodec";
import { pastedFiles } from "../workspace/pastedFiles";
import { isAcceptedAnswer } from "../workspace/answerLifecycle";
import { speak, stop as stopSpeech } from "../workspace/voice";
import { EliraMark } from "../ui/EliraMark";
import { COMPANION_TITLE as TITLE, companionTitle, deriveState, helpnetAlertStep, lastAgentTurn, noticeFor, runBusy, selectionPrompt, SELECTION_LIMIT, speakingMs, stepNote, threadOf, type CompanionState, type SelectionAction } from "./companionState";
import { captureScreen, inTauri, onExplainScreen, onSelection, openHelpnet, openMainChat, pngFile, setHitRegions, startWindowDrag, type HitRegion } from "./tauriBridge";
import "./companion.css";

const SESSION_KEY = "elira.companion.sessionId";
const HELPNET_POLL_MS = 20_000;
const VOICE_FAILURE: Record<VoiceFailure, string> = {
  "no-microphone": "Нет доступа к микрофону.",
  "nothing-heard": "Ничего не расслышала — попробуй ещё раз.",
  "transcription-failed": "Распознавание речи не удалось.",
};

const LABEL: Record<CompanionState, string> = {
  idle: "На связи",
  listening: "Слушаю…",
  looking: "Смотрю на экран…",
  thinking: "Думаю…",
  speaking: "Отвечаю",
};

/** The main window's composer choices (same WebView profile, same localStorage). */
function readPermissionMode(): PermissionMode {
  try {
    const value = localStorage.getItem("elira.permissionMode");
    return value === "ask" || value === "accept_edits" ? value : "bypass";
  } catch {
    return "bypass";
  }
}

function readReasoningEffort(): ReasoningEffort {
  try {
    const value = localStorage.getItem("elira.thinking");
    if (value === "1") return "xhigh";
    return value === "low" || value === "medium" || value === "xhigh" ? value : "none";
  } catch {
    return "none";
  }
}

const errorText = (error: unknown) => (error instanceof Error ? error.message : String(error));

/** A screenshot or file pasted with Ctrl+V or dropped on the spark, sent with the next question. */
type Staged = { id: number; name: string; image: boolean; status: "uploading" | "ready" | "error"; resource?: ResourceAttachment; error?: string };
const turnIds = (snapshot: bg.RunSnapshot) => snapshot.turns.map((turn) => turn.id);

export default function CompanionApp() {
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [snapshot, setSnapshot] = useState<bg.RunSnapshot | null>(null);
  const [inputOpen, setInputOpen] = useState(false);
  const [bubbleDismissed, setBubbleDismissed] = useState(false);
  const [draft, setDraft] = useState("");
  const [reply, setReply] = useState("");
  const [capturing, setCapturing] = useState(false);
  const [localNotice, setLocalNotice] = useState<string | null>(null);
  const [hidden, setHidden] = useState<ReadonlySet<string>>(() => new Set());
  const [speaking, setSpeaking] = useState<{ turnId: string; start: number; until: number } | null>(null);
  const [aloud, setAloud] = useState(false);
  const [now, setNow] = useState(() => Date.now());
  const [staged, setStaged] = useState<Staged[]>([]);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [selection, setSelection] = useState<string | null>(null);
  const [signal, setSignal] = useState<CompanionSignal | null>(null);
  const [dropActive, setDropActive] = useState(false);
  const stagedId = useRef(0);
  const helpnetBaseline = useRef<number | null>(null);
  const rootRef = useRef<HTMLDivElement>(null);
  const threadRef = useRef<HTMLDivElement>(null);
  const replyRef = useRef<HTMLInputElement>(null);
  const sessionRef = useRef<string | null>(null);
  const capturingRef = useRef(false);
  const spokenRef = useRef<string | null>(null);
  const regionsRef = useRef("");
  const press = useRef<{ x: number; y: number; dragging: boolean } | null>(null);
  const suppressMiniClick = useRef(false);

  useEffect(() => {
    document.documentElement.classList.add("companion-page");
    return () => document.documentElement.classList.remove("companion-page");
  }, []);

  const attach = useCallback((id: string) => {
    sessionRef.current = id;
    setSessionId(id);
    bg.setPersist(id, (snap) => {
      if (!snap.turns.some((turn) => turn.kind === "user")) return;
      void patchCodeSession(id, {
        title: companionTitle(snap.turns), turns: serializeTurns(snap.turns), contextState: snap.contextState, taskLedger: snap.taskLedger,
      }).catch(() => { /* backend restarting: the next answer saves again */ });
    });
  }, []);

  // Reopen the companion's chat; its earlier turns stay in the chat, not on screen.
  useEffect(() => {
    let stored: string | null = null;
    try { stored = localStorage.getItem(SESSION_KEY); } catch { /* private mode */ }
    if (!stored) return;
    const id = stored;
    void (async () => {
      try {
        const saved = await getCodeSession(id);
        if (!saved) return;
        bg.seed(id, deserializeTurns(saved.turns), saved.task_ledger || [], saved.context_state || null);
        setHidden(new Set(turnIds(bg.getSnapshot(id))));
        attach(id);
      } catch { /* backend not up yet: the first question loads or creates the chat */ }
    })();
  }, [attach]);

  useEffect(() => {
    if (!sessionId) return;
    setSnapshot(bg.getSnapshot(sessionId));
    return bg.subscribe(sessionId, () => setSnapshot(bg.getSnapshot(sessionId)));
  }, [sessionId]);

  /** The chat, freshly loaded: the main window may have added turns to it. */
  const ensureSession = useCallback(async (): Promise<string> => {
    const known = sessionRef.current;
    if (known) {
      if (bg.isRunning(known)) return known;
      const saved = await getCodeSession(known).catch(() => undefined);
      if (saved) {
        const before = new Set(turnIds(bg.getSnapshot(known)));
        bg.seed(known, deserializeTurns(saved.turns), saved.task_ledger || [], saved.context_state || null);
        // Turns written elsewhere (the main window) are history, not part of this bubble.
        const fresh = turnIds(bg.getSnapshot(known)).filter((id) => !before.has(id));
        if (fresh.length) setHidden((previous) => new Set([...previous, ...fresh]));
        return known;
      }
      if (saved === undefined) return known; // backend hiccup: keep the chat we have
    }
    const created = await createCodeSession({ title: TITLE });
    try { localStorage.setItem(SESSION_KEY, created.id); } catch { /* private mode */ }
    bg.seed(created.id, []);
    attach(created.id);
    return created.id;
  }, [attach]);

  const ask = useCallback(async (text: string, resources?: ResourceAttachment[]) => {
    stopSpeech();
    setAloud(false);
    const id = await ensureSession();
    bg.send({
      sessionId: id, text, mode: "code", projectRoot: "", model: "auto", resources,
      permissionMode: readPermissionMode(), reasoningEffort: readReasoningEffort(),
    });
  }, [ensureSession]);

  const running = Boolean(sessionId && runBusy(snapshot));

  const explainScreen = useCallback(async () => {
    if (capturingRef.current || (sessionRef.current && bg.isRunning(sessionRef.current))) return;
    capturingRef.current = true;
    setCapturing(true);
    setInputOpen(false);
    setBubbleDismissed(false);
    setLocalNotice(null);
    try {
      const shot = await captureScreen();
      const id = await ensureSession();
      const ref = await uploadResource(pngFile(shot), id);
      const where = shot.source === "window" && shot.title ? `окно «${shot.title}»` : "весь экран";
      await ask(`Объясни, что сейчас на экране (${where}). Снимок во вложении.`, [{ ...ref, status: "ready" }]);
    } catch (error) {
      setLocalNotice(`Не получилось посмотреть на экран: ${errorText(error)}`);
    } finally {
      capturingRef.current = false;
      setCapturing(false);
    }
  }, [ask, ensureSession]);

  const explainRef = useRef(explainScreen);
  explainRef.current = explainScreen;
  useEffect(() => {
    let off = () => {};
    let cancelled = false;
    void onExplainScreen(() => void explainRef.current()).then((stop) => {
      if (cancelled) stop(); else off = stop;
    });
    return () => { cancelled = true; off(); };
  }, []);

  const stagedReady = staged.every((item) => item.status === "ready");

  /** Upload files into the companion's chat; they ride along with the next question. */
  const stageFiles = (files: File[]) => {
    if (!files.length) return;
    const entries = files.map((file) => ({ id: ++stagedId.current, name: file.name, file }));
    setStaged((previous) => [...previous, ...entries.map(({ id, name, file }) => (
      { id, name, image: file.type.startsWith("image/"), status: "uploading" as const }))]);
    const update = (id: number, patch: Partial<Staged>) =>
      setStaged((previous) => previous.map((item) => (item.id === id ? { ...item, ...patch } : item)));
    void (async () => {
      let chat: string;
      try { chat = await ensureSession(); } catch (error) {
        entries.forEach(({ id }) => update(id, { status: "error", error: errorText(error) }));
        return;
      }
      await Promise.all(entries.map(async ({ id, file }) => {
        try {
          const ref = await uploadResource(file, chat);
          update(id, { status: "ready", resource: { ...ref, status: "ready" } });
        } catch (error) { update(id, { status: "error", error: errorText(error) }); }
      }));
    })();
  };

  const onPaste = (event: ReactClipboardEvent<HTMLInputElement>) => {
    const files = pastedFiles(event.clipboardData);
    if (!files.length) return;
    event.preventDefault();
    stageFiles(files);
  };

  const send = async (text: string, clear: () => void) => {
    const question = text.trim();
    if (!question || running || capturing || !stagedReady) return;
    const resources = staged.map((item) => item.resource!).filter(Boolean);
    clear();
    setStaged([]);
    setInputOpen(false);
    setBubbleDismissed(false);
    setLocalNotice(null);
    try { await ask(question, resources.length ? resources : undefined); } catch (error) { setLocalNotice(`Не получилось отправить: ${errorText(error)}`); }
  };

  // A spoken question is sent at once, after whatever is already typed in the open field.
  const voice = useVoiceInput((text) => {
    if (bubble) void send(`${reply} ${text}`, () => setReply(""));
    else void send(`${draft} ${text}`, () => setDraft(""));
  }, (failure) => { setLocalNotice(VOICE_FAILURE[failure]); setBubbleDismissed(false); });

  // Ctrl+Shift+Q: the text selected in the program the user is in.
  useEffect(() => {
    let off = () => {};
    let cancelled = false;
    void onSelection((capture) => {
      setHistoryOpen(false);
      const text = capture.text?.trim() ? capture.text : "";
      if (text) {
        setSelection(text.slice(0, SELECTION_LIMIT + 1));
        return;
      }
      setSelection(null);
      setLocalNotice(capture.error
        ? `Не получилось взять выделенный текст: ${capture.error}`
        : "Не нашла выделенного текста: выдели текст в программе и нажми Ctrl+Shift+Q ещё раз.");
      setBubbleDismissed(false);
    }).then((stop) => { if (cancelled) stop(); else off = stop; });
    return () => { cancelled = true; off(); };
  }, []);

  const askSelection = (action: SelectionAction | { question: string }) => {
    if (!selection || running || capturing || !stagedReady) return;
    const text = selection;
    setSelection(null);
    void send(selectionPrompt(action, text), () => {});
  };

  /** Continue a past companion conversation: its last exchanges come back into the bubble. */
  const openPast = async (id: string) => {
    if (running || capturing) return;
    setHistoryOpen(false);
    try {
      const saved = await getCodeSession(id);
      if (!saved) {
        setLocalNotice("Этот разговор не нашёлся: возможно, его удалили.");
        setBubbleDismissed(false);
        return;
      }
      stopSpeech();
      setAloud(false);
      setSpeaking(null);
      bg.seed(id, deserializeTurns(saved.turns), saved.task_ledger || [], saved.context_state || null);
      // An old answer is shown as it is, not typed out again.
      spokenRef.current = lastAgentTurn(bg.getSnapshot(id))?.id ?? null;
      try { localStorage.setItem(SESSION_KEY, id); } catch { /* private mode */ }
      setHidden(new Set());
      attach(id);
      setStaged([]);
      setReply("");
      setLocalNotice(null);
      setInputOpen(false);
      setBubbleDismissed(false);
    } catch (error) {
      setLocalNotice(`Не получилось открыть разговор: ${errorText(error)}`);
      setBubbleDismissed(false);
    }
  };

  // The main window leaves a signal in shared storage when a long task finishes.
  useEffect(() => {
    const onStorage = (event: StorageEvent) => {
      if (event.key !== SIGNAL_KEY) return;
      const next = readSignal(event.newValue);
      if (next) setSignal(next);
    };
    window.addEventListener("storage", onStorage);
    return () => window.removeEventListener("storage", onStorage);
  }, []);

  // New Helpnet alerts light the spark; the first count is only the starting point.
  useEffect(() => {
    let alive = true;
    const poll = async () => {
      try {
        const result = await helpnetRequest<{ unread: number }>("/api/helpnet/alerts", { timeoutMs: 4000 });
        if (!alive || !Number.isSafeInteger(result.unread) || result.unread < 0) return;
        const step = helpnetAlertStep(helpnetBaseline.current, result.unread);
        helpnetBaseline.current = step.baseline;
        if (step.signal) setSignal({ id: `helpnet:${Date.now()}`, kind: "helpnet", count: result.unread, at: Date.now() });
      } catch { /* Helpnet is not running: nothing to signal */ }
    };
    void poll();
    const timer = window.setInterval(() => void poll(), HELPNET_POLL_MS);
    return () => { alive = false; window.clearInterval(timer); };
  }, []);

  const openSignal = () => {
    if (!signal) return;
    if (signal.kind === "task") void openMainChat(signal.sessionId);
    else void openHelpnet();
    setSignal(null);
  };

  // A file dragged from Explorer onto the spark (or the open bubble) is attached to the next question.
  const dropHandlers = {
    onDragOver: (event: ReactDragEvent<HTMLDivElement>) => {
      if (![...event.dataTransfer.types].includes("Files")) return;
      event.preventDefault();
      event.dataTransfer.dropEffect = "copy";
      if (!dropActive) setDropActive(true);
    },
    onDragLeave: (event: ReactDragEvent<HTMLDivElement>) => {
      if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDropActive(false);
    },
    onDrop: (event: ReactDragEvent<HTMLDivElement>) => {
      const files = [...event.dataTransfer.files];
      setDropActive(false);
      if (!files.length) return;
      event.preventDefault();
      stageFiles(files);
      setHistoryOpen(false);
      setSelection(null);
      setBubbleDismissed(false);
      if (hasConversation) requestAnimationFrame(() => replyRef.current?.focus());
      else setInputOpen(true);
    },
  };

  const stagedChips = staged.map((item) => (
    <span key={item.id} className={`cmp-file${item.status === "error" ? " cmp-file--error" : ""}`} title={item.error ?? item.name}>
      {item.status === "uploading" ? <Loader2 size={11} className="cmp-spin" /> : item.image ? <ImageIcon size={11} /> : <FileText size={11} />}
      <span>{item.name}</span>
      <button type="button" aria-label={`Убрать ${item.name}`}
        onClick={() => setStaged((previous) => previous.filter(({ id }) => id !== item.id))}><X size={10} /></button>
    </span>
  ));

  // A fresh answer is typed out with lips moving, then it stays in the bubble.
  useEffect(() => {
    const turn = lastAgentTurn(snapshot);
    if (!turn || turn.running || snapshot?.runControlState !== "idle" || bubbleDismissed
      || hidden.has(turn.id) || spokenRef.current === turn.id) return;
    if (!isAcceptedAnswer(turn) || !turn.text.trim()) return;
    spokenRef.current = turn.id;
    const start = Date.now();
    setSpeaking({ turnId: turn.id, start, until: start + speakingMs(turn.text) });
  }, [snapshot, hidden, bubbleDismissed]);

  useEffect(() => {
    if (!speaking) return;
    const timer = window.setInterval(() => {
      const current = Date.now();
      setNow(current);
      if (current >= speaking.until) window.clearInterval(timer);
    }, 40);
    return () => window.clearInterval(timer);
  }, [speaking]);

  const thread = threadOf(snapshot, hidden);
  const lastAgent = lastAgentTurn(snapshot);
  const speakingUntil = speaking && speaking.turnId === lastAgent?.id ? speaking.until : 0;
  const state = deriveState({ snapshot, capturing, inputOpen, aloud, speakingUntil, now });
  const typing = speakingUntil > now && speaking;
  const latestAnswer = [...thread].reverse().find((item) => item.role === "agent" && item.text)?.text ?? "";

  const typedOf = (text: string, id: string) => (typing && speaking && speaking.turnId === id
    ? text.slice(0, Math.ceil(text.length * Math.min(1, (now - speaking.start) / Math.max(1, speaking.until - speaking.start))))
    : text);

  const toggleAloud = () => {
    if (aloud) { stopSpeech(); setAloud(false); return; }
    if (!latestAnswer) return;
    setAloud(true);
    void speak(latestAnswer).finally(() => setAloud(false));
  };

  const closeBubble = () => {
    stopSpeech();
    setAloud(false);
    setSpeaking(null);
    setInputOpen(false);
    setBubbleDismissed(true);
  };

  const hasConversation = thread.length > 0 || Boolean(localNotice);
  const bubble = !bubbleDismissed && hasConversation;
  const openConversation = () => {
    // With the history list or a selected text open, the spark closes that panel.
    if (historyOpen || selection !== null) {
      setHistoryOpen(false);
      setSelection(null);
      return;
    }
    // A second click on the spark hides the open chat (John 2026-12-02); the conversation is kept.
    if (bubble) {
      closeBubble();
      return;
    }
    setBubbleDismissed(false);
    if (hasConversation) {
      setInputOpen(false);
      requestAnimationFrame(() => replyRef.current?.focus());
    } else if (!running) setInputOpen((open) => !open);
  };
  /** A clean bubble; the next question creates a new chat. The current chat stays as it is. */
  const newConversation = () => {
    if (running || capturing) return;
    stopSpeech();
    setAloud(false);
    setSpeaking(null);
    spokenRef.current = null;
    sessionRef.current = null;
    setSessionId(null);
    setSnapshot(null);
    try { localStorage.removeItem(SESSION_KEY); } catch { /* private mode */ }
    setHidden(new Set());
    setStaged([]);
    setReply("");
    setLocalNotice(null);
    setHistoryOpen(false);
    setBubbleDismissed(false);
    setInputOpen(true);
  };
  const stopRun = () => {
    if (!sessionId) return;
    stopSpeech();
    setAloud(false);
    setSpeaking(null);
    void bg.stop(sessionId);
  };

  const avatarPointerHandlers = {
    onPointerDown: (event: ReactPointerEvent<HTMLElement>) => {
      if (event.button === 0) {
        suppressMiniClick.current = false;
        press.current = { x: event.screenX, y: event.screenY, dragging: false };
      }
    },
    onPointerMove: (event: ReactPointerEvent<HTMLElement>) => {
      const current = press.current;
      if (!current || current.dragging || !(event.buttons & 1)) return;
      if (Math.hypot(event.screenX - current.x, event.screenY - current.y) > 5) {
        current.dragging = true;
        suppressMiniClick.current = true;
        void startWindowDrag();
      }
    },
    // The spark opens the chat from its click handler: keyboard and accessibility Invoke use it too.
    onPointerUp: () => { press.current = null; },
    onPointerCancel: () => { press.current = null; },
  };

  useEffect(() => {
    const element = threadRef.current;
    if (element) element.scrollTop = element.scrollHeight;
  });

  // Tell the native side where the companion takes the mouse; elsewhere clicks go through.
  useEffect(() => {
    if (!inTauri()) return;
    const frame = requestAnimationFrame(() => {
      const root = rootRef.current;
      if (!root) return;
      const regions: HitRegion[] = [...root.querySelectorAll<HTMLElement>("[data-hit]")].map((element) => {
        const rect = element.getBoundingClientRect();
        return { x: rect.left, y: rect.top, width: rect.width, height: rect.height };
      });
      const key = JSON.stringify(regions.map((region) => [region.x, region.y, region.width, region.height].map(Math.round)));
      if (key === regionsRef.current) return;
      regionsRef.current = key;
      void setHitRegions(regions);
    });
    return () => cancelAnimationFrame(frame);
  });

  const controlNotice = lastAgent && (snapshot?.runControlState === "stopping"
    || snapshot?.runControlState === "cancel_failed" || snapshot?.runControlState === "stopped")
    ? noticeFor(lastAgent) : null;
  const thinkingLine = controlNotice ?? stepNote(lastAgent) ?? LABEL.thinking;
  const historyButton = (
    <button type="button" className="cmp-icon" onClick={() => setHistoryOpen(true)} disabled={running || capturing}
      aria-label="Прошлые разговоры" title={running ? "Прошлые разговоры — после ответа или остановки задачи" : "Прошлые разговоры"}>
      <History size={15} />
    </button>
  );
  const micButton = (blocked: boolean) => (
    <button type="button" className={`cmp-icon${voice.recording ? " cmp-rec" : ""}`} onClick={voice.toggle}
      disabled={voice.busy || (blocked && !voice.recording)}
      aria-label={voice.recording ? "Остановить запись и спросить" : "Спросить голосом"}
      title={voice.busy ? "Распознаю речь…" : voice.recording ? "Остановить запись и спросить" : "Спросить голосом"}>
      {voice.busy ? <Loader2 size={15} className="cmp-spin" /> : voice.recording ? <Square size={13} /> : <Mic size={15} />}
    </button>
  );
  const showThought = state === "looking" || state === "thinking";
  return (
    <div className={`cmp-root cmp--${state}`} ref={rootRef} {...dropHandlers}>
      {selection !== null ? (
        <CompanionSelection text={selection} busy={running || capturing} onAction={askSelection} onClose={() => setSelection(null)} />
      ) : historyOpen ? (
        <CompanionHistory currentId={sessionId} onPick={(id) => void openPast(id)} onClose={() => setHistoryOpen(false)} />
      ) : bubble ? (
        <div className="cmp-bubble" data-hit="bubble">
          {/* Own row above the thread: the scrollbar can no longer cover the X. */}
          <div className="cmp-head">
            {historyButton}
            <button type="button" className="cmp-icon" onClick={newConversation} disabled={running || capturing}
              aria-label="Новый разговор"
              title={running ? "Новый разговор — после ответа или остановки задачи" : "Новый разговор (этот останется в списке чатов)"}>
              <MessageSquarePlus size={15} />
            </button>
            <button type="button" className="cmp-icon" onClick={closeBubble} aria-label="Закрыть мини-чат" title="Закрыть (Esc)"><X size={15} /></button>
          </div>
          <div className="cmp-thread" ref={threadRef}>
            {thread.map((item) => item.role === "user" ? (
              <p key={item.id} className="cmp-q">{item.text}</p>
            ) : (
              <div key={item.id} className="cmp-a">
                {item.running
                  ? <p className="cmp-progress"><span className="cmp-dots"><i /><i /><i /></span>{item.note ?? LABEL.thinking}</p>
                  : item.text
                    ? <div className="cmp-text"><MarkdownRenderer content={typedOf(item.text, item.id)} />{typing && speaking?.turnId === item.id && <span className="cmp-caret" />}</div>
                    : item.notice !== controlNotice && <p className="cmp-text cmp-notice">{item.notice}</p>}
              </div>
            ))}
            {localNotice && <p className="cmp-text cmp-notice">{localNotice}</p>}
          </div>
          {controlNotice && <p className="cmp-text cmp-notice" role={snapshot?.runControlState === "cancel_failed" ? "alert" : "status"}>{controlNotice}</p>}
          <div className="cmp-actions">
            <CompanionStopControl snapshot={snapshot} onStop={stopRun} />
            {latestAnswer && (
              <button className="cmp-chip" onClick={toggleAloud}>
                {aloud ? <><Square size={12} /> Остановить</> : <><Volume2 size={13} /> Озвучить</>}
              </button>
            )}
            {latestAnswer && <button className="cmp-chip" onClick={() => void navigator.clipboard?.writeText(latestAnswer)}><Copy size={13} /> Копировать</button>}
            <button className="cmp-chip" onClick={() => void openMainChat(sessionId)}><MessageSquare size={13} /> Открыть в чате</button>
          </div>
          <form className="cmp-reply" onSubmit={(event) => { event.preventDefault(); void send(reply, () => setReply("")); }}>
            {stagedChips}
            <input
              ref={replyRef} value={reply} placeholder={running ? "Элира отвечает…" : "Ответить…"} disabled={running || capturing}
              onChange={(event) => setReply(event.target.value)} onPaste={onPaste}
              onKeyDown={(event) => { if (event.key === "Escape") closeBubble(); }}
            />
            <button type="submit" className="cmp-icon" disabled={!reply.trim() || running || capturing || !stagedReady} aria-label="Отправить"><Send size={15} /></button>
            {micButton(running || capturing)}
            <button type="button" className="cmp-icon" disabled={running || capturing} onClick={() => void explainScreen()} title="Объясни экран (Ctrl+Shift+E)"><ScanEye size={15} /></button>
          </form>
        </div>
      ) : inputOpen ? (
        <form className="cmp-input" data-hit="input" onSubmit={(event) => { event.preventDefault(); void send(draft, () => setDraft("")); }}>
          {stagedChips}
          <input
            autoFocus value={draft} placeholder="Спроси Элиру…"
            onChange={(event) => setDraft(event.target.value)} onPaste={onPaste}
            onKeyDown={(event) => { if (event.key === "Escape") setInputOpen(false); }}
          />
          <button type="submit" className="cmp-icon" disabled={!draft.trim() || !stagedReady} aria-label="Отправить"><Send size={15} /></button>
          {micButton(capturing)}
          <button type="button" className="cmp-icon" onClick={() => void explainScreen()} title="Объясни экран (Ctrl+Shift+E)"><ScanEye size={15} /></button>
          {historyButton}
        </form>
      ) : showThought ? (
        <div className="cmp-thought" data-hit="thought">
          {state === "looking"
            ? <><Eye size={15} /><span>{LABEL.looking}</span></>
            : <><span className="cmp-dots"><i /><i /><i /></span><span>{thinkingLine}</span></>}
        </div>
      ) : signal && (
        <div className="cmp-signal" data-hit="signal" role="status">
          <span>{signalText(signal)}</span>
          <button type="button" className="cmp-signal-open" onClick={openSignal}>{signal.kind === "task" ? "Открыть чат" : "Открыть Helpnet"}</button>
          <button type="button" className="cmp-icon" aria-label="Убрать сигнал" onClick={() => setSignal(null)}><X size={13} /></button>
        </div>
      )}
      <button type="button" className={`cmp-mini${signal ? " cmp-mini--signal" : ""}${dropActive ? " cmp-mini--drop" : ""}`}
        data-hit="mini" aria-label="Элира — мини"
        title={dropActive ? "Отпусти — файл пойдёт со следующим вопросом"
          : signal ? signalText(signal) : "Нажми, чтобы спросить; потяни, чтобы передвинуть; перетащи файл, чтобы спросить про него"}
        {...avatarPointerHandlers}
        onClick={(event) => {
          if ((event.detail === 0 || !suppressMiniClick.current) && !capturing) openConversation();
          suppressMiniClick.current = false;
        }}>
        <EliraMark className="cmp-mini-mark" id="companion-mini-mark" />
      </button>
      {/* «Объясни экран» lives in the chat box (and Ctrl+Shift+E); under the spark only Stop of a running task. */}
      {!bubble && runBusy(snapshot) && (
        <div className="cmp-dock" data-hit="dock">
          <CompanionStopControl snapshot={snapshot} onStop={stopRun} compact />
        </div>
      )}
    </div>
  );
}

function CompanionStopControl({ snapshot, onStop, compact = false }: {
  snapshot: bg.RunSnapshot | null;
  onStop: () => void;
  compact?: boolean;
}) {
  if (!runBusy(snapshot)) return null;
  const stopping = snapshot?.runControlState === "stopping";
  const label = stopping ? "Останавливаю…" : snapshot?.runControlState === "cancel_failed" ? "Повторить остановку" : "Остановить задачу";
  return <button type="button" className={compact ? "cmp-dock-btn" : "cmp-chip cmp-stop"}
    onClick={onStop} disabled={stopping} title={label} aria-label={label}>
    <Square size={compact ? 15 : 12} />{!compact && label}
  </button>;
}

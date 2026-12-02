// Text selected in any program and sent with Ctrl+Shift+Q (John 2026-12-02): explain, translate, fix,
// or the user's own question about it.
import { useState } from "react";
import { Languages, Lightbulb, Send, SpellCheck, TextSelect, X } from "lucide-react";
import type { SelectionAction } from "./companionState";

export function CompanionSelection({ text, busy, onAction, onClose }: {
  text: string;
  busy: boolean;
  onAction: (action: SelectionAction | { question: string }) => void;
  onClose: () => void;
}) {
  const [question, setQuestion] = useState("");
  return (
    <div className="cmp-panel cmp-pick" data-hit="selection">
      <div className="cmp-panel-head">
        <span><TextSelect size={13} /> Выделенный текст</span>
        <button type="button" className="cmp-icon" aria-label="Убрать выделенный текст" onClick={onClose}><X size={15} /></button>
      </div>
      <p className="cmp-pick-text">{text}</p>
      <div className="cmp-actions">
        <button type="button" className="cmp-chip" disabled={busy} onClick={() => onAction("explain")}><Lightbulb size={13} /> Объясни</button>
        <button type="button" className="cmp-chip" disabled={busy} onClick={() => onAction("translate")}><Languages size={13} /> Переведи</button>
        <button type="button" className="cmp-chip" disabled={busy} onClick={() => onAction("fix")}><SpellCheck size={13} /> Исправь</button>
      </div>
      <form className="cmp-reply" onSubmit={(event) => { event.preventDefault(); if (question.trim() && !busy) onAction({ question }); }}>
        <input
          autoFocus value={question} disabled={busy}
          placeholder={busy ? "Элира отвечает…" : "или свой вопрос про этот текст…"}
          onChange={(event) => setQuestion(event.target.value)}
          onKeyDown={(event) => { if (event.key === "Escape") onClose(); }}
        />
        <button type="submit" className="cmp-icon" disabled={busy || !question.trim()} aria-label="Спросить про текст"><Send size={15} /></button>
      </form>
      {busy && <p className="cmp-panel-note">Элира ещё занята прошлым вопросом: дождись ответа или останови задачу.</p>}
    </div>
  );
}

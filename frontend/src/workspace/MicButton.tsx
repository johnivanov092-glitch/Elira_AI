/**
 * Voice input (Living Persona step D, slice 2). Toggle-record: click to start,
 * click to stop → the clip is transcribed by the self-hosted whisper service
 * and the text is handed to `onText` (the composer appends it). Mic access is
 * the webview's getUserMedia (the OS prompts for permission); strictly local —
 * audio goes only to the LAN STT service.
 */
import { Loader2, Mic, Square } from "lucide-react";
import { toast } from "../components/ToastHost";
import { cn } from "../ui/cn";
import { useVoiceInput } from "./useVoiceInput";

const FAILURE_TEXT = {
  "no-microphone": "Нет доступа к микрофону",
  "nothing-heard": "Ничего не распознано",
  "transcription-failed": "Распознавание не удалось",
} as const;

export function MicButton({ onText, disabled }: { onText: (text: string) => void; disabled?: boolean }) {
  const { recording, busy, toggle } = useVoiceInput(onText, (failure) => {
    if (failure === "nothing-heard") toast.info(FAILURE_TEXT[failure]);
    else toast.error(FAILURE_TEXT[failure]);
  });

  const Icon = busy ? Loader2 : recording ? Square : Mic;
  return (
    <button
      type="button"
      onClick={toggle}
      disabled={disabled || busy}
      title={recording ? "Остановить и распознать" : "Голосовой ввод"}
      aria-label="Голосовой ввод"
      className={cn(
        "flex h-7 w-7 shrink-0 items-center justify-center rounded-full border transition-colors disabled:opacity-60",
        recording ? "border-acl bg-acs text-ac" : "border-line text-t2 hover:bg-hover hover:text-tx",
      )}
    >
      <Icon size={13} className={busy ? "animate-spin" : recording ? "animate-pulse" : ""} />
    </button>
  );
}

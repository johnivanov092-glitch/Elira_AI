/**
 * Toggle-record voice input shared by the composer's MicButton and the companion: start records from
 * the webview's microphone, stop transcribes the clip with the self-hosted whisper service and hands
 * the text over. Audio goes only to the LAN STT service.
 */
import { useRef, useState } from "react";
import { transcribeAudio } from "../api/voice";

export type VoiceFailure = "no-microphone" | "nothing-heard" | "transcription-failed";

export function useVoiceInput(onText: (text: string) => void, onFailure: (failure: VoiceFailure) => void) {
  const [recording, setRecording] = useState(false);
  const [busy, setBusy] = useState(false);
  const recRef = useRef<MediaRecorder | null>(null);
  const chunksRef = useRef<Blob[]>([]);
  const handlers = useRef({ onText, onFailure });
  handlers.current = { onText, onFailure };

  async function start() {
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      const rec = new MediaRecorder(stream);
      chunksRef.current = [];
      rec.ondataavailable = (e) => { if (e.data.size) chunksRef.current.push(e.data); };
      rec.onstop = async () => {
        stream.getTracks().forEach((t) => t.stop());
        const blob = new Blob(chunksRef.current, { type: rec.mimeType || "audio/webm" });
        setBusy(true);
        try {
          const text = (await transcribeAudio(blob)).trim();
          if (text) handlers.current.onText(text);
          else handlers.current.onFailure("nothing-heard");
        } catch {
          handlers.current.onFailure("transcription-failed");
        } finally {
          setBusy(false);
        }
      };
      rec.start();
      recRef.current = rec;
      setRecording(true);
    } catch {
      handlers.current.onFailure("no-microphone");
    }
  }

  function stop() {
    try {
      recRef.current?.stop();
    } catch {
      /* ignore */
    }
    recRef.current = null;
    setRecording(false);
  }

  return { recording, busy, toggle: () => (recording ? stop() : void start()) };
}

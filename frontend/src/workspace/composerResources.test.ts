/// <reference types="vite/client" />
import { describe, it, expect } from "vitest";
import composerSource from "./Composer.tsx?raw";
import shellSource from "./WorkspaceShell.tsx?raw";

// R1: the composer UPLOADS a file on pick (registration only) and never shows a
// processing/transcription indicator — content is read later by resource_process.
// Composer.attachments.test.tsx covers per-file identity, states and outgoing refs.
describe("Composer resource attach flow", () => {
  it("uploads via uploadResource, not the eager attachToChat parser", () => {
    expect(composerSource).toContain("uploadResource");
    expect(composerSource).not.toContain("attachToChat");
  });

  it("does not claim processing/transcription on a plain attach", () => {
    // No "идёт транскрипция / расшифровка / обработка" wording on the upload chip.
    expect(composerSource).not.toMatch(/транскрип|расшифров/i);
    expect(composerSource).not.toContain("и обрабатывается");
  });

  it("routes drag-and-drop through the same deferred resource intake", () => {
    expect(shellSource).toContain("attachControls.current?.attachFiles(files)");
    expect(shellSource).not.toContain("run.addFiles(files)");
  });

  it("remounts staged attachments when the active chat changes", () => {
    expect(shellSource).toContain("<Composer key={activeKey}");
  });

  it("does not route by extension in the file picker", () => {
    expect(composerSource).toContain('type="file"');
    expect(composerSource).not.toContain('accept="');
  });
});

import { afterEach, describe, expect, it, vi } from "vitest";
import { synthesizeSpeech } from "./voice";
import { DEFAULT_API_TRANSPORT } from "./client";

afterEach(() => { vi.unstubAllGlobals(); });

describe("speech transport", () => {
  it("posts private text and auth to the explicit endpoint while preserving the main default", async () => {
    const fetch = vi.fn().mockImplementation(async () => new Response(new Blob(["speech"], { type: "audio/wav" })));
    vi.stubGlobal("fetch", fetch);
    const transport = Object.freeze({ baseUrl: "http://127.0.0.1:8742", token: "private-test-token" });
    expect((await synthesizeSpeech("Частный ответ", "xenia", transport)).type).toBe("audio/wav");
    const [url, options] = fetch.mock.calls[0];
    expect(url).toBe("http://127.0.0.1:8742/api/voice/tts");
    expect(new Headers(options.headers).get("Authorization")).toBe("Bearer private-test-token");
    expect(JSON.parse(options.body)).toEqual({ text: "Частный ответ", voice: "xenia" });
    await synthesizeSpeech("Обычный ответ");
    expect(fetch.mock.calls[1][0]).toBe(DEFAULT_API_TRANSPORT.baseUrl + "/api/voice/tts");
  });
});

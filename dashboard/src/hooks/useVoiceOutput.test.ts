import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { voiceApi } from "../api/modules/voice";
import { speakBrowserText } from "../utils/browserSpeech";
import { message } from "@/utils/antdMessage";
import { invalidateVoiceConfigCache, fetchActiveVoice } from "./useVoiceConfig";
import { useVoiceOutput } from "./useVoiceOutput";

vi.mock("../api/modules/voice", () => ({
  voiceApi: {
    getActive: vi.fn(),
    synthesize: vi.fn(),
    synthesizeStream: vi.fn(),
  },
}));
vi.mock("../utils/mobileDevice", () => ({ isMobileUserAgent: () => true }));
vi.mock("../utils/browserSpeech", () => ({
  speakBrowserText: vi.fn(),
  stopBrowserSpeech: vi.fn(),
}));
vi.mock("@/utils/antdMessage", () => ({
  message: { info: vi.fn(), error: vi.fn() },
}));
let audio: {
  volume: number;
  play: ReturnType<typeof vi.fn>;
  load: ReturnType<typeof vi.fn>;
};

beforeEach(() => {
  invalidateVoiceConfigCache();
  vi.clearAllMocks();
  audio = {
    volume: 1,
    play: vi.fn().mockResolvedValue(undefined),
    load: vi.fn(),
  };
  vi.stubGlobal("Audio", function () {
    return audio;
  });
  vi.stubGlobal("URL", { createObjectURL: () => "blob:read-aloud" });
});
afterEach(() => {
  vi.unstubAllGlobals();
  invalidateVoiceConfigCache();
});

it.each([true, false])(
  "uses the selected server route on mobile (cached=%s)",
  async (cached) => {
    vi.mocked(voiceApi.getActive).mockResolvedValue({
      stt: "browser",
      tts: "my-speech",
    });
    vi.mocked(voiceApi.synthesize).mockResolvedValue(new Blob(["audio"]));
    if (cached) await fetchActiveVoice();
    const { result } = renderHook(useVoiceOutput);
    act(() => result.current.speak("message", "Hello"));
    await waitFor(() => expect(audio.load).toHaveBeenCalledOnce());
    expect(audio.volume).toBe(1);
    expect(voiceApi.synthesize).toHaveBeenCalledExactlyOnceWith("Hello");
    expect(speakBrowserText).not.toHaveBeenCalled();
  },
);

it("never sends browser speech to a paid server when a voice is unavailable", async () => {
  vi.mocked(voiceApi.getActive).mockResolvedValue({
    stt: "browser",
    tts: "browser",
  });
  vi.mocked(speakBrowserText).mockImplementationOnce(
    (_, callbacks) => callbacks.onNoVoice?.(),
  );
  const { result } = renderHook(useVoiceOutput);
  act(() => result.current.speak("message", "Hello"));
  await waitFor(() =>
    expect(message.info).toHaveBeenCalledWith("voice.browserNoChineseVoice"),
  );
  expect(voiceApi.synthesize).not.toHaveBeenCalled();
  expect(voiceApi.synthesizeStream).not.toHaveBeenCalled();
  expect(result.current.speakingId).toBeNull();
});

it.each([{ enabled: false }, { tts_allowed: false }])(
  "blocks playback when access is disabled (%o)",
  async (flags) => {
    vi.mocked(voiceApi.getActive).mockResolvedValue({
      stt: "browser",
      tts: "edge",
      ...flags,
    });
    const { result } = renderHook(useVoiceOutput);
    act(() => result.current.speak("message", "Hello"));
    await waitFor(() => expect(message.error).toHaveBeenCalledOnce());
    expect(voiceApi.synthesize).not.toHaveBeenCalled();
    expect(speakBrowserText).not.toHaveBeenCalled();
  },
);

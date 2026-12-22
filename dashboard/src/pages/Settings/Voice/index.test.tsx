import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { voiceApi } from "../../../api/modules/voice";
import { VoiceSettingsPanel } from "./index";

vi.mock("../../../api/modules/voice", () => ({
  voiceApi: {
    getPresets: vi.fn().mockResolvedValue([
      {
        id: "openai",
        name: "OpenAI",
        kind: "openai",
        capability: "both",
        requires_key: true,
      },
    ]),
    getProviders: vi.fn().mockResolvedValue([
      {
        id: 17,
        name: "router-stt",
        kind: "openai",
        capability: "stt",
        enabled: true,
        base_url: "https://example.test/v1",
        api_key: "mock",
        extra: { model: "asr-test" },
      },
    ]),
    getActive: vi.fn().mockResolvedValue({ stt: "router-stt", tts: "browser" }),
    patchProvider: vi.fn(),
    testConfiguration: vi.fn().mockResolvedValue({ ok: true }),
  },
}));

it("keeps the endpoint and model when editing a custom speech provider", async () => {
  const user = userEvent.setup();
  render(<VoiceSettingsPanel />);
  expect(await screen.findByText("router-stt")).toBeVisible();
  await user.click(screen.getByText("common.edit"));
  const dialog = within(await screen.findByRole("dialog"));
  expect(dialog.getByLabelText("voice.mimoEndpoint")).toHaveValue(
    "https://example.test/v1",
  );
  expect(dialog.getByLabelText("voice.sttModel")).toHaveValue("asr-test");
  expect(dialog.queryByLabelText("voice.ttsModel")).toBeNull();
  await user.click(dialog.getByText("common.save"));
  expect(voiceApi.patchProvider).toHaveBeenCalledWith(
    17,
    expect.objectContaining({
      base_url: "https://example.test/v1",
      extra_json: JSON.stringify({ model: "asr-test" }),
    }),
  );
});

it("probes distinct recognition and synthesis models at a compatible endpoint", async () => {
  const user = userEvent.setup();
  render(<VoiceSettingsPanel />);
  await user.click((await screen.findAllByText("OpenAI"))[0]);
  const dialog = within(await screen.findByRole("dialog"));
  await user.type(dialog.getByPlaceholderText("API Key"), "mock");
  for (const [key, value] of [
    ["mimoEndpoint", "https://example.test/v1/"],
    ["sttModel", "transcribe"],
    ["ttsModel", "speak"],
  ]) {
    const field = dialog.getByLabelText("voice." + key);
    await user.clear(field);
    await user.type(field, value);
  }
  await user.click(dialog.getByText("voice.probe"));
  for (const mode of ["stt", "tts"]) {
    expect(voiceApi.testConfiguration).toHaveBeenCalledWith(
      expect.objectContaining({
        mode,
        base_url: "https://example.test/v1",
        extra_json: JSON.stringify({
          stt_model: "transcribe",
          tts_model: "speak",
        }),
      }),
    );
  }
});

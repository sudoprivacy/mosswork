import {
  fireEvent,
  render,
  screen,
  within,
  waitFor,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";
import { voiceApi } from "../../../api/modules/voice";
import { VoiceSettingsPanel } from "./index";

vi.mock("../../../api/modules/voice", () => ({
  voiceApi: {
    getPresets: vi.fn().mockResolvedValue([
      {
        id: "browser",
        name: "Browser Native",
        kind: "browser",
        capability: "both",
        requires_key: false,
        free: true,
      },
      {
        id: "edge",
        name: "Edge TTS",
        kind: "edge",
        capability: "tts",
        requires_key: false,
        free: true,
      },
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
    patchProvider: vi
      .fn()
      .mockImplementation(async (id, body) => ({
        id,
        ...body,
        enabled: true,
        extra: JSON.parse(body.extra_json),
      })),
    createProvider: vi
      .fn()
      .mockImplementation(async (body) => ({
        id: 18,
        ...body,
        enabled: true,
        extra: JSON.parse(body.extra_json),
      })),
    setActive: vi
      .fn()
      .mockImplementation(async (body) => ({
        stt: "router-stt",
        tts: "browser",
        enabled: true,
        ...body,
      })),
    testConfiguration: vi.fn().mockResolvedValue({ ok: true }),
  },
}));

beforeEach(() => {
  vi.clearAllMocks();
});

it("stages independent routes, filters capabilities and saves only on confirmation", async () => {
  const user = userEvent.setup();
  render(<VoiceSettingsPanel />);
  const input = await screen.findByRole("combobox", {
    name: "voice.defaultStt",
  });
  const output = screen.getByRole("combobox", { name: "voice.defaultTts" });
  const save = screen
    .getByText("mediaGeneration.saveRouting")
    .closest("button");
  expect(save).toBeDisabled();
  await user.click(input);
  expect(screen.queryByRole("option", { name: "Edge TTS" })).toBeNull();
  await user.keyboard("{Escape}");
  await user.click(output);
  expect(screen.queryByRole("option", { name: /router-stt/ })).toBeNull();
  await user.click(
    screen
      .getAllByText("Edge TTS")
      .find((el) => el.closest(".ant-select-item"))!,
  );
  expect(voiceApi.setActive).not.toHaveBeenCalled();
  await user.click(save!);
  expect(voiceApi.setActive).toHaveBeenCalledWith({
    stt: "router-stt",
    tts: "edge",
    enabled: true,
  });
  await waitFor(() => expect(save).toBeDisabled());
});

it("creates a compatible speech provider without changing either current route", async () => {
  const user = userEvent.setup();
  render(<VoiceSettingsPanel />);
  await user.click(await screen.findByText("mediaGeneration.addProvider"));
  const dialog = within(await screen.findByRole("dialog"));
  for (const [key, value] of [
    ["providerName", "Custom audio"],
    ["mimoEndpoint", "https://audio.example.test/v1/"],
    ["sttModel", "custom-asr"],
    ["ttsModel", "custom-tts"],
  ]) {
    fireEvent.change(dialog.getByLabelText("voice." + key), {
      target: { value },
    });
  }
  fireEvent.change(dialog.getByPlaceholderText("API Key"), {
    target: { value: "test" },
  });
  await user.click(dialog.getByText("common.save"));
  expect(voiceApi.createProvider).toHaveBeenCalledWith(
    expect.objectContaining({
      name: "Custom audio",
      kind: "openai",
      capability: "both",
      base_url: "https://audio.example.test/v1",
      extra_json: JSON.stringify({
        stt_model: "custom-asr",
        tts_model: "custom-tts",
      }),
    }),
  );
  expect(await screen.findByText("custom-asr")).toBeVisible();
  expect(screen.getByText("custom-tts")).toBeVisible();
  expect(voiceApi.setActive).not.toHaveBeenCalled();
});

it("rejects duplicate names and submits only the selected capability", async () => {
  const user = userEvent.setup();
  render(<VoiceSettingsPanel />);
  await user.click(await screen.findByText("mediaGeneration.addProvider"));
  const dialog = within(await screen.findByRole("dialog"));
  await user.click(dialog.getByRole("combobox", { name: "voice.capability" }));
  await user.click(
    screen.getByText("voice.ttsSection", {
      selector: ".ant-select-item-option-content",
    }),
  );
  expect(dialog.queryByLabelText("voice.sttModel")).toBeNull();
  const name = dialog.getByLabelText("voice.providerName");
  fireEvent.change(name, { target: { value: "router-stt" } });
  fireEvent.change(dialog.getByLabelText("voice.ttsModel"), {
    target: { value: "my-tts" },
  });
  fireEvent.change(dialog.getByLabelText("voice.mimoEndpoint"), {
    target: { value: "https://audio.example.test/v1" },
  });
  fireEvent.change(dialog.getByPlaceholderText("API Key"), {
    target: { value: "test" },
  });
  await user.click(dialog.getByText("common.save"));
  expect(voiceApi.createProvider).not.toHaveBeenCalled();
  fireEvent.change(name, { target: { value: "router-tts" } });
  await user.click(dialog.getByText("common.save"));
  expect(voiceApi.createProvider).toHaveBeenCalledWith(
    expect.objectContaining({
      name: "router-tts",
      capability: "tts",
      extra_json: JSON.stringify({ model: "my-tts" }),
    }),
  );
  expect(voiceApi.setActive).not.toHaveBeenCalled();
});

it("keeps routes read-only until a failed load is retried", async () => {
  vi.mocked(voiceApi.getActive).mockRejectedValueOnce(new Error("offline"));
  const user = userEvent.setup();
  render(<VoiceSettingsPanel />);
  expect(await screen.findByText("voice.loadError")).toBeVisible();
  expect(screen.queryByText("mediaGeneration.saveRouting")).toBeNull();
  await user.click(screen.getByText("common.refresh"));
  expect(await screen.findByText("router-stt")).toBeVisible();
  expect(voiceApi.setActive).not.toHaveBeenCalled();
});

it("pauses both routes without replacing their saved names", async () => {
  const user = userEvent.setup();
  render(<VoiceSettingsPanel />);
  await user.click(await screen.findByRole("switch", { name: "voice.enable" }));
  expect(
    screen.getByRole("combobox", { name: "voice.defaultStt" }),
  ).toBeDisabled();
  expect(voiceApi.setActive).not.toHaveBeenCalled();
  await user.click(screen.getByText("mediaGeneration.saveRouting"));
  expect(voiceApi.setActive).toHaveBeenCalledWith({
    enabled: false,
    stt: "router-stt",
    tts: "browser",
  });
});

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

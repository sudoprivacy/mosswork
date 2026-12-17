import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ResolvedModel } from "../../../api/types";
import { CurrentUserProvider } from "../../../hooks/useCurrentUser";
import ChatInputActionsRow from "./ChatInputActionsRow";

const models: ResolvedModel[] = [
  {
    provider_id: 1,
    provider_name: "Provider",
    provider_kind: "openai",
    model: "compact-model",
    name: "Compact Model",
    context_window: 128_000,
  },
];

const baseProps = {
  isMobile: false,
  isStreaming: false,
  canSend: false,
  text: "",
  polishing: false,
  uploading: false,
  recording: false,
  transcribing: false,
  availableModels: models,
  onModelChange: vi.fn(),
  onConversationModeChange: vi.fn(),
  onHitlPolicyChange: vi.fn(),
  slashPickerGroups: null,
  slashMenuItems: [],
  onSlashShortcutSelect: vi.fn(),
  onFileSelect: vi.fn(),
  onPolish: vi.fn(),
  onToggleVoice: vi.fn(),
  onCancel: vi.fn(),
  onSubmit: vi.fn(),
};

beforeEach(() => {
  vi.clearAllMocks();
  const original = HTMLElement.prototype.getBoundingClientRect;
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(
    function (this: HTMLElement) {
      const rect = original.call(this);
      return this.className.includes("actionsRow")
        ? { ...rect, width: 900, height: 40, toJSON: () => ({}) }
        : rect;
    },
  );
});

afterEach(() => vi.restoreAllMocks());

describe("ChatInputActionsRow plus menu", () => {
  it("keeps settings, approval and attachments visible while moving secondary actions into more", () => {
    render(
      <MemoryRouter>
        <ChatInputActionsRow {...baseProps} />
      </MemoryRouter>,
    );

    expect(screen.getByTestId("composer-plus")).toBeInTheDocument();
    expect(screen.getByTestId("hitl-policy-picker")).toBeInTheDocument();
    expect(screen.queryByLabelText("快捷指令")).not.toBeInTheDocument();
    expect(screen.getByLabelText("Upload attachment")).toBeInTheDocument();
    expect(screen.getByTestId("composer-settings")).toBeInTheDocument();
    expect(screen.queryByLabelText("chatWelcome.newChat")).toBeNull();
    expect(
      screen.queryByTestId("conversation-mode-picker"),
    ).not.toBeInTheDocument();
  });

  it("hides the approval picker when HITL policy cannot be changed", () => {
    render(
      <MemoryRouter>
        <ChatInputActionsRow {...baseProps} onHitlPolicyChange={undefined} />
      </MemoryRouter>,
    );

    expect(screen.queryByTestId("hitl-policy-picker")).not.toBeInTheDocument();
    expect(screen.getByTestId("composer-settings")).toBeInTheDocument();
  });

  it("shows granted chat resources and uploads for an event account", async () => {
    const eventUser = {
      id: 1,
      username: "guest",
      display_name: null,
      locale: "zh",
      role: "external_event_user",
      promo_registered: true,
      permissions: ["connectors", "knowledge_bases", "skill_packages"],
    };
    const { rerender } = render(
      <CurrentUserProvider user={eventUser} setUser={vi.fn()}>
        <MemoryRouter>
          <ChatInputActionsRow
            {...baseProps}
            availableConnectors={[]}
            onConnectorsChange={vi.fn()}
            availableKnowledgeBases={[]}
            onKnowledgeBaseIdsChange={vi.fn()}
            availableSkills={[]}
            onInsertSkillCommand={vi.fn()}
            onFileSelect={baseProps.onFileSelect}
          />
        </MemoryRouter>
      </CurrentUserProvider>,
    );
    expect(screen.getByLabelText("chat.polish.tooltip")).toBeVisible();
    expect(screen.getByLabelText("语音输入")).toBeVisible();
    expect(screen.getByLabelText("Upload attachment")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("composer-plus"));
    await screen.findByText("快捷指令");
    expect(screen.getByText("connectors.chatPicker")).toBeInTheDocument();
    expect(screen.getByText("chat.knowledgePicker")).toBeInTheDocument();
    expect(screen.getByText("chat.skillPicker")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("composer-settings"));
    fireEvent.click(await screen.findByRole("button", { name: "Model" }));
    expect(await screen.findByRole("button", { name: /^Auto/ })).toBeVisible();
    expect(screen.queryByText("chat.modelPickerManage")).toBeNull();

    rerender(
      <CurrentUserProvider user={eventUser} setUser={vi.fn()}>
        <MemoryRouter>
          <ChatInputActionsRow {...baseProps} localRuntime />
        </MemoryRouter>
      </CurrentUserProvider>,
    );
    fireEvent.click(screen.getByLabelText("Upload attachment"));
    expect(baseProps.onFileSelect).toHaveBeenCalledOnce();
  });

  it("opens a flyout beside the plus menu instead of a window drawer", async () => {
    render(
      <MemoryRouter>
        <ChatInputActionsRow {...baseProps} isMobile />
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByTestId("composer-plus"));

    await waitFor(() => {
      expect(document.querySelector(".ant-popover")).toBeInTheDocument();
    });
    expect(screen.getByText("Model")).toBeInTheDocument();
    expect(screen.queryByTestId("composer-plus-panel")).not.toBeInTheDocument();

    fireEvent.click(screen.getByText("Model"));

    const panel = await screen.findByTestId("composer-plus-panel");
    expect(panel.querySelector("img")).not.toBeNull();
    expect(panel.style.maxHeight).toBe("");
    expect(document.querySelector(".ant-drawer-content")).toBeNull();
    expect(document.querySelector(".ant-popover")).toBeInTheDocument();
    expect(screen.getByText("Model")).toBeInTheDocument();
  });

  it("changes the model from the desktop settings entry and closes it", async () => {
    render(
      <MemoryRouter>
        <ChatInputActionsRow
          {...baseProps}
          selectedModel="Provider/compact-model"
        />
      </MemoryRouter>,
    );
    const settings = screen.getByTestId("composer-settings");
    expect(settings).toHaveTextContent("compact-model");
    fireEvent.click(settings);
    fireEvent.click(await screen.findByRole("button", { name: "Model" }));
    fireEvent.click(await screen.findByRole("button", { name: /^Auto/ }));
    expect(baseProps.onModelChange).toHaveBeenCalledWith(null);
    await waitFor(() =>
      expect(settings).toHaveAttribute("aria-expanded", "false"),
    );
  });

  it("changes the conversation mode from settings", async () => {
    render(
      <MemoryRouter>
        <ChatInputActionsRow {...baseProps} />
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByTestId("composer-settings"));
    fireEvent.click(
      await screen.findByRole("button", { name: /chat.conversationMode.ask/ }),
    );
    expect(baseProps.onConversationModeChange).toHaveBeenCalledWith("ask");
  });

  it("keeps mobile settings and approval available inside more", async () => {
    render(
      <MemoryRouter>
        <ChatInputActionsRow {...baseProps} isMobile />
      </MemoryRouter>,
    );
    expect(screen.queryByTestId("composer-settings")).toBeNull();
    expect(screen.queryByTestId("hitl-policy-picker")).toBeNull();
    fireEvent.click(screen.getByTestId("composer-plus"));
    expect(await screen.findByTestId("hitl-policy-picker")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Model/ })).toBeInTheDocument();
  });

  it("keeps polish directly available and browser recording actions in more", async () => {
    const start = vi.fn();
    const replay = vi.fn();
    render(
      <MemoryRouter>
        <ChatInputActionsRow
          {...baseProps}
          text="Draft"
          agentId="agent"
          onStartBrowserRecording={start}
          onReplayBrowserRecording={replay}
          browserLastRecordingId="recording"
        />
      </MemoryRouter>,
    );
    fireEvent.click(
      screen.getByRole("button", { name: "chat.polish.tooltip" }),
    );
    expect(baseProps.onPolish).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByTestId("composer-plus"));
    fireEvent.click(
      await screen.findByRole("button", { name: "开始浏览器录制" }),
    );
    expect(start).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByTestId("composer-plus"));
    fireEvent.click(
      await screen.findByRole("button", { name: "回放最近一次浏览器录制" }),
    );
    expect(replay).toHaveBeenCalledOnce();
  });

  it("keeps recording stop and message queue controls directly available", () => {
    const stop = vi.fn();
    render(
      <MemoryRouter>
        <ChatInputActionsRow
          {...baseProps}
          browserRecording
          onStopBrowserRecording={stop}
          isStreaming
          canSend
          text="Next message"
        />
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByRole("button", { name: "停止浏览器录制" }));
    expect(stop).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole("button", { name: "chat.queue.action" }));
    expect(baseProps.onSubmit).toHaveBeenCalledOnce();
  });
});

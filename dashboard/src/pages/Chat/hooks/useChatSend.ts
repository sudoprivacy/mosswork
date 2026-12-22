import type { UiContext } from "@/utils/uiContext";
import { createOperationId } from "../../../utils/operationId";
import type { DeviceSelection } from "@/api/modules/devices";
import type { DesktopDeviceWait } from "@/api/desktopDeviceReady";
import { useCallback, useEffect, useLayoutEffect, useRef } from "react";
import type { TFunction } from "i18next";
import { useLocation, useNavigate } from "react-router-dom";
import type { ChatAttachment, UserComposerContext } from "./useChat";
import {
  isPendingThread,
  syncSessionHitlPolicy,
  type Session,
} from "./useSessions";
import type { HitlSessionPolicy } from "../utils/hitlSessionPolicy";
import * as chatStore from "./chatStore";
import { EMPTY_CHAT_SESSION_KEY, PENDING_THREAD_ID } from "../constants";
import { clipThreadTitle } from "../utils/threadTitle";
import { message } from "@/utils/antdMessage";
import { useConversationPageVisible } from "../../../hooks/useConversationPageVisible";

import {
  buildComposerContext,
  buildUserMessage,
  resolveTurnModelRef,
} from "../utils/chatMessages";
import { parseSkillSlugsInText } from "../utils/skillSlash";

interface UseChatSendParams {
  resolvedAgentId: string | null | undefined;
  activeThreadId: string | null;
  projectId?: string;
  sessions: Session[];
  messagesLength: number;
  selectedModel: string | null;
  selectedConnectors: string[];
  selectedKnowledgeBaseIds: string[];
  selectedTargetAgents?: string[];
  reasoningMode: "auto" | "enabled" | "disabled";
  reasoningEffort: string | null;
  conversationMode?: "ask" | "plan" | "craft";
  hitlPolicy?: HitlSessionPolicy;
  device?: DeviceSelection | null;
  defaultModel?: string | null;
  sendMessage: (
    text: string,
    sessionKey: string,
    agentId: string,
    attachments?: ChatAttachment[],
    storeKey?: string,
    modelRef?: string | null,
    mcpServers?: string[] | null,
    knowledgeBaseIds?: string[] | null,
    targetAgentIds?: string[] | null,
    composerContext?: UserComposerContext,
    reasoningMode?: "auto" | "enabled" | "disabled",
    reasoningEffort?: string | null,
    conversationMode?: "ask" | "plan" | "craft" | null,
    hitlPolicy?: HitlSessionPolicy | null,
    device?: DeviceSelection | null,
    requestId?: string,
    context?: UiContext,
  ) => void;
  createSession: (
    cloud?: boolean,
    agent?: string,
    wait?: DesktopDeviceWait,
    retryIntent?: string,
    requestId?: string,
    projectId?: string,
  ) => { session: Session; resolvedId: Promise<string> };
  renameSession: (id: string, name: string, requestId?: string) => void;
  /** Called when auto-recording starts successfully from a pending message. */
  onAutoRecordingStarted?: (recordingId: string) => void;
  t: TFunction;
}

function deriveThreadTitle(msg: string): string {
  return clipThreadTitle(msg);
}

/** Optional composer snapshot used when flushing a queued message. */
export type ChatSendOverrides = {
  requestId?: string;
  context?: UiContext;
  selectedModel?: string | null;
  selectedConnectors?: string[];
  selectedKnowledgeBaseIds?: string[];
  selectedTargetAgents?: string[];
  composerContext?: UserComposerContext;
  modelRef?: string | null;
  /** Send to this thread instead of the active one (queued flush). */
  threadId?: string | null;
  /** Send as this agent instead of the active one (queued flush). */
  agentId?: string | null;
  conversationMode?: "ask" | "plan" | "craft";
  hitlPolicy?: HitlSessionPolicy;
  device?: DeviceSelection | null;
};

export function useChatSend({
  resolvedAgentId,
  activeThreadId,
  projectId,
  sessions,
  messagesLength,
  selectedModel,
  selectedConnectors,
  selectedKnowledgeBaseIds,
  selectedTargetAgents = [],
  reasoningMode,
  reasoningEffort,
  conversationMode = "craft",
  hitlPolicy,
  device,
  defaultModel,
  sendMessage,
  createSession,
  renameSession,
  onAutoRecordingStarted,
  t,
}: UseChatSendParams) {
  const pageVisible = useConversationPageVisible();
  const navigate = useNavigate();
  const { pathname } = useLocation();
  const latestCreation = useRef<{ pendingPath: string; leftView: boolean }>();
  useLayoutEffect(() => {
    const creation = latestCreation.current;
    if (creation && (!pageVisible || pathname !== creation.pendingPath)) {
      creation.leftView = true;
    }
  }, [pageVisible, pathname]);
  useLayoutEffect(
    () => () => {
      if (latestCreation.current) latestCreation.current.leftView = true;
    },
    [],
  );

  /** @returns false when the send was rejected before starting a turn. */
  const handleSend = useCallback(
    (
      text: string,
      attachments?: ChatAttachment[],
      overrides?: ChatSendOverrides,
    ): boolean => {
      const rejectAction = (text: string) => {
        if (overrides?.threadId) {
          chatStore.setChatActionNotice(
            overrides.threadId,
            {
              type: "error",
              text,
            },
            overrides.context,
          );
        } else {
          void message.warning(text);
        }
      };
      const agent = overrides?.agentId ?? resolvedAgentId;
      if (!agent) {
        rejectAction(t("chat.pickAgent", "请先选择一个 Agent"));
        return false;
      }

      const requestId = overrides?.requestId ?? createOperationId();
      const trimmed = text.trim();
      if (!trimmed && !(attachments && attachments.length > 0)) return false;

      const maybeRenameNewThread = (tid: string, hadMessages: boolean) => {
        const current = sessions.find((s) => s.id === tid);
        if (current?.name === "New Chat" && !hadMessages) {
          renameSession(tid, deriveThreadTitle(trimmed), requestId);
        }
      };

      const mode = overrides?.conversationMode ?? conversationMode;
      const policy = overrides?.hitlPolicy ?? hitlPolicy;
      const selectedDevice =
        overrides?.device !== undefined ? overrides.device : device;
      if (
        selectedDevice &&
        (!selectedDevice.device_id || !selectedDevice.grant_id)
      ) {
        rejectAction(t("devices.chooseDirectory"));
        return false;
      }
      const restricted = mode === "ask" || mode === "plan";
      const connectors = restricted
        ? []
        : overrides?.selectedConnectors ?? selectedConnectors;
      const knowledgeBaseIds =
        overrides?.selectedKnowledgeBaseIds ?? selectedKnowledgeBaseIds;
      const targetAgents = restricted
        ? []
        : overrides?.selectedTargetAgents ?? selectedTargetAgents;
      const modelSelection =
        overrides?.selectedModel !== undefined
          ? overrides.selectedModel
          : selectedModel;

      const composerContext =
        overrides?.composerContext ??
        buildComposerContext({
          skills: restricted ? [] : parseSkillSlugsInText(trimmed),
          connectors,
          knowledgeBaseIds,
          targetAgents,
          selectedModel: modelSelection,
          reasoningMode:
            overrides?.composerContext?.reasoningMode ?? reasoningMode,
          reasoningEffort:
            overrides?.composerContext?.reasoningEffort ?? reasoningEffort,
        });

      const modelOverride =
        overrides?.modelRef !== undefined
          ? overrides.modelRef
          : resolveTurnModelRef(modelSelection, defaultModel);

      const runSend = (tid: string, hadMessages: boolean) => {
        maybeRenameNewThread(tid, hadMessages);
        sendMessage(
          trimmed,
          "",
          agent,
          attachments,
          tid,
          modelOverride,
          connectors,
          knowledgeBaseIds,
          targetAgents,
          composerContext,
          composerContext?.reasoningMode ?? reasoningMode,
          composerContext?.reasoningEffort ?? reasoningEffort,
          mode,
          policy,
          selectedDevice,
          requestId,
          overrides?.context,
        );
      };

      const pathParts = window.location.pathname.split("/").filter(Boolean);
      const isCurrentAgentNewChat =
        pathParts.length === 2 &&
        pathParts[0] === "chat" &&
        decodeURIComponent(pathParts[1]) === agent;
      const targetThreadId =
        overrides?.threadId !== undefined
          ? overrides.threadId
          : isCurrentAgentNewChat
          ? null
          : activeThreadId;

      if (targetThreadId) {
        if (isPendingThread(targetThreadId)) {
          message.info(t("chat.creatingSession", "正在创建会话，请稍候"));
          return false;
        }
        const hadMessages =
          targetThreadId === activeThreadId
            ? messagesLength > 0
            : chatStore.getSnapshot(targetThreadId).messages.length > 0;
        runSend(targetThreadId, hadMessages);
        return true;
      }

      const userMsg = buildUserMessage(trimmed, attachments, composerContext);
      chatStore.appendUserMessage(EMPTY_CHAT_SESSION_KEY, userMsg);

      const snap = chatStore.getSnapshot(EMPTY_CHAT_SESSION_KEY);
      // Break any leftover ``__pending__`` → previous thr_* alias so this new
      // chat cannot mutate / stream into an older thread's bucket.
      chatStore.detachSessionKey(PENDING_THREAD_ID);
      chatStore.setMessages(PENDING_THREAD_ID, snap.messages);
      chatStore.clearMessages(EMPTY_CHAT_SESSION_KEY);
      const wait = window.mossworkDesktopWorkspace
        ? chatStore.prepareLocalThread()
        : undefined;
      const pendingPath = `/chat/${agent}/${PENDING_THREAD_ID}`;
      const creation = { pendingPath, leftView: false };
      latestCreation.current = creation;
      const { resolvedId } = createSession(
        false,
        agent,
        wait,
        JSON.stringify([trimmed, attachments ?? [], projectId]),
        requestId,
        projectId,
      );
      navigate(pendingPath);

      void resolvedId.then((tid) => {
        const ownsPlaceholder =
          latestCreation.current === creation && (!wait || wait.isCurrent());
        const stillViewing =
          ownsPlaceholder &&
          !creation.leftView &&
          window.location.pathname === pendingPath;
        wait?.finish();
        if (wait?.signal.aborted) {
          if (
            stillViewing &&
            !chatStore.getSnapshot(PENDING_THREAD_ID).isStreaming
          ) {
            chatStore.clearMessages(PENDING_THREAD_ID);
            navigate(`/chat/${agent}`, { replace: true });
          }
          return;
        }
        if (!tid) {
          if (ownsPlaceholder) chatStore.clearMessages(PENDING_THREAD_ID);
          if (stillViewing) {
            navigate(`/chat/${agent}`, { replace: true });
            message.error(
              t("chat.createSessionFailed", "创建会话失败，请重试"),
            );
          }
          return;
        }
        const currentSnap = chatStore.getSnapshot(PENDING_THREAD_ID);
        const hadMessages = ownsPlaceholder && currentSnap.messages.length > 1;
        if (ownsPlaceholder) chatStore.renameSessionKey(PENDING_THREAD_ID, tid);
        // ``sessions`` in this closure predates the thread just created, so the
        // name lookup in maybeRenameNewThread always misses here. A freshly
        // created thread has no title yet — rename it straight away.
        if (!hadMessages)
          renameSession(tid, deriveThreadTitle(trimmed), requestId);
        if (policy) syncSessionHitlPolicy(tid, policy);
        chatStore.sendTurn(
          tid,
          trimmed,
          agent,
          "",
          attachments,
          undefined,
          modelOverride,
          tid,
          connectors,
          knowledgeBaseIds,
          targetAgents,
          composerContext?.reasoningMode ?? reasoningMode,
          composerContext?.reasoningEffort ?? reasoningEffort,
          mode,
          policy,
          selectedDevice,
          undefined,
          requestId,
        );
        if (stillViewing) navigate(`/chat/${agent}/${tid}`, { replace: true });
      });
      return true;
    },
    [
      activeThreadId,
      projectId,
      sessions,
      messagesLength,
      sendMessage,
      createSession,
      renameSession,
      navigate,
      resolvedAgentId,
      selectedModel,
      selectedConnectors,
      selectedKnowledgeBaseIds,
      selectedTargetAgents,
      reasoningMode,
      reasoningEffort,
      conversationMode,
      hitlPolicy,
      device,
      defaultModel,
      t,
    ],
  );

  useEffect(() => {
    const consumePending = () => {
      const raw = localStorage.getItem("mosswork.pendingChatMessage");
      if (!raw) return;
      localStorage.removeItem("mosswork.pendingChatMessage");

      let textToSend = raw;
      let autoRecord = false;

      // Support JSON format: { text, agentId, autoRecord }
      try {
        const parsed = JSON.parse(raw);
        if (typeof parsed === "object" && parsed.text) {
          textToSend = parsed.text;
          autoRecord = Boolean(parsed.autoRecord);
        }
      } catch {
        // Not JSON — treat as plain text (legacy format)
      }

      setTimeout(() => handleSend(textToSend), 500);

      // If autoRecord flag is set, start browser recording after sending the message
      if (autoRecord) {
        setTimeout(async () => {
          try {
            const { browserApi } = await import("../../../api/modules/browser");
            const data = await browserApi.startRecording({
              name: activeThreadId
                ? `chat-${activeThreadId}`
                : "skill-recording",
            });
            if (data.ok) {
              // Notify the chat page that recording has started (update UI state)
              if (data.recordingId && onAutoRecordingStarted) {
                onAutoRecordingStarted(data.recordingId);
              }
              // Push a system message into the chat about recording started
              const { generateId } = await import(
                "../../../utils/messageParser"
              );
              const pushMsg = {
                id: generateId(),
                role: "assistant" as const,
                content: `🎬 录制已开始！请在浏览器中进行你想要自动化的操作。\n\n操作完成后，输入"结束"即可结束录制，系统将自动生成技能脚本。`,
                timestamp: Date.now(),
                status: "done" as const,
              };
              // Append directly to chat store
              const { appendPushMessage } = await import("./chatStore");
              appendPushMessage(pushMsg.content);
            }
          } catch {
            // Silently ignore recording start failure; the user can manually start
          }
        }, 1500);
      }
    };

    if (!pageVisible) return;
    consumePending();

    const handler = () => consumePending();
    window.addEventListener("mosswork:pending-chat-message", handler);
    return () =>
      window.removeEventListener("mosswork:pending-chat-message", handler);
  }, [handleSend, activeThreadId, onAutoRecordingStarted, pageVisible]);

  return { handleSend };
}

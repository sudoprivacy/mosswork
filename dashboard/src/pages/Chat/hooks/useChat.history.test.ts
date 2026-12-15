import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { mossworkThreadsApi } from "../../../api/modules/mossworkThreads";
import * as chatStore from "./chatStore";
import { convertHistoryMessages, useChat } from "./useChat";

const thread = "versioned-history-test";

afterEach(() => {
  vi.restoreAllMocks();
  chatStore.removeSession(thread);
});

describe("history failures", () => {
  it("preserves the server diagnostic in a reloaded error bubble", () => {
    expect(
      convertHistoryMessages([
        {
          role: "assistant",
          content: "The model failed",
          status: "error",
          error_code: "INTERNAL_ERROR",
          request_id: "server-1",
        },
      ]),
    ).toMatchObject([
      {
        content: "The model failed",
        status: "error",
        historicalError: true,
        errorInfo: {
          code: "INTERNAL_ERROR",
          request_id: "server-1",
          source: "server_stream",
        },
      },
    ]);
  });

  it("discards a history refresh started before an edited message replaces its branch", async () => {
    chatStore.setHistoryPage(
      thread,
      [
        { id: "keep", role: "user", content: "earlier", timestamp: 1 },
        { id: "edit", role: "user", content: "old", timestamp: 2 },
        {
          id: "answer",
          role: "assistant",
          content: "old answer",
          timestamp: 3,
        },
      ],
      { hasMore: false, nextOffset: 3 },
    );
    let complete!: (
      value: Awaited<ReturnType<typeof mossworkThreadsApi.history>>,
    ) => void;
    vi.spyOn(mossworkThreadsApi, "history").mockReturnValue(
      new Promise((resolve) => {
        complete = resolve;
      }),
    );
    const { result } = renderHook(() => useChat(thread, "agent"));
    let refresh!: Promise<void>;
    act(() => {
      refresh = result.current.refreshHistory();
    });
    await act(async () => {
      chatStore.truncateAndReplaceUserMessage(thread, "edit", "revised");
      complete({
        thread_id: thread,
        messages: [
          { id: "keep", role: "user", content: "earlier" },
          { id: "edit", role: "user", content: "old" },
          { id: "answer", role: "assistant", content: "old answer" },
        ],
        has_more: false,
      });
      await refresh;
    });
    expect(result.current.messages.map((m) => m.content)).toEqual([
      "earlier",
      "revised",
    ]);
    expect(result.current.historyRefreshing).toBe(false);
  });

  it("keeps a loaded conversation and its cursor when refreshing fails", async () => {
    chatStore.setHistoryPage(
      thread,
      [{ id: "old", role: "user", content: "keep me", timestamp: 1 }],
      { hasMore: true, nextOffset: 25, nextCursor: "boundary" },
    );
    vi.spyOn(mossworkThreadsApi, "history").mockRejectedValue(
      new Error("archive unavailable"),
    );
    const { result } = renderHook(() => useChat(thread, "agent"));
    await act(async () => {
      await result.current.refreshHistory();
    });
    expect(result.current.historyError).toBe(true);
    expect(chatStore.getSnapshot(thread).messages[0].content).toBe("keep me");
    expect(chatStore.getSnapshot(thread).historyNextCursor).toBe("boundary");
    expect(chatStore.getSnapshot(thread).historyHasMore).toBe(true);
  });

  it("does not mark a failed initial load as an empty hydrated conversation", async () => {
    const history = vi
      .spyOn(mossworkThreadsApi, "history")
      .mockRejectedValueOnce(new Error("decode failed"));
    const { result } = renderHook(() => useChat(thread, "agent"));
    await act(async () => {
      await result.current.loadHistory(thread);
    });
    expect(result.current.historyError).toBe(true);
    expect(chatStore.getSnapshot(thread).historyHydrated).toBe(false);
    history.mockResolvedValueOnce({
      thread_id: thread,
      messages: [{ id: "ok", role: "user", content: "restored" }],
      has_more: false,
    });
    await act(async () => {
      await result.current.loadHistory(thread);
    });
    expect(result.current.historyError).toBe(false);
    expect(chatStore.getSnapshot(thread).historyHydrated).toBe(true);
    expect(chatStore.getSnapshot(thread).messages[0].content).toBe("restored");
  });

  it("refetches a thread cached as empty so background turns show up", async () => {
    chatStore.setHistoryPage(thread, [], {
      hasMore: false,
      nextOffset: 0,
      nextCursor: null,
    });
    const history = vi.spyOn(mossworkThreadsApi, "history").mockResolvedValue({
      thread_id: thread,
      messages: [{ id: "cron", role: "assistant", content: "task done" }],
      has_more: false,
    });
    const { result } = renderHook(() => useChat(thread, "agent"));
    await act(async () => {
      await result.current.loadHistory(thread);
    });
    expect(history).toHaveBeenCalled();
    expect(chatStore.getSnapshot(thread).messages[0].content).toBe("task done");
  });

  it("loads an existing conversation when only its first local turn is cached", async () => {
    chatStore.setMessages(thread, [
      { id: "first", role: "user", content: "你好啊", timestamp: 1 },
    ]);
    const history = vi.spyOn(mossworkThreadsApi, "history").mockResolvedValue({
      thread_id: thread,
      messages: [
        { id: "first", role: "user", content: "你好啊" },
        { id: "reply", role: "assistant", content: "你好！" },
      ],
      has_more: false,
    });
    const { result } = renderHook(() => useChat(thread, "agent"));
    await act(async () => {
      await result.current.loadHistory(thread);
    });
    expect(history).toHaveBeenCalledOnce();
    expect(result.current.historyHydrated).toBe(true);
    expect(result.current.messages.map((m) => m.id)).toEqual([
      "first",
      "reply",
    ]);
  });

  it("hydrates a thread with optimistic messages after the stream ends", async () => {
    chatStore.appendUserMessage(thread, {
      id: "optimistic-user",
      role: "user",
      content: "继续做",
      timestamp: Date.now(),
    });
    const history = vi.spyOn(mossworkThreadsApi, "history").mockResolvedValue({
      thread_id: thread,
      messages: [{ id: "answer", role: "assistant", content: "完成" }],
      has_more: false,
    });
    const { result } = renderHook(() => useChat(thread, "agent"));

    await act(async () => {
      await result.current.loadHistory(thread);
    });

    expect(history).toHaveBeenCalledTimes(1);
    expect(chatStore.getSnapshot(thread).historyHydrated).toBe(true);
  });

  it("keeps concurrent history loads race-safe when optimistic messages exist", async () => {
    chatStore.appendUserMessage(thread, {
      id: "optimistic-user",
      role: "user",
      content: "继续做",
      timestamp: Date.now(),
    });
    let resolveHistory!: (
      value: Awaited<ReturnType<typeof mossworkThreadsApi.history>>,
    ) => void;
    const gate = new Promise<
      Awaited<ReturnType<typeof mossworkThreadsApi.history>>
    >((resolve) => {
      resolveHistory = resolve;
    });
    const history = vi
      .spyOn(mossworkThreadsApi, "history")
      .mockImplementation(() => gate);
    const { result } = renderHook(() => useChat(thread, "agent"));
    const first = result.current.loadHistory(thread);
    const second = result.current.loadHistory(thread);

    await waitFor(() => expect(history).toHaveBeenCalledTimes(2));
    resolveHistory({
      thread_id: thread,
      messages: [{ id: "answer", role: "assistant", content: "完成" }],
      has_more: false,
    });
    await act(async () => {
      await Promise.all([first, second]);
    });

    expect(chatStore.getSnapshot(thread).historyHydrated).toBe(true);
    expect(
      chatStore.getSnapshot(thread).messages.map((message) => message.id),
    ).toEqual(["answer", "optimistic-user"]);
  });

  it("passes the pinned cursor when loading older messages", async () => {
    chatStore.setHistoryPage(
      thread,
      [{ id: "new", role: "user", content: "new", timestamp: 1 }],
      { hasMore: true, nextOffset: 25, nextCursor: "pinned-boundary" },
    );
    const history = vi
      .spyOn(mossworkThreadsApi, "history")
      .mockResolvedValue({ thread_id: thread, messages: [], has_more: false });
    const { result } = renderHook(() => useChat(thread, "agent"));
    await act(async () => {
      await result.current.loadMoreHistory();
    });
    expect(history).toHaveBeenCalledWith(
      "agent",
      thread,
      expect.objectContaining({ cursor: "pinned-boundary" }),
    );
  });
  it("retries the failed older page with the same cursor", async () => {
    chatStore.setHistoryPage(
      thread,
      [{ id: "latest", role: "user", content: "latest", timestamp: 1 }],
      { hasMore: true, nextOffset: 25, nextCursor: "same-boundary" },
    );
    const history = vi
      .spyOn(mossworkThreadsApi, "history")
      .mockRejectedValueOnce(new Error("unavailable"))
      .mockResolvedValueOnce({
        thread_id: thread,
        messages: [{ id: "older", role: "user", content: "older" }],
        has_more: false,
      });
    const { result } = renderHook(() => useChat(thread, "agent"));
    await act(async () => {
      await result.current.loadMoreHistory();
    });
    expect(result.current.historyError).toBe(true);
    await act(async () => {
      await result.current.retryHistory();
    });
    expect(history).toHaveBeenLastCalledWith(
      "agent",
      thread,
      expect.objectContaining({ cursor: "same-boundary" }),
    );
    expect(result.current.historyError).toBe(false);
    expect(
      chatStore.getSnapshot(thread).messages.map((m) => m.content),
    ).toEqual(["older", "latest"]);
  });

  it("keeps a message sent while the history request is still in flight", async () => {
    let resolveHistory: (value: unknown) => void = () => {};
    const gate = new Promise((resolve) => {
      resolveHistory = resolve;
    });
    vi.spyOn(mossworkThreadsApi, "history").mockImplementation(
      () => gate as ReturnType<typeof mossworkThreadsApi.history>,
    );
    const { result } = renderHook(() => useChat(thread, "agent"));
    const pending = result.current.loadHistory(thread);
    // Dynamic import inside the loader yields before the request is awaited.
    await new Promise((resolve) => setTimeout(resolve, 0));
    act(() => {
      chatStore.appendUserMessage(thread, {
        id: "local-user",
        role: "user",
        content: "继续做",
        timestamp: Date.now(),
      });
    });
    resolveHistory({
      thread_id: thread,
      messages: [{ id: "old", role: "assistant", content: "之前的回复" }],
      has_more: false,
    });
    await act(async () => {
      await pending;
    });
    expect(
      chatStore.getSnapshot(thread).messages.map((message) => message.content),
    ).toEqual(["之前的回复", "继续做"]);
  });
});

it("restores local artifact receipts from server history with a stable identity", async () => {
  const artifact = {
    path: "/work/report.xlsx",
    size: 12,
    sha256: "a".repeat(64),
  };
  vi.spyOn(mossworkThreadsApi, "history").mockResolvedValue({
    thread_id: thread,
    messages: [],
    local_artifacts: [artifact],
    execution_location: "desktop",
    local_device_id: "original-device",
    has_more: false,
  });
  const { result } = renderHook(() => useChat(thread, "agent"));
  await act(async () => {
    await result.current.loadHistory(thread);
  });
  expect(chatStore.getSnapshot(thread).messages.at(-1)).toMatchObject({
    id: `${thread}:local-artifacts`,
    localArtifacts: [artifact],
    localArtifactDeviceId: "original-device",
  });
  await act(async () => {
    await result.current.refreshHistory();
  });
  expect(
    chatStore
      .getSnapshot(thread)
      .messages.filter((message) => message.id === `${thread}:local-artifacts`),
  ).toHaveLength(1);
});

it("restores original image turns separately across pagination and refresh", async () => {
  const first = { path: "/work/one.png", size: 1, sha256: "a".repeat(64) };
  const second = { path: "/work/two.png", size: 2, sha256: "b".repeat(64) };
  const turns = [
    {
      task_id: "t1",
      user_message_id: "t1_user",
      message_id: "a1",
      files: [first],
    },
    {
      task_id: "t2",
      user_message_id: "t2_user",
      message_id: "a2",
      files: [second],
    },
  ];
  const latest = {
    thread_id: thread,
    messages: [
      { id: "t2_user", role: "user", content: "second" },
      { id: "a2", role: "assistant", content: "second image" },
    ],
    local_artifact_turns: turns,
    local_artifacts: [first, second],
    has_more: true,
    next_cursor: "older",
  };
  vi.spyOn(mossworkThreadsApi, "history")
    .mockResolvedValueOnce(latest)
    .mockResolvedValueOnce({
      ...latest,
      messages: [
        { id: "t1_user", role: "user", content: "first" },
        { id: "a1", role: "assistant", content: "first image" },
      ],
      has_more: false,
    })
    .mockResolvedValue(latest);
  const { result } = renderHook(() => useChat(thread, "agent"));
  await act(async () => {
    await result.current.loadHistory(thread);
  });
  expect(
    chatStore
      .getSnapshot(thread)
      .messages.filter((m) => m.localArtifacts)
      .map((m) => m.localArtifacts),
  ).toEqual([[second]]);
  await act(async () => {
    await result.current.loadMoreHistory();
  });
  expect(chatStore.getSnapshot(thread).messages.map((m) => m.id)).toEqual([
    "t1_user",
    "a1",
    "t1:local-artifacts",
    "t2_user",
    "a2",
    "t2:local-artifacts",
  ]);
  await act(async () => {
    await result.current.refreshHistory();
  });
  expect(chatStore.getSnapshot(thread).messages.map((m) => m.id)).toEqual([
    "t1_user",
    "a1",
    "t1:local-artifacts",
    "t2_user",
    "a2",
    "t2:local-artifacts",
  ]);
  expect(
    chatStore
      .getSnapshot(thread)
      .messages.filter((m) => m.localArtifacts)
      .map((m) => m.localArtifacts),
  ).toEqual([[first], [second]]);
});

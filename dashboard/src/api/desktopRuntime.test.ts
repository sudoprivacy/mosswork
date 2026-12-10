import { afterEach, beforeEach, expect, it, vi } from "vitest";
import {
  runLocalTurn,
  createRuntimeTaskId,
  matchesRuntimeTask,
  type DesktopRuntimeBridge,
  type RuntimeEvent,
} from "./desktopRuntime";
let listener: ((event: RuntimeEvent) => void) | undefined;
let bridge: DesktopRuntimeBridge;
const params = {
  task_id: "task",
  thread_id: "thread",
  agent_id: "expert",
  text: "calculate locally",
};
beforeEach(() => {
  bridge = {
    version: 1,
    status: vi.fn().mockResolvedValue({ active_tasks: [] }),
    start: vi.fn().mockResolvedValue({ task_id: "task" }),
    cancel: vi.fn().mockResolvedValue({ status: "cancel_requested" }),
    reveal: vi.fn(),
    subscribe: vi.fn((fn) => {
      listener = fn;
      return () => {
        listener = undefined;
      };
    }),
  };
  window.__mossworkRuntime = bridge;
});
afterEach(() => {
  delete window.__mossworkRuntime;
  listener = undefined;
  vi.restoreAllMocks();
});
it("subscribes before start, filters other threads, and waits for native completion", async () => {
  const events = vi.fn();
  vi.mocked(bridge.start).mockImplementation(async () => {
    listener?.({
      event: "chunk",
      thread_id: "other",
      data: { type: "token", content: "foreign" },
    });
    listener?.({
      event: "chunk",
      thread_id: "thread",
      data: { type: "token", content: "local" },
    });
    listener?.({ event: "done", thread_id: "thread", status: "completed" });
    return { task_id: "task" };
  });
  await runLocalTurn(params, events, new AbortController().signal);
  expect(events).toHaveBeenCalledTimes(2);
  expect(listener).toBeUndefined();
});
it("retries classified pre-task preparation failures with bounded backoff", async () => {
  vi.useFakeTimers();
  try {
    const events = vi.fn();
    const preparationError = Object.assign(new Error("preparing"), {
      stage: "runtime_preparing",
      retryable: true,
    });
    vi.mocked(bridge.start)
      .mockRejectedValueOnce(preparationError)
      .mockRejectedValueOnce(preparationError)
      .mockImplementationOnce(async () => {
        listener?.({ event: "done", thread_id: "thread", status: "completed" });
        return { task_id: "task" };
      });

    const pending = runLocalTurn(params, events, new AbortController().signal);
    await Promise.resolve();
    await vi.advanceTimersByTimeAsync(500);
    await vi.advanceTimersByTimeAsync(1_500);
    await expect(pending).resolves.toBeUndefined();

    expect(bridge.start).toHaveBeenCalledTimes(3);
    expect(events).toHaveBeenCalledWith(
      expect.objectContaining({ event: "done", status: "completed" }),
    );
  } finally {
    vi.useRealTimers();
  }
});

it("stops after three total preparation attempts", async () => {
  vi.useFakeTimers();
  try {
    const preparationError = Object.assign(new Error("preparing"), {
      stage: "runtime_preparing",
      retryable: true,
    });
    vi.mocked(bridge.start).mockRejectedValue(preparationError);

    const pending = runLocalTurn(params, vi.fn(), new AbortController().signal);
    const rejected = expect(pending).rejects.toThrow("preparing");
    await Promise.resolve();
    await vi.advanceTimersByTimeAsync(500);
    await vi.advanceTimersByTimeAsync(1_500);
    await rejected;

    expect(bridge.start).toHaveBeenCalledTimes(3);
  } finally {
    vi.useRealTimers();
  }
});

it("does not retry when cancellation arrives during preparation backoff", async () => {
  vi.useFakeTimers();
  try {
    const controller = new AbortController();
    const preparationError = Object.assign(new Error("preparing"), {
      stage: "runtime_preparing",
      retryable: true,
    });
    vi.mocked(bridge.start).mockRejectedValueOnce(preparationError);

    const pending = runLocalTurn(params, vi.fn(), controller.signal);
    await Promise.resolve();
    controller.abort();
    await expect(pending).resolves.toBeUndefined();

    expect(bridge.start).toHaveBeenCalledOnce();
    expect(bridge.cancel).toHaveBeenCalledWith({ thread_id: "thread" });
  } finally {
    vi.useRealTimers();
  }
});

it("does not replay or fall back when the worker exits or start fails", async () => {
  const pending = runLocalTurn(params, vi.fn(), new AbortController().signal);
  listener?.({ event: "runtime_exit", error: "结果未知" });
  await expect(pending).rejects.toThrow("结果未知");
  expect(bridge.start).toHaveBeenCalledOnce();
  vi.mocked(bridge.start).mockClear();
  vi.mocked(bridge.start).mockRejectedValueOnce(new Error("旧会话只读"));
  await expect(
    runLocalTurn(params, vi.fn(), new AbortController().signal),
  ).rejects.toThrow("旧会话只读");
  expect(bridge.start).toHaveBeenCalledOnce();
});
it("cancel requests remain pending until the native task terminates", async () => {
  const controller = new AbortController();
  const done = vi.fn();
  const pending = runLocalTurn(params, vi.fn(), controller.signal).then(done);
  controller.abort();
  expect(bridge.cancel).toHaveBeenCalledWith({ thread_id: "thread" });
  await Promise.resolve();
  expect(done).not.toHaveBeenCalled();
  listener?.({ event: "done", thread_id: "thread", status: "cancelled" });
  await pending;
  expect(done).toHaveBeenCalledOnce();
});

it("reconciles an exited worker without replaying an unresolved task", async () => {
  vi.mocked(bridge.status).mockResolvedValueOnce({
    active_tasks: [{ ...params, status: "running" }],
  });
  const pending = runLocalTurn(params, vi.fn(), new AbortController().signal);
  await Promise.resolve();
  listener?.({
    event: "runtime_exit",
    stage: "runtime_exit",
    error_code: "runtime_process_disconnected",
    request_id: "rt_fixture",
  });
  await expect(pending).rejects.toMatchObject({
    stage: "runtime_exit",
    request_id: "rt_fixture",
    action: "check_task_status",
  });
  expect(bridge.start).toHaveBeenCalledOnce();
  expect(bridge.status).toHaveBeenCalledOnce();
});

it.each([true, false])(
  "checks an interrupted worker's receipt when its start acknowledgement arrived first: %s",
  async (acknowledged) => {
    const events = vi.fn();
    vi.mocked(bridge.status).mockResolvedValueOnce({
      active_tasks: [{ ...params, status: "completed" }],
    });
    const pending = runLocalTurn(params, events, new AbortController().signal);
    if (acknowledged) await Promise.resolve();
    listener?.({
      event: "runtime_exit",
      error_code: "device_lease_interrupted",
    });
    await pending;
    expect(bridge.start).toHaveBeenCalledOnce();
    expect(bridge.status).toHaveBeenCalledOnce();
    expect(events).toHaveBeenCalledWith(
      expect.objectContaining({ event: "done", status: "completed" }),
    );
  },
);

it("leaves an interrupted command unresolved when only a different task completed", async () => {
  vi.mocked(bridge.status).mockResolvedValueOnce({
    active_tasks: [
      { ...params, task_id: "earlier", status: "completed" },
      { ...params, thread_id: "other", status: "completed" },
    ],
  });
  const pending = runLocalTurn(params, vi.fn(), new AbortController().signal);
  listener?.({
    event: "runtime_exit",
    error_code: "device_lease_interrupted",
    error: "check the original result",
  });
  await expect(pending).rejects.toThrow("check the original result");
  expect(bridge.start).toHaveBeenCalledOnce();
});

it("recovers a failed task's diagnosis if its done event was lost", async () => {
  const events = vi.fn();
  vi.mocked(bridge.status).mockResolvedValueOnce({
    active_tasks: [
      {
        ...params,
        status: "failed",
        request_id: "upstream-1",
        error_code: "company_model_timeout",
        error_stage: "model.provider.idle",
        error_retryable: false,
      },
    ],
  });
  const pending = runLocalTurn(params, events, new AbortController().signal);
  listener?.({
    event: "runtime_exit",
    stage: "runtime_exit",
    error_code: "runtime_process_disconnected",
    request_id: "worker-exit",
  });
  await expect(pending).rejects.toMatchObject({
    request_id: "upstream-1",
    errorCode: "company_model_timeout",
    stage: "model.provider.idle",
    retryable: false,
  });
  expect(events).toHaveBeenCalledOnce();
  expect(bridge.start).toHaveBeenCalledOnce();
});

it.each(["running", "completed", "unknown"])(
  "checks the original %s task after losing its start acknowledgement",
  async (status) => {
    const failure = Object.assign(new Error("missing receipt"), {
      errorCode: "task_result_unknown",
    });
    vi.mocked(bridge.start).mockRejectedValueOnce(failure);
    vi.mocked(bridge.status).mockResolvedValueOnce({
      active_tasks: [
        { task_id: params.task_id, thread_id: params.thread_id, status },
      ],
    });
    const started = vi.fn();
    const pending = runLocalTurn(
      params,
      vi.fn(),
      new AbortController().signal,
      started,
    );
    if (status === "unknown") await expect(pending).rejects.toBe(failure);
    else {
      if (status === "running") {
        await vi.waitFor(() => expect(started).toHaveBeenCalledOnce());
        listener?.({
          event: "done",
          thread_id: params.thread_id,
          task_id: params.task_id,
          status: "completed",
        });
      }
      await pending;
    }
    expect(bridge.start).toHaveBeenCalledOnce();
  },
);
it("fails with a specific installation error when the bridge is missing", async () => {
  delete window.__mossworkRuntime;
  await expect(
    runLocalTurn(params, vi.fn(), new AbortController().signal),
  ).rejects.toThrow("完整企业客户端");
});

it("creates task identities on intranet HTTP without crypto.randomUUID", () => {
  expect(createRuntimeTaskId()).toMatch(
    /^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/,
  );
  expect(createRuntimeTaskId()).not.toBe(createRuntimeTaskId());
});

it("matches global runtime progress events without a thread id", () => {
  expect(
    matchesRuntimeTask(
      { event: "runtime_progress", phase: "tools" },
      "thread",
      "task",
    ),
  ).toBe(true);
});

it("keeps completed local work successful while its company receipt is pending", async () => {
  const onEvent = vi.fn();
  const pending = runLocalTurn(params, onEvent, new AbortController().signal);
  listener?.({
    event: "done",
    thread_id: "thread",
    task_id: "task",
    status: "completed",
    sync_state: "pending",
  });
  await expect(pending).resolves.toBeUndefined();
  expect(bridge.start).toHaveBeenCalledOnce();
  expect(onEvent).toHaveBeenCalledWith(
    expect.objectContaining({ sync_state: "pending" }),
  );
});

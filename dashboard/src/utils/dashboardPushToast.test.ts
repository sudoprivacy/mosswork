import { describe, expect, it } from "vitest";
import {
  parseCredentialReminderFrame,
  parseDashboardPushFrame,
  truncatePushText,
} from "./dashboardPushToast";

describe("parseDashboardPushFrame", () => {
  it("accepts a dashboard_push frame", () => {
    expect(
      parseDashboardPushFrame({
        type: "dashboard_push",
        agent_id: "a1",
        thread_id: "thr_1",
        text: "记得喝水",
        agent_name: "助手",
      }),
    ).toEqual({
      type: "dashboard_push",
      agent_id: "a1",
      thread_id: "thr_1",
      text: "记得喝水",
      agent_name: "助手",
    });
  });

  it("rejects other frame types and incomplete payloads", () => {
    expect(
      parseDashboardPushFrame({ type: "token", content: "hi" }),
    ).toBeNull();
    expect(
      parseDashboardPushFrame({
        type: "dashboard_push",
        agent_id: "a1",
        text: "x",
      }),
    ).toBeNull();
    expect(parseDashboardPushFrame(null)).toBeNull();
  });
});

describe("truncatePushText", () => {
  it("keeps short text intact", () => {
    expect(truncatePushText("记得喝水")).toBe("记得喝水");
  });

  it("truncates long text with an ellipsis", () => {
    const long = "a".repeat(300);
    const out = truncatePushText(long, 80);
    expect(out.length).toBe(81);
    expect(out.endsWith("…")).toBe(true);
  });
});

it("accepts a credential reminder only with a public ID and display name", () => {
  const data = { credential_id: "cred_1", display_name: "Orders" };
  const frame = { ...data, type: "credential_rotation_reminder" };
  expect(parseCredentialReminderFrame(frame)).toEqual(data);
  expect(parseCredentialReminderFrame({ ...frame, credential_id: 1 })).toBeNull();
  expect(parseCredentialReminderFrame({ ...frame, display_name: null })).toBeNull();
  expect(parseCredentialReminderFrame(data)).toBeNull();
});

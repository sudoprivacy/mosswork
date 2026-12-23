import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import ReviewNoticeModal, {
  isReviewNoticeRead,
  markReviewNoticeRead,
} from "./ReviewNoticeModal";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({
    t: (key: string, fallback?: string) => fallback ?? key,
    i18n: { language: "zh" },
  }),
}));

const notice = {
  enabled: true,
  notice: {
    zh: "这是企业 Agent 对话。经企业授权的管理员可在规定范围内查阅提问和回复，查阅会留痕。",
  },
  effective_at: "2027-01-01T00:00:00+08:00",
  earliest_from: "2026-12-01T00:00:00+08:00",
  contact: "合规部 张三",
};

describe("ReviewNoticeModal", () => {
  afterEach(() => {
    localStorage.clear();
  });

  it("renders the notice text with effective date, scope and contact", async () => {
    render(<ReviewNoticeModal open notice={notice} onClose={() => {}} />);
    expect(await screen.findByText(notice.notice.zh!)).toBeInTheDocument();
    expect(await screen.findByText(/合规部 张三/)).toBeInTheDocument();
    expect(
      (await screen.findAllByText(/2027\/1\/1|2027-01-01/)).length,
    ).toBeGreaterThan(0);
  });

  it("falls back to the default notice text when the policy text is missing", () => {
    render(
      <ReviewNoticeModal open notice={{ enabled: true }} onClose={() => {}} />,
    );
    expect(
      screen.getByText(
        "这是企业 Agent 对话。经企业授权的管理员可在规定范围内查阅提问和回复，查阅会留痕。",
      ),
    ).toBeInTheDocument();
  });

  it("acknowledges via the ack button and records the read per user and policy version", () => {
    const onClose = vi.fn();
    render(<ReviewNoticeModal open notice={notice} onClose={onClose} />);
    fireEvent.click(screen.getByRole("button", { name: "我知道了" }));
    expect(onClose).toHaveBeenCalledOnce();
    expect(isReviewNoticeRead(undefined)).toBe(false);
    markReviewNoticeRead(42, 1);
    expect(isReviewNoticeRead(42, 1)).toBe(true);
    expect(isReviewNoticeRead(42, 2)).toBe(false);
    expect(isReviewNoticeRead(7, 1)).toBe(false);
  });

  it("renders nothing visible when closed", () => {
    render(
      <ReviewNoticeModal open={false} notice={notice} onClose={() => {}} />,
    );
    expect(screen.queryByText(notice.notice.zh!)).toBeNull();
  });
});

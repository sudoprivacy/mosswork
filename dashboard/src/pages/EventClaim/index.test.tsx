import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { createInstance } from "i18next";
import zh from "../../locales/zh.json";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";
import { request, setAuthToken } from "../../api/request";
import EventClaimPage from "./index";

vi.mock("../../api/request", () => ({
  request: vi.fn(),
  setAuthToken: vi.fn(),
}));
vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: translate }) }));
const translate = vi.fn(
  (key: string, _values?: Record<string, unknown>) => key,
);

function showCampaign(status: string, voucherStatus: string, recover = false) {
  vi.mocked(request).mockResolvedValueOnce({
    campaign: {
      name: "Spring",
      amount_cny: "1000.00",
      valid_days: 365,
      status,
    },
    voucher: {
      status: voucherStatus,
      can_claim: status === "active" && voucherStatus === "unclaimed",
      can_recover: recover,
    },
    captcha: { provider: "mock", mock: true },
  });
  return render(
    <MemoryRouter initialEntries={["/e/unique-token"]}>
      <Routes>
        <Route path="/e/:qrToken" element={<EventClaimPage />} />
      </Routes>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  vi.resetAllMocks();
  sessionStorage.clear();
});

it.each([
  ["draft", "unclaimed", "scheduled"],
  ["scheduled", "unclaimed", "scheduled"],
  ["ended", "expired", "ended"],
  ["paused", "claimed", "paused"],
  ["active", "revoked", "revoked"],
])("shows %s / %s as unavailable", async (campaign, voucher, state) => {
  showCampaign(campaign, voucher);
  expect(
    await screen.findByText(`eventClaim.${state}Title`),
  ).toBeInTheDocument();
  expect(
    screen.queryByRole("button", { name: "eventClaim.sendCode" }),
  ).not.toBeInTheDocument();
});

it.each([
  ["spring", "1000.00", "1000"],
  ["winter-campaign", "86.25", "86.25"],
])(
  "shows the application logo and configured credit for campaign %s",
  async (slug, amountCny, amount) => {
    const i18n = createInstance();
    await i18n.init({ lng: "zh", resources: { zh: { translation: zh } } });
    translate.mockImplementation((key, values) => i18n.t(key, values));
    vi.mocked(request).mockResolvedValueOnce({
      campaign: {
        slug,
        name: "Campaign name",
        amount_cny: amountCny,
        valid_days: 17,
        status: "active",
      },
      voucher: { status: "unclaimed", can_claim: true, can_recover: false },
      captcha: { provider: "mock", mock: true },
    });
    render(
      <MemoryRouter initialEntries={["/e/card"]}>
        <Routes>
          <Route path="/e/:qrToken" element={<EventClaimPage />} />
        </Routes>
      </MemoryRouter>,
    );
    expect(
      await screen.findByRole("heading", {
        name: "国内外前沿模型 · 高质量持续调用",
      }),
    ).toBeVisible();
    const logo = screen.getByRole("img", { name: zh.app.productName });
    expect(logo).toBeVisible();
    expect(logo).toHaveAttribute("src", "/logo_vertical_dark.svg");
    expect(await screen.findByText(amount)).toBeVisible();
    expect(screen.getByText("元人民币 · TOKEN 权益")).toBeVisible();
    expect(screen.getByText("注册即可领取 · 有效期 17 天")).toBeVisible();
    expect(
      screen.getByRole("button", { name: `立即领取${amount}元Token` }),
    ).toBeVisible();
    expect(screen.getByText("权益到账", { selector: "li" })).toBeVisible();
    expect(
      screen.getByText(
        "手机号仅用于身份核验与权益到账通知，不会用于其他用途。",
      ),
    ).toBeVisible();
    expect(screen.getByText("领取即表示同意服务条款").closest("a")).toBeNull();
  },
);

it.each(["claim", "recover"] as const)(
  "shows field errors before %s and sends only valid input",
  async (mode) => {
    const recover = mode === "recover";
    showCampaign("active", recover ? "claimed" : "unclaimed", recover);
    const phone = await screen.findByLabelText("eventClaim.phone");
    const code = screen.getByLabelText("eventClaim.smsCode");
    const submit = screen.getByRole("button", {
      name: `eventClaim.shubao.${mode}`,
    });
    fireEvent.click(
      screen.getByRole("button", { name: "eventClaim.sendCode" }),
    );
    expect(phone).toHaveAccessibleDescription("eventClaim.phoneRequired");
    expect(code).not.toHaveAccessibleDescription("eventClaim.codeRequired");
    fireEvent.click(submit);
    expect(phone).toHaveFocus();
    expect(code).toHaveAccessibleDescription("eventClaim.codeRequired");
    fireEvent.change(phone, { target: { value: "123" } });
    fireEvent.change(code, { target: { value: "12abc3" } });
    expect(phone).toHaveAccessibleDescription("eventClaim.phoneFormat");
    expect(code).toHaveAccessibleDescription("eventClaim.codeFormat");
    fireEvent.change(phone, { target: { value: "+86 138-0013-8000" } });
    fireEvent.click(submit);
    expect(code).toHaveFocus();
    expect(request).toHaveBeenCalledTimes(1);

    fireEvent.change(code, { target: { value: "012345" } });
    vi.mocked(request).mockRejectedValueOnce(
      new Error(
        'Request failed: 422 - {"detail":[{"type":"string_too_short"}]}',
      ),
    );
    fireEvent.click(submit);
    expect(await screen.findByText("eventClaim.claimFailed")).toBeVisible();
    expect(request).toHaveBeenCalledWith("/public/events/claim", {
      method: "POST",
      body: JSON.stringify({
        qr_token: "unique-token",
        phone: "13800138000",
        code: "012345",
      }),
    });
    expect(screen.queryByText(/string_too_short/)).not.toBeInTheDocument();
  },
);

it.each([false, true])(
  "lets the owner recover after the campaign closes with installers available = %s",
  async (available) => {
    showCampaign("ended", "redeemed", true);
    const phone = await screen.findByPlaceholderText("eventClaim.phone");
    expect(
      screen.queryByText("eventClaim.mockCaptcha"),
    ).not.toBeInTheDocument();
    fireEvent.change(phone, { target: { value: "13800138000" } });
    vi.mocked(request).mockResolvedValueOnce({ next_send_in: 60 });
    fireEvent.click(
      screen.getByRole("button", { name: "eventClaim.sendCode" }),
    );
    await waitFor(() =>
      expect(request).toHaveBeenCalledWith("/auth/phone/send-code", {
        method: "POST",
        body: JSON.stringify({
          phone: "13800138000",
          purpose: "event_claim",
          qr_token: "unique-token",
          captcha_token: "mock-ok",
        }),
      }),
    );
    fireEvent.change(screen.getByPlaceholderText("eventClaim.smsCode"), {
      target: { value: "123456" },
    });
    vi.mocked(request).mockResolvedValueOnce({
      voucher_code: "SPRING-1",
      status: "redeemed",
      auto_redeemed: false,
      web_login_url: "/login?handoff_token=one",
      client_downloads: {
        version: "1.0",
        windows_url: available
          ? "/api/auth/client-downloads/windows?version=1.0"
          : null,
        macos_url: available
          ? "/api/auth/client-downloads/macos?version=1.0"
          : null,
      },
    });
    fireEvent.click(
      screen.getByRole("button", { name: "eventClaim.shubao.recover" }),
    );
    expect(
      await screen.findByText("eventClaim.shubao.credited"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("eventClaim.shubao.pending"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "eventClaim.shubao.openWeb" }),
    ).toHaveAttribute("href", "/login?handoff_token=one");
    if (available) {
      expect(
        screen.getByRole("button", { name: "eventClaim.downloadWindows" }),
      ).toBeEnabled();
      const fetch = vi
        .spyOn(globalThis, "fetch")
        .mockResolvedValue(new Response(null, { status: 503 }));
      try {
        fireEvent.click(
          screen.getByRole("button", { name: "eventClaim.downloadMac" }),
        );
        expect(await screen.findByRole("dialog")).toBeInTheDocument();
        expect(fetch).toHaveBeenCalledWith(
          "/api/auth/client-downloads/challenge",
          expect.objectContaining({
            body: JSON.stringify({ platform: "macos", version: "1.0" }),
          }),
        );
        expect(await screen.findByRole("alert")).toBeInTheDocument();
      } finally {
        fetch.mockRestore();
      }
    } else {
      expect(screen.getByText("eventClaim.downloadsUnavailable")).toBeVisible();
      expect(
        screen.queryByRole("button", { name: "eventClaim.downloadWindows" }),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "eventClaim.downloadMac" }),
      ).not.toBeInTheDocument();
    }
  },
);

it.each(["claimed", "redeemed"])(
  "restores a claim and exchanges one SMS verification for chat (%s)",
  async (status) => {
    sessionStorage.setItem(
      "promo-claim:unique-token",
      JSON.stringify({
        until: Date.now() + 60000,
        result: {
          voucher_code: "EVENT-A",
          status,
          auto_redeemed: status === "redeemed",
          web_login_url: "/login?handoff_token=ht_test",
          client_downloads: { macos_url: null, windows_url: null },
        },
      }),
    );
    vi.mocked(request).mockImplementation(async (path) =>
      path === "/auth/phone/handoff"
        ? {
            access_token: "session",
            voucher_code: "EVENT-A",
            voucher_status: status,
          }
        : {
            campaign: { name: "Campaign" },
            voucher: { status },
            captcha: { provider: "mock", mock: true },
          },
    );
    function Chat() {
      const location = useLocation();
      return <p>chat {location.state?.voucherCode}</p>;
    }
    render(
      <MemoryRouter initialEntries={["/e/unique-token"]}>
        <Routes>
          <Route path="/e/:qrToken" element={<EventClaimPage />} />
          <Route path="/chat" element={<Chat />} />
        </Routes>
      </MemoryRouter>,
    );
    fireEvent.click(
      await screen.findByRole("link", {
        name:
          status === "claimed"
            ? "eventClaim.shubao.redeemWeb"
            : "eventClaim.shubao.openWeb",
      }),
    );
    expect(
      await screen.findByText(status === "claimed" ? "chat EVENT-A" : "chat"),
    ).toBeVisible();
    expect(setAuthToken).toHaveBeenCalledWith("session", true);
    expect(request).toHaveBeenCalledWith("/auth/phone/handoff", {
      method: "POST",
      body: JSON.stringify({ handoff_token: "ht_test", confirm_switch: false }),
    });
    expect(sessionStorage.getItem("promo-claim:unique-token")).toBeNull();
  },
);

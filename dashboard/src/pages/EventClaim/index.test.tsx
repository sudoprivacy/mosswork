import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";
import { request, setAuthToken } from "../../api/request";
import EventClaimPage from "./index";

vi.mock("../../api/request", () => ({
  request: vi.fn(),
  setAuthToken: vi.fn(),
}));
vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: translate }) }));
const translate = (key: string) => key;

function showCampaign(status: string, voucherStatus: string, recover = false) {
  vi.mocked(request).mockResolvedValueOnce({
    campaign: {
      name: "Spring",
      amount_cny: "1000.00",
      valid_days: 365,
      status,
    },
    voucher: { status: voucherStatus, can_claim: false, can_recover: recover },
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
    fireEvent.click(screen.getByRole("button", { name: "eventClaim.recover" }));
    expect(await screen.findByText("eventClaim.redeemed")).toBeInTheDocument();
    expect(
      screen.queryByText("eventClaim.manualRedeem"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "eventClaim.openWeb" }),
    ).toHaveAttribute("href", "/login?handoff_token=one");
    if (available) {
      expect(
        screen.getByRole("link", { name: "eventClaim.downloadWindows" }),
      ).toHaveAttribute(
        "href",
        "/api/auth/client-downloads/windows?version=1.0",
      );
      expect(
        screen.getByRole("link", { name: "eventClaim.downloadMac" }),
      ).toHaveAttribute("href", "/api/auth/client-downloads/macos?version=1.0");
    } else {
      expect(screen.getByText("eventClaim.downloadsUnavailable")).toBeVisible();
      expect(
        screen.queryByRole("link", { name: "eventClaim.downloadWindows" }),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByRole("link", { name: "eventClaim.downloadMac" }),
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
      await screen.findByRole("link", { name: "eventClaim.openWeb" }),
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

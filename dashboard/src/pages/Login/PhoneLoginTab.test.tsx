import { StrictMode } from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";
import PhoneLoginTab from "./PhoneLoginTab";
import { request, setAuthToken } from "../../api/request";

vi.mock("../../api/request", () => ({
  request: vi.fn(),
  setAuthToken: vi.fn(),
}));
vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: translate }) }));
const translate = (key: string) => key;

function WalletDestination() {
  return <output>{useLocation().state?.voucherCode ?? "home"}</output>;
}

beforeEach(() => vi.clearAllMocks());

it.each([
  ["claimed", "13800138000", "EVENT-1234"],
  ["redeemed", "13800138000", "home"],
  ["claimed", "13800138001", "home"],
])(
  "prefills the phone and routes a %s voucher for account %s",
  async (status, loginPhone, destination) => {
    vi.mocked(request).mockImplementation(async (path) => {
      if (path === "/auth/phone/captcha")
        return { provider: "mock", mock: true };
      if (path.startsWith("/auth/phone/handoff?")) {
        return {
          phone: "13800138000",
          voucher_code: "EVENT-1234",
          voucher_status: status,
          next_send_in: 42,
        };
      }
      if (path === "/auth/phone/login")
        return { access_token: "access", user: {} };
      throw new Error("unexpected request");
    });
    render(
      <StrictMode>
        <MemoryRouter initialEntries={["/login?handoff_token=one-time"]}>
          <Routes>
            <Route path="/login" element={<PhoneLoginTab />} />
            <Route path="/chat" element={<WalletDestination />} />
          </Routes>
        </MemoryRouter>
      </StrictMode>,
    );
    const phone = await screen.findByDisplayValue("13800138000");
    expect(
      screen.getByRole("button", { name: "eventClaim.resend" }),
    ).toBeDisabled();
    fireEvent.change(phone, { target: { value: loginPhone } });
    fireEvent.change(screen.getByPlaceholderText("login.phone.code"), {
      target: { value: "123456" },
    });
    fireEvent.click(screen.getByRole("button", { name: "login.submit" }));
    await waitFor(() =>
      expect(screen.getByRole("status")).toHaveTextContent(destination),
    );
    expect(setAuthToken).toHaveBeenCalledWith("access", true);
    expect(
      vi
        .mocked(request)
        .mock.calls.filter(([path]) => path.startsWith("/auth/phone/handoff")),
    ).toHaveLength(1);
    expect(vi.mocked(request).mock.calls.map(([path]) => path)).not.toContain(
      "/credits/redeem",
    );
  },
);

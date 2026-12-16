import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { request } from "../../../api/request";
import AdminPromosPage from ".";
import AdminBillingPage from "../Billing";

vi.mock("react-i18next", () => {
  const t = (key: string) => (key === "promos.kpiUnitPercent" ? "%" : key);
  return { useTranslation: () => ({ t }) };
});
vi.mock("../../../api/request", () => ({
  request: vi.fn(),
  requestBlob: vi.fn(),
}));
vi.mock("../../../hooks/useCurrentUser", () => ({
  useCurrentUser: () => ({ role: "admin" }),
}));
vi.mock("../../../hooks/useServerTimezone", () => ({
  useServerTimezone: () => "UTC",
}));
vi.mock("../../../layouts/PageShell", () => ({
  default: { Tabbed: ({ children }: { children: ReactNode }) => children },
}));

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

it("loads the saved SMS limits and submits a two-parameter template with an updated validity", async () => {
  const verification = {
    template_parameters: "code",
    validity_minutes: 5,
    cooldown_seconds: 12,
    phone_hourly_limit: 2,
    ip_hourly_limit: 15,
    max_attempts: 3,
  };
  const sms = {
    provider: "tencent",
    sdk_app_id: "app",
    sign_name: "sign",
    template_id: "template",
    region: "ap-beijing",
    secret_key_set: true,
    secret_id_set: true,
    verification,
  };
  vi.mocked(request).mockImplementation(async (path, init) => {
    if (path !== "/admin/sms-config") return { items: [], catalog: [] };
    return init?.method === "PUT"
      ? { ...sms, ...JSON.parse(String(init.body)) }
      : sms;
  });
  render(
    <MemoryRouter initialEntries={["/admin/promos?tab=sms"]}>
      <AdminPromosPage />
    </MemoryRouter>,
  );
  const validity = await screen.findByRole("spinbutton", {
    name: "promos.smsValidityMinutes",
  });
  expect(screen.getByText("promos.smsProviderHint")).toBeVisible();
  expect(screen.getByText("promos.smsHint")).toBeVisible();
  expect(validity).toHaveValue("5");
  expect(
    screen.getByRole("spinbutton", { name: "promos.smsCooldownSeconds" }),
  ).toHaveValue("12");
  fireEvent.change(validity, { target: { value: "7" } });
  fireEvent.mouseDown(
    screen.getByRole("combobox", { name: "promos.smsTemplateParameters" }),
  );
  fireEvent.click(await screen.findByText("promos.smsCodeAndMinutes"));
  fireEvent.click(screen.getByRole("button", { name: "promos.smsSave" }));
  await waitFor(() => {
    const saved = vi
      .mocked(request)
      .mock.calls.find(
        ([path, init]) =>
          path === "/admin/sms-config" && init?.method === "PUT",
      );
    expect(saved).toBeDefined();
    expect(JSON.parse(String(saved?.[1]?.body))).toMatchObject({
      verification: {
        ...verification,
        template_parameters: "code_and_minutes",
        validity_minutes: 7,
      },
      secret_id: null,
      secret_key: null,
    });
  });
});

it("updates cumulative voucher rates every 30 seconds while visible and resumes on return", async () => {
  const getComputedStyle = window.getComputedStyle.bind(window);
  vi.spyOn(window, "getComputedStyle").mockImplementation((element) =>
    getComputedStyle(element),
  );
  vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
  const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(false);
  let reads = 0;
  vi.mocked(request).mockImplementation(async (path) => {
    if (path === "/admin/promos/reconciliation") {
      reads++;
      return {
        as_of: 1000,
        ledger: [
          {
            id: 1,
            user_id: 39516,
            user_name: "李华",
            user_phone: "13800000001",
            kind: "redeem",
            delta_cny: "1",
            created_at: 1000,
          },
        ],
        settlement_issues: [],
        issued_count: 4,
        claimed_count: reads === 1 ? 0 : 1,
        redeemed_count: 0,
        claim_rate: reads === 1 ? 0 : 0.25,
        redemption_rate: reads === 1 ? null : 0,
      };
    }
    return { items: [], catalog: [] };
  });
  const { unmount } = render(
    <MemoryRouter initialEntries={["/admin/promos?tab=reconcile"]}>
      <Routes>
        <Route path="/admin/promos" element={<AdminPromosPage />} />
        <Route path="/admin/billing" element={<AdminBillingPage />} />
      </Routes>
    </MemoryRouter>,
  );
  const rate = (label: string) =>
    screen.getByText(label).nextElementSibling?.textContent;
  await act(async () => {});
  expect(screen.getByText("李华 · 13800000001")).toBeInTheDocument();
  expect(screen.queryByText("39516")).toBeNull();
  expect(rate("promos.kpiRedemptionRate")).toBe("—");
  await act(async () => {
    await vi.advanceTimersByTimeAsync(30_000);
  });
  expect(reads).toBe(2);
  expect(rate("promos.kpiClaimRate")).toBe("25.0%");
  hidden.mockReturnValue(true);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(60_000);
  });
  expect(reads).toBe(2);
  hidden.mockReturnValue(false);
  await act(async () => {
    document.dispatchEvent(new Event("visibilitychange"));
  });
  expect(reads).toBe(3);
  unmount();
  await vi.advanceTimersByTimeAsync(30_000);
  expect(reads).toBe(3);
});

it("renders the claimant name and phone in the voucher list", async () => {
  vi.mocked(request).mockImplementation(async (path) => {
    if (path === "/admin/promos/campaigns") {
      return {
        items: [{ id: 5, name: "春季活动", slug: "spring", status: "active" }],
      };
    }
    if (path.startsWith("/admin/promos/campaigns/5/vouchers?")) {
      return {
        total: 1,
        items: [
          {
            id: 1,
            batch_no: "A",
            voucher_code: "V001",
            status: "claimed",
            claimed_by_user_id: 39516,
            user_name: "李华",
            user_phone: "13800000001",
          },
        ],
      };
    }
    if (path === "/admin/promos/grant-roles") return [];
    return { items: [], catalog: [] };
  });
  render(
    <MemoryRouter initialEntries={["/admin/promos"]}>
      <AdminPromosPage />
    </MemoryRouter>,
  );
  expect(await screen.findByText("李华 · 13800000001")).toBeInTheDocument();
  expect(screen.queryByText("39516")).toBeNull();
});

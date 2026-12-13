import { act, cleanup, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { request } from "../../../api/request";
import AdminPromosPage from ".";

vi.mock("react-i18next", () => {
  const t = (key: string) => (key === "promos.kpiUnitPercent" ? "%" : key);
  return { useTranslation: () => ({ t }) };
});
vi.mock("../../../api/request", () => ({
  request: vi.fn(),
  requestBlob: vi.fn(),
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
        ledger: [],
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
      <AdminPromosPage />
    </MemoryRouter>,
  );
  const rate = (label: string) =>
    screen.getByText(label).nextElementSibling?.textContent;
  await act(async () => {});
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

import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { request } from "../../../api/request";
import { saveDownloadWithStatus } from "../../../api/nativeFileSave";
import { CurrentUserProvider } from "../../../hooks/useCurrentUser";

vi.mock("../../../api/nativeFileSave", () => ({
  saveDownloadWithStatus: vi.fn().mockResolvedValue("started"),
}));

vi.mock("../../../api/request", () => ({
  request: vi.fn((url: string) => {
    if (url === "/admin/card-batches/partners") {
      return Promise.resolve({
        items: [
          { id: 42, name: "ssss", discount_ppm: 1_000_000 },
          { id: 7, name: "Agency", discount_ppm: 900_000 },
        ],
      });
    }
    if (url === "/admin/card-batches") return Promise.resolve({ id: 9 });
    if (url === "/admin/card-batches/9/export") {
      return Promise.resolve({
        package_b64: "YWJj",
        password: "Example_Zip-Password1234",
      });
    }
    if (String(url).includes("/admin/finance/reconciliation")) {
      return Promise.resolve({
        conservation_ok: true,
        buckets: {},
        card_revenue: {
          recognized_sale_micro_cny: 1_500_000,
          deferred_sale_micro_cny: 800_000,
          unredeemed_face_micro_cny: 1_000_000,
          discount_micro_cny: 200_000,
          reversal_sale_micro_cny: 0,
          unredeemed_count: 2,
          redeemed_count: 1,
        },
      });
    }
    return Promise.resolve({ items: [] });
  }),
  getAuthToken: () => "token",
}));

vi.mock("../../../hooks/useServerTimezone", () => ({
  useServerTimezone: () => "Asia/Shanghai",
}));

import AdminBillingPage from "./index";
import WalletPage from "../../Wallet";

async function openCardBatch() {
  const user = userEvent.setup();
  render(
    <MemoryRouter>
      <AdminBillingPage />
    </MemoryRouter>,
  );
  await user.click(
    screen.getByRole("tab", { name: "billingAdmin.tabs.cards" }),
  );
  await user.click(screen.getByRole("button", { name: /制\s*卡/ }));
  for (const [label, value] of Object.entries({
    面值: "300",
    售价: "300",
    数量: "2",
    品牌码: "3211",
  })) {
    fireEvent.change(await screen.findByLabelText(label), {
      target: { value },
    });
  }
  const confirm = screen.getByRole("button", { name: "common.confirm" });
  return { user, confirm };
}

async function openPartnerBatch() {
  const { user, confirm } = await openCardBatch();
  await user.click(screen.getByLabelText("opsUI.saleChannel"));
  await user.click(await screen.findByText("opsUI.partner"));
  const partner = await screen.findByRole("combobox", {
    name: "opsUI.partner",
  });
  return { user, partner, confirm };
}

async function submittedBatch() {
  await waitFor(() => expect(saveDownloadWithStatus).toHaveBeenCalledOnce());
  const call = vi
    .mocked(request)
    .mock.calls.find(([path]) => path === "/admin/card-batches");
  return JSON.parse(String(call?.[1]?.body));
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe("billing pages", () => {
  it("renders the wallet inside the page shell", () => {
    render(<WalletPage />);
    expect(screen.getByText("pageShell.wallet.title")).toBeInTheDocument();
    expect(screen.getByText("pageShell.wallet.subtitle")).toBeInTheDocument();
  });

  it("distinguishes pending review from payouts and keeps approval independent", async () => {
    const user = userEvent.setup();
    const rows = [
      { status: "requested", payout_method: "original", requested_by: 1 },
      { status: "approved", payout_method: "original", requested_by: 1 },
      { status: "processing", payout_method: "original", requested_by: 1 },
      { status: "requested", payout_method: "offline", requested_by: 2 },
      {
        status: "requested",
        payout_method: "original",
        requested_by: 2,
        exceeds_principal: true,
      },
      {
        status: "processing",
        payout_method: "original",
        requested_by: 1,
        review_reason: "5019",
        review_responses: {
          submit: {
            code: "5019",
            description: "余额不足",
            merchant_match: false,
          },
          query: {
            code: "1013",
            description: "未查询到原交易！",
            merchant_match: true,
          },
        },
      },
    ].map((row, i) => ({
      ...row,
      id: i + 1,
      order_no: "RC" + i,
      refund_no: "RF" + i,
      amount_cny: "0.01",
    }));
    vi.mocked(request)
      .mockResolvedValueOnce({
        items: rows.map((r) => ({
          id: r.id,
          order_no: r.order_no,
          channel: "online",
          status: r.exceeds_principal ? "refunded" : "refunding",
          refund: r.exceeds_principal
            ? {
                status: "paid",
                payout_method: "original",
                refund_no: "RF-paid",
              }
            : r,
        })),
      })
      .mockResolvedValueOnce({ items: rows });
    render(
      <CurrentUserProvider
        user={{
          id: 1,
          role: "admin",
          username: "admin",
          display_name: null,
          locale: "zh",
        }}
        setUser={vi.fn()}
      >
        <MemoryRouter>
          <AdminBillingPage />
        </MemoryRouter>
      </CurrentUserProvider>,
    );
    await user.click(
      screen.getByRole("tab", { name: "billingAdmin.tabs.orders" }),
    );
    const own = within((await screen.findByText("RF0")).closest("tr")!);
    expect(own.getByText("RC0")).toBeInTheDocument();
    expect(own.getByText("billingOps.otherReviewer")).toBeInTheDocument();
    expect(
      own.queryByRole("button", { name: /批\s*准/ }),
    ).not.toBeInTheDocument();
    expect(
      screen.getAllByText("billingOps.refundStatus.requested"),
    ).toHaveLength(4);
    expect(screen.getAllByText("billingOps.awaitingOriginal")).toHaveLength(2);
    expect(
      screen.getAllByText("billingOps.refundStatus.processing"),
    ).toHaveLength(2);
    const other = within(screen.getByText("RF3").closest("tr")!);
    expect(other.getByRole("button", { name: /批\s*准/ })).toBeEnabled();
    expect(screen.getByText("refunded")).toBeInTheDocument();
    const stale = within(screen.getByText("RF4").closest("tr")!);
    const review = within(screen.getByText("RF5").closest("tr")!);
    expect(
      review.getByText("billingOps.refundReview.5019"),
    ).toBeInTheDocument();
    expect(
      review.getByRole("button", { name: "billingOps.checkRefund" }),
    ).toBeEnabled();
    expect(review.queryByText("opsUI.original")).not.toBeInTheDocument();
    await user.hover(review.getByText("billingOps.refundReview.5019"));
    expect(await screen.findByText(/5019 · 余额不足/)).toBeInTheDocument();
    expect(screen.getByText(/1013 · 未查询到原交易/)).toBeInTheDocument();
    expect(screen.getByText("billingOps.fuiouUnverified")).toBeInTheDocument();
    await user.unhover(review.getByText("billingOps.refundReview.5019"));
    await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
    expect(stale.getByText("billingOps.exceedsPrincipal")).toBeInTheDocument();
    expect(
      stale.queryByRole("button", { name: /批\s*准/ }),
    ).not.toBeInTheDocument();
    await user.hover(own.getByText("billingOps.refundStatus.requested"));
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("billingOps.payout.original");
    expect(tooltip).toHaveTextContent("billingOps.notSent");
    await user.click(other.getByText("billingOps.refundStatus.requested"));
    expect(
      await screen.findByText(/billingOps.payout.offline/),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "申请退款" }));
    expect(
      await screen.findByText("billingOps.fuiouTiming"),
    ).toBeInTheDocument();
    expect(
      await screen.findByText("billingOps.refundApprovalHint"),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /取\s*消/ }));
    await user.click(review.getByText("billingOps.checkRefund"));
    const confirm = (
      await screen.findByText("billingOps.checkRefundConfirm")
    ).closest(".ant-popconfirm")!;
    await user.click(
      within(confirm as HTMLElement).getByRole("button", {
        name: /OK|确\s*定/i,
      }),
    );
    await waitFor(() =>
      expect(request).toHaveBeenCalledWith(
        "/admin/refunds/6/pay-original?query_only=true",
        expect.objectContaining({ method: "POST" }),
      ),
    );
  });

  it("scrolls billing tabs inside the shell and opens the card modal", async () => {
    const user = userEvent.setup();
    render(
      <MemoryRouter>
        <AdminBillingPage />
      </MemoryRouter>,
    );
    expect(
      screen.getByText("pageShell.adminBilling.title"),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText("面值")).not.toBeInTheDocument();
    await user.click(
      screen.getByRole("tab", { name: "billingAdmin.tabs.cards" }),
    );
    await user.click(screen.getByRole("button", { name: /制\s*卡/ }));
    const face = await screen.findByLabelText("面值");
    expect(face).toHaveValue("");
    expect(face).toHaveAttribute("placeholder", "例如 10.00");
    expect(screen.getByLabelText("品牌码")).toHaveValue("");
    expect(screen.getByLabelText("售价")).toHaveValue("");
  });

  it("records the handover recipient separately from the redeeming user", async () => {
    const user = userEvent.setup();
    const card = {
      card_no: "0011223344556677",
      batch_id: 5,
      status: "inactive",
    };
    vi.mocked(request).mockResolvedValueOnce({ items: [card] });
    render(
      <MemoryRouter>
        <AdminBillingPage />
      </MemoryRouter>,
    );
    await user.click(
      screen.getByRole("tab", { name: "billingAdmin.tabs.cards" }),
    );
    const action = { name: "billingOps.stockOut" };
    await user.click(await screen.findByRole("button", action));
    const modal = within(await screen.findByRole("dialog", action));
    const receiver = modal.getByLabelText("billingOps.stockReceiver");
    expect(receiver).toHaveAttribute(
      "placeholder",
      "billingOps.stockReceiverPlaceholder",
    );
    expect(receiver).toHaveAccessibleDescription(
      "billingOps.stockReceiverHint",
    );
    const submit = modal.getByRole("button", action);
    await user.click(submit);
    expect(
      await modal.findByText("billingOps.stockReceiverRequired"),
    ).toBeVisible();
    await user.type(receiver, "   ");
    await user.click(submit);
    expect(
      await modal.findByText("billingOps.stockReceiverRequired"),
    ).toBeVisible();
    await user.type(receiver, "华东代理商  ");
    await user.click(submit);
    const path = "/admin/card-batches/5/stock-out";
    await waitFor(() =>
      expect(request).toHaveBeenCalledWith(path, expect.anything()),
    );
    const posts = vi.mocked(request).mock.calls.filter(([url]) => url === path);
    expect(posts).toHaveLength(1);
    expect(JSON.parse(String(posts[0][1]?.body))).toEqual({
      card_no_from: card.card_no,
      card_no_to: card.card_no,
      receiver: "华东代理商",
      amount_received_cny: "0",
    });
  });

  it("requires a selection and sends the numeric distributor ID", async () => {
    const { user, partner, confirm } = await openPartnerBatch();
    await user.type(partner, "ssss");
    await user.click(confirm);
    await waitFor(() =>
      expect(partner).toHaveAttribute("aria-invalid", "true"),
    );
    expect(request).not.toHaveBeenCalledWith(
      "/admin/card-batches",
      expect.anything(),
    );

    await user.click(partner);
    await user.click(await screen.findByText("ssss · #42 · 100%"));
    await user.click(confirm);
    expect(await submittedBatch()).toMatchObject({
      sales_channel: "partner",
      partner_id: 42,
      face_value_cny: "300",
      sale_price_cny: "300",
    });
  });

  it("shows the ZIP and password only until closing is confirmed", async () => {
    const { user, confirm } = await openCardBatch();
    await user.click(confirm);
    expect(
      await screen.findByText("billingOps.cardsIssued"),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText("面值")).not.toBeInTheDocument();
    expect(screen.getByText("billingOps.archiveWarning")).toBeInTheDocument();
    expect(screen.getByText("prepaid-cards-9.zip")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent(
      "billingOps.archiveStatus.started",
    );
    expect(saveDownloadWithStatus).toHaveBeenCalledWith(
      expect.any(Blob),
      "prepaid-cards-9.zip",
    );
    vi.stubGlobal("isSecureContext", true);
    try {
      await user.click(screen.getByText("billingOps.copyPassword"));
      expect(await navigator.clipboard.readText()).toBe(
        "Example_Zip-Password1234",
      );
    } finally {
      vi.unstubAllGlobals();
    }
    const warnOnLeave = () =>
      !window.dispatchEvent(new Event("beforeunload", { cancelable: true }));
    expect(warnOnLeave()).toBe(true);
    fireEvent.keyDown(screen.getByRole("dialog"), {
      key: "Escape",
      keyCode: 27,
    });
    await user.click(await screen.findByText("billingOps.backToSave"));
    await waitFor(() =>
      expect(
        screen.queryByText("billingOps.backToSave"),
      ).not.toBeInTheDocument(),
    );
    expect(screen.getByText("Example_Zip-Password1234")).toBeInTheDocument();
    await user.click(screen.getByText("common.close"));
    await user.click(await screen.findByText("billingOps.confirmClose"));
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(
      screen.queryByText("Example_Zip-Password1234"),
    ).not.toBeInTheDocument();
    expect(warnOnLeave()).toBe(false);
  });

  it("keeps the same ZIP after a cancelled or failed save without reissuing", async () => {
    const save = vi
      .mocked(saveDownloadWithStatus)
      .mockResolvedValueOnce("cancelled")
      .mockRejectedValueOnce(new Error("disk unavailable"))
      .mockResolvedValueOnce("saved");
    const { user, confirm } = await openCardBatch();
    await user.click(confirm);
    expect(
      await screen.findByText("billingOps.archiveStatus.cancelled"),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Close" }));
    expect(
      await screen.findByText("billingOps.closeAnyway"),
    ).toBeInTheDocument();
    await user.click(screen.getByText("billingOps.backToSave"));
    await user.click(screen.getByText("billingOps.saveCardArchive"));
    expect(
      await screen.findByText("billingOps.archiveStatus.failed"),
    ).toBeInTheDocument();
    await user.click(screen.getByText("billingOps.saveCardArchive"));
    expect(
      await screen.findByText("billingOps.archiveStatus.saved"),
    ).toBeInTheDocument();
    expect(save).toHaveBeenCalledTimes(3);
    expect(save.mock.calls[2][0]).toBe(save.mock.calls[0][0]);
    expect(
      vi
        .mocked(request)
        .mock.calls.map(([path]) => path)
        .filter((path) => path.startsWith("/admin/card-batches")),
    ).toEqual(["/admin/card-batches", "/admin/card-batches/9/export"]);
  });

  it("does not offer another issuance when only the export failed", async () => {
    const { user, confirm } = await openCardBatch();
    vi.mocked(request)
      .mockResolvedValueOnce({ id: 9 })
      .mockRejectedValueOnce(new Error("export failed"));
    await user.click(confirm);
    expect(
      await screen.findByText("billingOps.archiveExportFailed"),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText("面值")).not.toBeInTheDocument();
    expect(
      screen.queryByText("billingOps.cardsIssued"),
    ).not.toBeInTheDocument();
    expect(saveDownloadWithStatus).not.toHaveBeenCalled();
  });

  it("clears the distributor when switching back to direct sales", async () => {
    const { user, partner, confirm } = await openPartnerBatch();
    await user.click(partner);
    await user.click(await screen.findByText("Agency · #7 · 90%"));
    await user.click(screen.getByLabelText("opsUI.saleChannel"));
    await user.click(await screen.findByText("opsUI.direct"));
    expect(partner).not.toBeInTheDocument();
    await user.click(confirm);
    const body = await submittedBatch();
    expect(body.sales_channel).toBe("direct");
    expect(body).not.toHaveProperty("partner_id");
  });

  it("requires a month selection before preview or lock", async () => {
    const user = userEvent.setup();
    render(
      <MemoryRouter>
        <AdminBillingPage />
      </MemoryRouter>,
    );
    await user.click(screen.getByRole("tab", { name: "billingOps.title" }));
    expect(screen.getByLabelText("billingOps.monthEnd")).toHaveAttribute(
      "readonly",
    );
    expect(
      screen.getByText("billingOps.lock").closest("button"),
    ).toBeDisabled();
  });

  it("shows card revenue in yuan on the reconciliation tab", async () => {
    const user = userEvent.setup();
    render(
      <MemoryRouter>
        <AdminBillingPage />
      </MemoryRouter>,
    );
    await user.click(
      screen.getByRole("tab", { name: "billingAdmin.tabs.reconcile" }),
    );
    expect(await screen.findByText("充值卡收入确认与递延")).toBeInTheDocument();
    expect(screen.getByText("¥1.50")).toBeInTheDocument();
    expect(screen.getByText("¥0.80")).toBeInTheDocument();
    expect(screen.getByText("¥0.00")).toBeInTheDocument();
    expect(screen.queryByText("billingAdmin.writeoff")).not.toBeInTheDocument();
    expect(
      vi
        .mocked(request)
        .mock.calls.some(([url]) => url.includes("unsettled-usage")),
    ).toBe(false);
  });

  it("writes off only the selected failed hold and refreshes the wallet ledger", async () => {
    const user = userEvent.setup();
    const first = {
      id: 41,
      username: "alice",
      model_ref: "model-a",
      amount_cny: "0.20",
    };
    const second = {
      id: 73,
      username: "bob",
      model_ref: "model-b",
      amount_cny: "1.50",
    };
    vi.mocked(request).mockResolvedValueOnce({ items: [first, second] });
    render(
      <CurrentUserProvider
        user={{
          id: 1,
          role: "admin",
          username: "admin",
          display_name: null,
          locale: "zh",
        }}
        setUser={vi.fn()}
      >
        <MemoryRouter>
          <AdminBillingPage />
        </MemoryRouter>
      </CurrentUserProvider>,
    );
    expect(
      screen.queryByRole("tab", { name: "billingAdmin.tabs.holds" }),
    ).not.toBeInTheDocument();
    await user.click(
      screen.getByRole("tab", { name: "billingAdmin.tabs.reconcile" }),
    );
    const alice = within((await screen.findByText("alice")).closest("tr")!);
    const bob = within(screen.getByText("bob").closest("tr")!);
    expect(bob.getByText("opsUI.retry")).toBeVisible();
    await user.click(alice.getByText("billingAdmin.writeoff"));
    await user.click(
      within(await screen.findByRole("dialog")).getByText("common.cancel"),
    );
    await user.click(bob.getByText("billingAdmin.writeoff"));
    const dialog = within(await screen.findByRole("dialog"));
    await waitFor(() => expect(dialog.getByText("73")).toBeVisible());
    expect(dialog.getByText("bob")).toBeVisible();
    expect(dialog.getByText("model-b")).toBeVisible();
    expect(dialog.getByText("¥1.50")).toBeVisible();
    expect(dialog.getAllByRole("textbox")).toHaveLength(1);
    const reason = dialog.getByLabelText("billingAdmin.writeoffReason");
    fireEvent.change(reason, { target: { value: "    x   " } });
    await user.click(dialog.getByText("billingAdmin.confirmWriteoff"));
    expect(
      await dialog.findByText("billingAdmin.writeoffReasonRequired"),
    ).toBeVisible();
    expect(
      vi.mocked(request).mock.calls.some(([url]) => url.endsWith("/writeoff")),
    ).toBe(false);
    vi.mocked(request)
      .mockResolvedValueOnce({ settled_micro_cny: 0 })
      .mockResolvedValueOnce({ items: [first] });
    fireEvent.change(reason, { target: { value: "  无法恢复用量  " } });
    await user.click(dialog.getByText("billingAdmin.confirmWriteoff"));
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(
      vi
        .mocked(request)
        .mock.calls.filter(([url]) => url.endsWith("/writeoff")),
    ).toEqual([
      [
        "/admin/finance/holds/73/writeoff",
        { method: "POST", body: JSON.stringify({ reason: "无法恢复用量" }) },
      ],
    ]);
    expect(screen.queryByText("bob")).not.toBeInTheDocument();
    expect(screen.getByText("alice")).toBeVisible();
    expect(
      vi
        .mocked(request)
        .mock.calls.filter(([url]) => url === "/admin/finance/reconciliation"),
    ).toHaveLength(2);
  });
});

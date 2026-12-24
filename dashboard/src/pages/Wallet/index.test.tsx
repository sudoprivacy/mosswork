import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import WalletPage from "./index";

vi.mock("../../hooks/useServerTimezone", () => ({
  useServerTimezone: () => "Asia/Shanghai",
}));

vi.mock("../../api/request", () => ({
  getAuthToken: () => "token",
  request: vi.fn(async (url: string) => {
    if (url === "/credits/recharge-orders?page=1") {
      const items = ["fuiou_alipay", "mock", "fuiou_wechat"].map((method) => ({
        order_no: "RC-" + method,
        channel: "online",
        method,
        principal_cny: "12.34",
        status: "credited",
      }));
      return { items, total: items.length };
    }
    if (url.startsWith("/credits/ledger")) {
      const items = [
        {
          kind: "topup",
          meta: {
            order_no: "RC-fuiou_wechat",
            channel: "online",
            method: "fuiou_wechat",
          },
        },
        {
          kind: "topup",
          meta: {
            order_no: "RC-fuiou_alipay",
            channel: "online",
            method: "fuiou_alipay",
          },
        },
        { kind: "bonus", meta: { order_no: "RC-fuiou_alipay" } },
        {
          kind: "topup",
          meta: { order_no: "RC-mock", channel: "online", method: "mock" },
        },
        { kind: "topup", meta: { channel: "card" } },
        { kind: "topup" },
        { kind: "consume", meta: { order_no: "RC-fuiou_wechat" } },
        {
          kind: "consume",
          model_ref: "plugin:web_search",
          meta: { usage: { units: 1 }, rates: { unit_price_micro_cny: 12000 } },
        },
      ].map((item, id) => ({
        ...item,
        id,
        created_at: 1710000000,
        delta_cny: "12.34",
      }));
      return { items };
    }
    return {};
  }),
}));

it("matches sources by order number, leaving unlinked and non-recharge entries alone", async () => {
  const user = userEvent.setup();
  render(<WalletPage />);
  await screen.findByText("merchantPayment.fuiou_wechat");
  const rows = screen.getAllByRole("row").slice(1);
  expect(
    rows.map((row) => within(row).getAllByRole("cell")[1].textContent),
  ).toEqual([
    "merchantPayment.fuiou_wechat",
    "merchantPayment.fuiou_alipay",
    "bonus",
    "walletUi.source.mock",
    "walletUi.card",
    "walletUi.source.recharge",
    "consume",
    "web_search · walletUi.perCall",
  ]);
  await user.click(screen.getByRole("tab", { name: "walletUi.orders" }));
  const order = await screen.findByRole("row", { name: /RC-fuiou_alipay/ });
  expect(within(order).getByText("merchantPayment.fuiou_alipay")).toBeVisible();
});

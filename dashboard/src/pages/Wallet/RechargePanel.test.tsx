import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { request } from "../../api/request";
import { message } from "../../utils/antdMessage";
import RechargePanel from "./RechargePanel";

vi.mock("../../api/request", () => ({ request: vi.fn() }));
vi.mock("../../utils/antdMessage", () => ({ message: { error: vi.fn() } }));

const options = {
  configured: true,
  providers: ["fuiou_wechat", "fuiou_alipay"],
};

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(request)
    .mockReset()
    .mockResolvedValueOnce(options)
    .mockResolvedValue({
      order_no: "test-order",
      payment: { code_url: "https://example.invalid/checkout" },
    });
});

describe("wallet recharge", () => {
  it.each(options.providers)(
    "shows only the QR payment details for %s",
    async (method) => {
      const user = userEvent.setup();
      render(<RechargePanel reload={vi.fn()} />);
      await user.click(await screen.findByText("merchantPayment." + method));
      await user.click(
        screen.getByRole("button", { name: "walletPayment.pay" }),
      );
      const dialog = await screen.findByRole("dialog");
      expect(dialog).toHaveTextContent("¥100.00");
      expect(dialog).toHaveTextContent("test-order");
      expect(dialog.querySelector("svg[width='208']")).toBeInTheDocument();
      expect(within(dialog).queryByRole("link")).not.toBeInTheDocument();
      expect(
        within(dialog).queryByText("billingOps.checkout"),
      ).not.toBeInTheDocument();
    },
  );

  it.each(["10", "50", "100", "200", "500"])(
    "submits %s yuan through WeChat",
    async (amount) => {
      const user = userEvent.setup();
      render(<RechargePanel reload={vi.fn()} />);
      await screen.findByText("merchantPayment.fuiou_wechat");
      expect(screen.getByRole("radio", { name: /100/ })).toBeChecked();
      await user.click(
        screen.getByRole("radio", {
          name: new RegExp("¥\\s*" + amount + "(?![0-9])"),
        }),
      );
      await user.click(
        screen.getByRole("button", { name: "walletPayment.pay" }),
      );
      expect(request).toHaveBeenCalledWith(
        "/credits/recharge-orders",
        expect.objectContaining({
          method: "POST",
          body: JSON.stringify({
            amount_cny: amount + ".00",
            provider: "fuiou_wechat",
          }),
        }),
      );
      expect(await screen.findByRole("dialog")).toHaveTextContent(
        "¥" + amount + ".00",
      );
      expect(message.error).not.toHaveBeenCalled();
    },
  );

  it("keeps the custom value across plan changes and charges Alipay in whole cents", async () => {
    const user = userEvent.setup();
    render(<RechargePanel reload={vi.fn()} />);
    await user.click(await screen.findByText("merchantPayment.fuiou_alipay"));
    const custom = screen.getByText("walletPayment.custom");
    const submit = screen.getByRole("button", { name: "walletPayment.pay" });
    await user.click(custom);
    const field = screen.getByRole("textbox");
    expect(submit).toBeDisabled();
    for (const input of ["0", "-1", "1.001", "1e2"]) {
      await user.clear(field);
      await user.type(field, input);
      expect(submit).toBeDisabled();
    }
    await user.clear(field);
    await user.type(field, "66.6");
    await user.click(screen.getByRole("radio", { name: /200/ }));
    expect(screen.getByText("¥200.00")).toBeVisible();
    await user.click(custom);
    expect(screen.getByRole("textbox")).toHaveValue("66.6");
    await user.click(submit);
    expect(request).toHaveBeenCalledWith(
      "/credits/recharge-orders",
      expect.objectContaining({
        body: JSON.stringify({ amount_cny: "66.60", provider: "fuiou_alipay" }),
      }),
    );
  });

  it("only reports payment failure on submit and hides merchant diagnostics", async () => {
    vi.mocked(request)
      .mockReset()
      .mockResolvedValueOnce({ ...options, configured: false })
      .mockRejectedValueOnce(new Error("Fuiou merchant is not configured"));
    const user = userEvent.setup();
    render(<RechargePanel reload={vi.fn()} />);
    await screen.findByText("merchantPayment.fuiou_wechat");
    expect(screen.queryByText("walletPayment.unconfigured")).toBeNull();
    await user.click(screen.getByRole("radio", { name: /500/ }));
    expect(screen.getByText("¥500.00")).toBeVisible();
    expect(request).toHaveBeenCalledTimes(1);
    expect(message.error).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "walletPayment.pay" }));
    expect(message.error).toHaveBeenCalledWith("walletPayment.failed");
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});

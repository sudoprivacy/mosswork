import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";
import { request } from "../../../api/request";
import { canAccessPath } from "../../../utils/permissions";
import PricingPage from "./index";

vi.mock("../../../api/request", () => ({
  request: vi.fn(),
  getAuthToken: () => "token",
}));
vi.mock("../../../hooks/useCurrentUser", () => ({
  useCurrentUser: () => ({ role: "admin" }),
}));
vi.mock("../../../hooks/useServerTimezone", () => ({
  useServerTimezone: () => "Asia/Shanghai",
}));

beforeEach(() => {
  vi.mocked(request)
    .mockReset()
    .mockResolvedValue({
      catalog: [
        { ref: "demo/m", model: "Model A" },
        { ref: "demo/new", model: "Model B" },
      ],
      items: [
        {
          id: 1,
          model_ref: "demo/m",
          input_cny_per_1m: "1",
          output_cny_per_1m: "3",
          cache_read_cny_per_1m: "0.005000",
          cache_write_cny_per_1m: "0.05",
          cost_cache_read_cny_per_1m: "0.002",
          hold_cap_cny: "2",
          effective_from: 1,
          enabled: true,
          active: true,
        },
      ],
    });
});
it("keeps the complete model price and cost fields when saving an event catalog item", async () => {
  const user = userEvent.setup();
  render(<PricingPage />);
  const row = await screen.findByRole("row", { name: /Model A/ });
  expect(screen.getByText("pricingAdmin.missing")).toBeVisible();
  await user.click(
    within(row).getByRole("button", { name: "pricingAdmin.edit" }),
  );
  const dialog = within(await screen.findByRole("dialog"));
  expect(
    dialog.getByLabelText("pricingAdmin.cache_read pricingAdmin.rate"),
  ).toHaveValue("0.005000");
  await user.type(
    dialog.getByLabelText("pricingAdmin.input pricingAdmin.basis"),
    "0.7",
  );
  await user.type(
    dialog.getByLabelText("pricingAdmin.output pricingAdmin.basis"),
    "1.5",
  );
  await user.type(
    dialog.getByLabelText("pricingAdmin.cache_write pricingAdmin.basis"),
    "0.01",
  );
  await user.type(dialog.getByLabelText("pricingAdmin.note"), "Test release");
  await user.click(dialog.getByRole("button", { name: "promos.pricingSave" }));
  await waitFor(() =>
    expect(
      vi.mocked(request).mock.calls.some(([, opts]) => opts?.method === "PUT"),
    ).toBe(true),
  );
  const put = vi
    .mocked(request)
    .mock.calls.find(([, opts]) => opts?.method === "PUT");
  expect(JSON.parse(String(put?.[1]?.body))).toMatchObject({
    model_ref: "demo/m",
    input_cny_per_1m: "1",
    output_cny_per_1m: "3",
    cache_read_cny_per_1m: "0.005000",
    cache_write_cny_per_1m: "0.05",
    cost_input_cny_per_1m: "0.7",
    cost_output_cny_per_1m: "1.5",
    cost_cache_read_cny_per_1m: "0.002",
    cost_cache_write_cny_per_1m: "0.01",
    hold_cap_cny: "2",
    version_note: "Test release",
    enabled: true,
  });
});
it("separates per-unit plugins from the model catalog", async () => {
  const user = userEvent.setup();
  render(<PricingPage />);
  await screen.findByText("Model A");
  await user.click(screen.getByRole("tab", { name: "pricingAdmin.plugins" }));
  expect(screen.queryByText("Model A")).not.toBeInTheDocument();
  expect(screen.getByText(/plugin:video/)).toBeVisible();
});
it("rejects zero and sub-micro prices and saves exact per-call rates", async () => {
  const user = userEvent.setup();
  render(<PricingPage />);
  await screen.findByText("Model A");
  await user.click(screen.getByRole("tab", { name: "pricingAdmin.plugins" }));
  const row = within(screen.getByRole("row", { name: /plugin:web_search/ }));
  await user.click(row.getByRole("button", { name: "pricingAdmin.edit" }));
  const drawer = within(await screen.findByRole("dialog"));
  const rate = drawer.getByLabelText(
    "pricingAdmin.unit_price pricingAdmin.rate",
  );
  const save = drawer.getByRole("button", { name: "promos.pricingSave" });
  const puts = () =>
    vi.mocked(request).mock.calls.filter(([, opts]) => opts?.method === "PUT");
  await user.type(rate, "0");
  await user.click(save);
  expect(await screen.findByText("pricingAdmin.positiveRate")).toBeVisible();
  await user.type(rate, ".0000001");
  await user.click(save);
  expect(await drawer.findByText("pricingAdmin.invalid")).toBeVisible();
  expect(puts()).toHaveLength(0);
  await user.clear(rate);
  await user.type(rate, "0.012001");
  await user.click(save);
  await waitFor(() => expect(puts()).toHaveLength(1));
  expect(JSON.parse(String(puts()[0][1]?.body))).toMatchObject({
    model_ref: "plugin:web_search",
    unit_price_cny: "0.012001",
    input_cny_per_1m: "0.012001",
    enabled: true,
  });
});

it("routes event registrations, enterprise accounts and price operators separately", () => {
  for (const role of ["user", "admin"])
    expect(canAccessPath({ role }, "/wallet")).toBe(false);
  expect(canAccessPath({ role: "external_event_user" }, "/wallet")).toBe(true);
  expect(
    canAccessPath({ role: "custom", promo_registered: true }, "/wallet"),
  ).toBe(true);
  expect(
    canAccessPath(
      {
        role: "custom",
        promo_registered: true,
        permissions: ["billing.pricing"],
      },
      "/admin/pricing",
    ),
  ).toBe(false);
  expect(
    canAccessPath(
      { role: "staff", permissions: ["billing.pricing"] },
      "/admin/pricing",
    ),
  ).toBe(true);
  expect(
    canAccessPath(
      { role: "staff", permissions: ["billing.view"] },
      "/admin/pricing",
    ),
  ).toBe(false);
});

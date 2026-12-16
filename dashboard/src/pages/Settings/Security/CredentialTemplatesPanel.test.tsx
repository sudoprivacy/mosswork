import { fireEvent, render, screen, within } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import CredentialTemplatesPanel from "./CredentialTemplatesPanel";

vi.mock("react-i18next", () => {
  const t = (key: string) => key;
  return { useTranslation: () => ({ t, i18n: { language: "zh" } }) };
});

const tpl = {
  template_id: "orders-v1",
  name: "Orders",
  version: 1,
  revision: 4,
  owner_type: "user",
  status: "disabled",
  kind: "http_basic",
  fields: [],
  target_policy: {},
  rotation_policy: {},
  consumer_types: [],
  dependencies: { user: 1 },
};
vi.mock("../../../api/modules/credentials", async (original) => ({
  ...(await original<typeof import("../../../api/modules/credentials")>()),
  credentialAdminApi: {
    listTemplates: async () => [tpl],
    getTemplate: async () => tpl,
    audit: async () => [],
  },
}));

it("opens a read-only template with copyable ID and dependency summary", async () => {
  render(<CredentialTemplatesPanel />);
  fireEvent.click(await screen.findByRole("button", { name: "Orders" }));
  const drawer = within(await screen.findByRole("dialog"));
  expect(drawer.getByText(tpl.template_id)).toBeTruthy();
  expect(drawer.queryByRole("textbox")).toBeNull();
  expect(
    drawer.getByRole("button", { name: "credentials.copyId" }),
  ).toBeTruthy();
  expect(drawer.getByText(/credentials.dep_user/)).toBeTruthy();
  expect(
    screen.getByRole("button", { name: "credentials.enable" }),
  ).toBeTruthy();
  expect(
    screen.getByRole("button", { name: "credentials.deleteTemplate" }),
  ).toBeTruthy();
});

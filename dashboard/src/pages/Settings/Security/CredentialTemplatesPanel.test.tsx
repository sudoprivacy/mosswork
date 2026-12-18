import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { expect, it, vi } from "vitest";
import type { CredentialTemplate } from "@/api/modules/credentials";
import { message } from "@/utils/antdMessage";
import { copyText } from "@/utils/copyText";
import CredentialTemplatesPanel from "./CredentialTemplatesPanel";

vi.mock("@/utils/copyText", () => ({ copyText: vi.fn() }));
vi.mock("@/utils/antdMessage", () => ({
  message: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("react-i18next", () => {
  const t = (key: string) => key;
  return { useTranslation: () => ({ t, i18n: { language: "zh" } }) };
});

const tpl: CredentialTemplate = {
  template_id: "orders-v1",
  name: "Orders",
  description: "",
  created_at: 0,
  updated_at: 0,
  test_operation: null,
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
const getTemplate = vi.fn(async () => tpl);
const listTemplates = vi.fn(async (): Promise<CredentialTemplate[]> => [tpl]);
const createTemplate = vi.fn();
vi.mock("../../../api/modules/credentials", async (original) => ({
  ...(await original<typeof import("../../../api/modules/credentials")>()),
  credentialAdminApi: {
    listTemplates: () => listTemplates(),
    getTemplate: () => getTemplate(),
    createTemplate: (body: unknown) => createTemplate(body),
    audit: async () => [],
  },
}));

it("shows standard authentication kinds for both built-ins", async () => {
  listTemplates.mockResolvedValueOnce([
    { ...tpl, template_id: "zentao-api", delivery: "zentao_token" },
    { ...tpl, template_id: "shareone-api", kind: "api_key_header" },
  ]);
  render(<CredentialTemplatesPanel />);
  expect(await screen.findByText("Basic 认证")).toBeTruthy();
  expect(screen.getByText("API Key（Header）")).toBeTruthy();
});

it("requires a nonblank template ID and submits the trimmed ID", async () => {
  render(<CredentialTemplatesPanel />);
  fireEvent.click(
    await screen.findByRole("button", { name: "credentials.newTemplate" }),
  );
  const drawer = within(await screen.findByRole("dialog"));
  const id = drawer.getByLabelText("credentials.templateId");
  const save = drawer.getByRole("button", { name: "common.save" });
  fireEvent.change(drawer.getByLabelText("credentials.templateName"), {
    target: { value: "Orders" },
  });
  expect(drawer.queryByLabelText("credentials.baseUrl")).toBeNull();
  fireEvent.change(drawer.getByDisplayValue("base_url"), {
    target: { value: "service_url" },
  });
  fireEvent.click(save);
  await waitFor(() => expect(id).toHaveAttribute("aria-invalid", "true"));
  expect(createTemplate).not.toHaveBeenCalled();
  fireEvent.change(id, { target: { value: "Orders-v1" } });
  await waitFor(() => expect(id).not.toHaveAttribute("aria-invalid", "true"));
  fireEvent.change(id, { target: { value: "   " } });
  fireEvent.click(save);
  await waitFor(() => expect(id).toHaveAttribute("aria-invalid", "true"));
  expect(createTemplate).not.toHaveBeenCalled();
  fireEvent.change(id, { target: { value: " Orders-v1 " } });
  fireEvent.click(save);
  await waitFor(() =>
    expect(createTemplate).toHaveBeenCalledWith(
      expect.objectContaining({
        template_id: "Orders-v1",
        fields: expect.arrayContaining([
          expect.objectContaining({ key: "service_url", input_type: "url" }),
        ]),
      }),
    ),
  );
  expect(createTemplate).toHaveBeenCalledTimes(1);
});

it("keeps an existing template ID read-only when editing", async () => {
  render(<CredentialTemplatesPanel />);
  fireEvent.click(
    await screen.findByRole("button", { name: "credentials.editTemplate" }),
  );
  const drawer = within(await screen.findByRole("dialog"));
  expect(drawer.getByText(tpl.template_id)).toBeTruthy();
  expect(drawer.queryByLabelText("credentials.templateId")).toBeNull();
});

it("opens a read-only template with copyable ID and dependency summary", async () => {
  render(<CredentialTemplatesPanel />);
  fireEvent.click(await screen.findByRole("button", { name: "Orders" }));
  const drawer = within(await screen.findByRole("dialog"));
  expect(drawer.getByText(tpl.template_id)).toBeTruthy();
  expect(drawer.queryByRole("textbox")).toBeNull();
  expect(drawer.queryByRole("table")).toBeNull();
  expect(drawer.getByText("credentials.status_disabled")).toBeTruthy();
  expect(drawer.getByText("Basic 认证")).toBeTruthy();
  expect(drawer.queryByText("credentials.headerName")).toBeNull();
  expect(drawer.queryByText("credentials.authorizationUrl")).toBeNull();
  expect(drawer.queryByText("credentials.tokenUrl")).toBeNull();
  const copy = drawer.getByRole("button", { name: "credentials.copyId" });
  vi.mocked(copyText).mockResolvedValueOnce(true).mockResolvedValueOnce(false);
  fireEvent.click(copy);
  expect(copyText).toHaveBeenCalledWith(tpl.template_id);
  await waitFor(() =>
    expect(message.success).toHaveBeenCalledWith("common.copied"),
  );
  fireEvent.click(copy);
  await waitFor(() =>
    expect(message.error).toHaveBeenCalledWith("common.copyFailed"),
  );
  expect(drawer.getByText(/credentials.dep_user/)).toBeTruthy();
  expect(
    screen.getByRole("button", { name: "credentials.enable" }),
  ).toBeTruthy();
  expect(
    screen.getByRole("button", { name: "credentials.deleteTemplate" }),
  ).toBeTruthy();
});

it("shows the configured API key header and closes the drawer", async () => {
  getTemplate.mockResolvedValueOnce({
    ...tpl,
    kind: "api_key_header",
    target_policy: { header_name: "X-API-Key", network_scope: "loopback_test" },
    consumer_types: ["connector_instance"],
  });
  render(<CredentialTemplatesPanel />);
  fireEvent.click(await screen.findByRole("button", { name: "Orders" }));
  const drawer = within(await screen.findByRole("dialog"));
  expect(drawer.getByText("X-API-Key")).toBeTruthy();
  expect(drawer.queryByText("credentials.scopeLoopbackTest")).toBeNull();
  expect(drawer.getByText("nav.connectors")).toBeTruthy();
  fireEvent.click(drawer.getByRole("button", { name: /close/i }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
});

it("keeps the field attributes, target policy and rotation details visible", async () => {
  getTemplate.mockResolvedValueOnce({
    ...tpl,
    status: "active",
    description: "Service access",
    kind: "oauth2",
    fields: [
      {
        key: "client",
        label: { zh: "应用" },
        input_type: "text",
        required: true,
        secret: false,
        auth_role: "client_id",
      },
      {
        key: "secret",
        label: { zh: "密钥" },
        input_type: "password",
        required: true,
        secret: true,
        auth_role: "client_secret",
      },
      {
        key: "note",
        label: {},
        input_type: "text",
        required: false,
        secret: false,
      },
    ],
    target_policy: {
      base_url: "https://orders.example.com",
      allowed_path_prefixes: ["/orders", "/me"],
      allowed_methods: ["GET", "POST"],
      network_scope: "public_https",
      authorization_url: "https://id.example.com/auth",
      token_url: "https://id.example.com/token",
    },
    consumer_types: ["agent_skill", "cron_job"],
    test_operation: { method: "GET", path: "/me" },
    rotation_policy: { remind_after_days: 30, expires_after_days: 90 },
    dependencies: {},
  });
  render(<CredentialTemplatesPanel />);
  fireEvent.click(await screen.findByRole("button", { name: "Orders" }));
  const drawer = within(await screen.findByRole("dialog"));
  for (const value of [
    "Orders",
    "Service access",
    "credentials.templateActive",
    "1",
    "credentials.scope_user",
    "OAuth2",
    "应用",
    "client",
    "客户端 ID",
    "密钥",
    "secret",
    "credentials.inputPassword",
    "客户端密钥",
    "credentials.secretField",
    "credentials.fieldOptional",
    "GET, POST",
    "nav.skills、nav.cronJobs",
    "https://id.example.com/auth",
    "https://id.example.com/token",
    "GET /me",
    "30",
    "90",
    "credentials.usageNone",
  ]) {
    expect(drawer.getByText(value)).toBeTruthy();
  }
  expect(drawer.getAllByText("credentials.fieldRequired")).toHaveLength(2);
  expect(drawer.getAllByText("credentials.inputText")).toHaveLength(2);
  const fields = within(drawer.getByRole("table"));
  expect(fields.getAllByRole("columnheader").map((cell) => cell.textContent)).toEqual([
    "credentials.fieldLabel",
    "credentials.colFieldKey",
    "credentials.colFieldType",
    "credentials.authRole",
  ]);
  expect(fields.getAllByRole("row")).toHaveLength(4);
  const optional = within(fields.getByRole("row", { name: /note/ }));
  expect(optional.getAllByRole("cell")[2]).toBeEmptyDOMElement();
  expect(drawer.getAllByText("note")).toHaveLength(2);
});

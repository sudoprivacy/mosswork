import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";

// The drawer reads copy through the real i18n instance, which is not
// initialized in unit tests (initI18n runs in main.tsx). Return the key so
// assertions stay deterministic (ErrorBoundary test precedent).
vi.mock("../../../../i18n", () => ({
  default: { t: (key: string) => key },
}));

import type { CredentialTemplate } from "../../../../api/modules/credentials";

const createCredential = vi.fn(async () => ({ credential_id: "cred_1" }));
const rotateCredential = vi.fn(async () => ({ credential_id: "cred_1" }));
const createAdminCredential = vi.fn(async () => ({ credential_id: "cred_1" }));
const departments = vi.fn(async () => ({
  items: [{ department_id: "d1", name: "研发部" }],
}));

vi.mock("../../../../api/modules/credentials", () => ({
  credentialApi: {
    createCredential: (...args: unknown[]) => createCredential(...(args as [])),
    rotateCredential: (...args: unknown[]) => rotateCredential(...(args as [])),
  },
  credentialAdminApi: {
    createCredential: (...args: unknown[]) =>
      createAdminCredential(...(args as [])),
  },
}));

vi.mock("../../../../api/modules/communication", () => ({
  communicationApi: { organization: { departments: () => departments() } },
}));

import { NewCredentialDrawer } from "./NewCredentialDrawer";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: "zh" } }),
}));

const TEMPLATE: CredentialTemplate = {
  template_id: "orders-v1",
  version: 1,
  owner_type: "user",
  name: "订单系统只读账号",
  description: "用于订单查询",
  kind: "http_basic",
  fields: [
    {
      key: "service_url",
      label: { zh: "服务地址", en: "Service URL" },
      input_type: "url",
      required: true,
      secret: false,
      default_value: "https://orders.example.com",
    },
    {
      key: "username",
      label: { zh: "用户名", en: "Username" },
      input_type: "text",
      required: true,
      secret: false,
    },
    {
      key: "password",
      label: { zh: "密码", en: "Password" },
      input_type: "password",
      required: true,
      secret: true,
    },
  ],
  target_policy: {
    base_url: "https://orders.example.com",
    allowed_path_prefixes: ["/api/"],
    allowed_methods: ["GET"],
  },
  consumer_types: ["agent_skill", "cron_job"],
  test_operation: null,
  rotation_policy: {},
  status: "active",
  created_at: 0,
  updated_at: 0,
};

function renderDrawer(mode: Parameters<typeof NewCredentialDrawer>[0]["mode"]) {
  return render(
    <NewCredentialDrawer mode={mode} onClose={() => {}} onSaved={() => {}} />,
  );
}

describe("NewCredentialDrawer", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("renders the template-generated fields (form comes from the template)", () => {
    renderDrawer({ kind: "create", scope: "user", template: TEMPLATE });
    expect(screen.getByText("用户名 *")).toBeTruthy();
    expect(screen.getByText("密码 *")).toBeTruthy();
    expect(screen.getByText("用于订单查询")).toBeTruthy();
    expect(screen.getByDisplayValue("https://orders.example.com")).toHaveAttribute("type", "url");
    for (const input of document.querySelectorAll('input:not([type="url"])')) {
      expect(input).toHaveValue("");
    }
  });

  it("renders secret fields as password inputs", () => {
    renderDrawer({ kind: "create", scope: "user", template: TEMPLATE });
    // Drawer content renders in a body-level portal, so query the document.
    const passwordBoxes = document.querySelectorAll('input[type="password"]');
    expect(passwordBoxes.length).toBeGreaterThanOrEqual(1);
    for (const box of passwordBoxes) {
      expect((box as HTMLInputElement).value).toBe("");
      expect((box as HTMLInputElement).autocomplete).toContain("new-password");
    }
  });

  it("rotate mode shows blank secret inputs without the create-name field", () => {
    renderDrawer({
      kind: "rotate",
      scope: "user",
      template: TEMPLATE,
      credential: {
        credential_id: "cred_9",
        base_url: "https://current.example.com",
        template_id: "orders-v1",
        owner_user_id: 1,
        display_name: "我的订单账号",
        scope_type: "user",
        status: "active",
        current_version: 1,
        expires_at: null,
        created_at: 0,
        updated_at: 0,
        rotated_at: null,
        binding_count: 0,
      },
    });
    expect(screen.getByDisplayValue("https://current.example.com")).toBeTruthy();
    expect(screen.getByText(/credentials\.rotateTitle/)).toBeTruthy();
    expect(screen.queryByText(/credentials\.displayName/)).toBeNull();
  });

  it("department scope loads the organization directory", async () => {
    renderDrawer({
      kind: "create",
      scope: "department",
      template: { ...TEMPLATE, owner_type: "department" },
    });
    await vi.waitFor(() => expect(departments).toHaveBeenCalled());
  });
});

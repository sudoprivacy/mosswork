import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";

vi.mock("../../../../api/modules/credentials", async (importOriginal) => {
  const actual = await importOriginal<
    typeof import("../../../../api/modules/credentials")
  >();
  return {
    ...actual,
    credentialApi: {
      listBindings: vi.fn(),
      bindingOptions: vi.fn(),
      createBinding: vi.fn(),
      deleteBinding: vi.fn(),
    },
  };
});

import { credentialApi } from "../../../../api/modules/credentials";
import type { CredentialBinding } from "../../../../api/modules/credentials";
import { SkillCredentialBindings } from "./SkillCredentialBindings";

const mockedApi = vi.mocked(credentialApi);

/**
 * Render-level coverage. Select interactions (bind/unbind orchestration,
 * including the unbind-before-rebind rule) are exercised end-to-end by the
 * Playwright suite (e2e/p3-skills.spec.ts) in a real browser — jsdom cannot
 * faithfully drive antd Select dropdowns here.
 */

const REQ = {
  id: "basic-user",
  template_ref: "e2e-basic-user-v1",
  required: true,
};

function binding(
  overrides: Partial<CredentialBinding> = {},
): CredentialBinding {
  return {
    binding_id: "bnd-1",
    credential_id: 11,
    consumer_type: "agent_skill",
    consumer_id: "e2e-basic-skill",
    agent_id: "agent-1",
    binding_alias: "basic-user",
    requirement_id: "basic-user",
    status: "active",
    created_at: 0,
    updated_at: 0,
    ...overrides,
  };
}

function renderPanel(overrides: { requirements?: (typeof REQ)[] } = {}) {
  return render(
    <SkillCredentialBindings
      agentId="agent-1"
      slug="e2e-basic-skill"
      requirements={overrides.requirements ?? [REQ]}
    />,
  );
}

describe("<SkillCredentialBindings />", () => {
  // Per-case timeout: antd + jsdom renders slowly on this machine (logic is fast).
  beforeEach(() => {
    vi.clearAllMocks();
    mockedApi.listBindings.mockResolvedValue([]);
  }, 30_000);

  it("renders nothing without requirements", () => {
    const { container } = renderPanel({ requirements: [] });
    expect(container).toBeEmptyDOMElement();
  }, 30_000);

  it("shows each requirement with template ref and the unbound state", async () => {
    renderPanel();
    expect(await screen.findByText("e2e-basic-user-v1")).toBeVisible();
    expect(screen.getByText("未绑定")).toBeVisible();
  }, 30_000);

  it("loads bindings for this agent+skill only (consumer filter)", async () => {
    renderPanel();
    await screen.findByText("e2e-basic-user-v1");
    await waitFor(() =>
      expect(mockedApi.listBindings).toHaveBeenCalledWith("agent-1"),
    );
  }, 30_000);

  it("reflects the active binding state and offers unbind", async () => {
    mockedApi.listBindings.mockResolvedValue([binding({binding_alias: "e2e-basic-skill:basic-user"})]);
    renderPanel();
    const unbind = await screen.findByRole("button", { name: /解绑/ });
    expect(unbind).toBeVisible();
    expect(screen.getByText("已绑定")).toBeVisible();
  }, 30_000);

  it("reflects the needs_review state", async () => {
    mockedApi.listBindings.mockResolvedValue([
      binding({ status: "needs_review" }),
    ]);
    renderPanel();
    await waitFor(() => expect(screen.getByText("需要重新确认")).toBeVisible());
  });
});

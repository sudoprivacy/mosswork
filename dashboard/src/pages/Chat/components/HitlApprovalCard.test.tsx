import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { credentialApi } from "../../../api/modules/credentials";
import HitlApprovalCard from "./HitlApprovalCard";

describe("HitlApprovalCard", () => {
  it("does not dump raw JSON arguments", () => {
    render(
      <HitlApprovalCard
        actions={[
          {
            name: "browser_use",
            args: { action: "dom_tree", level: "interactive" },
          },
        ]}
        status="pending"
        onDecision={vi.fn()}
      />,
    );

    expect(
      screen.getByText("Read the interactive structure of the current page"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/"action"/)).not.toBeInTheDocument();
    expect(screen.queryByText(/\{\s*"action"/)).not.toBeInTheDocument();
    expect(document.querySelector("svg")).toBeTruthy();
  });

  it("approves and rejects through the decision callback", async () => {
    const onDecision = vi.fn();
    render(
      <HitlApprovalCard
        actions={[{ name: "execute", args: { command: "ls" } }]}
        status="pending"
        onDecision={onDecision}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    expect(onDecision).toHaveBeenCalledWith([{ type: "approve" }]);

    fireEvent.click(screen.getByRole("button", { name: "Allow" }));
    fireEvent.click(await screen.findByText("Allow this tool for this chat"));
    expect(onDecision).toHaveBeenCalledWith([{ type: "approve" }], {
      mode: "allow_tools",
      tools: ["execute"],
    });

    fireEvent.click(screen.getByRole("button", { name: "Allow" }));
    fireEvent.click(await screen.findByText("Allow all for this chat"));
    expect(onDecision).toHaveBeenCalledWith([{ type: "approve" }], {
      mode: "allow_all",
    });

    fireEvent.click(screen.getByRole("button", { name: "Reject" }));
    expect(onDecision).toHaveBeenCalledWith([
      { type: "reject", message: "Rejected by user" },
    ]);
  });

  it("uses plural allow copy when several tools are waiting", async () => {
    render(
      <HitlApprovalCard
        actions={[
          { name: "execute", args: { command: "ls" } },
          { name: "write_file", args: { path: "a.txt" } },
        ]}
        status="pending"
        onDecision={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Allow" }));
    expect(
      await screen.findByText("Allow these tools for this chat"),
    ).toBeInTheDocument();
  });

  it("shows the session policy after approval", () => {
    const { rerender } = render(
      <HitlApprovalCard
        actions={[{ name: "execute", args: { command: "ls" } }]}
        status="approved"
        resolution="allow_all"
      />,
    );
    expect(screen.getByText("Allowed all for this chat")).toBeInTheDocument();

    rerender(
      <HitlApprovalCard
        actions={[{ name: "execute", args: { command: "ls" } }]}
        status="approved"
        resolution="allow_tool"
      />,
    );
    expect(
      screen.getByText("Allowed this tool for this chat"),
    ).toBeInTheDocument();
  });

  it("does not treat a pending card without a callback as rejected", () => {
    render(
      <HitlApprovalCard
        actions={[{ name: "execute", args: { command: "ls" } }]}
        status="pending"
      />,
    );

    expect(screen.queryByText("Rejected")).not.toBeInTheDocument();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });
});

describe("chat credential requests", () => {
  afterEach(() => vi.restoreAllMocks());
  const request = {
    status: "pending",
    skill: "example",
    template: {
      name: "Example",
      owner_type: "user",
      kind: "bearer_token",
      target_policy: { base_url: "https://example.test" },
      fields: [
        {
          key: "token",
          label: { en: "Token", zh: "Token" },
          input_type: "password",
          secret: true,
          required: true,
        },
      ],
    },
    options: {},
  } satisfies Awaited<ReturnType<typeof credentialApi.dialog>>;

  function show() {
    const decide = vi.fn();
    render(
      <HitlApprovalCard
        actions={[
          { name: "mosswork_credential_request", args: { request_id: "r1" } },
        ]}
        status="pending"
        onDecision={decide}
      />,
    );
    return decide;
  }

  it("sends the secret through the credential endpoint and only a status through chat", async () => {
    vi.spyOn(credentialApi, "dialog").mockResolvedValue({
      ...request,
      template: {
        ...request.template,
        fields: [
          {
            key: "site",
            label: { en: "Site", zh: "Site" },
            input_type: "url",
            secret: false,
            required: true,
            default_value: "https://orders.example.com",
          },
          ...request.template.fields,
        ],
      },
    });
    const submit = vi
      .spyOn(credentialApi, "submitDialog")
      .mockResolvedValue({ status: "submitted" });
    const decide = show();
    const token = await screen.findByLabelText("Token");
    expect(token).toHaveAttribute("type", "password");
    fireEvent.change(token, { target: { value: "private-test-token" } });
    fireEvent.click(
      screen.getByRole("button", { name: "chat.credential.continue" }),
    );
    await waitFor(() =>
      expect(decide).toHaveBeenCalledWith([
        { type: "respond", message: "submitted" },
      ]),
    );
    expect(submit).toHaveBeenCalledExactlyOnceWith("r1", {
      save: false,
      field_values: { site: "https://orders.example.com", token: "private-test-token" },
    });
  });

  it("reuses a selected credential without loading its secret", async () => {
    vi.spyOn(credentialApi, "dialog").mockResolvedValue({
      ...request,
      options: { mine: [{ display_name: "Personal", credential_id: "ref" }] },
    });
    const submit = vi
      .spyOn(credentialApi, "submitDialog")
      .mockResolvedValue({ status: "submitted" });
    const decide = show();
    await screen.findByRole("option", { name: "Personal" });
    expect(screen.queryByLabelText("Token")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(
      screen.getByRole("button", { name: "chat.credential.continue" }),
    );
    await waitFor(() => expect(decide).toHaveBeenCalled());
    expect(submit).toHaveBeenCalledExactlyOnceWith("r1", {
      credential_id: "ref",
      save: true,
    });
  });

  it.each(["submitted", "cancelled"])(
    "restores the %s decision after reconnect",
    async (status) => {
      vi.spyOn(credentialApi, "dialog").mockResolvedValue({
        ...request,
        status,
      });
      const submit = vi.spyOn(credentialApi, "submitDialog");
      const decide = show();
      await waitFor(() =>
        expect(decide).toHaveBeenCalledExactlyOnceWith([
          status === "submitted"
            ? { type: "respond", message: "submitted" }
            : { type: "reject" },
        ]),
      );
      expect(submit).not.toHaveBeenCalled();
    },
  );
});

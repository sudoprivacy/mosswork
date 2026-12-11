import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { BuiltinMossworkUiFallback } from "./BuiltinMossworkUiFallback";
import { DefaultToolRenderer } from "./DefaultToolRenderer";
import type { ToolRenderProps } from "../types";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock("../../../pages/Chat/components/MessageFileCard", () => ({
  MessageFileCard: ({ url, filename }: { url: string; filename: string }) => (
    <a href={url}>{filename}</a>
  ),
}));

function props(extra: Partial<ToolRenderProps> = {}): ToolRenderProps {
  return {
    pluginId: "builtin",
    toolName: "execute",
    displayName: "Run command",
    status: "done",
    args: undefined,
    data: undefined,
    isStreaming: false,
    host: {
      registerRenderer: vi.fn(),
      patchResult: vi.fn(),
      request: vi.fn(),
      openSidePanel: vi.fn(),
      closeSidePanel: vi.fn(),
      getToolContext: () => ({
        agentId: null,
        threadId: null,
        locale: "en",
        theme: "light",
      }),
    },
    ...extra,
  };
}

describe("tool result presentation", () => {
  it.each([DefaultToolRenderer, BuiltinMossworkUiFallback])(
    "shows a failed call as failed",
    (Renderer) => {
      render(
        <Renderer
          {...props({ status: "error", output: "Permission denied" })}
        />,
      );
      expect(screen.getByText("toolFeedback.failed")).toBeInTheDocument();
      expect(screen.queryByText("common.done")).not.toBeInTheDocument();
    },
  );

  it("keeps complex fields and original output available in structured fallback", () => {
    const rows = [
      { name: "First", count: 0 },
      { name: "Second", count: 25 },
    ];
    const output = JSON.stringify({ original: rows });
    render(
      <BuiltinMossworkUiFallback
        {...props({
          data: { title: "Report", total: 0, enabled: false, rows },
          output,
        })}
      />,
    );
    expect(screen.getByText("Report")).toBeInTheDocument();
    expect(screen.getByText("0", { selector: "dd" })).toBeInTheDocument();
    expect(screen.getByText("false", { selector: "dd" })).toBeInTheDocument();
    const detailText = [...document.querySelectorAll("details pre")].map(
      (item) => item.textContent,
    );
    expect(detailText).toContain(JSON.stringify(rows, null, 2));
    expect(detailText).toContain(output);
    expect(document.querySelector("details")).not.toHaveAttribute("open");
  });

  it.each([
    { data: [{ name: "First" }], output: undefined },
    { data: undefined, output: '{"name":"First"}' },
  ])("folds raw arrays and JSON without discarding their content", (result) => {
    render(<BuiltinMossworkUiFallback {...props(result)} />);
    const details = document.querySelector("details");
    expect(details).not.toHaveAttribute("open");
    expect(details?.querySelector("pre")?.textContent).toContain("First");
  });

  it("preserves fallback text when structured data has no original output", () => {
    const textFallback = "All records processed successfully.";
    render(
      <BuiltinMossworkUiFallback
        {...props({ data: { count: 5 }, textFallback })}
      />,
    );
    expect(document.querySelector("details pre")?.textContent).toBe(
      textFallback,
    );
  });

  it("does not show silent plugin results", () => {
    const { container } = render(
      <BuiltinMossworkUiFallback {...props({ data: { silent: true } })} />,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it("keeps arguments and complete output behind the summary toggle", async () => {
    const user = userEvent.setup();
    const output = "Completed successfully\n" + "Full output\n".repeat(50);
    render(
      <DefaultToolRenderer
        {...props({ args: { command: "echo hello" }, output })}
      />,
    );
    const toggle = screen.getByRole("button", { name: /Run command/ });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(document.querySelectorAll("pre")).toHaveLength(0);
    await user.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(
      [...document.querySelectorAll("pre")].map((item) => item.textContent),
    ).toContain(output);
    expect(screen.getByText(/echo hello/)).toBeInTheDocument();
  });

  it("preserves permission choices and the selected runner", async () => {
    const user = userEvent.setup();
    const select = vi.fn();
    render(
      <DefaultToolRenderer
        {...props({
          toolName: "acp_runner",
          displayName: "External Agent",
          args: { runner: "worker" },
          output:
            "[permission_required] Access workspace\n- Allow once (id=allow_once)",
          onAcpPermissionSelect: select,
        })}
      />,
    );
    await user.click(screen.getByRole("button", { name: /External Agent/ }));
    await user.click(screen.getByRole("button", { name: "Allow once" }));
    expect(select).toHaveBeenCalledWith(
      expect.stringContaining('runner="worker"'),
    );
    expect(select).toHaveBeenCalledWith(
      expect.stringContaining('message="allow_once"'),
    );
  });

  it("keeps generated media visible when details are folded", () => {
    render(
      <DefaultToolRenderer
        {...props({
          toolName: "generate_image",
          agentId: "agent-1",
          output: JSON.stringify({
            type: "image_gen_tool_result",
            images: [{ path: "generated/a.png", mediaType: "image/png" }],
          }),
        })}
      />,
    );
    expect(document.querySelector("img")?.getAttribute("src")).toContain(
      "generated%2Fa.png",
    );
    expect(screen.getByRole("button", { name: /Run command/ })).toHaveAttribute(
      "aria-expanded",
      "false",
    );
  });
});

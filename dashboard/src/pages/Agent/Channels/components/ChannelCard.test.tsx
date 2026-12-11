import type { ComponentProps } from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ChannelCard } from "./ChannelCard";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

function renderCard(extra: Partial<ComponentProps<typeof ChannelCard>> = {}) {
  const onClick = vi.fn();
  const onToggleEnabled = vi.fn();
  render(
    <ChannelCard
      channelKey="telegram"
      enabled={false}
      hasChannel
      isHover={false}
      onClick={onClick}
      onToggleEnabled={onToggleEnabled}
      onMouseEnter={vi.fn()}
      onMouseLeave={vi.fn()}
      {...extra}
    />,
  );
  return { onClick, onToggleEnabled };
}

describe("channel directory controls", () => {
  it("opens configuration with the keyboard", async () => {
    const user = userEvent.setup();
    const { onClick, onToggleEnabled } = renderCard();
    const button = screen.getByRole("button", {
      name: "channels.label_telegram",
    });
    button.focus();
    await user.keyboard("{Enter}");
    expect(onClick).toHaveBeenCalledOnce();
    expect(onToggleEnabled).not.toHaveBeenCalled();
  });

  it("toggles enablement without opening configuration", async () => {
    const user = userEvent.setup();
    const { onClick, onToggleEnabled } = renderCard();
    await user.click(
      screen.getByRole("switch", { name: "channels.label_telegram" }),
    );
    expect(onToggleEnabled).toHaveBeenCalledWith("telegram", true);
    expect(onClick).not.toHaveBeenCalled();
  });

  it("keeps unconfigured channels disabled until configuration is opened", async () => {
    const user = userEvent.setup();
    const { onClick, onToggleEnabled } = renderCard({ hasChannel: false });
    expect(screen.getByRole("switch")).toBeDisabled();
    await user.click(
      screen.getByRole("button", { name: "channels.label_telegram" }),
    );
    expect(onClick).toHaveBeenCalledOnce();
    expect(onToggleEnabled).not.toHaveBeenCalled();
  });

  it("shows runtime connection failure for an enabled channel", () => {
    renderCard({
      enabled: true,
      runtime: { connected: false, error: "Connection lost" },
    });
    expect(screen.getByText("channels.disconnected")).toBeInTheDocument();
    expect(screen.queryByText("channels.connected")).not.toBeInTheDocument();
    expect(screen.getByRole("switch")).toHaveAttribute("aria-checked", "true");
  });
});

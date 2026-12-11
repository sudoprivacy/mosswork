import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { MossworkUser } from "../api/modules/auth";
import AvatarDropdown from "./AvatarDropdown";

const mocks = vi.hoisted(() => ({
  navigate: vi.fn(),
  setPreference: vi.fn(),
  available: false,
}));

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: "en" } }),
}));
vi.mock("react-router-dom", () => ({ useNavigate: () => mocks.navigate }));
vi.mock("../hooks/useUserRole", () => ({ useUserRole: () => "admin" }));
vi.mock("../hooks/useIsMobile", () => ({ useIsMobile: () => false }));
vi.mock("../context/LayoutModeContext", () => ({
  useLayoutMode: () => ({ layoutMode: "minimal", setLayoutMode: vi.fn() }),
}));
vi.mock("../context/DesktopWorkspaceContext", () => ({
  useDesktopWorkspace: () => ({ available: mocks.available }),
}));
vi.mock("../context/ThemeContext", () => ({
  useTheme: () => ({
    preference: "system",
    setPreference: mocks.setPreference,
  }),
}));
vi.mock("../hooks/useAuthImageSrc", () => ({
  useAuthImageSrc: () => ({ src: "", loadState: "idle" }),
}));

const user = {
  username: "ada",
  display_name: "Ada Lovelace",
  role: "admin",
  permissions: ["update"],
} as MossworkUser;

beforeEach(() => {
  vi.clearAllMocks();
  mocks.available = false;
});

describe("account panel", () => {
  it("opens the compact account button with the keyboard and preserves theme controls", async () => {
    const events = userEvent.setup();
    render(<AvatarDropdown user={user} placement="sidebar" compact />);
    const trigger = screen.getByRole("button", { name: "Ada Lovelace" });
    await events.tab();
    expect(trigger).toHaveFocus();
    await events.keyboard("{Enter}");

    const panel = await screen.findByRole("dialog", {
      name: "account.settings",
    });
    expect(trigger).toHaveAttribute("aria-expanded", "true");
    expect(within(panel).getByText("@ada")).toBeInTheDocument();
    expect(
      within(panel).getByRole("button", { name: "header.themeSystem" }),
    ).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(
      within(panel).getByRole("button", { name: "header.themeDark" }),
    );
    expect(mocks.setPreference).toHaveBeenCalledWith("dark");
  });

  it("closes the panel before opening navigation customization", async () => {
    const customize = vi.fn();
    const beforeOpen = vi.fn();
    render(
      <AvatarDropdown
        user={user}
        placement="sidebar"
        onCustomizeNav={customize}
        onBeforeOpenSettings={beforeOpen}
      />,
    );
    const trigger = screen.getByRole("button", { name: "Ada Lovelace" });
    fireEvent.click(trigger);
    const panel = await screen.findByRole("dialog", {
      name: "account.settings",
    });
    fireEvent.click(
      within(panel).getByRole("button", { name: "nav.customize" }),
    );
    await waitFor(() => expect(customize).toHaveBeenCalledOnce());
    expect(beforeOpen).toHaveBeenCalledOnce();
    expect(trigger).toHaveAttribute("aria-expanded", "false");
  });

  it("keeps device navigation available on Web and hides it in the desktop runtime", async () => {
    const view = render(<AvatarDropdown user={user} placement="sidebar" />);
    fireEvent.click(screen.getByRole("button", { name: "Ada Lovelace" }));
    const panel = await screen.findByRole("dialog", {
      name: "account.settings",
    });
    fireEvent.click(
      within(panel).getByRole("button", { name: "devices.title" }),
    );
    expect(mocks.navigate).toHaveBeenCalledWith("/devices");
    mocks.available = true;
    view.rerender(<AvatarDropdown user={user} placement="sidebar" />);
    fireEvent.click(screen.getByRole("button", { name: "Ada Lovelace" }));
    const desktopPanel = await screen.findByRole("dialog", {
      name: "account.settings",
    });
    expect(
      within(desktopPanel).queryByRole("button", { name: "devices.title" }),
    ).not.toBeInTheDocument();
  });
});

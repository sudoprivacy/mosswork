import { useState } from "react";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";
import Sidebar from "./Sidebar";
import { ConversationNavigationProvider } from "./ConversationNavigation";

const preferences = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("../api/modules/preferences", () => ({ preferencesApi: preferences }));
vi.mock("../components/AvatarDropdown", () => ({ default: () => null }));
vi.mock("../components/BrandLockup", () => ({ default: () => null }));
vi.mock("./SidebarNavCustomizer", () => ({ default: () => null }));
vi.mock("../hooks/useCurrentUser", () => ({
  useCurrentUser: () => ({ id: 1, role: "admin", permissions: ["*"] }),
  useSetCurrentUser: () => vi.fn(),
}));
vi.mock("../hooks/useUserRole", () => ({ useUserRole: () => "admin" }));
vi.mock("../hooks/useUpdateStatus", () => ({
  useUpdateStatus: () => ({ hasUpdate: false }),
}));
vi.mock("../hooks/useServerCapabilities", () => ({
  useServerCapabilities: () => ({ mobileEnabled: false }),
}));
vi.mock("../context/LayoutModeContext", () => ({
  useLayoutMode: () => ({ layoutMode: "classic" }),
}));
vi.mock("../pages/Chat/hooks/useChatSidebarState", () => ({
  useChatSidebarOpen: () => [true, vi.fn()],
}));
vi.mock("../pages/Chat/components/ChatSidebarPanel", () => ({
  EXPAND_CHAT_RAIL_EVENT: "expand-chat",
}));
vi.mock("../pages/Messaging/hooks/CommunicationContext", () => ({
  useCommunication: () => ({
    state: { directoryName: "Company", conversations: {} },
  }),
}));

function Workspace({
  mobile = false,
  collapsed = false,
  onToggle = () => {},
}: {
  mobile?: boolean;
  collapsed?: boolean;
  onToggle?: () => void;
}) {
  const [host, setHost] = useState<HTMLElement | null>(null);
  const location = useLocation();
  return (
    <>
      <nav ref={setHost} aria-label="Primary" />
      <aside data-testid="sidebar">
        <Sidebar
          selectedKey="chat"
          collapsed={collapsed}
          onToggle={onToggle}
          isMobile={mobile}
          topNavHost={mobile ? null : host}
        />
      </aside>
      <output data-testid="location">{location.pathname}</output>
    </>
  );
}

function mount(mobile = false, collapsed = false, onToggle?: () => void) {
  render(
    <MemoryRouter initialEntries={["/chat/expert/thread"]}>
      <ConversationNavigationProvider>
        <Workspace mobile={mobile} collapsed={collapsed} onToggle={onToggle} />
      </ConversationNavigationProvider>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  localStorage.clear();
  preferences.get.mockResolvedValue({ sidebar_nav: null });
});

it("moves primary navigation into the header and restores the last chat", async () => {
  mount();
  const header = within(screen.getByRole("navigation", { name: "Primary" }));
  expect(header.getByRole("button", { name: "nav.chat" })).toBeVisible();
  expect(
    within(screen.getByTestId("sidebar")).queryByText("nav.chat"),
  ).toBeNull();
  expect(screen.getByRole("button", { name: "nav.connectors" })).toBeVisible();
  fireEvent.click(header.getByRole("button", { name: "Company" }));
  expect(screen.getByTestId("location")).toHaveTextContent("/contacts");
  fireEvent.click(header.getByRole("button", { name: "nav.chat" }));
  expect(screen.getByTestId("location")).toHaveTextContent(
    "/chat/expert/thread",
  );
});

it("preserves hidden navigation preferences when populating the header", async () => {
  preferences.get.mockResolvedValue({
    sidebar_nav: { groups: [], items: [{ key: "experts", hidden: true }] },
  });
  mount();
  await waitFor(() => expect(screen.queryByText("nav.experts")).toBeNull());
  expect(screen.getByRole("button", { name: "nav.chat" })).toBeVisible();
});

it("keeps primary navigation in the mobile drawer", () => {
  mount(true);
  expect(
    within(screen.getByRole("navigation", { name: "Primary" })).queryByRole(
      "button",
    ),
  ).toBeNull();
  expect(
    within(screen.getByTestId("sidebar")).getByRole("button", {
      name: "nav.chat",
    }),
  ).toBeVisible();
});

it("makes closed mobile navigation inert and hides it from assistive technology", () => {
  mount(true, true);
  const drawer = document.getElementById("mosswork-mobile-navigation");
  expect(drawer).toHaveAttribute("inert");
  expect(drawer).toHaveAttribute("aria-hidden", "true");
  expect(screen.queryByRole("button", { name: "nav.chat" })).toBeNull();
});

it("lets the mobile close control toggle navigation", () => {
  const onToggle = vi.fn();
  mount(true, false, onToggle);
  expect(
    document.getElementById("mosswork-mobile-navigation"),
  ).not.toHaveAttribute("inert");
  fireEvent.click(screen.getByRole("button", { name: "nav.collapseSidebar" }));
  expect(onToggle).toHaveBeenCalledOnce();
});

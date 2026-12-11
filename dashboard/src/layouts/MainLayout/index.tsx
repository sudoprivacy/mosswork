import { Layout } from "antd";
import { lazy, Suspense, useEffect, useState, useCallback } from "react";
import { Routes, Route, useLocation } from "react-router-dom";
import Sidebar from "../Sidebar";
import WorkbenchHeader from "../WorkbenchHeader";
import Header from "../Header";
import RailEdgeControl from "../../components/RailEdgeControl";
import PageLoading from "../../components/PageLoading";
import { ServiceRestartProvider } from "../../context/ServiceRestartContext";
import { BackupOperationProvider } from "../../context/BackupOperationContext";
import PwaUpdatePrompt from "../../components/PwaUpdatePrompt";
import ClientConfigUpdatePrompt from "../../components/ClientConfigUpdatePrompt";
import { PwaAutoPrompt } from "../../components/PwaInstallPrompt";
import {
  routeConfigs,
  resolveSelectedKey,
  FULLSCREEN_PATHS,
  MOBILE_FULLSCREEN_PATHS,
  SELF_HEADER_PATHS,
  isWorkbenchPath,
} from "../../routes";
import { CHAT_HISTORY_RAIL_ID, isChatPath } from "../chatHistoryRail";
import { useIsMobile } from "../../hooks/useIsMobile";
import { useKeyboardOffset } from "../../hooks/useKeyboardOffset";
import { useChatSidebarOpen } from "../../pages/Chat/hooks/useChatSidebarState";
import { EXPAND_CHAT_RAIL_EVENT } from "../../pages/Chat/components/ChatSidebarPanel";
import RequirePermission from "../../components/RequirePermission";
import PrivateExpertBoundary from "../../components/PrivateExpertBoundary";
import { routeNeedsPermission } from "../../utils/permissions";
import { useLayoutMode } from "../../context/LayoutModeContext";
import { useDashboardPushToast } from "../../hooks/useDashboardPushToast";
import { useCurrentUser } from "../../hooks/useCurrentUser";
import { isConversationPath } from "../ConversationNavigation";
import ConversationRoutes from "../ConversationRoutes";

const Chat = lazy(() => import("../../pages/Chat"));
const WorkbenchPage = lazy(() => import("../../pages/Control/Workbench"));

const { Content } = Layout;

const SIDEBAR_COLLAPSED_KEY = "mosswork:sidebar:collapsed";
const CHAT_NAV_COLLAPSED_KEY = "mosswork:chat-nav:collapsed";

function getSavedCollapsed(
  key = SIDEBAR_COLLAPSED_KEY,
  defaultCollapsed = false,
): boolean {
  try {
    const saved = localStorage.getItem(key);
    if (saved !== null) return saved === "true";
  } catch {
    // localStorage may be unavailable (e.g. private browsing restrictions)
  }
  return defaultCollapsed;
}

/**
 * Chat route wrapper. Intentionally does NOT key on threadId — switching
 * conversations updates URL params only; chatStore + useChat load history
 * per thread without remounting the whole page.
 */
function ChatWithKey() {
  return (
    <PrivateExpertBoundary>
      <Chat />
    </PrivateExpertBoundary>
  );
}

export default function MainLayout() {
  const location = useLocation();
  const currentPath = location.pathname;
  const user = useCurrentUser();
  const isConversationRoute = isConversationPath(currentPath);
  const selectedKey = resolveSelectedKey(currentPath);
  const isMobile = useIsMobile();
  const { layoutMode } = useLayoutMode();
  useDashboardPushToast();
  useKeyboardOffset();
  const isMinimalLayout = layoutMode === "minimal";
  const isFullscreen =
    FULLSCREEN_PATHS.has(currentPath) ||
    [...FULLSCREEN_PATHS].some((p) => currentPath.startsWith(p + "/")) ||
    (isMobile && MOBILE_FULLSCREEN_PATHS.has(currentPath));
  const onWorkbench = isWorkbenchPath(currentPath);
  const isChatRoute = isChatPath(currentPath);
  const hasSeparateChatNav = isChatRoute && !isMinimalLayout;

  const [navCollapsed, setCollapsed] = useState(() => getSavedCollapsed());
  const [chatNavCollapsed, setChatNavCollapsed] = useState(() =>
    getSavedCollapsed(CHAT_NAV_COLLAPSED_KEY, true),
  );
  const collapsed =
    !isMobile && hasSeparateChatNav ? chatNavCollapsed : navCollapsed;
  const [topNavHost, setTopNavHost] = useState<HTMLElement | null>(null);
  const [, setChatSidebarOpen] = useChatSidebarOpen();
  const [workbenchMounted, setWorkbenchMounted] = useState(() => onWorkbench);

  useEffect(() => {
    if (onWorkbench) {
      setWorkbenchMounted(true);
    }
  }, [onWorkbench]);

  const persistNavCollapsed = useCallback(
    (next: boolean) => {
      const chatNav = !isMobile && hasSeparateChatNav;
      if (chatNav) {
        setChatNavCollapsed(next);
      } else {
        setCollapsed(next);
      }
      try {
        localStorage.setItem(
          chatNav ? CHAT_NAV_COLLAPSED_KEY : SIDEBAR_COLLAPSED_KEY,
          String(next),
        );
      } catch {
        /* ignore */
      }
    },
    [hasSeparateChatNav, isMobile],
  );

  /** Mobile header / overlay: simple nav toggle. */
  const toggleCollapsed = useCallback(() => {
    persistNavCollapsed(!collapsed);
  }, [collapsed, persistNavCollapsed]);

  // When switching to mobile, always collapse; restore saved preference on desktop
  useEffect(() => {
    if (isMobile) {
      setCollapsed(true);
    } else {
      setCollapsed(getSavedCollapsed());
    }
  }, [isMobile]);

  // On mobile, collapse sidebar when navigating to a new page
  useEffect(() => {
    if (isMobile) {
      setCollapsed(true);
    }
  }, [currentPath, isMobile]);

  // Listen for custom event from ChatPage mobile header to toggle the global
  // navigation sidebar (since the global Header is hidden on mobile fullscreen).
  useEffect(() => {
    const handler = toggleCollapsed;
    window.addEventListener("mosswork:toggle-nav", handler);
    return () => window.removeEventListener("mosswork:toggle-nav", handler);
  }, [toggleCollapsed]);

  // Chat history opens independently of the workspace navigation.
  // Minimal layout has no second rail — Sidebar handles records pane itself.
  useEffect(() => {
    if (isMinimalLayout) return;
    const handler = () => {
      setChatSidebarOpen(true);
    };
    window.addEventListener(EXPAND_CHAT_RAIL_EVENT, handler);
    return () => window.removeEventListener(EXPAND_CHAT_RAIL_EVENT, handler);
  }, [isMinimalLayout, setChatSidebarOpen]);

  const routeElements = routeConfigs.map((rc) => {
    let el = rc.useWrapper ? <ChatWithKey /> : rc.element;
    if (!rc.useWrapper && routeNeedsPermission(rc.path)) {
      el = <RequirePermission>{el}</RequirePermission>;
    }
    return <Route key={rc.path} path={rc.path} element={el} />;
  });
  const routes = isConversationRoute ? (
    <ConversationRoutes key={user?.id}>{routeElements}</ConversationRoutes>
  ) : (
    <Suspense fallback={<PageLoading />}>
      <Routes>{routeElements}</Routes>
    </Suspense>
  );

  useEffect(() => {
    document.documentElement.classList.toggle(
      "mosswork-chat-open",
      isChatRoute,
    );
    return () => {
      document.documentElement.classList.remove("mosswork-chat-open");
    };
  }, [isChatRoute]);

  return (
    <ServiceRestartProvider>
      <BackupOperationProvider>
        <div
          style={{
            height: "100%",
            boxSizing: "border-box",
            /* iOS PWA landscape sides. Top is owned by Header (#664/#746),
               bottom is handled per-surface. */
            paddingLeft: "env(safe-area-inset-left, 0px)",
            paddingRight: "env(safe-area-inset-right, 0px)",
            display: "flex",
            flexDirection: "column",
            background: isChatRoute
              ? "var(--fn-bg-elevated, #fff)"
              : "var(--fn-bg-primary)",
            transition: "background var(--fn-transition)",
            overflow: "hidden",
          }}
        >
          {!isMobile && <WorkbenchHeader onNavMount={setTopNavHost} />}
          <div style={{ display: "flex", flex: 1, minHeight: 0, minWidth: 0 }}>
            {/* Mobile overlay backdrop */}
            {isMobile && !collapsed && (
              <div
                onClick={toggleCollapsed}
                style={{
                  position: "fixed",
                  inset: 0,
                  background: "rgba(0, 0, 0, 0.40)",
                  zIndex: 99,
                }}
              />
            )}

            <div
              style={{
                position: "relative",
                flexShrink: 0,
                alignSelf: "stretch",
                display: "flex",
                minHeight: 0,
              }}
            >
              <Sidebar
                selectedKey={selectedKey}
                collapsed={collapsed}
                onToggle={toggleCollapsed}
                isMobile={isMobile}
                topNavHost={isMobile ? null : topNavHost}
              />
              {!isMobile && (
                <RailEdgeControl
                  expanded={!collapsed}
                  onToggle={toggleCollapsed}
                  side="end"
                />
              )}
            </div>

            <div
              style={{
                flex: 1,
                minWidth: 0,
                minHeight: 0,
                display: "flex",
                flexDirection: "column",
                overflow: "hidden",
              }}
            >
              <div
                style={{
                  display: "flex",
                  flex: 1,
                  minHeight: 0,
                  minWidth: 0,
                  overflow: "hidden",
                }}
              >
                {isConversationRoute && !isMinimalLayout && (
                  <div
                    id={CHAT_HISTORY_RAIL_ID}
                    style={{
                      flexShrink: 0,
                      display: isChatRoute ? "flex" : "none",
                      alignSelf: "stretch",
                      minHeight: 0,
                      height: "100%",
                      position: "relative",
                    }}
                  />
                )}

                {/* Right column: mobile header (if any) + page content */}
                <div
                  style={{
                    flex: 1,
                    minWidth: 0,
                    minHeight: 0,
                    display: "flex",
                    flexDirection: "column",
                    overflow: "hidden",
                  }}
                >
                  {isMobile &&
                    !(
                      SELF_HEADER_PATHS.has(currentPath) ||
                      [...SELF_HEADER_PATHS].some((p) =>
                        currentPath.startsWith(p + "/"),
                      )
                    ) && (
                      <Header
                        selectedKey={selectedKey}
                        collapsed={collapsed}
                        onToggle={toggleCollapsed}
                        isMobile={isMobile}
                      />
                    )}

                  <Layout
                    style={{
                      background: "transparent",
                      flex: 1,
                      display: "flex",
                      flexDirection: "column",
                      overflow: "hidden",
                      minWidth: 0,
                      minHeight: 0,
                    }}
                  >
                    <Content
                      className="page-container"
                      style={{
                        background: isChatRoute
                          ? "var(--fn-bg-elevated, #fff)"
                          : "var(--fn-bg-layout)",
                        transition: "background var(--fn-transition)",
                        flex: 1,
                        overflow: "hidden",
                        display: "flex",
                        flexDirection: "column",
                        minHeight: 0,
                      }}
                    >
                      <PwaUpdatePrompt />
                      <ClientConfigUpdatePrompt />
                      <PwaAutoPrompt />

                      {workbenchMounted && (
                        <div
                          style={{
                            flex: 1,
                            minHeight: 0,
                            overflow: "hidden",
                            display: onWorkbench ? "flex" : "none",
                            flexDirection: "column",
                          }}
                        >
                          <RequirePermission>
                            <Suspense fallback={<PageLoading />}>
                              <WorkbenchPage isVisible={onWorkbench} />
                            </Suspense>
                          </RequirePermission>
                        </div>
                      )}

                      {/* Keep Routes mounted when visiting Workbench so leaving/re-entering
                  does not remount every lazy page (lag + lost UI state). */}
                      <div
                        style={{
                          flex: 1,
                          minHeight: 0,
                          overflow: "hidden",
                          display: onWorkbench ? "none" : "flex",
                          flexDirection: "column",
                        }}
                      >
                        {isFullscreen ? (
                          <div
                            style={{
                              flex: 1,
                              minHeight: 0,
                              overflow: "hidden",
                              display: "flex",
                              flexDirection: "column",
                            }}
                          >
                            {routes}
                          </div>
                        ) : (
                          <div className="page-content">{routes}</div>
                        )}
                      </div>
                    </Content>
                  </Layout>
                </div>
              </div>
            </div>
          </div>
        </div>
      </BackupOperationProvider>
    </ServiceRestartProvider>
  );
}

import ErrorDiagnostics from "./ErrorDiagnostics";
import ExecutionNodes from "./ExecutionNodes";
import { useTranslation } from "react-i18next";
import { Navigate, useSearchParams } from "react-router-dom";
import {
  Archive,
  Lock,
  RefreshCw,
  ShieldCheck,
  Variable,
  Activity,
  Server,
} from "lucide-react";
import EnvironmentsPage from "../Environments";
import { ObservabilitySettingsPanel } from "../Observability";
import BackupRestorePanel from "../BackupRestore";
import { HttpsSettingsPanel } from "../HttpsSettings";
import UpdateConfig from "./UpdateConfig";
import CaptchaSettingsPanel from "./CaptchaSettings";
import PageShell from "../../../layouts/PageShell";
import TabBar, { type TabBarItem } from "../../../components/TabLabel/TabBar";
import tabStyles from "./tabContent.module.less";
import ForbiddenPage from "../../../components/ForbiddenPage";
import { useGatedSearchTabs } from "../../../hooks/useGatedSearchTabs";
import { ADVANCED_TAB_PERMISSIONS } from "../../../utils/permissions";

type TabKey =
  | "env-vars"
  | "observability"
  | "execution-nodes"
  | "backup"
  | "https"
  | "updates"
  | "captcha";

const TABS: TabBarItem<TabKey>[] = [
  { key: "env-vars", labelKey: "nav.environments", icon: Variable },
  { key: "observability", labelKey: "nav.observability", icon: Activity },
  { key: "execution-nodes", labelKey: "executionNodes.title", icon: Server },
  { key: "backup", labelKey: "nav.backupRestore", icon: Archive },
  { key: "https", labelKey: "nav.https", icon: Lock },
  { key: "captcha", labelKey: "nav.loginCaptcha", icon: ShieldCheck },
  { key: "updates", labelKey: "nav.checkUpdates", icon: RefreshCw },
];

function parseTab(raw: string | null): TabKey {
  if (
    raw === "observability" ||
    raw === "execution-nodes" ||
    raw === "backup" ||
    raw === "https" ||
    raw === "updates" ||
    raw === "captcha"
  ) {
    return raw;
  }
  return "env-vars";
}

export default function AdvancedSettingsPage() {
  const { t } = useTranslation();
  const [searchParams] = useSearchParams();
  const { user, allowedTabs, activeTab, forbidden, selectTab } =
    useGatedSearchTabs({
      tabs: TABS,
      tabPermissions: ADVANCED_TAB_PERMISSIONS,
      parseTab,
      querylessKey: "env-vars",
    });

  const moved = searchParams.get("tab");
  if (moved === "voice" || moved === "search") {
    return <Navigate to={`/admin/models?tab=${moved}`} replace />;
  }
  if (moved === "bridge") {
    return <Navigate to="/bridge" replace />;
  }

  if (forbidden) return <ForbiddenPage />;

  const renderTab = () => {
    switch (activeTab) {
      case "env-vars":
        return <EnvironmentsPage />;
      case "execution-nodes":
        return user?.role === "admin" ? <ExecutionNodes /> : null;
      case "observability":
        return (
          <>
            <ErrorDiagnostics />
            <ObservabilitySettingsPanel />
          </>
        );
      case "backup":
        return <BackupRestorePanel />;
      case "https":
        return <HttpsSettingsPanel />;
      case "updates":
        return <UpdateConfig />;
      case "captcha":
        return <CaptchaSettingsPanel />;
    }
  };

  return (
    <PageShell.Tabbed
      title={t("pageShell.adminAdvanced.title")}
      subtitle={t("pageShell.adminAdvanced.subtitle")}
      tabBar={
        <TabBar tabs={allowedTabs} activeKey={activeTab} onChange={selectTab} />
      }
    >
      <div className={tabStyles.tabContent}>{renderTab()}</div>
    </PageShell.Tabbed>
  );
}

import CreditBadge from "../components/CreditBadge";
import { FolderOpen } from "lucide-react";
import { useTranslation } from "react-i18next";
import { useNavigate } from "react-router-dom";
import BrandLockup from "../components/BrandLockup";
import { useDesktopWorkspace } from "../context/DesktopWorkspaceContext";
import { DESKTOP_DRAG_REGION_CLASS } from "../utils/desktopChrome";
import styles from "./WorkbenchHeader.module.less";

export default function WorkbenchHeader({
  onNavMount,
}: {
  onNavMount: (element: HTMLElement | null) => void;
}) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { available, state } = useDesktopWorkspace();
  return (
    <header className={`${styles.header} ${DESKTOP_DRAG_REGION_CLASS}`}>
      <div className={styles.brand}>
        <BrandLockup />
      </div>
      <nav
        ref={onNavMount}
        className={styles.navigation}
        aria-label={t("workbenchUi.navigation")}
      />
      <CreditBadge />
      {available && (
        <button
          type="button"
          className={styles.workspace}
          onClick={() => navigate("/settings/workspace")}
          title={state?.path || t("devices.workspaceTitle")}
        >
          <FolderOpen size={16} aria-hidden />
          <span>{state?.path || t("devices.workspaceTitle")}</span>
        </button>
      )}
    </header>
  );
}

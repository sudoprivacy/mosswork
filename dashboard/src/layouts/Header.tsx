import CreditBadge from "../components/CreditBadge";
import { Menu as MenuIcon, X } from "lucide-react";
import PwaInstallPrompt from "../components/PwaInstallPrompt";
import AppVersionBadge from "../components/AppVersionBadge";
import EnterpriseBadge from "../components/EnterpriseBadge";
import BrandLockup from "../components/BrandLockup";
import { useTranslation } from "react-i18next";
import styles from "./Header.module.less";

interface HeaderProps {
  selectedKey?: string;
  collapsed?: boolean;
  onToggle?: () => void;
  isMobile?: boolean;
}

/** Mobile brand and navigation controls share the workbench's visual treatment. */
export default function Header({
  onToggle,
  isMobile,
  collapsed = true,
}: HeaderProps) {
  const { t } = useTranslation();
  if (!isMobile) return null;
  const safeTop = "env(safe-area-inset-top, 0px)";
  return (
    <header
      className={styles.header}
      style={{
        height: `calc(56px + ${safeTop})`,
        padding: `${safeTop} calc(12px + var(--window-controls-inset-end, 0px)) 0 12px`,
        backdropFilter: "none",
        WebkitBackdropFilter: "none",
      }}
    >
      <div className={styles.identity}>
        {onToggle && (
          <button
            type="button"
            className={styles.toggle}
            onClick={onToggle}
            aria-label={t(
              collapsed ? "nav.expandSidebar" : "nav.collapseSidebar",
            )}
            aria-expanded={!collapsed}
            aria-controls="mosswork-mobile-navigation"
          >
            {collapsed ? (
              <MenuIcon size={20} strokeWidth={1.75} aria-hidden />
            ) : (
              <X size={20} strokeWidth={1.75} aria-hidden />
            )}
          </button>
        )}
        <BrandLockup className={styles.brand} />
        <div className={styles.badges}>
          <EnterpriseBadge isMobile />
          <AppVersionBadge isMobile />
        </div>
      </div>
      <div className={styles.actions}>
        <CreditBadge />
        <PwaInstallPrompt compact />
      </div>
    </header>
  );
}

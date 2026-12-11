import { useEffect, useState } from "react";
import { RefreshCw, X } from "lucide-react";
import { useTranslation } from "react-i18next";
import { applyUpdate } from "../../pwa";
import { updateApi } from "../../api/modules/update";
import { isCompanyDesktop } from "../../api/desktopRuntime";
import { useCurrentUser } from "../../hooks/useCurrentUser";
import { userCan } from "../../utils/permissions";
import styles from "../UpdateNotice.module.less";

/**
 * Listens for the "pwa:update-ready" event (dispatched by sw-register.ts) and
 * renders a dismissible banner so the user can choose when to reload.
 * Designed to be mounted once in MainLayout.
 * Enterprise desktop clients receive packages from their administrator and
 * never enter this flow. Browser users need the update permission.
 *
 * When the process is running as a system service (MOSSWORK_SERVICE_MODE is
 * set), clicking the update-now action also triggers a backend service restart so that
 * the new Python package takes effect alongside the new frontend bundle.
 */
export default function PwaUpdatePrompt() {
  const { t } = useTranslation();
  const user = useCurrentUser();
  const canUpdate = !isCompanyDesktop() && userCan(user, "update");
  const [visible, setVisible] = useState(false);
  const [serviceMode, setServiceMode] = useState<string | null>(null);

  useEffect(() => {
    if (!canUpdate) return;
    const handler = () => setVisible(true);
    window.addEventListener("pwa:update-ready", handler);
    return () => window.removeEventListener("pwa:update-ready", handler);
  }, [canUpdate]);

  // Fetch service mode once so we know whether to also restart the backend.
  useEffect(() => {
    if (!canUpdate) return;
    updateApi
      .getUpdateStatus()
      .then((s) => setServiceMode(s.service_mode))
      .catch(() => {});
  }, [canUpdate]);

  if (!canUpdate || !visible) return null;

  const handleUpdate = async () => {
    setVisible(false);
    // If running as a system service, trigger backend restart first.
    // applyUpdate() reloads once after posting SKIP_WAITING.
    if (serviceMode) {
      updateApi.restartService().catch(() => {});
    }
    await applyUpdate();
  };

  const handleDismiss = () => setVisible(false);

  return (
    <div
      className={`${styles.banner} ${styles.floating}`}
      role="alert"
      aria-live="polite"
    >
      <span className={styles.icon}>
        <RefreshCw size={16} strokeWidth={1.75} aria-hidden />
      </span>
      <div className={styles.copy}>
        <span>{t("pwa.updateReady")}</span>
      </div>
      <div className={styles.actions}>
        <button type="button" className={styles.primary} onClick={handleUpdate}>
          {t("pwa.updateNow")}
        </button>
        <button
          type="button"
          className={styles.secondary}
          onClick={handleDismiss}
          aria-label={t("pwa.later")}
        >
          <X size={16} strokeWidth={1.75} aria-hidden />
        </button>
      </div>
    </div>
  );
}

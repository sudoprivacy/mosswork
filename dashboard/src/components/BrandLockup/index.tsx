import { useTranslation } from "react-i18next";
import shubaoMark from "../../assets/shubao-mark.png";
import { PRODUCT_NAME } from "../../utils/branding";
import AppVersionBadge from "../AppVersionBadge";
import EnterpriseBadge from "../EnterpriseBadge";
import styles from "./index.module.less";

interface BrandLockupProps {
  compact?: boolean;
  login?: boolean;
  showEnterprise?: boolean;
  showVersion?: boolean;
  className?: string;
}

/** Split brand mark and wordmark so their proportions can be tuned independently. */
export default function BrandLockup({
  compact = false,
  login = false,
  showEnterprise = false,
  showVersion = false,
  className,
}: BrandLockupProps) {
  const { t } = useTranslation();
  return (
    <div
      className={`${styles.lockup} ${compact ? styles.compact : ""} ${
        className ?? ""
      }`}
    >
      <img
        className={login ? styles.loginMark : styles.mark}
        src={login ? "/shubao-logo.jpg" : shubaoMark}
        alt={login ? t("eventClaim.shubao.brand") : ""}
      />
      {!compact && <span className={styles.wordmark}>{PRODUCT_NAME}</span>}
      {showEnterprise && <EnterpriseBadge />}
      {showVersion && <AppVersionBadge />}
    </div>
  );
}

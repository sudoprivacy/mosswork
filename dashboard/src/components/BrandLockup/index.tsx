import { PRODUCT_NAME, loginLogo, shubaoBrand } from "../../utils/branding";
import AppVersionBadge from "../AppVersionBadge";
import EnterpriseBadge from "../EnterpriseBadge";
import styles from "./index.module.less";

interface BrandLockupProps {
  login?: boolean;
  compact?: boolean;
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
  const standardMark = compact ? "/pwa-192.png" : "/logo_vertical_dark.svg";
  const mark = shubaoBrand
    ? login
      ? loginLogo
      : "/brand-mark.png"
    : standardMark;
  return (
    <div
      className={`${styles.lockup} ${compact ? styles.compact : ""} ${
        className ?? ""
      }`}
    >
      <img
        className={styles.mark}
        data-brand={shubaoBrand ? (login ? "login" : "mark") : undefined}
        src={mark}
        alt=""
        aria-hidden="true"
      />
      {!compact && <span className={styles.wordmark}>{PRODUCT_NAME}</span>}
      {showEnterprise && <EnterpriseBadge />}
      {showVersion && <AppVersionBadge />}
    </div>
  );
}

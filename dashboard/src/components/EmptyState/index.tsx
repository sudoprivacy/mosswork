import { Button, Spin } from "antd";
import { Inbox, AlertCircle } from "lucide-react";
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { MossworkEmptyMascot } from "./MossworkEmptyMascot";
import styles from "./EmptyState.module.less";

interface EmptyStateProps {
  /** Icon element. Overrides the default for the current variant. */
  icon?: ReactNode;
  /** Main title */
  title?: string;
  /** Descriptive subtitle */
  description?: string;
  /** Optional action button text */
  actionLabel?: string;
  /** Optional action button callback */
  onAction?: () => void;
  /**
   * Visual variant:
   * - empty: inbox icon
   * - error: alert icon
   * - mascot: shared mosswork empty mascot (prefer for list/detail empty shells)
   */
  variant?: "empty" | "error" | "mascot";
  className?: string;
}

/**
 * Generic empty/error state placeholder for list and table pages.
 * Provides a consistent visual treatment across the app.
 */
export function EmptyState({
  icon,
  title,
  description,
  actionLabel,
  onAction,
  variant = "empty",
  className,
}: EmptyStateProps) {
  const defaultIcon =
    variant === "error" ? (
      <AlertCircle
        size={40}
        strokeWidth={1.2}
        style={{ color: "var(--fn-color-danger)" }}
      />
    ) : variant === "mascot" ? (
      <MossworkEmptyMascot />
    ) : (
      <Inbox
        size={40}
        strokeWidth={1.2}
        style={{ color: "var(--fn-text-quaternary, #bfbfbf)" }}
      />
    );

  return (
    <div
      className={className}
      style={{
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        justifyContent: "center",
        padding: "24px 16px",
        boxSizing: "border-box",
        gap: 8,
        textAlign: "center",
      }}
    >
      <div style={{ marginBottom: 4 }}>{icon ?? defaultIcon}</div>
      {title && (
        <div
          style={{
            fontSize: 15,
            fontWeight: 600,
            color: "var(--fn-text-primary)",
          }}
        >
          {title}
        </div>
      )}
      {description && (
        <div
          style={{
            fontSize: 13,
            color: "var(--fn-text-tertiary)",
            maxWidth: 320,
            lineHeight: 1.6,
          }}
        >
          {description}
        </div>
      )}
      {actionLabel && onAction && (
        <Button type="primary" onClick={onAction} style={{ marginTop: 8 }}>
          {actionLabel}
        </Button>
      )}
    </div>
  );
}

/** Shared list/detail loading placeholder; refresh overlays stay with their content. */
export function LoadingState() {
  const { t } = useTranslation();
  return (
    <div className={styles.loading} role="status">
      <Spin size="small" />
      <span>{t("common.loading")}</span>
    </div>
  );
}

export { MossworkEmptyMascot } from "./MossworkEmptyMascot";
export { MOSSWORK_EMPTY_MASCOT_SRC } from "../../assets/mascot";

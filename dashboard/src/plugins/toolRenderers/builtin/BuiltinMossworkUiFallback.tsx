import { AlertCircle, CheckCircle2, Clock3 } from "lucide-react";
import { useTranslation } from "react-i18next";
import type { ToolRenderProps } from "../types";
import { isSilentPluginUiData } from "../isPinnedToolUi";
import { builtinToolIcon } from "../../../utils/builtinToolIcons";
import styles from "./ToolResult.module.less";

/** Show structured results even when the owning plugin UI is unavailable. */
export function BuiltinMossworkUiFallback({
  toolName,
  displayName,
  data,
  textFallback,
  status,
  output,
}: ToolRenderProps) {
  const { t } = useTranslation();
  if (isSilentPluginUiData(data)) return null;
  const obj =
    data && typeof data === "object" && !Array.isArray(data)
      ? (data as Record<string, unknown>)
      : null;
  const title =
    (obj && typeof obj.title === "string" && obj.title) ||
    displayName ||
    toolName ||
    t("chatUsage.result");
  const entries = obj
    ? Object.entries(obj).filter(([key]) => key !== "title")
    : [];
  const running = status === "running";
  const failed = status === "error";
  const statusLabel = failed
    ? t("toolFeedback.failed")
    : running
    ? t("common.running")
    : t("common.done");
  const StatusIcon = failed ? AlertCircle : running ? Clock3 : CheckCircle2;
  const ToolIcon = builtinToolIcon(toolName);
  const text =
    textFallback ?? (typeof data === "string" ? data : undefined) ?? output;
  const originalText = output ?? textFallback;

  const structuredText =
    text?.trim().startsWith("{") || text?.trim().startsWith("[");

  return (
    <div
      className={`mosswork-builtin-ui-fallback ${styles.card}`}
      data-mosswork-plugin-ui="builtin-fallback"
      data-status={status}
      aria-busy={running || undefined}
    >
      <div className={styles.header}>
        <span className={styles.icon}>
          <ToolIcon size={16} strokeWidth={1.75} aria-hidden />
        </span>
        <div className={styles.identity}>
          <span className={styles.title}>{title}</span>
          {toolName && <span className={styles.handle}>{toolName}</span>}
        </div>
        <span className={styles.status} data-status={status}>
          <StatusIcon size={12} aria-hidden />
          {statusLabel}
        </span>
      </div>
      <div className={styles.body}>
        {entries.length > 0 && textFallback && (
          <p className={styles.preview}>{textFallback}</p>
        )}
        {entries.length > 0 ? (
          <dl className={styles.fields}>
            {entries.map(([key, value]) => (
              <div key={key}>
                <dt>{key}</dt>
                <dd>
                  {value !== null && typeof value === "object" ? (
                    <details className={styles.details}>
                      <summary>{t("chatUsage.result")}</summary>
                      <pre className={styles.code}>
                        {JSON.stringify(value, null, 2)}
                      </pre>
                    </details>
                  ) : (
                    String(value)
                  )}
                </dd>
              </div>
            ))}
          </dl>
        ) : Array.isArray(data) ? (
          <>
            {textFallback && <p className={styles.preview}>{textFallback}</p>}
            <details className={styles.details}>
              <summary>{t("chatUsage.result")}</summary>
              <pre className={styles.code}>{JSON.stringify(data, null, 2)}</pre>
            </details>
          </>
        ) : text !== undefined && text !== "" ? (
          structuredText ? (
            <details className={styles.details}>
              <summary>{t("chatUsage.result")}</summary>
              <pre className={styles.code}>{text}</pre>
            </details>
          ) : (
            <pre className={styles.code}>{text}</pre>
          )
        ) : data !== undefined && data !== null && typeof data !== "object" ? (
          <pre className={styles.code}>{String(data)}</pre>
        ) : (
          <span className={styles.handle}>{t("tokenUsage.noData")}</span>
        )}
        {(entries.length > 0 || Array.isArray(data)) && originalText && (
          <details className={styles.details}>
            <summary>{t("chatUsage.result")}</summary>
            <pre className={styles.code}>{originalText}</pre>
          </details>
        )}
      </div>
    </div>
  );
}

/**
 * Enterprise review notice — informational modal for enterprise agent chats.
 *
 * Shown once before the employee's first affected send (non-blocking), with a
 * persistent reopen entry in the chat title bar. Pure notice: no consent
 * semantics, no action beyond acknowledgement.
 */
import { Button, Modal, Typography } from "antd";
import { Info } from "lucide-react";
import { useTranslation } from "react-i18next";
import type { ReviewNotice } from "../../../api/modules/agentChat";
import { pickLocale } from "../../../utils/localizedText";

export const REVIEW_NOTICE_READ_KEY = "mosswork:review-notice-read";

function readKey(userId?: number | null, version?: number | null): string {
  const base =
    userId == null || userId <= 0
      ? REVIEW_NOTICE_READ_KEY
      : `${REVIEW_NOTICE_READ_KEY}:${userId}`;
  return version == null ? base : `${base}:v${version}`;
}

export function isReviewNoticeRead(
  userId?: number | null,
  version?: number | null,
): boolean {
  try {
    return localStorage.getItem(readKey(userId, version)) === "1";
  } catch {
    return false;
  }
}

export function markReviewNoticeRead(
  userId?: number | null,
  version?: number | null,
): void {
  try {
    localStorage.setItem(readKey(userId, version), "1");
  } catch {
    // quota / private mode — notice may resurface, which is safe.
  }
}

function formatDate(iso?: string, display?: string): string {
  if (display) return display;
  if (!iso) return "";
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return iso.slice(0, 10);
  return parsed.toLocaleDateString();
}

interface ReviewNoticeModalProps {
  open: boolean;
  notice: ReviewNotice | null;
  onClose: () => void;
}

export default function ReviewNoticeModal({
  open,
  notice,
  onClose,
}: ReviewNoticeModalProps) {
  const { t, i18n } = useTranslation();
  const locale: "zh" | "en" = i18n.language.startsWith("zh") ? "zh" : "en";
  const text =
    (notice && pickLocale(notice.notice ?? {}, locale)) ||
    t(
      "chat.reviewNoticeDefault",
      "这是企业 Agent 对话。经企业授权的管理员可在规定范围内查阅提问和回复，查阅会留痕。",
    );

  return (
    <Modal
      title={
        <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
          <Info size={18} aria-hidden />
          <span>{t("chat.reviewNoticeTitle", "企业对话查阅告知")}</span>
        </div>
      }
      open={open}
      onCancel={onClose}
      width={480}
      footer={
        <Button type="primary" onClick={onClose}>
          {t("chat.reviewNoticeAck", "我知道了")}
        </Button>
      }
      destroyOnHidden
    >
      <div style={{ padding: "8px 0" }}>
        <Typography.Paragraph>{text}</Typography.Paragraph>
        {notice?.effective_at && (
          <Typography.Paragraph type="secondary" style={{ marginBottom: 4 }}>
            {t("chat.reviewNoticeEffectiveAt", "生效时间")}:{" "}
            {formatDate(notice.effective_at, notice.effective_display)}
          </Typography.Paragraph>
        )}
        {notice?.earliest_from && (
          <Typography.Paragraph type="secondary" style={{ marginBottom: 4 }}>
            {t("chat.reviewNoticeEarliestFrom", "历史适用范围")}:{" "}
            {formatDate(notice.earliest_from, notice.earliest_display)}
          </Typography.Paragraph>
        )}
        {notice?.contact && (
          <Typography.Paragraph type="secondary" style={{ marginBottom: 0 }}>
            {t("chat.reviewNoticeContact", "企业联系人")}: {notice.contact}
          </Typography.Paragraph>
        )}
      </div>
    </Modal>
  );
}

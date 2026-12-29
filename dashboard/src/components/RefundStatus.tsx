import { Tooltip } from "antd";
import { Info } from "lucide-react";
import { useTranslation } from "react-i18next";

export type RefundInfo = {
  status: string;
  payout_method: string;
  refund_no: string;
  exceeds_principal?: boolean;
  review_reason?: string | null;
  review_responses?: Partial<
    Record<
      "submit" | "query",
      {
        code?: string | null;
        description?: string | null;
        merchant_match?: boolean | null;
      }
    >
  >;
};

export function RefundReview({ refund }: { refund: RefundInfo }) {
  const { t } = useTranslation();
  const responses = refund.review_responses;
  return (
    <div style={{ overflowWrap: "anywhere" }}>
      <div>{refund.refund_no}</div>
      {(["submit", "query"] as const).map((stage) => {
        const entry = responses?.[stage];
        if (!entry) return null;
        const result = [entry.code, entry.description]
          .filter(Boolean)
          .join(" · ");
        return (
          <div key={stage}>
            {t(
              stage === "submit"
                ? "billingOps.fuiouSubmit"
                : "billingOps.fuiouQuery",
            )}
            {" · "}
            {result || t("billingOps.fuiouNoResponse")}
          </div>
        );
      })}
      {(responses?.submit?.merchant_match === false ||
        responses?.query?.merchant_match === false) && (
        <div>{t("billingOps.fuiouUnverified")}</div>
      )}
      {refund.review_reason === "5019" && (
        <div>{t("billingOps.reviewFundsHint")}</div>
      )}
      <div>{t("billingOps.reviewRefundHint")}</div>
    </div>
  );
}

export default function RefundStatus({
  status,
  refund,
}: {
  status: string;
  refund?: RefundInfo;
}) {
  const { t } = useTranslation();
  const label = t("walletUi.status." + status, { defaultValue: status });
  if (!refund) return <>{label}</>;

  const method = refund.payout_method;
  const original = method === "original";
  let progress = label;
  if (refund.review_reason)
    progress = t("billingOps.refundReview." + refund.review_reason);
  else if (refund.exceeds_principal)
    progress = t("billingOps.exceedsPrincipal");
  else if (method === "reversal") {
    progress = t(
      refund.status === "approved"
        ? "billingOps.reversed"
        : "walletUi.status." + refund.status,
    );
  } else if (refund.status === "approved") {
    progress = t(
      original ? "billingOps.awaitingOriginal" : "billingOps.awaitingOffline",
    );
  } else if (refund.status !== "paid" || status === "paid") {
    progress = t("billingOps.refundStatus." + refund.status);
  }

  return (
    <Tooltip
      trigger={
        window.matchMedia("(pointer: coarse)").matches
          ? "click"
          : ["hover", "focus"]
      }
      title={
        <>
          {!refund.review_reason && <div>{refund.refund_no}</div>}
          <div>
            {t("opsUI.method")} · {t("billingOps.payout." + method)}
          </div>
          {refund.review_reason ? (
            <RefundReview refund={refund} />
          ) : refund.exceeds_principal ? (
            <div>{t("billingOps.staleRequest")}</div>
          ) : refund.status === "requested" && original ? (
            <div>{t("billingOps.notSent")}</div>
          ) : null}
        </>
      }
    >
      <span tabIndex={0} style={{ cursor: "help" }}>
        {progress}{" "}
        <Info size={14} aria-hidden style={{ verticalAlign: "middle" }} />
      </span>
    </Tooltip>
  );
}

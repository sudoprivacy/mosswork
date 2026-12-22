import { Tooltip } from "antd";
import { Info } from "lucide-react";
import { useTranslation } from "react-i18next";

export type RefundInfo = {
  status: string;
  payout_method: string;
  refund_no: string;
  exceeds_principal?: boolean;
};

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
  if (refund.exceeds_principal) progress = t("billingOps.exceedsPrincipal");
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
          <div>{refund.refund_no}</div>
          <div>
            {t("opsUI.method")} · {t("billingOps.payout." + method)}
          </div>
          {refund.exceeds_principal ? (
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

import { Tooltip } from "antd";
import { Info } from "lucide-react";

export default function BillingTermLabel({
  label,
  tip,
}: {
  label: string;
  tip: string;
}) {
  return (
    <span style={{ display: "inline-flex", alignItems: "center", gap: 4 }}>
      {label}
      <Tooltip title={tip} placement="top">
        <Info size={14} aria-label={tip} />
      </Tooltip>
    </span>
  );
}

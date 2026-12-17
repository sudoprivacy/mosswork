import { useState } from "react";
import {
  Button,
  Card,
  DatePicker,
  Descriptions,
  Form,
  Input,
  Popconfirm,
  Space,
  Table,
} from "antd";
import type { Dayjs } from "dayjs";
import { useTranslation } from "react-i18next";
import { FinanceTools } from "./BillingTools";
import { yuan } from "./BillingActions";
import { ChannelReconciliation } from "./ChannelReconciliation";
import { saveDownload } from "../../../api/nativeFileSave";
import { request, requestBlob } from "../../../api/request";
import { apiErrorMessage } from "../../../utils/apiError";
import { message } from "../../../utils/antdMessage";

type Close = {
  month: string;
  marketing_micro_cny: number;
  shadow_cost_micro_cny: number;
  sales_discount_micro_cny: number;
  missing_cost_count: number;
  cash_in_micro_cny: number;
  accounts: number;
  opening_micro_cny: number;
  closing_micro_cny: number;
  revenue_micro_cny: number;
  cost_micro_cny: number;
  gross_profit_micro_cny: number;
  locked_at: number | null;
};
type ImportResult = {
  batch_no: string;
  valid: boolean;
  submitted: boolean;
  rows: { line: number; payment_ref: string; valid: boolean }[];
};

export default function FinanceOperations() {
  const { t } = useTranslation();
  const [period, setPeriod] = useState<Dayjs | null>(null);
  const month = period?.format("YYYY-MM") ?? "";
  const [report, setReport] = useState<Close>();
  const [batch, setBatch] = useState("");
  const [csv, setCsv] = useState("");
  const [validation, setValidation] = useState<ImportResult>();
  const [busy, setBusy] = useState(false);
  async function loadMonth(lock: boolean) {
    if (
      !month ||
      busy ||
      (lock && (report?.month !== month || report.locked_at))
    )
      return;
    setBusy(true);
    try {
      setReport(
        await request<Close>(
          `/admin/finance/month-end${
            lock ? "/lock" : ""
          }?month=${encodeURIComponent(month)}`,
          { method: lock ? "POST" : "GET" },
        ),
      );
    } catch (error) {
      message.error(apiErrorMessage(error, t("billingOps.error")));
    } finally {
      setBusy(false);
    }
  }
  async function submitBatch(dryRun: boolean) {
    setBusy(true);
    try {
      setValidation(
        await request<ImportResult>(
          `/admin/recharge-orders/batch?dry_run=${dryRun}`,
          {
            method: "POST",
            body: JSON.stringify({ batch_no: batch, csv_text: csv }),
          },
        ),
      );
    } catch (error) {
      message.error(apiErrorMessage(error, t("billingOps.error")));
    } finally {
      setBusy(false);
    }
  }
  return (
    <Space direction="vertical" style={{ width: "100%" }}>
      <Card title={t("billingOps.monthEnd")}>
        <Space wrap>
          <DatePicker
            aria-label={t("billingOps.monthEnd")}
            placeholder={t("billingOps.month")}
            picker="month"
            format="YYYY-MM"
            inputReadOnly
            disabled={busy}
            value={period}
            onChange={(value) => {
              setPeriod(value);
              setReport(undefined);
            }}
          />
          <Button
            disabled={!month || busy}
            onClick={() => void loadMonth(false)}
          >
            {t("billingOps.preview")}
          </Button>
          <Button
            disabled={!report || busy}
            onClick={async () => {
              try {
                const blob = await requestBlob(
                  "/admin/finance/export.xlsx?month=" +
                    encodeURIComponent(month),
                );
                await saveDownload(blob, `finance_${month}.xlsx`);
              } catch (error) {
                message.error(apiErrorMessage(error, t("billingOps.error")));
              }
            }}
          >
            {t("billingOps.export")}
          </Button>
          <Popconfirm
            key={month}
            title={month + " · " + t("billingOps.confirmLock")}
            disabled={busy || !report || !!report.locked_at}
            onConfirm={() => loadMonth(true)}
          >
            <Button disabled={busy || !report || !!report.locked_at}>
              {t("billingOps.lock")}
            </Button>
          </Popconfirm>
        </Space>
        {report && (
          <Descriptions
            style={{ marginTop: 16 }}
            items={[
              ...(
                [
                  "opening",
                  "closing",
                  "revenue",
                  "cost",
                  "gross_profit",
                ] as const
              ).map((key) => ({
                key,
                label: t(`billingOps.${key}`),
                children: `¥${(report[`${key}_micro_cny`] / 1000000).toFixed(
                  6,
                )}`,
              })),
              {
                key: "status",
                label: t("billingOps.status"),
                children: t(
                  report.locked_at ? "billingOps.locked" : "billingOps.open",
                ),
              },
            ]}
          />
        )}
      </Card>
      <ChannelReconciliation />
      <Card title={t("billingOps.batch")}>
        <Form layout="vertical" onFinish={() => submitBatch(true)}>
          <Form.Item label={t("billingOps.number")}>
            <Input
              value={batch}
              onChange={(e) => {
                setBatch(e.target.value);
                setValidation(undefined);
              }}
            />
          </Form.Item>
          <Form.Item label={t("billingOps.csv")}>
            <Input.TextArea
              rows={4}
              value={csv}
              placeholder={
                "user_id,principal_cny,bonus_cny,bonus_valid_days,payment_ref,note"
              }
              onChange={(e) => {
                setCsv(e.target.value);
                setValidation(undefined);
              }}
            />
          </Form.Item>
          <Space>
            <Button htmlType="submit" disabled={busy || !batch || !csv}>
              {t("billingOps.validate")}
            </Button>
            <Button
              type="primary"
              disabled={busy || !validation?.valid || validation?.submitted}
              onClick={() => void submitBatch(false)}
            >
              {t("billingOps.submit")}
            </Button>
          </Space>
        </Form>
        {validation && (
          <Table
            rowKey="line"
            size="small"
            dataSource={validation.rows}
            columns={[
              { title: t("billingOps.line"), dataIndex: "line" },
              { title: t("billingOps.ref"), dataIndex: "payment_ref" },
              {
                title: t("billingOps.status"),
                render: (_, row) =>
                  t(
                    !row.valid
                      ? "billingOps.invalid"
                      : validation.submitted
                      ? "billingOps.pending"
                      : "billingOps.valid",
                  ),
              },
            ]}
          />
        )}
      </Card>
      {report && (
        <Space wrap>
          {t("opsUI.cash")} {yuan(report.cash_in_micro_cny)} ·{" "}
          {t("opsUI.marketing")} {yuan(report.marketing_micro_cny)} ·{" "}
          {t("opsUI.discount")} {yuan(report.sales_discount_micro_cny)} ·{" "}
          {t("opsUI.shadow")} {yuan(report.shadow_cost_micro_cny)}
          {report.missing_cost_count > 0 && (
            <strong>
              {t("opsUI.missingCosts")} {report.missing_cost_count}
            </strong>
          )}
        </Space>
      )}
      <FinanceTools />
    </Space>
  );
}

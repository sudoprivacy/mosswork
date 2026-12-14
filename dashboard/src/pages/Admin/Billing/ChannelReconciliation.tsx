import { useState } from "react";
import { Button, Card, Form, Input, Select, Space, Table } from "antd";
import { useTranslation } from "react-i18next";
import { request } from "../../../api/request";
import { apiErrorMessage } from "../../../utils/apiError";
import { message } from "../../../utils/antdMessage";

type Difference = {
  provider_txn_id: string;
  kind: string;
  ledger_micro_cny: number | null;
  channel_micro_cny: number | null;
};
type Report = {
  source?: string;
  ledger_micro_cny?: number;
  channel_micro_cny?: number;
  differences: Difference[];
};
type Values = { day: string; provider: string; statement?: string };

export function ChannelReconciliation() {
  const { t } = useTranslation();
  const [form] = Form.useForm<Values>();
  const [report, setReport] = useState<Report>();
  const [busy, setBusy] = useState(false);
  async function read(upload: boolean) {
    let values: Values;
    try {
      values = await form.validateFields(
        upload ? ["day", "provider", "statement"] : ["day", "provider"],
      );
    } catch {
      return;
    }
    setBusy(true);
    try {
      const search = new URLSearchParams({
        day: values.day,
        provider: values.provider,
      });
      setReport(
        await request<Report>(
          `/admin/payments/reconciliation?${search}`,
          upload
            ? {
                method: "POST",
                body: JSON.stringify({ csv_text: values.statement }),
              }
            : {},
        ),
      );
    } catch (error) {
      message.error(apiErrorMessage(error, t("billingOps.error")));
    } finally {
      setBusy(false);
    }
  }
  const sources = [
    "wechat_native",
    "wechat_h5",
    "alipay_page",
    "alipay_wap",
    "airwallex",
    "stripe",
  ];
  const money = (amount: number | null | undefined) =>
    amount == null ? "—" : `¥${(amount / 1_000_000).toFixed(2)}`;
  return (
    <Card title={t("billingOps.channelReport")}>
      <Form
        form={form}
        layout="vertical"
        initialValues={{ provider: "mock" }}
        onValuesChange={() => setReport(undefined)}
      >
        <Space wrap>
          <Form.Item
            name="day"
            label={t("billingOps.day")}
            rules={[{ required: true }]}
          >
            <Input type="date" />
          </Form.Item>
          <Form.Item
            name="provider"
            label={t("walletPayment.channel")}
            rules={[{ required: true }]}
          >
            <Select
              style={{ minWidth: 180 }}
              options={[
                { value: "mock", label: t("walletPayment.mock") },
                ...sources.flatMap((value) => [
                  {
                    value: "mock:" + value,
                    label: t("walletPayment." + value),
                  },
                  { value, label: t("merchantPayment." + value) },
                ]),
              ]}
            />
          </Form.Item>
        </Space>
        <Form.Item
          name="statement"
          label={t("billingOps.statementCSV")}
          rules={[{ required: true }]}
        >
          <Input.TextArea
            rows={3}
            placeholder="provider_txn_id,kind,amount_cny,currency"
          />
        </Form.Item>
        <Space>
          <Button loading={busy} onClick={() => void read(false)}>
            {t("billingOps.preview")}
          </Button>
          <Button disabled={busy} onClick={() => void read(true)}>
            {t("billingOps.importStatement")}
          </Button>
        </Space>
      </Form>
      {report &&
        (report.source === "awaiting_statement" ? (
          <p>{t("billingOps.awaitStatement")}</p>
        ) : (
          <>
            <p>
              {t("billingOps.booked")} {money(report.ledger_micro_cny)} ·{" "}
              {t("billingOps.received")} {money(report.channel_micro_cny)}
            </p>
            <Table
              dataSource={report.differences}
              rowKey={(row) => row.kind + "/" + row.provider_txn_id}
              size="small"
              columns={[
                { title: t("billingOps.ref"), dataIndex: "provider_txn_id" },
                {
                  title: t("billingOps.booked"),
                  dataIndex: "ledger_micro_cny",
                  render: money,
                },
                {
                  title: t("billingOps.received"),
                  dataIndex: "channel_micro_cny",
                  render: money,
                },
              ]}
            />
          </>
        ))}
    </Card>
  );
}

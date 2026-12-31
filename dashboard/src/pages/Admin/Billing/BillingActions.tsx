import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  Alert,
  Button,
  Descriptions,
  Form,
  Input,
  Modal,
  Popconfirm,
  Select,
  Space,
  Table,
  Typography,
} from "antd";
import { ChevronLeft, ChevronRight, RefreshCw, Search } from "lucide-react";
import { request } from "../../../api/request";
import {
  RefundReview,
  type RefundInfo,
} from "../../../components/RefundStatus";
import { message } from "../../../utils/antdMessage";
import { apiErrorMessage } from "../../../utils/apiError";
import { useServerTimezone } from "../../../hooks/useServerTimezone";
import { formatServerDateTime } from "../../../utils/formatMessageTime";
import { formatMicroCny } from "../../../utils/formatMicroCny";

type Row = Record<string, unknown>;
export const yuan = (v: unknown) =>
  formatMicroCny(v == null ? null : Number(v));

export function Action({
  path,
  title,
  confirm,
  body,
  done,
  danger = false,
}: {
  path: string;
  title: string;
  confirm?: string;
  body?: unknown;
  done: (row: Row) => void;
  danger?: boolean;
}) {
  const { t } = useTranslation();
  const [busy, setBusy] = useState(false);
  return (
    <Popconfirm
      title={confirm ?? t("opsUI.confirm")}
      onConfirm={async () => {
        if (busy) return;
        setBusy(true);
        try {
          const res = await request<Row>("/admin/" + path, {
            method: "POST",
            body: body ? JSON.stringify(body) : undefined,
          });
          done(res);
          if (res.review_reason)
            message.warning(
              t("billingOps.refundReview." + String(res.review_reason)),
            );
          else if (
            path.includes("/pay-original") &&
            res.status === "processing"
          )
            message.info(t("billingOps.refundStatus.processing"));
          else if (path.includes("/pay-original") && res.status === "failed")
            message.error(t("billingOps.refundStatus.failed"));
          else if (res.retried === 0) message.warning(t("opsUI.retryFailed"));
          else message.success(t("opsUI.recovered"));
        } catch (e) {
          message.error(apiErrorMessage(e, t("billingOps.error"), t));
        } finally {
          setBusy(false);
        }
      }}
    >
      <Button size="small" danger={danger} loading={busy}>
        {title}
      </Button>
    </Popconfirm>
  );
}

export type FailedHold = {
  id: number;
  username: string | null;
  model_ref: string;
  amount_cny: string;
  retry_count: number;
  last_error: string | null;
};

export function HoldWriteoff({
  hold,
  done,
}: {
  hold: FailedHold;
  done: () => void;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  async function submit({ reason }: { reason: string }) {
    if (busy) return;
    setBusy(true);
    try {
      const result = await request<{ settled_micro_cny: number }>(
        `/admin/finance/holds/${hold.id}/writeoff`,
        { method: "POST", body: JSON.stringify({ reason: reason.trim() }) },
      );
      if (result.settled_micro_cny === 0)
        message.success(t("billingAdmin.writeoffDone"));
      else message.warning(t("billingAdmin.alreadySettled"));
      setOpen(false);
      done();
    } catch (error) {
      message.error(apiErrorMessage(error, t("billingOps.error"), t));
    } finally {
      setBusy(false);
    }
  }
  return (
    <>
      <Button size="small" danger onClick={() => setOpen(true)}>
        {t("billingAdmin.writeoff")}
      </Button>
      {open && (
        <Modal
          open
          title={t("billingAdmin.writeoff")}
          onCancel={() => !busy && setOpen(false)}
          closable={!busy}
          footer={null}
        >
          <Descriptions size="small" column={1}>
            <Descriptions.Item label={t("billingAdmin.holdNumber")}>
              {hold.id}
            </Descriptions.Item>
            <Descriptions.Item label={t("walletUi.walletUser")}>
              {hold.username || "—"}
            </Descriptions.Item>
            <Descriptions.Item label={t("opsUI.model")}>
              {hold.model_ref}
            </Descriptions.Item>
            <Descriptions.Item label={t("billingAdmin.heldAmount")}>
              ¥{hold.amount_cny}
            </Descriptions.Item>
          </Descriptions>
          <Alert
            type="warning"
            showIcon
            message={t("billingAdmin.writeoffHint")}
          />
          <Form layout="vertical" onFinish={submit} style={{ marginTop: 16 }}>
            <Form.Item
              name="reason"
              label={t("billingAdmin.writeoffReason")}
              rules={[
                {
                  required: true,
                  min: 5,
                  transform: (value?: string) => value?.trim(),
                  message: t("billingAdmin.writeoffReasonRequired"),
                },
              ]}
            >
              <Input.TextArea rows={3} maxLength={500} disabled={busy} />
            </Form.Item>
            <Space style={{ display: "flex", justifyContent: "flex-end" }}>
              <Button disabled={busy} onClick={() => setOpen(false)}>
                {t("common.cancel")}
              </Button>
              <Button htmlType="submit" type="primary" danger loading={busy}>
                {t("billingAdmin.confirmWriteoff")}
              </Button>
            </Space>
          </Form>
        </Modal>
      )}
    </>
  );
}

export function OrderSearch({
  load,
  page,
  more,
}: {
  load: (page: number, filter?: string) => void;
  page: number;
  more: boolean;
}) {
  const { t } = useTranslation();
  const [query, setQuery] = useState("");
  const [channel, setChannel] = useState<string>();
  const [status, setStatus] = useState<string>();
  const search = () =>
    load(
      1,
      new URLSearchParams({
        q: query.trim(),
        channel: channel || "",
        status: status || "",
      }).toString(),
    );
  return (
    <Space wrap style={{ display: "flex", marginTop: 16 }}>
      <Input
        style={{ width: 250 }}
        placeholder={t("opsUI.orderQuery")}
        allowClear
        value={query}
        onChange={(e) => setQuery(e.target.value)}
        onPressEnter={search}
      />
      <Select
        style={{ width: 145 }}
        allowClear
        placeholder={t("opsUI.allChannels")}
        value={channel}
        onChange={setChannel}
        options={["online", "offline", "card", "corporate_batch"].map(
          (value) => ({ value, label: t("opsUI." + value) }),
        )}
      />
      <Select
        style={{ width: 145 }}
        allowClear
        placeholder={t("opsUI.allStatus")}
        value={status}
        onChange={setStatus}
        options={[
          "pending",
          "paid",
          "credited",
          "partially_refunded",
          "refunded",
          "refunding",
          "closed",
          "voided",
        ].map((value) => ({ value, label: t("walletUi.status." + value) }))}
      />
      <Button icon={<Search size={15} />} onClick={search}>
        {t("opsUI.search")}
      </Button>
      {(page > 1 || more) && (
        <>
          <Button
            aria-label={t("opsUI.previous")}
            disabled={page === 1}
            icon={<ChevronLeft size={16} />}
            onClick={() => load(page - 1)}
          />
          {page}
          <Button
            aria-label={t("opsUI.next")}
            disabled={!more}
            icon={<ChevronRight size={16} />}
            onClick={() => load(page + 1)}
          />
        </>
      )}
    </Space>
  );
}
export function Events({
  items,
  page,
  total,
  onPage,
}: {
  items: Row[];
  page?: number;
  total?: number;
  onPage?: (page: number) => void;
}) {
  const { t } = useTranslation();
  const zone = useServerTimezone();
  return (
    <Table
      size="small"
      scroll={{ x: 550 }}
      dataSource={items}
      rowKey={(r) => String(r.provider) + "/" + r.event_id}
      pagination={{
        pageSize: onPage ? 10 : 8,
        hideOnSinglePage: true,
        showSizeChanger: false,
        ...(onPage ? { current: page, total, onChange: onPage } : {}),
      }}
      columns={[
        {
          title: t("opsUI.time"),
          dataIndex: "received_at",
          render: (ts: number) => formatServerDateTime(ts, zone),
        },
        {
          title: t("opsUI.provider"),
          dataIndex: "provider",
          render: (v: string) => t("merchantPayment." + v, { defaultValue: v }),
        },
        { title: t("walletUi.orderNo"), dataIndex: "order_no" },
        { title: t("opsUI.event"), dataIndex: "event_id" },
        { title: t("opsUI.result"), dataIndex: "result" },
      ]}
    />
  );
}
export function OrderActions({
  row,
  reload,
}: {
  row: Row & { refund?: RefundInfo };
  reload: () => void;
}) {
  const { t } = useTranslation();
  const zone = useServerTimezone();
  const [detail, setDetail] = useState<Row>();
  const path = "recharge-orders/" + row.id;
  return (
    <Space wrap>
      <Button
        size="small"
        onClick={() =>
          void request<Row>("/admin/" + path + "/detail")
            .then(setDetail)
            .catch((e) =>
              message.error(apiErrorMessage(e, t("billingOps.error"), t)),
            )
        }
      >
        {t("opsUI.detail")}
      </Button>
      {row.channel === "online" && row.status === "pending" && (
        <Action path={path + "/sync"} title={t("opsUI.sync")} done={reload} />
      )}
      {row.status === "pending" && row.channel === "offline" && (
        <Action
          danger
          path={path + "/void"}
          title={t("opsUI.void")}
          done={reload}
        />
      )}
      {detail && (
        <Modal
          width={760}
          open
          title={String(detail.order_no)}
          footer={null}
          onCancel={() => setDetail(undefined)}
        >
          {row.refund?.review_reason ? (
            <Alert
              type="warning"
              showIcon
              message={t("billingOps.refundReview." + row.refund.review_reason)}
              description={<RefundReview refund={row.refund} />}
              style={{ marginBottom: 16 }}
            />
          ) : String(detail.method).startsWith("fuiou_") &&
            detail.paid_at != null ? (
            <Alert
              type="info"
              showIcon
              message={t("billingOps.fuiouTiming")}
              style={{ marginBottom: 16 }}
            />
          ) : null}
          <Descriptions size="small" column={{ xs: 1, sm: 2 }}>
            {[
              [t("walletUi.walletUser"), detail.username],
              [
                t("opsUI.provider"),
                t("merchantPayment." + detail.method, {
                  defaultValue: t("walletUi.source." + detail.method, {
                    defaultValue: t("opsUI." + detail.channel),
                  }),
                }),
              ],
              [t("opsUI.paid"), yuan(detail.paid_amount_micro_cny)],
              [
                t("billingOps.fuiouPaidAt"),
                detail.paid_at
                  ? formatServerDateTime(Number(detail.paid_at), zone)
                  : null,
              ],
              [t("opsUI.bonus"), yuan(detail.bonus_micro_cny)],
              [t("billingOps.walletDebited"), yuan(detail.refunded_micro_cny)],
              [t("billingOps.ref"), detail.payment_ref],
              [t("opsUI.payer"), detail.payer_name],
              [t("opsUI.note"), detail.note],
              [
                t("opsUI.receipts"),
                (detail.proof_file_ids as string[] | undefined)?.join(", "),
              ],
            ].map(([k, v]) => (
              <Descriptions.Item key={String(k)} label={String(k)}>
                {String(v || "—")}
              </Descriptions.Item>
            ))}
          </Descriptions>
          {Array.isArray(detail.events) && detail.events.length > 0 && (
            <Events items={detail.events} />
          )}
        </Modal>
      )}
    </Space>
  );
}
export function CardActions({ row, reload }: { row: Row; reload: () => void }) {
  const { t } = useTranslation();
  const [report, setReport] = useState<Row>();
  const [replacement, setReplacement] = useState<Row>();
  const path = "cards/" + row.card_no + "/";
  return (
    <Space wrap>
      {["active", "inactive"].includes(String(row.status)) && (
        <Action
          path={path + "freeze"}
          title={t("opsUI.freeze")}
          done={reload}
        />
      )}
      {["frozen", "expired"].includes(String(row.status)) && (
        <>
          <Action
            path={path + "unfreeze"}
            title={t(
              row.status === "expired" ? "opsUI.activate" : "opsUI.unfreeze",
            )}
            done={reload}
          />
          <Action
            danger
            path={path + "replace"}
            title={t("opsUI.replace")}
            confirm={t("opsUI.replaceWarning")}
            done={(value) => {
              setReplacement(value);
              reload();
            }}
          />
        </>
      )}
      <Button
        size="small"
        icon={<RefreshCw size={13} />}
        onClick={() =>
          void request<Row>(
            "/admin/card-batches/" + row.batch_id + "/reconciliation",
          )
            .then(setReport)
            .catch((e) =>
              message.error(apiErrorMessage(e, t("billingOps.error"), t)),
            )
        }
      >
        {t("opsUI.batchReport")}
      </Button>
      {report && (
        <Modal
          open
          title={String(report.batch_no)}
          onCancel={() => setReport(undefined)}
          footer={null}
        >
          <Descriptions column={2}>
            <Descriptions.Item label={t("opsUI.paid")}>
              {yuan(report.received_micro_cny)}
            </Descriptions.Item>
            <Descriptions.Item label={t("opsUI.outstanding")}>
              {yuan(report.outstanding_micro_cny)}
            </Descriptions.Item>
            {Object.entries(report.counts as Record<string, number>).map(
              ([key, n]) => (
                <Descriptions.Item
                  key={key}
                  label={t("walletUi.status." + key, { defaultValue: key })}
                >
                  {n}
                </Descriptions.Item>
              ),
            )}
          </Descriptions>
          {Number(report.outstanding_micro_cny) > 0 && (
            <FinanceReference
              collection
              path={"card-batches/" + row.batch_id + "/collections"}
              done={() => {
                setReport(undefined);
                reload();
              }}
            />
          )}
        </Modal>
      )}
      {replacement && (
        <Modal
          open
          maskClosable={false}
          title={t("opsUI.replace")}
          onCancel={() => setReplacement(undefined)}
          footer={null}
        >
          <Typography.Paragraph copyable>
            {String(replacement.card_no)}
          </Typography.Paragraph>
          <Typography.Paragraph copyable>
            {String(replacement.pin)}
          </Typography.Paragraph>
        </Modal>
      )}
    </Space>
  );
}

export function FinanceReference({
  path,
  collection = false,
  done,
}: {
  path: string;
  collection?: boolean;
  done: () => void;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const label = t(collection ? "opsUI.collection" : "opsUI.redInvoice");
  return (
    <>
      <Button size="small" onClick={() => setOpen(true)}>
        {label}
      </Button>
      <Modal
        open={open}
        title={label}
        destroyOnClose
        onCancel={() => setOpen(false)}
        footer={null}
      >
        <Form
          layout="vertical"
          onFinish={async (v) => {
            if (busy) return;
            setBusy(true);
            try {
              await request("/admin/" + path, {
                method: "POST",
                body: JSON.stringify(v),
              });
              message.success(t("opsUI.recovered"));
              setOpen(false);
              done();
            } catch (e) {
              message.error(apiErrorMessage(e, t("billingOps.error"), t));
            } finally {
              setBusy(false);
            }
          }}
        >
          {collection && (
            <Form.Item
              name="amount_cny"
              label={t("walletUi.amountLabel")}
              rules={[{ required: true, pattern: /^\d+(\.\d{1,2})?$/ }]}
            >
              <Input prefix="¥" inputMode="decimal" />
            </Form.Item>
          )}
          <Form.Item
            name="reference"
            label={t(collection ? "billingOps.ref" : "opsUI.redInvoiceNo")}
            rules={[{ required: true, whitespace: true }]}
          >
            <Input maxLength={180} />
          </Form.Item>
          <Button loading={busy} htmlType="submit" type="primary">
            {label}
          </Button>
        </Form>
      </Modal>
    </>
  );
}

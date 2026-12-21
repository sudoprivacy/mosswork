import { useEffect, useRef, useState } from "react";
import useRequest from "ahooks/es/useRequest";
import { useTranslation } from "react-i18next";
import {
  Alert,
  Button,
  Flex,
  Form,
  Input,
  Modal,
  Select,
  Typography,
  theme,
} from "antd";
import { CircleCheck, Copy, Download, FileArchive } from "lucide-react";
import {
  saveDownloadWithStatus,
  type DownloadStatus,
} from "../../../api/nativeFileSave";
import { request } from "../../../api/request";
import { message } from "../../../utils/antdMessage";
import { apiErrorMessage } from "../../../utils/apiError";
import { copyText } from "../../../utils/copyText";

type CardBatchValues = {
  sales_channel: "direct" | "partner" | "gift";
  partner_id?: number;
  redeem_window_days: number | string;
  bonus_cny?: string;
  face_value_cny: string;
  sale_price_cny: string;
  quantity: string;
  brand_code: string;
};

type CardPartner = { id: number; name: string; discount_ppm: number };

function CardPartnerField() {
  const { t } = useTranslation();
  const { data, loading, error, refresh } = useRequest(() =>
    request<{ items: CardPartner[] }>("/admin/card-batches/partners"),
  );
  const partners = data?.items ?? [];
  return (
    <Form.Item
      name="partner_id"
      preserve={false}
      label={t("opsUI.partner")}
      rules={[
        {
          type: "integer",
          min: 1,
          required: true,
          message: t("opsUI.choosePartner"),
        },
      ]}
      extra={
        loading ? null : error ? (
          <>
            {t("opsUI.partnerLoadFailed")}
            <Button type="link" size="small" onClick={refresh}>
              {t("common.retry")}
            </Button>
          </>
        ) : partners.length ? (
          t("opsUI.partnerPriceHint")
        ) : (
          t("opsUI.noPartners")
        )
      }
    >
      <Select
        showSearch
        allowClear
        optionFilterProp="label"
        loading={loading}
        disabled={!partners.length}
        placeholder={t(loading ? "common.loading" : "opsUI.choosePartner")}
        options={partners.map(({ id, name, discount_ppm }) => ({
          value: id,
          label: `${name} · #${id} · ${discount_ppm / 10_000}%`,
        }))}
      />
    </Form.Item>
  );
}

function CardBatchFields() {
  const { t } = useTranslation();
  return (
    <>
      <Alert type="info" showIcon message={t("opsUI.separate")} />
      <Form.Item name="sales_channel" label={t("opsUI.saleChannel")}>
        <Select
          options={["direct", "partner", "gift"].map((value) => ({
            value,
            label: t("opsUI." + value),
          }))}
        />
      </Form.Item>
      <Form.Item
        noStyle
        shouldUpdate={(a, b) => a.sales_channel !== b.sales_channel}
      >
        {({ getFieldValue }) =>
          getFieldValue("sales_channel") === "partner" && <CardPartnerField />
        }
      </Form.Item>
      <Form.Item
        name="redeem_window_days"
        label={t("opsUI.window")}
        rules={[{ required: true }]}
      >
        <Input type="number" min={1095} />
      </Form.Item>
      <Form.Item name="bonus_cny" label={t("opsUI.bonus")}>
        <Input prefix="¥" inputMode="decimal" />
      </Form.Item>
      <Form.Item
        name="face_value_cny"
        label="面值"
        rules={[{ required: true, message: "请填写面值" }]}
      >
        <Input placeholder="例如 10.00" />
      </Form.Item>
      <Form.Item
        name="sale_price_cny"
        label="售价"
        rules={[{ required: true, message: "请填写售价" }]}
      >
        <Input placeholder="例如 10.00" />
      </Form.Item>
      <Form.Item
        name="quantity"
        label="数量"
        rules={[{ required: true, message: "请填写数量" }]}
      >
        <Input placeholder="例如 1" />
      </Form.Item>
      <Form.Item
        name="brand_code"
        label="品牌码"
        rules={[
          {
            required: true,
            pattern: /^[0-9]{4}$/,
            message: t("billingOps.numericBrand"),
          },
        ]}
      >
        <Input placeholder="例如 1234" />
      </Form.Item>
    </>
  );
}

type CardArchive = {
  blob: Blob;
  name: string;
  password: string;
};

type SaveState = DownloadStatus | "saving" | "failed";

export default function CardIssueModal({
  onClose,
  onIssued,
}: {
  onClose: () => void;
  onIssued: () => void;
}) {
  const { t } = useTranslation();
  const { token } = theme.useToken();
  const [modal, contextHolder] = Modal.useModal();
  const [archive, setArchive] = useState<CardArchive>();
  const [saveState, setSaveState] = useState<SaveState>("saving");
  const [issuing, setIssuing] = useState(false);
  const [exportFailed, setExportFailed] = useState<number>();
  const inFlight = useRef(false);
  const unsaved = saveState === "cancelled" || saveState === "failed";
  const busy = issuing || (!!archive && saveState === "saving");

  useEffect(() => {
    if (!archive && !issuing) return;
    function warnBeforeLeaving(event: BeforeUnloadEvent) {
      event.preventDefault();
      event.returnValue = true;
    }
    window.addEventListener("beforeunload", warnBeforeLeaving);
    return () => window.removeEventListener("beforeunload", warnBeforeLeaving);
  }, [archive, issuing]);

  async function saveArchive(file: CardArchive) {
    setSaveState("saving");
    try {
      setSaveState(await saveDownloadWithStatus(file.blob, file.name));
    } catch {
      setSaveState("failed");
    }
  }

  async function issue(values: CardBatchValues) {
    if (inFlight.current) return;
    inFlight.current = true;
    setIssuing(true);
    let batchId: number | undefined;
    try {
      const created = await request<{ id: number }>("/admin/card-batches", {
        method: "POST",
        body: JSON.stringify(values),
      });
      batchId = created.id;
      const exported = await request<{
        package_b64: string;
        password: string;
      }>(`/admin/card-batches/${batchId}/export`, { method: "POST" });
      const bytes = Uint8Array.from(atob(exported.package_b64), (char) =>
        char.charCodeAt(0),
      );
      const file = {
        blob: new Blob([bytes], { type: "application/zip" }),
        name: `prepaid-cards-${batchId}.zip`,
        password: exported.password,
      };
      setArchive(file);
      void saveArchive(file);
    } catch (error) {
      if (batchId !== undefined) setExportFailed(batchId);
      else
        message.error(apiErrorMessage(error, t("billingOps.issueFailed"), t));
    } finally {
      inFlight.current = false;
      setIssuing(false);
      if (batchId !== undefined) onIssued();
    }
  }

  function requestClose() {
    if (busy) return;
    if (!archive) {
      onClose();
      return;
    }
    modal.confirm({
      title: t(
        unsaved ? "billingOps.archiveUnsaved" : "billingOps.archiveConfirm",
      ),
      content: t("billingOps.archiveCloseWarning"),
      okText: t(unsaved ? "billingOps.closeAnyway" : "billingOps.confirmClose"),
      okButtonProps: { danger: true },
      cancelText: t("billingOps.backToSave"),
      autoFocusButton: "cancel",
      onOk: onClose,
    });
  }

  return (
    <>
      {contextHolder}
      <Modal
        open
        title={
          archive ? (
            <Flex align="center" gap={8}>
              <CircleCheck color={token.colorSuccess} size={20} />
              {t("billingOps.cardsIssued")}
            </Flex>
          ) : (
            t("billingOps.issueCards")
          )
        }
        onCancel={requestClose}
        closable={!busy}
        maskClosable={!busy && !archive}
        keyboard={!busy}
        footer={
          archive || exportFailed ? (
            <Button type="primary" disabled={busy} onClick={requestClose}>
              {t("common.close")}
            </Button>
          ) : null
        }
      >
        {archive ? (
          <Flex vertical gap={20} style={{ marginTop: 16 }}>
            <Alert
              showIcon
              type="warning"
              message={t("billingOps.archiveReminder")}
              description={t("billingOps.archiveWarning")}
            />
            <Flex vertical gap={8}>
              <Typography.Text strong>
                {t("billingOps.archivePassword")}
              </Typography.Text>
              <Flex
                align="center"
                justify="space-between"
                wrap
                gap={8}
                style={{
                  padding: 12,
                  background: token.colorFillQuaternary,
                  borderRadius: token.borderRadiusLG,
                  border: `1px solid ${token.colorBorderSecondary}`,
                }}
              >
                <Typography.Text
                  style={{
                    fontFamily: token.fontFamilyCode,
                    fontSize: 17,
                    userSelect: "all",
                    overflowWrap: "anywhere",
                  }}
                >
                  {archive.password}
                </Typography.Text>
                <Button
                  autoFocus
                  type="primary"
                  icon={<Copy size={15} />}
                  onClick={async () => {
                    if (await copyText(archive.password)) {
                      message.success(t("common.copied"));
                    } else {
                      message.error(t("common.copyFailed"));
                    }
                  }}
                >
                  {t("billingOps.copyPassword")}
                </Button>
              </Flex>
            </Flex>
            <Flex vertical gap={6}>
              <Flex align="center" justify="space-between" gap={8} wrap>
                <Flex align="center" gap={8}>
                  <FileArchive size={18} />
                  <Typography.Text strong>{archive.name}</Typography.Text>
                </Flex>
                <Button
                  icon={<Download size={15} />}
                  loading={saveState === "saving"}
                  onClick={() => void saveArchive(archive)}
                >
                  {t(
                    unsaved
                      ? "billingOps.saveCardArchive"
                      : "billingOps.downloadAgain",
                  )}
                </Button>
              </Flex>
              <Typography.Text
                role="status"
                type={unsaved ? "danger" : "secondary"}
              >
                {t(`billingOps.archiveStatus.${saveState}`)}
              </Typography.Text>
            </Flex>
          </Flex>
        ) : exportFailed ? (
          <Alert
            type="error"
            showIcon
            message={t("billingOps.archiveExportFailed", { id: exportFailed })}
          />
        ) : (
          <Form<CardBatchValues>
            layout="vertical"
            initialValues={{
              sales_channel: "direct",
              redeem_window_days: 1095,
            }}
            disabled={issuing}
            onFinish={issue}
          >
            <CardBatchFields />
            <Flex justify="end" gap={8}>
              <Button onClick={requestClose}>{t("common.cancel")}</Button>
              <Button htmlType="submit" type="primary" loading={issuing}>
                {t("common.confirm")}
              </Button>
            </Flex>
          </Form>
        )}
      </Modal>
    </>
  );
}

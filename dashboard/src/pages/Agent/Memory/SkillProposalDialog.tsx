import { Alert, App, Form, Input, Modal } from "antd";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import type { MemoryDocument } from "../../../api/modules/memoryDashboard";
import {
  resourceMarketApi,
  type SkillProposal,
} from "../../../api/modules/resourceMarket";

type Props = {
  agentId: string;
  template: string;
  document: MemoryDocument;
  close: () => void;
};

export default function SkillProposalDialog({
  agentId,
  template,
  document,
  close,
}: Props) {
  const { t } = useTranslation();
  const { message } = App.useApp();
  const [busy, setBusy] = useState(false);
  const [form] = Form.useForm<SkillProposal>();
  const label = (key: string) => t(`memory.native.${key}`, { template });
  async function submit(fields: SkillProposal) {
    if (busy) return;
    setBusy(true);
    try {
      await resourceMarketApi.propose(agentId, {
        ...fields,
        template,
        id: document.id,
        revision: document.revision,
      });
      message.success(label("submitted"));
      close();
    } catch {
      message.error(label("failed"));
    } finally {
      setBusy(false);
    }
  }
  return (
    <Modal
      open
      title={label("propose")}
      confirmLoading={busy}
      onOk={form.submit}
      okText={label("submit")}
      onCancel={() => {
        if (!busy) close();
      }}
    >
      <Alert showIcon type="warning" message={label("notice")} />
      <Form
        layout="vertical"
        form={form}
        onFinish={submit}
        initialValues={{ version: "1.0.0" }}
        disabled={busy}
      >
        <Form.Item
          label={label("slug")}
          name="slug"
          rules={[
            { required: true, pattern: /^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$/ },
          ]}
        >
          <Input maxLength={80} />
        </Form.Item>
        <Form.Item
          label={label("version")}
          name="version"
          rules={[{ required: true, pattern: /^\d+\.\d+\.\d+$/ }]}
        >
          <Input maxLength={40} />
        </Form.Item>
        <Form.Item
          label={label("description")}
          name="description"
          rules={[{ required: true, whitespace: true }]}
        >
          <Input maxLength={320} />
        </Form.Item>
        <Form.Item
          label={label("procedure")}
          name="procedure"
          rules={[{ required: true, whitespace: true }]}
        >
          <Input.TextArea rows={5} maxLength={32768} />
        </Form.Item>
        <Form.Item
          label={label("verification")}
          name="verification"
          rules={[{ required: true, whitespace: true }]}
        >
          <Input.TextArea rows={3} maxLength={2048} />
        </Form.Item>
      </Form>
    </Modal>
  );
}

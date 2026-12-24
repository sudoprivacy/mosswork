// The native agent owns the documents. A failed write always requires a fresh read.
import {
  Alert,
  Button,
  Empty,
  Flex,
  Input,
  Popconfirm,
  Select,
  Typography,
} from "antd";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import SkillProposalDialog from "./SkillProposalDialog";
import { useCurrentUser } from "../../../hooks/useCurrentUser";
import { userCan } from "../../../utils/permissions";
import api, {
  type DocumentOperation,
  type MemoryDocument,
} from "../../../api/modules/memoryDashboard";

export default function NativeMemory({
  agentId,
  template,
}: {
  agentId: string;
  template?: string | null;
}) {
  const user = useCurrentUser();
  const [proposing, setProposing] = useState(false);
  const { t } = useTranslation();
  const [ids, setIds] = useState<string[]>([]);
  const [doc, setDoc] = useState<MemoryDocument>();
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(true);
  const [status, setStatus] = useState<string>();
  const dirty = doc !== undefined && doc.content !== text;
  const failed = Boolean(status && !["saved", "deleted"].includes(status));
  const label = (key: string) => t(`memory.native.${key}`);

  useEffect(() => {
    let current = true;
    api
      .documents(agentId, { op: "list" })
      .then((reply) => {
        if (!current) return;
        if (reply.kind === "list") setIds(reply.ids);
        else setStatus(reply.kind);
      })
      .catch(() => {
        if (current) setStatus("unavailable");
      })
      .finally(() => {
        if (current) setBusy(false);
      });
    return () => {
      current = false;
    };
  }, [agentId]);

  async function send(operation: DocumentOperation) {
    setBusy(true);
    setStatus(undefined);
    try {
      const result = await api.documents(agentId, operation);
      if (result.kind === "document") {
        setDoc(result);
        setText(result.content);
        if (operation.op === "replace") setStatus("saved");
      } else if (result.kind === "list" || result.kind === "deleted") {
        setDoc(undefined);
        setText("");
        if (result.kind === "list") setIds(result.ids);
        else {
          setIds(ids.filter((id) => id !== doc?.id));
          setStatus("deleted");
        }
      } else setStatus(result.kind);
    } catch {
      setStatus("unavailable");
    } finally {
      setBusy(false);
    }
  }

  return (
    <Flex vertical gap="middle" style={{ overflow: "auto", padding: 16 }}>
      <Typography.Text strong>{label("title")}</Typography.Text>
      <Typography.Text type="secondary">{label("info")}</Typography.Text>
      <Flex gap="small" wrap="wrap">
        <Select
          aria-label={label("files")}
          placeholder={label("choose")}
          style={{ flex: 1, minWidth: 160 }}
          loading={busy}
          disabled={busy || dirty}
          value={doc?.id}
          options={ids.map((id) => ({ value: id, label: id }))}
          onChange={(id) => void send({ op: "read", id })}
        />
        <Popconfirm
          disabled={!dirty}
          title={label("discard")}
          onConfirm={() => void send({ op: "list" })}
        >
          <Button
            disabled={busy}
            onClick={() => {
              if (!dirty) void send({ op: "list" });
            }}
          >
            {label("refresh")}
          </Button>
        </Popconfirm>
      </Flex>
      {status && (
        <Alert
          showIcon
          type={failed ? "warning" : "success"}
          message={label(status)}
        />
      )}
      {!busy && !failed && !ids.length && (
        <Empty description={label("empty")} />
      )}
      {doc && (
        <>
          <Input.TextArea
            aria-label={doc.id}
            value={text}
            readOnly={busy}
            autoSize={{ minRows: 10, maxRows: 24 }}
            onChange={(e) => setText(e.target.value)}
          />
          <Flex justify="space-between">
            <Popconfirm
              title={label("confirmDelete")}
              onConfirm={() =>
                void send({ op: "delete", id: doc.id, revision: doc.revision })
              }
            >
              <Button danger disabled={busy || dirty || failed}>
                {label("delete")}
              </Button>
            </Popconfirm>
            {template && userCan(user, "resource_market") && (
              <Button
                disabled={busy || dirty || failed}
                onClick={() => setProposing(true)}
              >
                {label("propose")}
              </Button>
            )}
            <Button
              type="primary"
              disabled={busy || !dirty || failed}
              onClick={() =>
                void send({
                  op: "replace",
                  id: doc.id,
                  revision: doc.revision,
                  content: text,
                })
              }
            >
              {label("save")}
            </Button>
            {proposing && template && (
              <SkillProposalDialog
                agentId={agentId}
                template={template}
                document={doc}
                close={() => setProposing(false)}
              />
            )}
          </Flex>
        </>
      )}
    </Flex>
  );
}

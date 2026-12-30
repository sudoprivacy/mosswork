import { useEffect, useState } from "react";
import { Button, Dropdown, Tooltip } from "antd";
import {
  ChevronDown,
  Folder,
  FolderOpen,
  FolderSearch,
  Lock,
} from "lucide-react";
import { useTranslation } from "react-i18next";
import type { ProjectFolder } from "@/api/desktopRuntime";
import { message } from "@/utils/antdMessage";
import styles from "./ProjectFolderPicker.module.css";

interface Props {
  agentId: string;
  threadId: string | null;
  selected?: ProjectFolder;
  onChange: (folder?: ProjectFolder) => void;
}

export default function ProjectFolderPicker({
  agentId,
  threadId,
  selected,
  onChange,
}: Props) {
  const { t } = useTranslation();
  const bridge = window.__mossworkRuntime?.projectFolder;
  const [recent, setRecent] = useState<ProjectFolder[]>([]);
  const [bound, setBound] = useState<ProjectFolder>();
  const [busy, setBusy] = useState(false);
  const folder = threadId ? bound : selected;
  useEffect(() => {
    if (!bridge || !threadId) return;
    let current = true;
    const refresh = () =>
      void bridge({ thread_id: threadId, agent_id: agentId })
        .then((result) => {
          if (current && result && !Array.isArray(result)) setBound(result);
        })
        .catch(() => {});
    refresh();
    window.addEventListener("focus", refresh);
    return () => {
      current = false;
      window.removeEventListener("focus", refresh);
    };
  }, [bridge, threadId, agentId]);
  if (!bridge || (threadId && !bound)) return null;
  const choose = async () => {
    setBusy(true);
    try {
      const result = await bridge({
        choose: true,
        agent_id: agentId,
        ...(threadId && { thread_id: threadId }),
      });
      if (result && !Array.isArray(result)) {
        if (threadId) setBound(result);
        else onChange(result);
      }
    } catch {
      message.error(t("chat.projectFolder.error"));
    } finally {
      setBusy(false);
    }
  };
  const label = t("chat.projectFolder.label");
  const auto = t("chat.projectFolder.auto");
  const missing = t("chat.projectFolder.missing");
  const text = folder?.missing ? missing : folder?.name ?? auto;
  const button = (
    <Button
      type="text"
      size="small"
      loading={busy}
      aria-label={label + " · " + text}
      icon={folder?.missing ? <FolderSearch size={16} /> : <Folder size={16} />}
      danger={folder?.missing}
      className={styles.trigger}
      onClick={threadId && folder?.missing ? choose : undefined}
    >
      <span className={styles.name}>{text}</span>
      {threadId ? (
        <Lock className={styles.indicator} size={11} />
      ) : (
        <ChevronDown className={styles.indicator} size={12} />
      )}
    </Button>
  );
  return (
    <Tooltip title={folder?.missing ? missing : folder?.path ?? label}>
      {threadId ? (
        button
      ) : (
        <Dropdown
          trigger={["click"]}
          placement="topLeft"
          onOpenChange={(open) => {
            if (open)
              void bridge({})
                .then((items) => setRecent(Array.isArray(items) ? items : []))
                .catch(() => setRecent([]));
          }}
          menu={{
            selectable: true,
            selectedKeys: [selected?.id ?? "auto"],
            items: [
              {
                key: "auto",
                icon: <Folder size={15} />,
                label: t("chat.projectFolder.autoOption"),
              },
              {
                key: "choose",
                icon: <FolderOpen size={15} />,
                label: t("chat.projectFolder.choose"),
              },
              ...(recent.length
                ? [
                    {
                      type: "group" as const,
                      label: t("chat.projectFolder.recent"),
                      children: recent.map((p) => ({
                        key: p.id,
                        disabled: p.missing,
                        label: (
                          <div
                            title={p.path}
                            style={{
                              maxWidth: "min(320px, 68vw)",
                              overflow: "hidden",
                              whiteSpace: "nowrap",
                              textOverflow: "ellipsis",
                            }}
                          >
                            {p.name}
                            <br />
                            <small>{p.path}</small>
                          </div>
                        ),
                      })),
                    },
                  ]
                : []),
            ],
            onClick: ({ key }) => {
              if (key === "choose") void choose();
              else onChange(recent.find((p) => p.id === key));
            },
          }}
        >
          {button}
        </Dropdown>
      )}
    </Tooltip>
  );
}

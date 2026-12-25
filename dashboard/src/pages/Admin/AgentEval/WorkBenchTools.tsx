import { useState } from "react";
import useRequest from "ahooks/es/useRequest";
import { Alert, Button, Input, Modal, Tag } from "antd";
import { Boxes, Search, Wrench } from "lucide-react";
import { useTranslation } from "react-i18next";
import {
  workbenchEvalApi as api,
  type Step,
} from "../../../api/modules/workbenchEval";
import { stepText, tools } from "./chinese";
import styles from "./WorkBench.module.less";

function Access({ writes }: { writes: boolean }) {
  const { t } = useTranslation();
  return (
    <Tag color={writes ? "gold" : "blue"}>
      {t(writes ? "wb.write" : "wb.read")}
    </Tag>
  );
}

export function ToolEnvironment({ revision }: { revision?: string }) {
  const { t, i18n } = useTranslation();
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const { data, loading, error, refresh } = useRequest(
    () => api.tools(revision!),
    { ready: open && !!revision, refreshDeps: [revision] },
  );
  const keyword = query.trim().toLowerCase();
  const visible = data?.filter((item) =>
    [
      item.name,
      item.model_name,
      tools[item.name.split(".")[1]],
      t("wb." + item.name.split(".")[0]),
    ]
      .join(" ")
      .toLowerCase()
      .includes(keyword),
  );
  return (
    <div className={styles.environment}>
      <Boxes size={20} />
      <div>
        <strong>{t("wb.simulation")}</strong>
        <span>{t("wb.scope")}</span>
      </div>
      {revision && (
        <Button icon={<Wrench size={16} />} onClick={() => setOpen(true)}>
          {t("wb.toolCatalog")}
        </Button>
      )}
      <Modal
        title={t("wb.toolCatalog")}
        open={open}
        onCancel={() => {
          setOpen(false);
          setQuery("");
        }}
        width={720}
        footer={null}
      >
        <div className={styles.catalog}>
          <p>{t("wb.binding")}</p>
          <Input
            allowClear
            prefix={<Search size={16} />}
            placeholder={t("wb.toolSearch")}
            value={query}
            onChange={(event) => setQuery(event.target.value)}
          />
          {loading ? (
            t("wb.loading")
          ) : error ? (
            <Alert
              type="error"
              message={t("wb.toolError")}
              action={<Button onClick={refresh}>{t("wb.retry")}</Button>}
            />
          ) : (
            data &&
            visible && (
              <>
                <small>
                  {t("wb.toolCounts", {
                    matched: visible.length,
                    total: data.length,
                    writes: data.filter((item) => item.writes).length,
                  })}
                </small>
                <div className={styles.catalogList}>
                  {visible.map((item) => {
                    const [domain, operation] = item.name.split(".");
                    return (
                      <details className={styles.trace} key={item.name}>
                        <summary>
                          <Access writes={item.writes} />
                          {t("wb." + domain)} ·{" "}
                          {i18n?.language?.startsWith("zh")
                            ? tools[operation] ?? operation
                            : operation}
                          <code>{item.name}</code>
                        </summary>
                        <small>{t("wb.modelTool")}</small>{" "}
                        <code>{item.model_name}</code>
                        <p>{item.description}</p>
                        <small>{t("wb.parameters")}</small>
                        {Object.entries(item.parameters.properties).map(
                          ([key, param]) => (
                            <div key={key}>
                              <code>{key}</code> · {param.type}{" "}
                              {item.parameters.required?.includes(key) &&
                                t("wb.required")}
                            </div>
                          ),
                        )}
                      </details>
                    );
                  })}
                  {!visible.length && <p>{t("wb.noTools")}</p>}
                </div>
              </>
            )
          )}
        </div>
      </Modal>
    </div>
  );
}

export function ToolCall({ step }: { step: Step }) {
  const { t, i18n } = useTranslation();
  const [expanded, setExpanded] = useState(false);
  return (
    <details
      className={styles.trace}
      onToggle={(e) => setExpanded(e.currentTarget.open)}
    >
      <summary>
        {step.rejected ? (
          <Tag color="error">{t("wb.rejected")}</Tag>
        ) : (
          step.writes !== undefined && <Access writes={step.writes} />
        )}
        <code>{step.tool}</code>
        {step.elapsed_ms != null && <small>{step.elapsed_ms} ms</small>}
        {i18n?.language?.startsWith("zh") && (
          <span className={styles.explanation}>{stepText(step)}</span>
        )}
      </summary>
      {expanded && (
        <>
          <small>{t("wb.modelTool")}</small>{" "}
          <code>{step.model_name ?? step.tool.replace(".", "_")}</code>
          <div>{t("wb.parameters")}</div>
          <pre>{JSON.stringify(step.args, null, 2)}</pre>
          <div>{t("wb.output")}</div>
          {step.output_preview != null ? (
            <pre>{step.output_preview || t("wb.emptyOutput")}</pre>
          ) : (
            <small>{t("wb.noOutput")}</small>
          )}
          {step.truncated && <small>{t("wb.truncated")}</small>}
        </>
      )}
    </details>
  );
}

import { useState } from "react";
import { Alert, Button, Collapse, Modal, Select, Tag } from "antd";
import { useTranslation } from "react-i18next";
import type { DatasetPreview } from "./dataset";
import styles from "./index.module.less";

export type DatasetSource = {
  dataset: DatasetPreview;
  files: ReadonlyMap<string, File>;
  prompts?: { baseline: string; candidate: string };
  example?: boolean;
};

const previewLimit = 64 * 1024;

export default function DatasetDialog({
  source,
  onClose,
  onExampleReport,
}: {
  source: DatasetSource;
  onClose: () => void;
  onExampleReport: () => void;
}) {
  const { t } = useTranslation();
  const [caseId, setCaseId] = useState(source.dataset.cases[0].id);
  const [preview, setPreview] = useState<{ source: string; text: string }>();
  const [error, setError] = useState(false);
  const selected =
    source.dataset.cases.find((item) => item.id === caseId) ??
    source.dataset.cases[0];

  async function openFixture(path: string, file: File) {
    try {
      const content = await file.slice(0, previewLimit).text();
      setError(false);
      setPreview({
        source: path,
        text: content + (file.size > previewLimit ? "\n…" : ""),
      });
    } catch {
      setError(true);
    }
  }

  return (
    <Modal
      open
      width={820}
      title={t(
        source.example ? "agentEval.example" : "agentEval.datasetPreview",
      )}
      onCancel={onClose}
      footer={
        source.example ? (
          <Button type="primary" onClick={onExampleReport}>
            {t("agentEval.exampleReport")}
          </Button>
        ) : (
          <Button onClick={onClose}>{t("agentEval.closePreview")}</Button>
        )
      }
    >
      <div className={styles.datasetBody}>
        <div className={styles.datasetTop}>
          <strong>{source.dataset.version}</strong>
          <Tag>
            {t("agentEval.caseCount", { count: source.dataset.cases.length })}
          </Tag>
        </div>
        <Select
          aria-label={t("agentEval.selectCase")}
          value={selected.id}
          options={source.dataset.cases.map((item) => ({
            value: item.id,
            label: `${item.id} · ${item.version}`,
          }))}
          onChange={(value) => {
            setCaseId(value);
            setPreview(undefined);
            setError(false);
          }}
        />
        <section>
          <h3>{t("agentEval.casePrompt")}</h3>
          <pre className={styles.preview}>{selected.prompt}</pre>
        </section>
        <section>
          <h3>{t("agentEval.inputFiles")}</h3>
          {selected.fixtures.length ? (
            <ul className={styles.datasetFiles}>
              {selected.fixtures.map((fixture) => {
                const file = source.files.get(fixture.source);
                return (
                  <li key={fixture.path}>
                    <span>
                      <strong>{fixture.path}</strong>
                      <small>{fixture.source}</small>
                    </span>
                    {file ? (
                      <Button
                        size="small"
                        onClick={() => {
                          void openFixture(fixture.source, file);
                        }}
                      >
                        {t("agentEval.previewFile")}
                      </Button>
                    ) : (
                      <Tag color="warning">{t("agentEval.fixtureMissing")}</Tag>
                    )}
                  </li>
                );
              })}
            </ul>
          ) : (
            <p className={styles.muted}>{t("agentEval.noFixtures")}</p>
          )}
          {error && (
            <Alert
              type="error"
              showIcon
              message={t("agentEval.artifactError")}
            />
          )}
          {preview && (
            <pre className={styles.preview} aria-label={preview.source}>
              {preview.text}
            </pre>
          )}
        </section>
        <section>
          <h3>{t("agentEval.assertionsTitle")}</h3>
          <ul className={styles.datasetAssertions}>
            {selected.assertions.map((check, index) => (
              <li key={index}>
                {t(`agentEval.check.${check.kind}`, {
                  ...check,
                  ...(check.kind === "csv_columns"
                    ? { columns: check.columns.join(", ") }
                    : {}),
                })}
              </li>
            ))}
          </ul>
          {selected.review && <Alert type="info" message={selected.review} />}
        </section>
        {source.prompts && (
          <Collapse
            size="small"
            items={(
              [
                ["baseline", source.prompts.baseline],
                ["candidate", source.prompts.candidate],
              ] as const
            ).map(([side, prompt]) => ({
              key: side,
              label: t(`agentEval.${side}`),
              children: <pre className={styles.preview}>{prompt}</pre>,
            }))}
          />
        )}
      </div>
    </Modal>
  );
}

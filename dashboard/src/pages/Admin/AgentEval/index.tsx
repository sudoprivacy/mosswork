import { useMemo, useRef, useState, type ChangeEvent } from "react";
import useRequest from "ahooks/es/useRequest";
import {
  Alert,
  Button,
  Collapse,
  Empty,
  Modal,
  Select,
  Tag,
  Typography,
} from "antd";
import {
  Download,
  ExternalLink,
  FileText,
  FlaskConical,
  FolderOpen,
} from "lucide-react";
import { useTranslation } from "react-i18next";
import { agentEvalApi } from "../../../api/modules/agentEval";
import { useServerTimezone } from "../../../hooks/useServerTimezone";
import { formatServerDateTime } from "../../../utils/formatMessageTime";
import PageShell from "../../../layouts/PageShell";
import RunPanel from "./RunPanel";
import DatasetDialog, { type DatasetSource } from "./DatasetDialog";
import { parseDataset } from "./dataset";
import { bundledDataset, bundledFiles, bundledVersions } from "./sample";
import { useOnlineRun } from "./useOnlineRun";
import example from "./example.json";
import {
  parseReport,
  safeTraceUrl,
  sides,
  statuses,
  type Attempt,
  type EvaluationReport,
  type Side,
} from "./report";
import styles from "./index.module.less";

type ReportFiles = {
  report: EvaluationReport;
  files: ReadonlyMap<string, File>;
  example?: boolean;
};

function downloadFile(file: File) {
  const url = URL.createObjectURL(file);
  const link = document.createElement("a");
  link.href = url;
  link.download = file.name;
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function VersionOverview({
  report,
  side,
}: {
  report: EvaluationReport;
  side: Side;
}) {
  const { t, i18n } = useTranslation();
  const version = report.versions[side];
  const totals = report.totals[side];
  const count = statuses.reduce((total, status) => total + totals[status], 0);
  const determined = totals.pass + totals.fail;
  const rate = determined
    ? new Intl.NumberFormat(i18n.resolvedLanguage, {
        style: "percent",
        maximumFractionDigits: 1,
      }).format(totals.pass / determined)
    : "—";

  return (
    <section className={styles.version}>
      <div className={styles.overviewHeading}>
        <div>
          <span className={styles.muted}>{t(`agentEval.${side}`)}</span>
          <h2>{version.version}</h2>
          <div className={styles.model}>{version.model}</div>
        </div>
        <div className={styles.rate}>
          <strong>{rate}</strong>
          <span>{t("agentEval.passRate")}</span>
        </div>
      </div>
      <div className={styles.bar} aria-hidden="true">
        {statuses.map(
          (status) =>
            totals[status] > 0 && (
              <span
                key={status}
                className={styles[status]}
                style={{ flexGrow: totals[status] }}
              />
            ),
        )}
      </div>
      <ul className={styles.legend}>
        {statuses.map((status) => (
          <li key={status}>
            <span className={styles[status]} />
            {t(`agentEval.status.${status}`)} <strong>{totals[status]}</strong>
          </li>
        ))}
      </ul>
      <div className={styles.versionFooter}>
        <span>{t("agentEval.attempts", { count })}</span>
        <span>{t("agentEval.build", { value: version.code_revision })}</span>
        <span>{t("agentEval.skills", { value: version.skills_revision })}</span>
      </div>
    </section>
  );
}

function AttemptDetail({
  attempt,
  hasArtifact,
  onArtifact,
}: {
  attempt: Attempt;
  hasArtifact: (path: string) => boolean;
  onArtifact: (path: string) => void;
}) {
  const { t } = useTranslation();
  const traceUrl = safeTraceUrl(attempt.trace_url);
  return (
    <div className={styles.attempt}>
      <div className={styles.attemptHeading}>
        <strong>
          {t("agentEval.repetition", { number: attempt.repetition })}
        </strong>
        <span className={styles.muted}>
          {[
            attempt.elapsed_seconds === undefined
              ? ""
              : t("agentEval.seconds", { value: attempt.elapsed_seconds }),
            attempt.tokens === undefined
              ? ""
              : t("agentEval.tokens", { value: attempt.tokens }),
          ]
            .filter(Boolean)
            .join(" · ")}
        </span>
        <StatusTag status={attempt.status} />
      </div>
      {attempt.error && (
        <Alert type="warning" message={attempt.error} showIcon />
      )}
      {attempt.review && attempt.status === "needs_review" && (
        <Alert type="info" message={attempt.review} />
      )}
      {attempt.assertions.length > 0 && (
        <ul className={styles.assertions}>
          {attempt.assertions.map((check, index) => (
            <li key={index}>
              <div className={styles.assertionTitle}>
                <span>{check.assertion}</span>
                <StatusTag status={check.passed ? "pass" : "fail"} />
              </div>
              <dl className={styles.values}>
                <div>
                  <dt>{t("agentEval.expected")}</dt>
                  <dd>{check.expected}</dd>
                </div>
                <div>
                  <dt>{t("agentEval.actual")}</dt>
                  <dd>{check.actual}</dd>
                </div>
              </dl>
            </li>
          ))}
        </ul>
      )}
      {(attempt.artifacts.length > 0 || attempt.trace) && (
        <div className={styles.links}>
          {attempt.artifacts.map((path) => {
            return (
              <Button
                key={path}
                size="small"
                icon={<FileText size={14} />}
                disabled={!hasArtifact(path)}
                onClick={() => onArtifact(path)}
              >
                {path.split("/").at(-1)}
              </Button>
            );
          })}
          {traceUrl ? (
            <Button
              size="small"
              icon={<ExternalLink size={14} />}
              href={traceUrl}
              target="_blank"
              rel="noreferrer"
            >
              {t("agentEval.openTrace")}
            </Button>
          ) : attempt.trace ? (
            <Typography.Text code copyable>
              {attempt.trace}
            </Typography.Text>
          ) : null}
        </div>
      )}
    </div>
  );
}

const statusColors: Record<Attempt["status"], string> = {
  pass: "success",
  fail: "error",
  infra_error: "warning",
  needs_review: "processing",
  incomplete: "default",
};

function StatusTag({ status }: { status: Attempt["status"] }) {
  const { t } = useTranslation();
  return (
    <Tag color={statusColors[status]}>{t(`agentEval.status.${status}`)}</Tag>
  );
}

export default function AgentEvalPage() {
  const { t } = useTranslation();
  const input = useRef<HTMLInputElement>(null);
  const filesInput = useRef<HTMLInputElement>(null);
  const [data, setData] = useState<ReportFiles>();
  const [filter, setFilter] = useState("all");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [datasetSource, setDatasetSource] = useState<DatasetSource>();
  const online = useOnlineRun();
  const [source, setSource] = useState<"live" | "local">("live");
  const [historyId, setHistoryId] = useState<string>();
  const timezone = useServerTimezone();
  const history = useRequest(agentEvalApi.history, {
    ready: !online.loading && !online.unavailable,
    refreshDeps: [online.runId, online.snapshot?.state],
  });
  const historyRun = useRequest(
    () =>
      historyId ? agentEvalApi.status(historyId) : Promise.resolve(undefined),
    { ready: Boolean(historyId), refreshDeps: [historyId] },
  );
  const liveReport = useMemo(() => {
    const { manifest, journal } = online.snapshot ?? {};
    return manifest && journal != null
      ? parseReport(manifest, journal)
      : undefined;
  }, [online.snapshot]);
  const historicalSnapshot =
    historyRun.data?.run_id === historyId ? historyRun.data : undefined;
  const historicalReport = useMemo(() => {
    const { manifest, journal } = historicalSnapshot ?? {};
    return manifest && journal != null
      ? parseReport(manifest, journal)
      : undefined;
  }, [historicalSnapshot]);
  const report =
    source === "local"
      ? data?.report
      : historyId
      ? historicalReport
      : liveReport;
  const [artifact, setArtifact] = useState<{ file: File; text: string }>();

  async function openArtifact(path: string) {
    try {
      const file =
        source === "live" && report
          ? await agentEvalApi.file(report.runId, path)
          : data?.files.get(path);
      if (!file) return;
      if (path === "report.md" || !/\.(csv|txt|md|json)$/i.test(file.name)) {
        downloadFile(file);
        return;
      }
      const content = await file.slice(0, 64 * 1024).text();
      setArtifact({
        file,
        text: content + (file.size > 64 * 1024 ? "\n…" : ""),
      });
    } catch {
      setError(t("agentEval.artifactError"));
    }
  }

  async function importFiles(event: ChangeEvent<HTMLInputElement>) {
    const folder = Array.from(event.target.files ?? []);
    event.target.value = "";
    if (!folder.length) return;
    setBusy(true);
    setError("");
    try {
      const files = new Map(
        folder.map((file) => [
          file.webkitRelativePath.split("/").slice(1).join("/") || file.name,
          file,
        ]),
      );
      const manifest = files.get("run.json");
      const journal = files.get("results.jsonl");
      const datasetFiles = [...files.keys()].filter(
        (name) => name === "dataset.json" || name.endsWith("/dataset.json"),
      );
      const datasetKey = files.has("dataset.json")
        ? "dataset.json"
        : datasetFiles.length === 1
        ? datasetFiles[0]
        : undefined;
      if (datasetKey) {
        const directory = datasetKey.slice(0, -"dataset.json".length);
        const relativeFiles = new Map(
          [...files]
            .filter(([name]) => name.startsWith(directory))
            .map(([name, file]) => [name.slice(directory.length), file]),
        );
        try {
          const datasetFile = files.get(datasetKey)!;
          if (datasetFile.size > 2 * 1024 * 1024)
            throw new Error("Dataset too large");
          const dataset = parseDataset(JSON.parse(await datasetFile.text()));
          // An explicit file picker has no directory paths. Only use an
          // unambiguous filename belonging to a single fixture source.
          if (!folder.some((file) => file.webkitRelativePath)) {
            const sources = [
              ...new Set(
                dataset.cases.flatMap((item) =>
                  item.fixtures.map((fixture) => fixture.source),
                ),
              ),
            ];
            for (const source of sources) {
              const basename = source.split("/").at(-1)!;
              const matches = folder.filter((file) => file.name === basename);
              if (
                matches.length === 1 &&
                sources.filter((path) => path.split("/").at(-1) === basename)
                  .length === 1
              ) {
                relativeFiles.set(source, matches[0]);
              }
            }
          }
          setDatasetSource({ dataset, files: relativeFiles });
        } catch {
          setError(t("agentEval.invalidDataset"));
        }
        return;
      }
      if (!manifest || !journal) {
        setError(
          t(
            datasetFiles.length > 1
              ? "agentEval.multipleDatasets"
              : "agentEval.missingFiles",
          ),
        );
        return;
      }
      const [manifestText, journalText] = await Promise.all([
        manifest.text(),
        journal.text(),
      ]);
      setData({ report: parseReport(manifestText, journalText), files });
      setSource("local");
      setFilter("all");
    } catch {
      setError(t("agentEval.invalidReport"));
    } finally {
      setBusy(false);
    }
  }

  function openExampleReport() {
    const files = new Map(
      Object.entries(example.files).map(([path, content]) => [
        path,
        new File([content], path.split("/").at(-1) ?? "summary.csv", {
          type: "text/csv",
        }),
      ]),
    );
    const journal =
      example.results.map((row) => JSON.stringify(row)).join("\n") + "\n";
    setData({
      report: parseReport(JSON.stringify(example.manifest), journal),
      files,
      example: true,
    });
    setSource("local");
    setDatasetSource(undefined);
    setFilter("all");
    setError("");
  }

  const canDownload =
    source === "live"
      ? (historyId ? historicalSnapshot : online.snapshot)?.state ===
        "completed"
      : data?.files.has("report.md");

  return (
    <PageShell title={t("agentEval.title")} subtitle={t("agentEval.subtitle")}>
      {datasetSource && (
        <DatasetDialog
          source={datasetSource}
          onClose={() => setDatasetSource(undefined)}
          onExampleReport={openExampleReport}
        />
      )}
      <Modal
        open={Boolean(artifact)}
        title={artifact?.file.name}
        onCancel={() => setArtifact(undefined)}
        footer={
          artifact && (
            <Button
              icon={<Download size={15} />}
              onClick={() => downloadFile(artifact.file)}
            >
              {t("agentEval.downloadArtifact")}
            </Button>
          )
        }
      >
        <pre className={styles.preview}>{artifact?.text}</pre>
      </Modal>
      <input
        ref={input}
        type="file"
        hidden
        {...{ webkitdirectory: "" }}
        aria-label={t("agentEval.openFolder")}
        onChange={importFiles}
      />
      <input
        ref={filesInput}
        type="file"
        hidden
        multiple
        aria-label={t("agentEval.openFiles")}
        onChange={importFiles}
      />
      <div className={styles.page}>
        <RunPanel
          online={online}
          report={liveReport}
          showLatest={
            (source === "local" || Boolean(historyId)) && Boolean(online.runId)
          }
          onShowLive={() => {
            setSource("live");
            setHistoryId(undefined);
            setFilter("all");
            setError("");
          }}
        />
        {Boolean(history.data?.length) && (
          <section className={styles.runPanel}>
            <h2 className={styles.historyHeading}>
              {t("agentEval.runHistory")}
            </h2>
            <Select
              aria-label={t("agentEval.runHistory")}
              value={source === "live" ? historyId ?? "" : undefined}
              placeholder={t("agentEval.runHistory")}
              options={[
                { value: "", label: t("agentEval.latestResult") },
                ...(history.data ?? [])
                  .filter((run) => run.run_id !== online.runId)
                  .map((run) => ({
                    value: run.run_id,
                    label: [
                      formatServerDateTime(run.created_at, timezone),
                      run.model,
                      t(`agentEval.runState.${run.state}`),
                      t("agentEval.historyAttempts", { count: run.planned }),
                    ].join(" · "),
                  })),
              ]}
              onChange={(id) => {
                setSource("live");
                setHistoryId(id || undefined);
                setFilter("all");
                setError("");
              }}
            />
          </section>
        )}
        {!online.unavailable && history.error && (
          <Alert
            type="warning"
            showIcon
            message={t("agentEval.historyUnavailable")}
          />
        )}
        {source === "live" && historyId && !historicalSnapshot && (
          <Alert
            type={historyRun.error ? "error" : "info"}
            showIcon
            message={t(
              historyRun.error
                ? "agentEval.viewRunFailed"
                : "agentEval.loadingHistoryRun",
            )}
          />
        )}
        <header className={styles.header}>
          <div>
            <p className={styles.kicker}>
              {source === "local" && data?.example
                ? t("agentEval.example")
                : t("agentEval.results")}
            </p>
            <h2>{report ? report.dataset : t("agentEval.emptyTitle")}</h2>
            <p className={styles.muted}>
              {report
                ? t("agentEval.caseCount", { count: report.cases.length })
                : t("agentEval.emptyBody")}
            </p>
          </div>
          <div className={styles.actions}>
            <Button
              onClick={() =>
                setDatasetSource({
                  dataset: bundledDataset,
                  files: bundledFiles(),
                  example: true,
                  prompts: {
                    baseline: bundledVersions.baseline.system_prompt,
                    candidate: bundledVersions.candidate.system_prompt,
                  },
                })
              }
              disabled={busy}
              icon={<FlaskConical size={16} />}
            >
              {t("agentEval.openExample")}
            </Button>
            <Button disabled={busy} onClick={() => filesInput.current?.click()}>
              {t("agentEval.openFiles")}
            </Button>
            <Button
              type="primary"
              loading={busy}
              onClick={() => input.current?.click()}
              icon={<FolderOpen size={16} />}
            >
              {t("agentEval.openFolder")}
            </Button>
          </div>
        </header>
        {error && <Alert type="error" showIcon message={error} />}
        {report && (
          <>
            <div className={styles.overview}>
              {sides.map((side) => (
                <VersionOverview key={side} report={report} side={side} />
              ))}
            </div>
            <section className={styles.cases}>
              <div className={styles.caseHeading}>
                <h2>{t("agentEval.byCase")}</h2>
                <div className={styles.actions}>
                  {canDownload && (
                    <Button
                      icon={<Download size={15} />}
                      onClick={() => {
                        void openArtifact("report.md");
                      }}
                    >
                      {t("agentEval.downloadReport")}
                    </Button>
                  )}
                  <Select
                    aria-label={t("agentEval.filter")}
                    value={filter}
                    onChange={setFilter}
                    options={["all", "regression", "improvement", "flaky"].map(
                      (value) => ({
                        value,
                        label: t(`agentEval.filterOptions.${value}`),
                      }),
                    )}
                  />
                </div>
              </div>
              {report.cases.some(
                (entry) => filter === "all" || entry.change === filter,
              ) ? (
                <Collapse
                  key={report.runId}
                  defaultActiveKey={
                    report.cases.find((entry) => entry.change === "regression")
                      ?.id ?? report.cases[0]?.id
                  }
                  items={report.cases
                    .filter(
                      (entry) => filter === "all" || entry.change === filter,
                    )
                    .map((entry) => ({
                      key: entry.id,
                      label: (
                        <div className={styles.caseLabel}>
                          <strong>
                            {entry.id} <small>{entry.version}</small>
                          </strong>
                          <div className={styles.caseTags}>
                            {sides.map((side) => (
                              <div key={side} className={styles.caseSide}>
                                <span>{t(`agentEval.${side}`)}</span>
                                {[
                                  ...new Set(
                                    entry.attempts[side].map(
                                      ({ status }) => status,
                                    ),
                                  ),
                                ].map((status) => (
                                  <StatusTag key={status} status={status} />
                                ))}
                              </div>
                            ))}
                            {entry.change !== "none" && (
                              <Tag
                                color={
                                  entry.change === "regression"
                                    ? "red"
                                    : entry.change === "flaky"
                                    ? "orange"
                                    : "green"
                                }
                              >
                                {t(`agentEval.filterOptions.${entry.change}`)}
                              </Tag>
                            )}
                          </div>
                        </div>
                      ),
                      children: (
                        <div className={styles.details}>
                          {sides.map((side) => (
                            <div className={styles.detailSide} key={side}>
                              <h3>{t(`agentEval.${side}`)}</h3>
                              {entry.attempts[side].map((attempt) => (
                                <AttemptDetail
                                  key={attempt.attempt_id}
                                  attempt={attempt}
                                  hasArtifact={(path) =>
                                    source === "live" ||
                                    Boolean(data?.files.has(path))
                                  }
                                  onArtifact={openArtifact}
                                />
                              ))}
                            </div>
                          ))}
                        </div>
                      ),
                    }))}
                />
              ) : (
                <Empty
                  image={Empty.PRESENTED_IMAGE_SIMPLE}
                  description={t("agentEval.noCases")}
                />
              )}
            </section>
          </>
        )}
      </div>
    </PageShell>
  );
}

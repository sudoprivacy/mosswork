import { useState } from "react";
import { Alert, Button, Progress, Select } from "antd";
import useRequest from "ahooks/es/useRequest";
import { Play } from "lucide-react";
import { useTranslation } from "react-i18next";
import { type EvaluationSuite } from "../../../api/modules/agentEval";
import { providerApi } from "../../../api/modules/provider";
import { parseApiError } from "../../../utils/apiError";
import { type EvaluationReport, sides } from "./report";
import { useOnlineRun } from "./useOnlineRun";
import styles from "./index.module.less";

export default function RunPanel({
  online,
  report,
  showLatest,
  onShowLive,
}: {
  online: ReturnType<typeof useOnlineRun>;
  report?: EvaluationReport;
  showLatest: boolean;
  onShowLive: () => void;
}) {
  const { t } = useTranslation();
  const [suite, setSuite] = useState<EvaluationSuite>("quick");
  const [model, setModel] = useState<string>();
  const [repeat, setRepeat] = useState(1);
  const models = useRequest(() => providerApi.listResolvedModels(), {
    ready: !online.unavailable,
  });
  const options = (models.data ?? []).map((item) => ({
    label: `${item.provider_name} / ${item.model}`,
    value: `${item.provider_name}/${item.model}`,
  }));
  const selected = options.find((option) => option.value === model)?.value;
  const plannedCount = (suite === "quick" ? 1 : 10) * repeat * sides.length;
  let planned = 0;
  let finished = 0;
  for (const entry of report?.cases ?? []) {
    for (const side of sides) {
      planned += entry.attempts[side].length;
      finished += entry.attempts[side].filter(
        (attempt) => attempt.status !== "incomplete",
      ).length;
    }
  }
  return (
    <section className={styles.runPanel}>
      <div className={styles.caseHeading}>
        <h2>{t("agentEval.runTitle")}</h2>
        {showLatest && (
          <Button onClick={onShowLive}>{t("agentEval.latestRun")}</Button>
        )}
      </div>
      <div className={styles.runControls}>
        <label>
          {t("agentEval.modelLabel")}
          <Select
            aria-label={t("agentEval.modelLabel")}
            value={selected}
            placeholder={t("agentEval.selectModel")}
            options={options}
            showSearch
            optionFilterProp="label"
            loading={models.loading}
            disabled={online.running || online.unavailable}
            onChange={setModel}
          />
        </label>
        <label>
          {t("agentEval.repeatLabel")}
          <Select
            aria-label={t("agentEval.repeatLabel")}
            value={repeat}
            disabled={online.running}
            onChange={setRepeat}
            options={[1, 2, 3].map((count) => ({
              value: count,
              label: t("agentEval.repeatValue", { count }),
            }))}
          />
        </label>
        <label>
          {t("agentEval.suiteLabel")}
          <Select
            aria-label={t("agentEval.suiteLabel")}
            value={suite}
            disabled={online.running}
            onChange={setSuite}
            options={[
              { value: "quick", label: t("agentEval.quickSuite") },
              { value: "full", label: t("agentEval.fullSuite") },
            ]}
          />
        </label>
        <Button
          type="primary"
          icon={<Play size={15} />}
          loading={online.starting}
          disabled={
            !selected || online.running || online.loading || online.unavailable
          }
          onClick={() => {
            if (!selected) return;
            onShowLive();
            online.start(selected, suite, repeat);
          }}
        >
          {t("agentEval.startRun")}
        </Button>
      </div>
      {!online.unavailable && !models.loading && options.length === 0 && (
        <p className={styles.muted}>
          {t(models.error ? "agentEval.modelError" : "agentEval.noModels")}
        </p>
      )}
      {!online.unavailable && (
        <p className={styles.muted}>
          {t("agentEval.plannedCount", { count: plannedCount })}
        </p>
      )}
      {online.unavailable && (
        <Alert
          type="warning"
          showIcon
          message={t("agentEval.onlineUnavailable")}
        />
      )}
      {online.startError && (
        <Alert
          type="error"
          showIcon
          message={t(
            parseApiError(online.startError)?.details?.reason ===
              "evaluation_model_unavailable"
              ? "agentEval.modelUnavailable"
              : "agentEval.startError",
          )}
        />
      )}
      {online.statusError && (
        <Alert type="warning" showIcon message={t("agentEval.statusError")} />
      )}
      {online.runId && (
        <div className={styles.runStatus} aria-live="polite">
          <span>
            {t(`agentEval.runState.${online.snapshot?.state ?? "running"}`)}
          </span>
          {planned > 0 && (
            <>
              <Progress
                percent={Math.round((100 * finished) / planned)}
                showInfo={false}
                size="small"
              />
              <span>{t("agentEval.finishedCount", { finished, planned })}</span>
            </>
          )}
        </div>
      )}
    </section>
  );
}

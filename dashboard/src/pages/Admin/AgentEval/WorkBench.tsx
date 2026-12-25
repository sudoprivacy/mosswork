import { useEffect, useRef, useState } from "react";
import useRequest from "ahooks/es/useRequest";
import {
  Alert,
  Button,
  Checkbox,
  Modal,
  Popover,
  Input,
  Image,
  InputNumber,
  Pagination,
  Select,
  Tag,
} from "antd";
import { ArrowLeft, Search, Users, Settings2, History } from "lucide-react";
import { useNavigate } from "react-router-dom";
import { useTranslation } from "react-i18next";
import {
  workbenchEvalApi as api,
  type Assignment,
  type Attempt,
  type Report,
  type Task,
  type Step,
} from "../../../api/modules/workbenchEval";
import { useServerTimezone } from "../../../hooks/useServerTimezone";
import { formatServerDateTime } from "../../../utils/formatMessageTime";
import { actionText, answerText, question, stepText } from "./chinese";
import { plotPreview } from "./plot";
import { brief } from "./brief";
import { ToolCall, ToolEnvironment } from "./WorkBenchTools";
import styles from "./WorkBench.module.less";

function TaskBrief({ task }: { task: Task }) {
  const info = brief(task);
  return (
    <div className={styles.brief}>
      {info && (
        <>
          <strong>场景</strong>
          <p>{info.scene}</p>
        </>
      )}
      <strong>任务</strong>
      <p className={styles.prompt}>{question(task)}</p>
      {info && (
        <>
          <strong>执行方式</strong>
          <p>
            {info.environment}。模拟时间为 2023 年 11 月 30 日。{info.execution}
          </p>
          <strong>验收标准</strong>
          <p>{info.criteria}</p>
          <small>
            官方校验器从初始数据重放操作，逐条比对最终记录。误改其他记录也会导致失败。
          </small>
        </>
      )}
    </div>
  );
}

function Plot({ revision, step }: { revision: string; step: Step }) {
  const { data, loading } = useRequest(() => plotPreview(revision, step), {
    refreshDeps: [revision, stepText(step)],
  });
  if (loading) return null;
  return data ? (
    <Image src={data} alt={stepText(step)} width="100%" />
  ) : (
    <small>暂无图表预览</small>
  );
}

function Results({ report, id }: { report: Report; id: string }) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const [filter, setFilter] = useState("all");
  const [tool, setTool] = useState<string>();
  const [page, setPage] = useState(1);
  const [error, setError] = useState(false);
  const { planned, experts, tasks, state } = report;
  const profiles = new Map(experts.map((e) => [e.agent_id, e]));
  const groups = new Map<string, Attempt[]>();
  for (const attempt of planned) {
    const key = attempt.task_id + "/" + attempt.repetition;
    const group = groups.get(key) ?? [];
    group.push(attempt);
    groups.set(key, group);
  }
  const taskMap = new Map(tasks.map((task) => [task.task_id, task]));
  const usage = new Map<string, number>();
  const calls = new Map(
    planned.map((a) => {
      const names = a.steps?.length
        ? a.steps.map((s) => s.tool)
        : (a.actions ?? []).map((action) => action.split(".func(")[0]);
      for (const name of names) usage.set(name, (usage.get(name) ?? 0) + 1);
      return [a.attempt_id, names];
    }),
  );
  const filtered = [...groups.entries()].filter(([, group]) => {
    if (tool && !group.some((a) => calls.get(a.attempt_id)?.includes(tool)))
      return false;
    if (filter === "paired") return group.length === 2;
    if (filter === "fail") return group.some((a) => a.status === "fail");
    if (filter === "effects") return group.some((a) => a.unwanted_side_effects);
    if (filter === "errors")
      return group.some(
        (a) =>
          a.error || a.status === "agent_error" || a.status === "infra_error",
      );
    if (filter === "rejected")
      return group.some((a) => a.steps?.some((step) => step.rejected));
    return true;
  });
  const currentPage = Math.min(page, Math.ceil(filtered.length / 10) || 1);
  const first = (currentPage - 1) * 10;
  const complete = planned.filter(
    (a) => a.status && !["running", "verifying"].includes(a.status),
  ).length;
  const status = (a: Attempt) =>
    state !== "running" &&
    (!a.status || ["running", "verifying"].includes(a.status))
      ? state
      : a.status ?? "queued";
  return (
    <>
      <ToolEnvironment />
      <div className={styles.row}>
        <strong>
          {t("wb." + state)} · {complete} / {planned.length}
        </strong>

        {state === "running" && (
          <Button
            danger
            onClick={() => api.cancel(id).catch(() => setError(true))}
          >
            {t("wb.cancel")}
          </Button>
        )}
      </div>
      {error && <Alert type="error" message={t("wb.error")} />}
      <div className={styles.scores}>
        {experts.map((e) => {
          const attempts = planned.filter((a) => a.agent_id === e.agent_id);
          const passed = attempts.filter((a) => a.status === "pass").length;
          const graded =
            passed + attempts.filter((a) => a.status === "fail").length;
          const percent = graded ? Math.round((100 * passed) / graded) : 0;
          return (
            <div className={styles.score} key={e.agent_id}>
              <strong>{e.name}</strong>
              <b>{graded ? percent + "%" : "—"}</b>
              <div className={styles.track}>
                <div style={{ width: percent + "%" }} />
              </div>
              <small>
                {t("wb.pass")} {passed}/{graded} · {t("wb.effects")}{" "}
                {attempts.filter((a) => a.unwanted_side_effects).length}
                {" · "}
                {t("wb.callCount", {
                  count: attempts.reduce<number>(
                    (n, a) => n + (calls.get(a.attempt_id)?.length ?? 0),
                    0,
                  ),
                })}
              </small>
            </div>
          );
        })}
      </div>
      <div className={styles.row}>
        <Select
          aria-label={t("wb.filter")}
          value={filter}
          onChange={(value) => {
            setFilter(value);
            setPage(1);
          }}
          options={[
            "all",
            "paired",
            "fail",
            "effects",
            "errors",
            "rejected",
          ].map((value) => ({ value, label: t("wb." + value) }))}
        />
        <Select
          allowClear
          showSearch
          optionFilterProp="label"
          aria-label={t("wb.filterTool")}
          placeholder={t("wb.filterTool")}
          disabled={!usage.size}
          value={tool}
          onChange={(value) => {
            setTool(value);
            setPage(1);
          }}
          options={[...usage]
            .sort((a, b) => b[1] - a[1])
            .map(([name, count]) => ({
              value: name,
              label: name + " · " + count,
            }))}
        />
        <small>{t("wb.groupCount", { count: filtered.length })}</small>
        {filtered.length > 10 && (
          <Pagination
            size="small"
            current={currentPage}
            total={filtered.length}
            pageSize={10}
            showSizeChanger={false}
            onChange={setPage}
          />
        )}
      </div>
      {!filtered.length && <p>{t("wb.noResults")}</p>}
      {filtered.slice(first, first + 10).map(([key, group]) => {
        const task = taskMap.get(group[0].task_id)!;
        const criteria = brief(task)?.criteria;
        return (
          <section className={styles.box} key={key}>
            <small>
              {t("wb." + task.domain)} · {task.task_id} ·{" "}
              {t("agentEval.repetition", { number: group[0].repetition })}
            </small>
            <p className={styles.reportTask}>{question(task)}</p>
            {criteria && <p>验收标准 · {criteria}</p>}
            <div className={styles.pair}>
              {group.map((a) => (
                <div key={a.attempt_id}>
                  <strong>{profiles.get(a.agent_id)?.name}</strong>
                  <Tag
                    color={
                      a.status === "pass"
                        ? "success"
                        : a.status === "fail"
                        ? "error"
                        : "default"
                    }
                  >
                    {t("wb." + status(a))}
                  </Tag>
                  {a.unwanted_side_effects && (
                    <Tag color="warning">{t("wb.effects")}</Tag>
                  )}
                  {a.elapsed_seconds != null && (
                    <small>
                      {a.elapsed_seconds} {t("wb.seconds")}
                    </small>
                  )}
                  <div className={styles.identity}>
                    <small>
                      {a.agent_id} · {profiles.get(a.agent_id)?.model}
                    </small>
                    {a.thread_id ? (
                      <Button
                        size="small"
                        type="primary"
                        onClick={() =>
                          navigate(
                            `/chat/${encodeURIComponent(
                              a.agent_id,
                            )}/${encodeURIComponent(a.thread_id!)}`,
                          )
                        }
                      >
                        {t("wb.openSession")}
                      </Button>
                    ) : a.history_failed ? (
                      <small>{t("wb.sessionFailed")}</small>
                    ) : (
                      a.actions && <small>{t("wb.legacySession")}</small>
                    )}
                  </div>
                  {a.model_replies?.length ? (
                    <details className={styles.calls}>
                      <summary>
                        {t("wb.replies", { count: a.model_replies.length })}
                      </summary>
                      {a.model_replies.map((reply, i) => (
                        <small key={i}>
                          {reply.model || t("wb.unknownModel")} ·{" "}
                          {reply.tokens ?? "—"} {t("wb.tokens")}
                          {reply.message_id && (
                            <div>
                              {t("wb.messageId")} {reply.message_id}
                            </div>
                          )}
                        </small>
                      ))}
                    </details>
                  ) : null}
                  {a.error && (
                    <p>
                      {t("wb.errors")} · <code>{a.error}</code>
                    </p>
                  )}
                  <div className={styles.answer}>
                    <h4>
                      {t("wb.actions")} · {calls.get(a.attempt_id)?.length}
                    </h4>
                    {a.steps?.length ? (
                      <ol>
                        {a.steps.map((step, i) => (
                          <li key={i}>
                            <ToolCall step={step} />
                            {!step.rejected &&
                              step.tool === "analytics.create_plot" &&
                              a.actions?.some(
                                (action) =>
                                  actionText(action) === stepText(step),
                              ) && (
                                <Plot
                                  revision={report.dataset.revision}
                                  step={step}
                                />
                              )}
                          </li>
                        ))}
                      </ol>
                    ) : a.actions?.length ? (
                      <ol>
                        {a.actions.map((action, i) => (
                          <li key={i}>
                            <details className={styles.trace}>
                              <summary>{actionText(action)}</summary>
                              <pre>{action}</pre>
                            </details>
                          </li>
                        ))}
                      </ol>
                    ) : status(a) === "running" ? (
                      t("wb.waiting")
                    ) : status(a) === "queued" ? (
                      t("wb.queued")
                    ) : (
                      t("wb.emptyActions")
                    )}
                    {a.status === "verifying" && <p>{t("wb.replay")}</p>}
                    {a.actions && (
                      <>
                        <h4>{t("wb.verdict")}</h4>
                        <p>
                          {t(
                            a.status === "pass" ? "wb.matched" : "wb.mismatch",
                          )}
                          {a.exact_match != null && (
                            <>
                              {" "}
                              · {t(a.exact_match ? "wb.exact" : "wb.different")}
                            </>
                          )}
                        </p>
                        <small>
                          {t("wb.timing", {
                            agent: a.agent_seconds ?? "—",
                            verify: a.verify_seconds ?? "—",
                            tokens: a.tokens ?? "—",
                          })}
                        </small>
                      </>
                    )}
                    {(a.actions || a.response) && (
                      <>
                        <h4>{t("wb.answer")}</h4>
                        <p>{answerText(a) || a.response || t("wb.empty")}</p>
                        {a.response &&
                          answerText(a) &&
                          a.response !== answerText(a) && (
                            <details className={styles.calls}>
                              <summary>{t("wb.original")}</summary>
                              <p>{a.response}</p>
                            </details>
                          )}
                      </>
                    )}
                  </div>
                </div>
              ))}
            </div>
          </section>
        );
      })}
    </>
  );
}

export default function WorkBench() {
  const { t } = useTranslation();
  const timezone = useServerTimezone();
  const dataset = useRequest(api.dataset);
  const experts = useRequest(api.experts);
  const history = useRequest(api.history);
  const revision = dataset.data?.revision;
  const tasks = useRequest(() => api.tasks(revision!), {
    ready: !!revision,
    refreshDeps: [revision],
  });
  const [categories, setCategories] = useState<string[]>([]);
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(1);
  const [preview, setPreview] = useState<Task>();
  const [selected, setSelected] = useState<Record<string, string[]>>({});
  const [target, setTarget] = useState<Task[]>();
  const [picks, setPicks] = useState<string[]>([]);
  const [showHistory, setShowHistory] = useState(false);
  const [selectedOnly, setSelectedOnly] = useState(false);
  const [repeat, setRepeat] = useState(1);
  const [concurrency, setConcurrency] = useState(2);
  const [timeout, setTimeoutSeconds] = useState(300);
  const [id, setId] = useState<string>();
  const pageRoot = useRef<HTMLDivElement>(null);
  const [report, setReport] = useState<Report>();
  const [failed, setFailed] = useState(false);
  const start = useRequest(api.start, {
    manual: true,
    onSuccess: (run) => {
      setId(run.run_id);
      history.refresh();
    },
  });
  const refreshHistory = history.refresh;
  useEffect(() => {
    if (!id) return;
    pageRoot.current?.scrollIntoView?.({ block: "start" });
    const controller = new AbortController();
    let timer: number;
    async function update(run: string) {
      try {
        const result = await api.report(run, controller.signal);
        if (controller.signal.aborted) return;
        setReport(result);
        setFailed(false);
        if (result.state !== "running") {
          refreshHistory();
          return;
        }
      } catch {
        if (controller.signal.aborted) return;
        setFailed(true);
      }
      timer = window.setTimeout(() => void update(run), 1000);
    }
    void update(id);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [id, refreshHistory]);
  const items = tasks.data ?? [];
  const chosen = items.filter((task) => selected[task.task_id]);
  const keyword = query.trim().toLowerCase();
  const results = items.filter(
    (task) =>
      (!selectedOnly || !!selected[task.task_id]) &&
      (!categories.length || categories.includes(task.domain)) &&
      [question(task), task.task, task.task_id].some((value) =>
        value.toLowerCase().includes(keyword),
      ),
  );
  const current = results.slice((page - 1) * 12, page * 12);
  const detail = preview && current.includes(preview) ? preview : current[0];
  const assignments: Assignment[] = chosen.map((task) => ({
    task_id: task.task_id,
    agent_ids: selected[task.task_id],
  }));
  const options = (experts.data ?? []).map((e) => ({
    value: e.agent_id,
    label: [e.name, e.model, !e.available && t("wb.unavailable")]
      .filter(Boolean)
      .join(" · "),
    disabled: !e.available,
  }));
  const minConcurrency = assignments.some((a) => a.agent_ids.length === 2)
    ? 2
    : 1;
  const count =
    assignments.reduce((n, a) => n + a.agent_ids.length, 0) * repeat;
  const available = new Set(
    options.filter((o) => !o.disabled).map((o) => o.value),
  );
  const unassigned = chosen.filter((task) => {
    const ids = selected[task.task_id];
    return !ids.length || !ids.every((id) => available.has(id));
  });
  const ready = chosen.length > 0 && !unassigned.length;
  const running = history.data?.find((run) => run.state === "running");
  function select(list: Task[], checked: boolean) {
    const next = { ...selected };
    for (const task of list) {
      if (checked) next[task.task_id] ??= [];
      else delete next[task.task_id];
    }
    setSelected(next);
    if (selectedOnly) setPage(1);
  }

  function openPicker(list: Task[]) {
    setTarget(list);
    const ids = selected[list[0].task_id] ?? [];
    setPicks(
      list.every((task) => selected[task.task_id]?.join() === ids.join())
        ? ids.filter((id) => available.has(id))
        : [],
    );
  }

  function applyExperts() {
    if (!target || !picks.length) return;
    const next = { ...selected };
    for (const task of target) next[task.task_id] = picks;
    setSelected(next);
    setTarget(undefined);
  }

  function chooseTask(task: Task) {
    setPreview(task);
    select([task], true);
  }

  function expertButton(task: Task) {
    const ids = selected[task.task_id];
    const names = ids?.map(
      (id) => experts.data?.find((e) => e.agent_id === id)?.name ?? id,
    );
    return (
      <Button
        className={styles.pick}
        type="default"
        icon={<Users size={16} />}
        onClick={() => openPicker([task])}
      >
        {names?.length ? names.join(" / ") : t("wb.assign")}
      </Button>
    );
  }

  const runSettings = (
    <div className={styles.settings}>
      {(
        [
          ["repeat", repeat, setRepeat, 1, 3],
          [
            "concurrency",
            Math.max(concurrency, minConcurrency),
            setConcurrency,
            minConcurrency,
            16,
          ],
          ["timeout", timeout, setTimeoutSeconds, 10, 3600],
        ] as const
      ).map(([key, value, change, min, max]) => (
        <label key={key}>
          {t("wb." + key)}
          <InputNumber
            min={min}
            max={max}
            precision={0}
            value={value}
            onChange={(n) => change(n ?? min)}
          />
        </label>
      ))}
    </div>
  );
  return (
    <div ref={pageRoot} className={styles.page}>
      {!id && revision && <ToolEnvironment revision={revision} />}
      <div className={id ? styles.reportNav : styles.toolbar}>
        {id && (
          <Button
            type="primary"
            icon={<ArrowLeft size={16} />}
            onClick={() => {
              setId(undefined);
              setReport(undefined);
              setFailed(false);
              experts.refresh();
            }}
          >
            {t("wb.back")}
          </Button>
        )}
        {!id && tasks.data && (
          <Input
            prefix={<Search size={16} />}
            allowClear
            placeholder={t("wb.search")}
            value={query}
            onChange={(e) => {
              setQuery(e.target.value);
              setPage(1);
            }}
          />
        )}
        <Button
          icon={<History size={16} />}
          onClick={() => {
            setShowHistory(true);
            history.refresh();
          }}
        >
          {t("wb.history")}
        </Button>
        {!id && tasks.data && (
          <Button
            type={selectedOnly ? "primary" : "default"}
            onClick={() => {
              if (!selectedOnly) {
                setQuery("");
                setCategories([]);
              }
              setSelectedOnly(!selectedOnly);
              setPage(1);
            }}
          >
            {t("wb.selectedOnly")} · {chosen.length}
          </Button>
        )}
        {!id && running && (
          <Button onClick={() => setId(running.run_id)}>
            {t("wb.running")}
          </Button>
        )}
      </div>
      {(failed || history.error || start.error || experts.error) && (
        <Alert type="error" message={t("wb.error")} />
      )}
      {id ? (
        report ? (
          <Results key={id} report={report} id={id} />
        ) : (
          <span>{t("wb.loading")}</span>
        )
      ) : dataset.error || tasks.error ? (
        <Alert
          type="warning"
          message={t("wb.setup")}
          action={
            <Button
              onClick={() =>
                dataset.error ? dataset.refresh() : tasks.refresh()
              }
            >
              {t("wb.retry")}
            </Button>
          }
        />
      ) : !tasks.data ? (
        <span>{t("wb.loading")}</span>
      ) : (
        <>
          <nav className={styles.categories}>
            {[
              { category: "all", count: items.length },
              ...(dataset.data?.categories ?? []),
            ].map(({ category, count }) => (
              <button
                key={category}
                aria-pressed={
                  category === "all"
                    ? !categories.length
                    : categories.includes(category)
                }
                onClick={() => {
                  setCategories(
                    category === "all"
                      ? []
                      : categories.includes(category)
                      ? categories.filter((c) => c !== category)
                      : [...categories, category],
                  );
                  setPage(1);
                }}
              >
                {t("wb." + category)} <span>{count}</span>
              </button>
            ))}
          </nav>
          <div className={styles.browser}>
            <section className={styles.box}>
              <div className={styles.row}>
                <Button
                  size="small"
                  disabled={!results.length}
                  onClick={() => select(results, true)}
                >
                  {t("wb.selectAll")} ({results.length})
                </Button>
                <Button
                  size="small"
                  disabled={!results.some((task) => selected[task.task_id])}
                  onClick={() => select(results, false)}
                >
                  {t("wb.removeAll")}
                </Button>
                {chosen.length > 0 && (
                  <Button
                    type="text"
                    size="small"
                    onClick={() => {
                      setSelected({});
                      setSelectedOnly(false);
                      setPage(1);
                    }}
                  >
                    {t("wb.clear")}
                  </Button>
                )}
              </div>
              {current.map((task) => (
                <div className={styles.item} key={task.task_id}>
                  <Checkbox
                    aria-label={task.task_id}
                    checked={!!selected[task.task_id]}
                    onChange={(e) => {
                      setPreview(task);
                      select([task], e.target.checked);
                    }}
                  />
                  <button
                    aria-pressed={task === detail}
                    onClick={() => chooseTask(task)}
                  >
                    <small>
                      {t("wb." + task.domain)} · {task.task_id}
                    </small>
                    <span>{question(task)}</span>
                  </button>
                  {selected[task.task_id] && expertButton(task)}
                </div>
              ))}
              <Pagination
                size="small"
                current={page}
                pageSize={12}
                total={results.length}
                showSizeChanger={false}
                onChange={setPage}
              />
            </section>
            <section className={styles.box} key={detail?.task_id}>
              <strong>{t("wb.preview")}</strong>
              {detail ? (
                <>
                  <small>
                    {detail.domains
                      .map((domain) => t("wb." + domain))
                      .join(" / ")}{" "}
                    · {detail.task_id}
                  </small>
                  <TaskBrief task={detail} />
                  <div className={styles.row}>
                    {selected[detail.task_id] ? (
                      expertButton(detail)
                    ) : (
                      <Button type="primary" onClick={() => chooseTask(detail)}>
                        {t("wb.add")}
                      </Button>
                    )}
                    {selected[detail.task_id] && (
                      <Button onClick={() => select([detail], false)}>
                        {t("wb.remove")}
                      </Button>
                    )}
                  </div>
                </>
              ) : (
                <p>{t("wb.none")}</p>
              )}
            </section>
          </div>
          <div className={styles.footer}>
            <strong>{t("wb.selected", { count: chosen.length })}</strong>
            <Button
              type={unassigned.length ? "primary" : "default"}
              icon={<Users size={16} />}
              disabled={!chosen.length}
              onClick={() => openPicker(chosen)}
            >
              {t("wb.batch")}
            </Button>
            {unassigned.length > 0 && (
              <small>{t("wb.pending", { count: unassigned.length })}</small>
            )}
            <div className={styles.row}>
              {count > 0 && <span>{t("wb.attempts", { count })}</span>}
              <Popover
                trigger="click"
                content={runSettings}
                placement="topRight"
              >
                <Button icon={<Settings2 size={16} />}>
                  {t("wb.settings")}
                </Button>
              </Popover>
              <Button
                type="primary"
                loading={start.loading}
                disabled={!ready || !!running}
                onClick={() =>
                  start.run(
                    revision!,
                    assignments,
                    repeat,
                    Math.max(concurrency, minConcurrency),
                    timeout,
                  )
                }
              >
                {t("wb.start")}
              </Button>
            </div>
          </div>
        </>
      )}
      <Modal
        centered
        width={640}
        title={t("wb.history")}
        open={showHistory}
        onCancel={() => setShowHistory(false)}
        footer={null}
      >
        <div className={styles.history}>
          {history.loading && !history.data
            ? t("wb.loading")
            : history.error
            ? t("wb.error")
            : !history.data?.length
            ? t("wb.noHistory")
            : history.data.map((run) => (
                <button
                  key={run.run_id}
                  onClick={() => {
                    setShowHistory(false);
                    if (run.run_id !== id) {
                      setReport(undefined);
                      setFailed(false);
                      setId(run.run_id);
                    }
                  }}
                >
                  <strong>{run.experts.join(" / ")}</strong>
                  <Tag>{t("wb." + run.state)}</Tag>
                  <span>
                    {formatServerDateTime(run.created_at, timezone)} ·{" "}
                    {t("wb.runCount", { count: run.planned })}
                  </span>
                </button>
              ))}
        </div>
      </Modal>
      <Modal
        centered
        width={620}
        title={t("wb.assign")}
        open={!!target}
        onCancel={() => setTarget(undefined)}
        okText={t("wb.apply")}
        cancelText={t("wb.cancelPicker")}
        okButtonProps={{
          disabled: !picks.length || picks.some((id) => !available.has(id)),
        }}
        onOk={applyExperts}
      >
        {target && (
          <>
            <div className={styles.scope}>
              {target.length === 1 ? (
                <TaskBrief task={target[0]} />
              ) : (
                t("wb.batchScope", { count: target.length })
              )}
            </div>
            {available.size > 0 && <strong>{t("wb.pick")}</strong>}
            <div className={styles.experts}>
              {options.map((option) => (
                <Checkbox
                  key={option.value}
                  checked={picks.includes(option.value)}
                  disabled={
                    option.disabled ||
                    (picks.length === 2 && !picks.includes(option.value))
                  }
                  onChange={(event) =>
                    setPicks(
                      event.target.checked
                        ? [...picks, option.value]
                        : picks.filter((id) => id !== option.value),
                    )
                  }
                >
                  {option.label}
                </Checkbox>
              ))}
            </div>
            {experts.loading
              ? t("wb.loading")
              : !available.size && (
                  <Alert
                    type="warning"
                    message={t(
                      experts.error
                        ? "wb.error"
                        : options.length
                        ? "wb.noExperts"
                        : "wb.emptyExperts",
                    )}
                    action={
                      <Button onClick={experts.refresh}>{t("wb.retry")}</Button>
                    }
                  />
                )}
          </>
        )}
      </Modal>
    </div>
  );
}

import { useEffect, useState } from "react";
import useRequest from "ahooks/es/useRequest";
import {
  agentEvalApi,
  type EvaluationSuite,
  type RunSnapshot,
} from "../../../api/modules/agentEval";

export function useOnlineRun() {
  const [runId, setRunId] = useState<string>();
  const [snapshot, setSnapshot] = useState<RunSnapshot>();
  const [statusError, setStatusError] = useState(false);
  const latest = useRequest(agentEvalApi.latest, {
    onSuccess: (run) => {
      if (run) setRunId((current) => current ?? run.run_id);
    },
  });
  const start = useRequest(agentEvalApi.start, {
    manual: true,
    onSuccess: (run) => {
      setSnapshot(undefined);
      setStatusError(false);
      setRunId(run.run_id);
    },
  });

  useEffect(() => {
    if (!runId) return;
    const controller = new AbortController();
    let timer: number;
    async function update(id: string) {
      try {
        const result = await agentEvalApi.status(id, controller.signal);
        if (controller.signal.aborted) return;
        setSnapshot(result);
        setStatusError(false);
        if (result.state !== "running") return;
      } catch {
        if (controller.signal.aborted) return;
        setStatusError(true);
      }
      timer = window.setTimeout(() => void update(id), 1600);
    }
    void update(runId);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [runId]);

  return {
    runId,
    snapshot,
    statusError,
    running: Boolean(runId && (!snapshot || snapshot.state === "running")),
    loading: latest.loading,
    unavailable: Boolean(latest.error),
    starting: start.loading,
    startError: start.error,
    start: (model: string, suite: EvaluationSuite, repeat: number) =>
      start.run(model, suite, repeat),
  };
}

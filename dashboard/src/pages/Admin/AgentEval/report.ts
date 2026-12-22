export const sides = ["baseline", "candidate"] as const;
export const statuses = [
  "pass",
  "fail",
  "infra_error",
  "needs_review",
  "incomplete",
] as const;

export type Side = (typeof sides)[number];
export type Status = (typeof statuses)[number];

type Assertion = {
  assertion: string;
  expected: string;
  actual: string;
  passed: boolean;
};
type Attempt = {
  attempt_id: string;
  case_id: string;
  case_version: string;
  side: Side;
  repetition: number;
  status: Status;
  error?: string;
  review?: string;
  elapsed_seconds?: number;
  tokens?: number;
  trace?: string;
  trace_url?: string;
  artifacts: string[];
  assertions: Assertion[];
};
type Version = {
  version: string;
  model: string;
  code_revision: string;
  skills_revision: string;
};
type CaseResult = {
  id: string;
  version: string;
  attempts: Record<Side, Attempt[]>;
  change: "regression" | "improvement" | "flaky" | "none";
};
export type EvaluationReport = {
  dataset: string;
  runId: string;
  versions: Record<Side, Version>;
  cases: CaseResult[];
  totals: Record<Side, Record<Status, number>>;
};

function record(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value))
    throw new Error("Invalid report");
  return value as Record<string, unknown>;
}

function requiredString(value: unknown) {
  if (typeof value !== "string" || !value)
    throw new Error("Invalid report field");
  return value;
}

function optionalString(value: unknown) {
  return typeof value === "string" ? value : undefined;
}

function optionalNumber(value: unknown) {
  return typeof value === "number" && Number.isFinite(value) && value >= 0
    ? value
    : undefined;
}

function version(value: unknown): Version {
  const data = record(value);
  return {
    version: requiredString(data.version),
    model: requiredString(data.model),
    code_revision: requiredString(data.code_revision),
    skills_revision: requiredString(data.skills_revision),
  };
}

function getChange(attempts: Record<Side, Attempt[]>): CaseResult["change"] {
  const base = new Set(attempts.baseline.map((attempt) => attempt.status));
  const candidate = new Set(
    attempts.candidate.map((attempt) => attempt.status),
  );
  if (
    [base, candidate].some(
      (results) => results.has("pass") && results.has("fail"),
    )
  )
    return "flaky";
  if (base.size === 1 && candidate.size === 1) {
    if (base.has("pass") && candidate.has("fail")) return "regression";
    if (base.has("fail") && candidate.has("pass")) return "improvement";
  }
  return "none";
}

export function parseReport(
  manifest: string,
  journal: string,
): EvaluationReport {
  const meta = record(JSON.parse(manifest));
  const runId = requiredString(meta.run_id);
  const versionData = record(meta.versions);
  if (!Array.isArray(meta.planned)) throw new Error("Missing attempts");
  const events = new Map<string, Record<string, unknown>>();
  const completeLines = journal.slice(0, journal.lastIndexOf("\n") + 1);
  for (const line of completeLines.split("\n")) {
    if (!line.trim()) continue;
    const event = record(JSON.parse(line));
    const id = requiredString(event.attempt_id);
    if (event.run_id !== undefined && event.run_id !== runId)
      throw new Error("Mismatched report");
    events.set(id, { ...events.get(id), ...event });
  }
  const totals = {
    baseline: {
      pass: 0,
      fail: 0,
      infra_error: 0,
      needs_review: 0,
      incomplete: 0,
    },
    candidate: {
      pass: 0,
      fail: 0,
      infra_error: 0,
      needs_review: 0,
      incomplete: 0,
    },
  };
  const cases = new Map<string, CaseResult>();
  const seen = new Set<string>();
  for (const value of meta.planned) {
    const plan = record(value);
    const id = requiredString(plan.attempt_id);
    const caseId = requiredString(plan.case_id);
    const caseVersion = requiredString(plan.case_version);
    const side = plan.side;
    const repetition = optionalNumber(plan.repetition);
    if (
      (side !== "baseline" && side !== "candidate") ||
      !repetition ||
      !Number.isInteger(repetition) ||
      seen.has(id)
    ) {
      throw new Error("Invalid attempt");
    }
    seen.add(id);
    const row = events.get(id) ?? {};
    const status = statuses.find((item) => item === row.status) ?? "incomplete";
    const assertions = Array.isArray(row.assertions)
      ? row.assertions.map((value: unknown) => {
          const check = record(value);
          if (typeof check.passed !== "boolean")
            throw new Error("Invalid assertion");
          return {
            assertion: requiredString(check.assertion),
            expected: optionalString(check.expected) ?? "",
            actual: optionalString(check.actual) ?? "",
            passed: check.passed,
          };
        })
      : [];
    const artifacts = Array.isArray(row.artifacts)
      ? row.artifacts.filter(
          (path): path is string =>
            typeof path === "string" && path.startsWith(`artifacts/${id}/`),
        )
      : [];
    const attempt: Attempt = {
      attempt_id: id,
      case_id: caseId,
      case_version: caseVersion,
      side,
      repetition,
      status,
      error: optionalString(row.error),
      review: optionalString(row.review),
      elapsed_seconds: optionalNumber(row.elapsed_seconds),
      tokens: optionalNumber(row.tokens),
      trace: optionalString(row.trace),
      trace_url: optionalString(row.trace_url),
      artifacts,
      assertions,
    };
    const entry = cases.get(caseId) ?? {
      id: caseId,
      version: caseVersion,
      attempts: { baseline: [], candidate: [] },
      change: "none",
    };
    entry.attempts[side].push(attempt);
    cases.set(caseId, entry);
    totals[side][status] += 1;
  }
  if ([...events.keys()].some((id) => !seen.has(id)))
    throw new Error("Mismatched attempts");
  return {
    dataset: requiredString(meta.dataset_version),
    runId,
    versions: {
      baseline: version(versionData.baseline),
      candidate: version(versionData.candidate),
    },
    cases: [...cases.values()].map((entry) => ({
      ...entry,
      change: getChange(entry.attempts),
    })),
    totals,
  };
}

export function safeTraceUrl(value?: string) {
  if (!value) return undefined;
  try {
    const url = new URL(value);
    if (
      ["http:", "https:"].includes(url.protocol) &&
      !url.username &&
      !url.password
    )
      return url.href;
  } catch {
    return undefined;
  }
}

export type { Attempt };

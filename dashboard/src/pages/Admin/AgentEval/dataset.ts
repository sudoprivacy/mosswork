type Assertion =
  | { kind: "file_exists"; path: string }
  | { kind: "csv_columns"; path: string; columns: string[] }
  | {
      kind: "csv_number";
      path: string;
      column: string;
      row: number;
      expected: string;
    }
  | { kind: "response_contains"; expected: string };

export type DatasetPreview = {
  version: string;
  cases: {
    id: string;
    version: string;
    prompt: string;
    review?: string;
    fixtures: { path: string; source: string }[];
    assertions: Assertion[];
  }[];
};

function object(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    throw new Error("Invalid dataset object");
  }
  return value as Record<string, unknown>;
}

function requiredText(value: unknown): string {
  if (typeof value !== "string" || !value.trim())
    throw new Error("Invalid dataset field");
  return value;
}

function assertion(value: unknown): Assertion {
  const check = object(value);
  if (check.kind === "response_contains") {
    return { kind: check.kind, expected: requiredText(check.expected) };
  }
  const path = requiredText(check.path);
  switch (check.kind) {
    case "file_exists":
      return { kind: check.kind, path };
    case "csv_columns":
      if (!Array.isArray(check.columns) || !check.columns.length) break;
      return {
        kind: check.kind,
        path,
        columns: check.columns.map(requiredText),
      };
    case "csv_number": {
      const row = check.row ?? 1;
      if (typeof row !== "number" || !Number.isInteger(row) || row < 1) break;
      return {
        kind: check.kind,
        path,
        row,
        column: requiredText(check.column),
        expected: requiredText(check.expected),
      };
    }
  }
  throw new Error("Invalid dataset assertion");
}

export function parseDataset(input: unknown): DatasetPreview {
  const data = object(input);
  if (!Array.isArray(data.cases) || !data.cases.length)
    throw new Error("Missing cases");
  const seen = new Set<string>();
  return {
    version: requiredText(data.version),
    cases: data.cases.map((entry) => {
      const item = object(entry);
      const id = requiredText(item.case_id);
      if (
        seen.has(id) ||
        !Array.isArray(item.assertions) ||
        !item.assertions.length
      ) {
        throw new Error("Invalid dataset case");
      }
      seen.add(id);
      return {
        id,
        version: requiredText(item.version),
        prompt: requiredText(item.prompt),
        review: item.review != null ? requiredText(item.review) : undefined,
        fixtures: Object.entries(object(item.fixtures ?? {})).map(
          ([path, source]) => ({
            path,
            source: requiredText(source),
          }),
        ),
        assertions: item.assertions.map(assertion),
      };
    }),
  };
}

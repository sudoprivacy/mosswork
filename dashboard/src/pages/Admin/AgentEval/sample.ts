import dataset from "../../../../../src/octop/infra/agent_eval/samples/sales_summary/dataset.json";
import baseline from "../../../../../src/octop/infra/agent_eval/samples/sales_summary/baseline.json";
import candidate from "../../../../../src/octop/infra/agent_eval/samples/sales_summary/candidate.json";
import { parseDataset } from "./dataset";

const inputs = import.meta.glob<string>(
  "../../../../../src/octop/infra/agent_eval/samples/sales_summary/inputs/*.csv",
  { eager: true, query: "?raw", import: "default" },
);

export const bundledDataset = parseDataset(dataset);
export const bundledVersions = { baseline, candidate };

export function bundledFiles() {
  return new Map(
    Object.entries(inputs).map(([path, content]) => {
      const name = path.slice(path.lastIndexOf("/") + 1);
      return [
        `inputs/${name}`,
        new File([content], name, { type: "text/csv" }),
      ];
    }),
  );
}

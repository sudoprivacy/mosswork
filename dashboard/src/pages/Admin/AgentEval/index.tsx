import { useTranslation } from "react-i18next";
import PageShell from "../../../layouts/PageShell";
import WorkBench from "./WorkBench";

export default function AgentEvalPage() {
  const { t } = useTranslation();
  return (
    <PageShell title={t("agentEval.title")}>
      <WorkBench />
    </PageShell>
  );
}

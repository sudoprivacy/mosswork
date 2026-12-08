import { useEffect, useState } from "react";
import { Alert, Button, List, Spin } from "antd";
import { useTranslation } from "react-i18next";
import { useNavigate } from "react-router-dom";
import {
  enterpriseAgentsApi,
  type EnterpriseAgent,
} from "../../../api/modules/enterpriseAgents";

export default function EnterpriseAgents() {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const [agents, setAgents] = useState<EnterpriseAgent[]>();
  const [error, setError] = useState("");
  useEffect(() => {
    let active = true;
    enterpriseAgentsApi.list().then(
      ({ agents }) => {
        if (active) setAgents(agents);
      },
      (e) => {
        if (active) setError(String(e));
      },
    );
    return () => {
      active = false;
    };
  }, []);
  if (error) return <Alert type="error" message={error} />;
  if (!agents) return <Spin />;
  return (
    <List
      dataSource={agents}
      locale={{ emptyText: t("enterpriseAgents.empty") }}
      renderItem={(agent) => (
        <List.Item
          actions={
            agent.can_run
              ? [
                  <Button
                    key="chat"
                    type="primary"
                    onClick={() =>
                      navigate(`/chat/enterprise-${agent.id}`, {
                        state: { newChat: true },
                      })
                    }
                  >
                    {t("chatWelcome.newChat")}
                  </Button>,
                ]
              : []
          }
        >
          <List.Item.Meta title={agent.name} description={agent.description} />
        </List.Item>
      )}
    />
  );
}

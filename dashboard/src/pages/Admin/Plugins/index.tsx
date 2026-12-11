import { useEffect, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { Alert, Button, List, Space, Spin, Tabs, Typography } from "antd";
import {
  pluginsApi,
  type PluginDeployment,
} from "../../../api/modules/plugins";
import { Puzzle, Store } from "lucide-react";
import PageShell from "../../../layouts/PageShell";
import TabLabel from "../../../components/TabLabel";
import { InstalledPluginsPanel } from "./InstalledPluginsPanel";
import { PluginMarketPanel } from "./PluginMarketPanel";

type TabKey = "installed" | "market";

function parseTab(raw: string | null): TabKey {
  if (raw === "market") return "market";
  // Legacy ?tab=agent-tools redirects to installed (tools live in plugin detail).
  return "installed";
}

export default function AdminPluginsPage() {
  const { t } = useTranslation();
  const [deployment, setDeployment] = useState<PluginDeployment>();
  const [loadError, setLoadError] = useState(false);
  const [refresh, setRefresh] = useState(0);
  useEffect(() => {
    let active = true;
    setLoadError(false);
    pluginsApi.deployment().then(
      (result) => {
        if (active) setDeployment(result);
      },
      () => {
        if (active) setLoadError(true);
      },
    );
    return () => {
      active = false;
    };
  }, [refresh]);
  const [searchParams, setSearchParams] = useSearchParams();
  const [activeTab, setActiveTab] = useState<TabKey>(() =>
    parseTab(searchParams.get("tab")),
  );

  useEffect(() => {
    setActiveTab(parseTab(searchParams.get("tab")));
  }, [searchParams]);

  const selectTab = (key: string) => {
    const next = parseTab(key);
    setActiveTab(next);
    if (next === "installed") {
      searchParams.delete("tab");
      setSearchParams(searchParams, { replace: true });
    } else {
      setSearchParams({ tab: next }, { replace: true });
    }
  };

  return (
    <PageShell.FillTabs
      title={t("pageShell.adminPlugins.title")}
      subtitle={t("pageShell.adminPlugins.subtitle")}
    >
      {loadError ? (
        <Alert
          type="error"
          message={t("plugins.loadError")}
          action={
            <Button onClick={() => setRefresh((n) => n + 1)}>
              {t("plugins.nodeRefresh")}
            </Button>
          }
        />
      ) : !deployment ? (
        <Spin />
      ) : deployment.managed ? (
        <Space direction="vertical">
          <Alert type="info" message={t("plugins.nodeDelivery")} />
          <Button onClick={() => setRefresh((n) => n + 1)}>
            {t("plugins.nodeRefresh")}
          </Button>
          <List
            dataSource={deployment.nodes}
            renderItem={(node) => (
              <List.Item key={node.node}>
                <Space direction="vertical">
                  <strong>
                    {node.node} ·{" "}
                    {t(
                      node.online
                        ? "plugins.nodeOnline"
                        : "plugins.nodeOffline",
                    )}
                  </strong>
                  <Typography.Text copyable={Boolean(node.set)}>
                    {node.reported
                      ? node.set || t("plugins.nodeLegacy")
                      : t("plugins.nodeUnknown")}
                  </Typography.Text>
                  {node.plugins.map((plugin) => (
                    <div key={plugin.id}>
                      {plugin.id} {plugin.version} ·{" "}
                      {t(
                        !plugin.enabled
                          ? "plugins.statusDisabled"
                          : plugin.loaded
                          ? "plugins.statusLoaded"
                          : "plugins.statusError",
                      )}{" "}
                      ·{" "}
                      <Typography.Text code copyable>
                        {plugin.sha256}
                      </Typography.Text>
                    </div>
                  ))}
                </Space>
              </List.Item>
            )}
          />
        </Space>
      ) : (
        <Tabs
          activeKey={activeTab}
          onChange={selectTab}
          items={[
            {
              key: "installed",
              label: (
                <TabLabel icon={Puzzle}>{t("plugins.tabInstalled")}</TabLabel>
              ),
              children: <InstalledPluginsPanel />,
            },
            {
              key: "market",
              label: <TabLabel icon={Store}>{t("plugins.tabMarket")}</TabLabel>,
              children: <PluginMarketPanel />,
            },
          ]}
        />
      )}
    </PageShell.FillTabs>
  );
}

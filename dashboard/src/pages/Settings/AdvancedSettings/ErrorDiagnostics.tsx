import { useCallback, useEffect, useState } from "react";
import { Alert, Button, Collapse, Input, Space, Typography } from "antd";
import { useTranslation } from "react-i18next";
import {
  getErrorDiagnostics,
  ERROR_DIAGNOSTICS_PAGE_SIZE,
  type ServerDiagnostic,
} from "../../../api/modules/errorDiagnostics";
import { clientDiagnostics } from "../../../utils/errorDiagnostics";
import { useServerTimezone } from "../../../hooks/useServerTimezone";
import { formatServerDateTime } from "../../../utils/formatMessageTime";

export default function ErrorDiagnostics() {
  const { t } = useTranslation();
  const timeZone = useServerTimezone();
  const [server, setServer] = useState<ServerDiagnostic[]>([]);
  const [client, setClient] = useState(clientDiagnostics);
  const [failure, setFailure] = useState("");
  const [loading, setLoading] = useState(false);
  const [identifier, setIdentifier] = useState("");
  const [hasMore, setHasMore] = useState(false);
  const refresh = useCallback(async (before?: number, filter = "") => {
    setLoading(true);
    setFailure("");
    try {
      const page = await getErrorDiagnostics(before, filter);
      setServer((records) => (before ? [...records, ...page] : page));
      setHasMore(page.length === ERROR_DIAGNOSTICS_PAGE_SIZE);
    } catch (error) {
      setFailure(error instanceof Error ? error.message : String(error));
    } finally {
      setClient(clientDiagnostics());
      setLoading(false);
    }
  }, []);
  useEffect(() => {
    void refresh();
  }, [refresh]);
  const items = [
    ...server.map((item) => {
      const context = [
        ["request_id", item.request_id],
        ["thread_id", item.thread_id],
        ["task_id", item.task_id],
        ["run_id", item.run_id],
      ].flatMap(([key, value]) => (value ? [`${key}=${value}`] : []));
      return {
        key: item.cursor,
        label: [
          formatServerDateTime(item.timestamp, timeZone),
          item.logger,
          ...context,
        ].join(" · "),
        children: (
          <>
            {context.length > 0 && (
              <Typography.Text copyable>{context.join(" ")}</Typography.Text>
            )}
            <pre style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>
              {item.text}
            </pre>
            {item.truncated && (
              <Alert message={t("errorDiagnostics.truncated")} type="warning" />
            )}
          </>
        ),
      };
    }),
    ...client.map((item, index) => ({
      key: `client-${index}`,
      label: `${formatServerDateTime(item.timestamp / 1000, timeZone)} · ${t(
        "errorDiagnostics.client",
      )}`,
      children: (
        <pre style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>
          {item.text}
        </pre>
      ),
    })),
  ];
  return (
    <Space direction="vertical" style={{ width: "100%" }}>
      <Typography.Title level={4}>
        {t("errorDiagnostics.title")}
      </Typography.Title>
      <Typography.Paragraph>
        {t("errorDiagnostics.description")}
      </Typography.Paragraph>
      <Space wrap>
        <Input.Search
          allowClear
          disabled={loading}
          maxLength={200}
          placeholder={t("errorDiagnostics.findById")}
          aria-label={t("errorDiagnostics.findById")}
          onSearch={(value) => {
            const filter = value.trim();
            setIdentifier(filter);
            setServer([]);
            setHasMore(false);
            void refresh(undefined, filter);
          }}
        />
        <Button
          loading={loading}
          onClick={() => void refresh(undefined, identifier)}
        >
          {t("errorDiagnostics.refresh")}
        </Button>
      </Space>
      {failure && <Alert type="error" message={failure} />}
      {items.length ? (
        <Collapse items={items} />
      ) : (
        <Typography.Text>{t("errorDiagnostics.empty")}</Typography.Text>
      )}
      {hasMore && (
        <Button
          loading={loading}
          onClick={() => void refresh(server.at(-1)?.cursor, identifier)}
        >
          {t("errorDiagnostics.loadMore")}
        </Button>
      )}
    </Space>
  );
}

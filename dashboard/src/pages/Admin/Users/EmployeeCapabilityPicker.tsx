import { useEffect, useState } from "react";
import { Alert, Button, Checkbox, Space, Spin, Tag } from "antd";
import { useTranslation } from "react-i18next";
import {
  usersApi,
  type EmployeeCapabilityAccess,
  type EmployeeCapabilitySelection,
} from "../../../api/modules/users";
import { apiErrorMessage } from "../../../utils/apiError";

export default function EmployeeCapabilityPicker({
  userId,
  disabled,
  onChange,
}: {
  userId: number;
  disabled: boolean;
  onChange: (selection: EmployeeCapabilitySelection | null) => void;
}) {
  const { t } = useTranslation();
  const [data, setData] = useState<EmployeeCapabilityAccess | null>(null);
  const [selected, setSelected] = useState<string[]>([]);
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    setData(null);
    setError("");
    onChange(null);
    void usersApi.capabilities(userId, controller.signal).then(
      (result) => {
        if (controller.signal.aborted) return;
        setData(result);
        setSelected(result.skill_ids);
      },
      (err) => {
        if (!controller.signal.aborted)
          setError(
            apiErrorMessage(
              err,
              t("employeeResources.capabilitiesLoadFailed"),
              t,
            ),
          );
      },
    );
    return () => controller.abort();
  }, [userId, attempt, onChange, t]);

  if (error) {
    return (
      <Alert
        type="error"
        showIcon
        message={error}
        action={
          <Button onClick={() => setAttempt(attempt + 1)}>
            {t("common.retry")}
          </Button>
        }
      />
    );
  }
  if (!data) return <Spin />;

  return (
    <Space direction="vertical">
      {data.items.map(({ id, inherited }) => (
        <Checkbox
          key={id}
          checked={selected.includes(id)}
          disabled={disabled}
          onChange={(event) => {
            const ids = event.target.checked
              ? [...selected, id]
              : selected.filter((skill) => skill !== id);
            setSelected(ids);
            const unchanged =
              ids.length === data.skill_ids.length &&
              data.skill_ids.every((skill) => ids.includes(skill));
            onChange(
              unchanged
                ? null
                : { skill_ids: ids, expected_revision: data.revision },
            );
          }}
        >
          <Space>
            {t(
              `employeeResources.capabilityNames.${id.slice(
                "capability:".length,
              )}`,
            )}
            {inherited && <Tag>{t("employeeResources.systemDefaults")}</Tag>}
          </Space>
        </Checkbox>
      ))}
    </Space>
  );
}

import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { credentialApi } from "../../../api/modules/credentials";
import styles from "./HitlApprovalCard.module.less";

export default function CredentialRequestCard({
  id,
  onDecision,
}: {
  id: string;
  onDecision: (type: "respond" | "reject") => void;
}) {
  const { t, i18n } = useTranslation();
  const [data, setData] =
    useState<Awaited<ReturnType<typeof credentialApi.dialog>>>();
  const [choice, setChoice] = useState("");
  const [values, setValues] = useState<Record<string, string>>({});
  const [save, setSave] = useState(false);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const decision = useRef(onDecision);
  useEffect(() => {
    decision.current = onDecision;
  }, [onDecision]);
  useEffect(() => {
    let active = true;
    credentialApi
      .dialog(id)
      .then((value) => {
        if (active) {
          setData(value);
          if (value.status === "submitted") decision.current("respond");
          if (value.status === "cancelled") decision.current("reject");
          setChoice(
            Object.values(value.options).flat()[0]?.credential_id ?? "",
          );
        }
      })
      .catch(() => {
        if (active) setFailed(true);
      });
    return () => {
      active = false;
    };
  }, [id]);
  const selected=data && Object.values(data.options).flat().find(x=>x.credential_id===choice);
  const address=data?.template.fields.find(f=>f.input_type==="url");
  const defaults: Record<string, string> = address?.default_value
    ? { [address.key]: address.default_value }
    : {};
  async function submit() {
    if (busy || !data) return;
    setBusy(true);
    setFailed(false);
    try {
      const status =
        data.status === "submitted"
          ? "submitted"
          : (
              await credentialApi.submitDialog(id, {
                save,
                ...(choice
                  ? { credential_id: choice, credential_version:selected?.current_version }
                  : { field_values: {...defaults,...values} }),
              })
            ).status;
      if (status !== "submitted") throw new Error();
      setValues({});
      setData({ ...data, status });
      onDecision("respond");
    } catch {
      setFailed(true);
    } finally {
      setBusy(false);
    }
  }
  const fields = data?.template.fields ?? [];
  const pending = data?.status === "pending";
  return (
    <form
      className={styles.card}
      onSubmit={(event) => {
        event.preventDefault();
        void submit();
      }}
    >
      <div className={styles.title}>{t("chat.credential.title")}</div>
      {data && (
        <p>
          {data.skill} · {data.template.name} ·{" "}
          {selected?.base_url ??
            (address && values[address.key]) ??
            address?.default_value ??
            data.template.target_policy.base_url}
        </p>
      )}
      {pending && data && (
        <>
          <label>
            {t("chat.credential.choose")}{" "}
            <select
              value={choice}
              onChange={(e) => {
                setChoice(e.target.value);
                setValues({});
              }}
            >
              {data.template.owner_type === "user" &&
                data.template.kind !== "oauth2" && (
                  <option value="">{t("chat.credential.new")}</option>
                )}
              {Object.values(data.options)
                .flat()
                .map((option) => (
                  <option
                    key={option.credential_id}
                    value={option.credential_id}
                  >
                    {option.display_name}
                  </option>
                ))}
            </select>
          </label>
          {!choice &&
            data.template.owner_type === "user" &&
            data.template.kind !== "oauth2" &&
            fields.map((field) => (
              <label key={field.key} className={styles.row}>
                {field.label[i18n.language.startsWith("zh") ? "zh" : "en"] ||
                  field.key}
                <input
                  required={field.required}
                  type={
                    field.secret ||
                    field.auth_role ||
                    field.input_type === "password"
                      ? "password"
                      : field.input_type
                  }
                  autoComplete="off"
                  value={values[field.key] ?? field.default_value ?? ""}
                  onChange={(e) =>
                    setValues({ ...values, [field.key]: e.target.value })
                  }
                />
              </label>
            ))}
          <label>
            <input
              type="checkbox"
              checked={save}
              onChange={(e) => setSave(e.target.checked)}
            />{" "}
            {t("chat.credential.save")}
          </label>
        </>
      )}
      {failed && <p role="alert">{t("chat.credential.failed")}</p>}
      <div className={styles.actions}>
        <button
          className={styles.actionButton}
          disabled={
            busy ||
            !data ||
            (!pending && data.status !== "submitted") ||
            (pending &&
              !choice &&
              (data.template.owner_type !== "user" ||
                data.template.kind === "oauth2"))
          }
        >
          {t("chat.credential.continue")}
        </button>
        <button
          type="button"
          className={styles.actionButton}
          disabled={busy || data?.status === "submitted"}
          onClick={async () => {
            setBusy(true);
            try {
              await credentialApi.cancelDialog(id);
              setValues({});
              onDecision("reject");
            } catch {
              setFailed(true);
            } finally {
              setBusy(false);
            }
          }}
        >
          {t("chat.credential.cancel")}
        </button>
      </div>
    </form>
  );
}

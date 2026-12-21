import { useEffect, useRef, useState } from "react";
import { Alert, Button, Input, Modal, Space, Spin } from "antd";
import { useTranslation } from "react-i18next";
import CaptchaField, { type CaptchaFieldHandle } from "./CaptchaField";
import type { PublicCaptchaConfig } from "./captchaAdapters";

export type DownloadPlatform = "windows" | "macos";
type Challenge = {
  challenge_id: string;
  captcha: PublicCaptchaConfig;
  image?: string;
};

const endpoint = "/api/auth/client-downloads";
const ns = "login.clientDownloads";

async function post<T>(
  path: string,
  body: object,
  signal: AbortSignal,
): Promise<T> {
  const response = await fetch(`${endpoint}/${path}`, {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal,
  });
  if (!response.ok) throw response;
  return response.json() as Promise<T>;
}

export default function DownloadVerification({
  platform,
  version,
  onClose,
}: {
  platform: DownloadPlatform;
  version: string;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const [generation, refresh] = useState(0);
  const [challenge, setChallenge] = useState<Challenge | null>(null);
  const [answer, setAnswer] = useState("");
  const [ready, setReady] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [wait, setWait] = useState(0);
  const active = useRef<AbortController | null>(null);
  const captcha = useRef<CaptchaFieldHandle>(null);

  function showError(reason: unknown, fallback: string) {
    if (reason instanceof Response && reason.status === 429) {
      setWait(Number(reason.headers.get("Retry-After")) || 0);
      setError("rateLimited");
    } else {
      setError(fallback);
    }
  }

  useEffect(() => {
    const controller = new AbortController();
    active.current = controller;
    setBusy(true);
    setError("");
    setChallenge(null);
    setReady(false);
    setAnswer("");
    void post<Challenge>("challenge", { platform, version }, controller.signal)
      .then((result) => {
        if (!controller.signal.aborted) setChallenge(result);
      })
      .catch((reason: unknown) => {
        if (!controller.signal.aborted)
          showError(reason, "challengeUnavailable");
      })
      .finally(() => {
        if (!controller.signal.aborted) setBusy(false);
      });
    return () => controller.abort();
  }, [platform, version, generation]);

  useEffect(() => {
    if (wait <= 0) return;
    const timer = window.setTimeout(() => setWait((value) => value - 1), 1000);
    return () => window.clearTimeout(timer);
  }, [wait]);

  async function verify() {
    const signal = active.current?.signal;
    if (!challenge || busy || !signal) return;
    setBusy(true);
    setError("");
    try {
      const token =
        challenge.captcha.provider === "image"
          ? answer.trim()
          : await captcha.current?.getToken();
      if (signal.aborted) return;
      if (!token) throw new Error();
      const result = await post<{ url: string }>(
        "verify",
        {
          challenge_id: challenge.challenge_id,
          captcha_token: token,
        },
        signal,
      );
      if (signal.aborted) return;
      const url = new URL(result.url, window.location.origin);
      if (
        url.origin !== window.location.origin ||
        url.pathname !== `${endpoint}/${platform}`
      )
        throw new Error();
      const link = document.createElement("a");
      link.href = url.href;
      link.download = "";
      link.referrerPolicy = "no-referrer";
      document.body.appendChild(link);
      link.click();
      link.remove();
      onClose();
    } catch (reason) {
      if (!signal.aborted) {
        showError(reason, "verificationFailed");
        setChallenge(null);
      }
    } finally {
      if (!signal.aborted) setBusy(false);
    }
  }

  const image = challenge?.captcha.provider === "image";
  return (
    <Modal
      open
      title={t(`${ns}.verifyTitle`, {
        platform: platform === "windows" ? "Windows" : "macOS",
      })}
      onCancel={onClose}
      width={400}
      footer={[
        <Button key="cancel" onClick={onClose}>
          {t("common.cancel")}
        </Button>,
        <Button
          key="download"
          type="primary"
          loading={busy && !!challenge}
          disabled={busy || !challenge || (image ? !answer.trim() : !ready)}
          onClick={() => void verify()}
        >
          {t(`${ns}.verifyDownload`)}
        </Button>,
      ]}
    >
      <Space direction="vertical" style={{ width: "100%" }}>
        {error && (
          <Alert
            type="error"
            role="alert"
            message={
              error === "rateLimited" && wait > 0
                ? t(`${ns}.retrySeconds`, { seconds: wait })
                : t(`${ns}.${error}`)
            }
          />
        )}
        {!challenge && busy && (
          <Spin aria-label={t(`${ns}.loadingChallenge`)} />
        )}
        {challenge &&
          (image ? (
            <>
              <img
                src={challenge.image}
                alt={t(`${ns}.challengeImage`)}
                style={{ maxWidth: "100%" }}
              />
              <Input
                aria-label={t(`${ns}.enterCode`)}
                placeholder={t(`${ns}.enterCode`)}
                value={answer}
                onChange={(event) => setAnswer(event.target.value)}
                autoComplete="off"
                maxLength={16}
                onPressEnter={() => {
                  if (answer.trim()) void verify();
                }}
              />
            </>
          ) : (
            <CaptchaField
              ref={captcha}
              config={challenge.captcha}
              onReadyChange={setReady}
              slideHint={t("login.slideHint")}
              slideVerifiedLabel={t("login.slideVerified")}
              unsupportedLabel={t("login.unsupportedCaptcha")}
            />
          ))}
        <Button
          type="link"
          disabled={busy || wait > 0}
          onClick={() => refresh((value) => value + 1)}
        >
          {t(`${ns}.refreshChallenge`)}
        </Button>
      </Space>
    </Modal>
  );
}

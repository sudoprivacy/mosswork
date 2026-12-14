import { useEffect, useRef, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { Alert, Button, Input, Spin, Tag } from "antd";
import {
  Ban,
  CalendarX,
  Check,
  Copy,
  Link2Off,
  Pause,
  UserX,
} from "lucide-react";
import BrandLockup from "../../components/BrandLockup";
import { request, setAuthToken } from "../../api/request";
import { message } from "../../utils/antdMessage";
import {
  apiErrorMessage,
  isNotFoundApiError,
  parseApiError,
  smsCooldownSeconds,
} from "../../utils/apiError";
import loginStyles from "../Login/Login.module.less";
import styles from "./index.module.less";

type VoucherView = {
  campaign: {
    name: string;
    subtitle?: string | null;
    amount_cny: string;
    valid_days: number;
    status: string;
  };
  voucher: { status: string; can_claim: boolean; can_recover: boolean };
  captcha: { provider: string; site_key?: string; mock?: boolean };
};

type ClaimResult = {
  voucher_code: string;
  status: string;
  auto_redeemed: boolean;
  amount_cny: string;
  web_login_url: string;
  client_downloads: {
    macos_url: string | null;
    windows_url: string | null;
    version: string;
  };
};

type TurnstileApi = {
  render: (
    el: HTMLElement,
    options: { sitekey: string; callback: (token: string) => void },
  ) => string;
  reset: (id?: string) => void;
};

type ExceptionKind =
  | "revoked"
  | "paused"
  | "ended"
  | "scheduled"
  | "claimed"
  | "invalid";

function turnstileApi(): TurnstileApi | undefined {
  return (window as unknown as { turnstile?: TurnstileApi }).turnstile;
}

function useNoReferrer() {
  useEffect(() => {
    const meta = document.createElement("meta");
    meta.name = "referrer";
    meta.content = "no-referrer";
    document.head.append(meta);
    return () => meta.remove();
  }, []);
}

export default function EventClaimPage() {
  const { qrToken = "" } = useParams();
  return <VoucherPage key={qrToken} qrToken={qrToken} />;
}

function VoucherPage({ qrToken }: { qrToken: string }) {
  const { t } = useTranslation();
  useNoReferrer();
  const [view, setView] = useState<VoucherView | null>(null);
  const [error, setError] = useState("");
  const [phone, setPhone] = useState("");
  const [code, setCode] = useState("");
  const [name, setName] = useState("");
  const [captchaToken, setCaptchaToken] = useState("");
  const navigate = useNavigate();
  const resultKey = "promo-claim:" + qrToken;
  const [result, setResult] = useState<ClaimResult | null>(() => {
    try {
      const saved = JSON.parse(sessionStorage.getItem(resultKey) || "null");
      return saved?.until > Date.now() ? saved.result : null;
    } catch {
      return null;
    }
  });
  const exchanging = useRef(false);
  const [busy, setBusy] = useState(false);
  const [cooldown, setCooldown] = useState(0);
  const [copied, setCopied] = useState(false);
  const [missing, setMissing] = useState(false);
  const widgetId = useRef<string | undefined>(undefined);

  useEffect(() => {
    void request<VoucherView>(`/public/events/vouchers/${qrToken}`)
      .then(setView)
      .catch((exc: unknown) => {
        const parsed = parseApiError(exc);
        if (
          parsed?.code === "VOUCHER_NOT_FOUND" ||
          parsed?.code === "NOT_FOUND" ||
          isNotFoundApiError(exc)
        ) {
          setMissing(true);
          setError("");
          return;
        }
        setError(apiErrorMessage(exc, t("eventClaim.invalidBody"), t));
      });
  }, [qrToken, t]);

  useEffect(() => {
    if (cooldown <= 0) return;
    const timer = window.setTimeout(
      () => setCooldown((value) => Math.max(0, value - 1)),
      1000,
    );
    return () => window.clearTimeout(timer);
  }, [cooldown]);

  useEffect(() => {
    if (
      !view ||
      view.captcha.provider !== "turnstile" ||
      !view.captcha.site_key
    )
      return;
    const script = document.createElement("script");
    script.src =
      "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit";
    script.async = true;
    script.onload = () => {
      const host = document.getElementById("turnstile-host");
      const api = turnstileApi();
      if (host && api && view.captcha.site_key) {
        widgetId.current = api.render(host, {
          sitekey: view.captcha.site_key,
          callback: (token) => setCaptchaToken(token),
        });
      }
    };
    document.head.append(script);
    return () => script.remove();
  }, [view]);

  function resetCaptcha() {
    setCaptchaToken("");
    const api = turnstileApi();
    if (api && widgetId.current) api.reset(widgetId.current);
  }

  async function sendCode() {
    setBusy(true);
    setError("");
    try {
      const res = await request<{ next_send_in: number }>(
        "/auth/phone/send-code",
        {
          method: "POST",
          body: JSON.stringify({
            phone,
            purpose: "event_claim",
            qr_token: qrToken,
            captcha_token: view?.captcha.mock ? "mock-ok" : captchaToken,
          }),
        },
      );
      setCooldown(res.next_send_in);
      resetCaptcha();
    } catch (exc: unknown) {
      setCooldown(smsCooldownSeconds(exc));
      setError(apiErrorMessage(exc, t("eventClaim.sendFailed"), t));
      resetCaptcha();
    } finally {
      setBusy(false);
    }
  }

  async function claim() {
    setBusy(true);
    setError("");
    try {
      const payload = await request<ClaimResult>("/public/events/claim", {
        method: "POST",
        body: JSON.stringify({
          qr_token: qrToken,
          phone,
          code,
          display_name: name || undefined,
        }),
      });
      setResult(payload);
      try {
        sessionStorage.setItem(
          resultKey,
          JSON.stringify({ result: payload, until: Date.now() + 300_000 }),
        );
      } catch {
        /* Storage is optional in private browsing. */
      }
    } catch (exc: unknown) {
      setError(apiErrorMessage(exc, t("eventClaim.claimFailed"), t));
    } finally {
      setBusy(false);
    }
  }

  async function openWeb(claim: ClaimResult) {
    if (exchanging.current) return;
    exchanging.current = true;
    setBusy(true);
    try {
      const link = new URL(claim.web_login_url, window.location.href);
      const handoff = link.searchParams.get("handoff_token");
      const exchange = (confirm_switch: boolean) =>
        request<{
          access_token: string;
          voucher_status: string;
          voucher_code: string;
        }>("/auth/phone/handoff", {
          method: "POST",
          body: JSON.stringify({ handoff_token: handoff, confirm_switch }),
        });
      let session;
      try {
        session = await exchange(false);
      } catch (error) {
        if (parseApiError(error)?.details?.reason !== "confirm_account_switch")
          throw error;
        if (!window.confirm(t("eventClaim.confirmSwitch"))) return;
        session = await exchange(true);
      }
      setAuthToken(session.access_token, true);
      sessionStorage.removeItem(resultKey);
      navigate("/chat", {
        replace: true,
        state:
          session.voucher_status === "claimed"
            ? { voucherCode: session.voucher_code }
            : null,
      });
    } catch (exc) {
      const code = parseApiError(exc)?.code;
      if (
        code === "HANDOFF_INVALID" ||
        code === "TOKEN_EXPIRED" ||
        code === "AUTH_FAILED"
      ) {
        window.location.assign(claim.web_login_url);
      } else {
        setError(apiErrorMessage(exc, t("login.phone.failed"), t));
      }
    } finally {
      exchanging.current = false;
      setBusy(false);
    }
  }

  const status = view?.voucher.status;
  const takenByOther = status === "claimed" || status === "redeemed";
  const showForm = Boolean(
    view && (view.voucher.can_claim || view.voucher.can_recover) && !result,
  );

  let exception: ExceptionKind | null = null;
  if (!result && !showForm) {
    if (!view && (error || missing)) exception = "invalid";
    else if (status === "revoked") exception = "revoked";
    else if (view?.campaign.status === "paused") exception = "paused";
    else if (status === "expired" || view?.campaign.status === "ended")
      exception = "ended";
    else if (
      view?.campaign.status === "draft" ||
      view?.campaign.status === "scheduled"
    )
      exception = "scheduled";
    else if (takenByOther) exception = "claimed";
  }

  const exceptionCopy: Record<
    ExceptionKind,
    { title: string; body: string; icon: typeof Ban }
  > = {
    scheduled: {
      title: t("eventClaim.scheduledTitle"),
      body: t("eventClaim.scheduledBody"),
      icon: CalendarX,
    },
    revoked: {
      title: t("eventClaim.revokedTitle"),
      body: t("eventClaim.revokedBody"),
      icon: Ban,
    },
    paused: {
      title: t("eventClaim.pausedTitle"),
      body: t("eventClaim.pausedBody"),
      icon: Pause,
    },
    ended: {
      title: t("eventClaim.endedTitle"),
      body: t("eventClaim.endedBody"),
      icon: CalendarX,
    },
    claimed: {
      title: t("eventClaim.claimedTitle"),
      body: t("eventClaim.claimedBody"),
      icon: UserX,
    },
    invalid: {
      title: t("eventClaim.invalidTitle"),
      body: missing
        ? t("eventClaim.invalidBody")
        : error || t("eventClaim.invalidBody"),
      icon: Link2Off,
    },
  };

  const state = exception ? exceptionCopy[exception] : null;
  const StateIcon = state?.icon;

  return (
    <main className={styles.page}>
      <section className={styles.card}>
        <BrandLockup className={styles.brand} />
        {!view && !error && !missing ? <Spin /> : null}
        <h1 className={styles.title}>
          {view?.campaign.name ?? t("eventClaim.fallbackTitle")}
        </h1>
        {view?.campaign.subtitle ? (
          <p className={styles.subtitle}>{view.campaign.subtitle}</p>
        ) : null}
        {view ? (
          <div className={styles.chips}>
            <span className={`${styles.chip} ${styles.chipAccent}`}>
              {t("eventClaim.amount", { amount: view.campaign.amount_cny })}
            </span>
            <span className={styles.chip}>
              {t("eventClaim.validDays", { days: view.campaign.valid_days })}
            </span>
          </div>
        ) : null}
        {state && StateIcon ? (
          <div className={styles.state} role="status">
            <span className={styles.stateIcon}>
              <StateIcon size={22} />
            </span>
            <h2 className={styles.stateTitle}>{state.title}</h2>
            <p className={styles.stateBody}>{state.body}</p>
          </div>
        ) : null}
        {result ? (
          <div className={styles.form}>
            <p className={styles.code}>{result.voucher_code}</p>
            {error ? <Alert type="error" showIcon message={error} /> : null}
            <Button
              icon={copied ? <Check size={16} /> : <Copy size={16} />}
              onClick={() => {
                void navigator.clipboard
                  .writeText(result.voucher_code)
                  .then(() => {
                    setCopied(true);
                    message.success(t("common.copied"));
                  });
              }}
            >
              {copied ? t("eventClaim.copied") : t("eventClaim.copy")}
            </Button>
            <Tag color={result.status === "redeemed" ? "success" : "default"}>
              {result.status === "redeemed"
                ? t(
                    result.auto_redeemed
                      ? "eventClaim.autoRedeemed"
                      : "eventClaim.redeemed",
                  )
                : t("eventClaim.manualRedeem")}
            </Tag>
            <div className={styles.actions}>
              <Button
                className={loginStyles.submitButton}
                type="primary"
                size="large"
                block
                href={result.web_login_url}
                loading={busy}
                onClick={(event) => {
                  event.preventDefault();
                  void openWeb(result);
                }}
                style={{ borderRadius: 8, height: 40, fontWeight: 500 }}
              >
                {t("eventClaim.openWeb")}
              </Button>
              {result.client_downloads.macos_url &&
              result.client_downloads.windows_url ? (
                <>
                  <Button
                    size="large"
                    block
                    href={result.client_downloads.macos_url}
                    style={{ borderRadius: 8 }}
                  >
                    {t("eventClaim.downloadMac")}
                  </Button>
                  <Button
                    size="large"
                    block
                    href={result.client_downloads.windows_url}
                    style={{ borderRadius: 8 }}
                  >
                    {t("eventClaim.downloadWindows")}
                  </Button>
                </>
              ) : (
                <p className={styles.lead} role="status">
                  {t("eventClaim.downloadsUnavailable")}
                </p>
              )}
            </div>
          </div>
        ) : null}
        {showForm ? (
          <form
            className={styles.form}
            onSubmit={(event) => {
              event.preventDefault();
              void claim();
            }}
          >
            <p className={styles.lead}>
              {view?.voucher.can_recover
                ? t("eventClaim.recoverHint")
                : takenByOther
                ? t("eventClaim.takenHint")
                : t("eventClaim.claimHint")}
            </p>
            <Input
              placeholder={t("eventClaim.name")}
              size="large"
              value={name}
              onChange={(event) => setName(event.target.value)}
              style={{ borderRadius: 8 }}
            />
            <Input
              placeholder={t("eventClaim.phone")}
              inputMode="tel"
              size="large"
              value={phone}
              onChange={(event) => setPhone(event.target.value)}
              style={{ borderRadius: 8 }}
            />
            {view?.captcha.provider === "turnstile" ? (
              <div id="turnstile-host" className={styles.captcha} />
            ) : null}
            <Button
              htmlType="button"
              size="large"
              block
              disabled={busy || cooldown > 0}
              onClick={() => void sendCode()}
              style={{ borderRadius: 8, height: 40 }}
            >
              {cooldown > 0
                ? t("eventClaim.resend", { seconds: cooldown })
                : t("eventClaim.sendCode")}
            </Button>
            <Input
              placeholder={t("eventClaim.smsCode")}
              inputMode="numeric"
              size="large"
              value={code}
              onChange={(event) => setCode(event.target.value)}
              style={{ borderRadius: 8 }}
            />
            {error ? <Alert type="error" showIcon message={error} /> : null}
            <Button
              className={loginStyles.submitButton}
              htmlType="submit"
              type="primary"
              size="large"
              block
              loading={busy}
              style={{ borderRadius: 8, height: 40, fontWeight: 500 }}
            >
              {view?.voucher.can_recover
                ? t("eventClaim.recover")
                : t("eventClaim.claim")}
            </Button>
          </form>
        ) : null}
        {error && !result && !showForm && !exception ? (
          <Alert type="error" showIcon message={error} />
        ) : null}
      </section>
    </main>
  );
}

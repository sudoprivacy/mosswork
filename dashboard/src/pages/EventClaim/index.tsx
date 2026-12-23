import { loginLogo, shubaoBrand } from "../../utils/branding";
import { useEffect, useRef, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { Alert, Button, Input, Spin, type InputRef } from "antd";
import {
  Ban,
  CalendarX,
  Check,
  Copy,
  Link2Off,
  Pause,
  UserX,
} from "lucide-react";
import { request, setAuthToken } from "../../api/request";
import { message } from "../../utils/antdMessage";
import {
  apiErrorMessage,
  isNotFoundApiError,
  parseApiError,
  smsCooldownSeconds,
} from "../../utils/apiError";
import DownloadVerification, {
  type DownloadPlatform,
} from "../Login/DownloadVerification";
import styles from "./index.module.less";

type VoucherView = {
  campaign: {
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
  const phoneInput = useRef<InputRef>(null);
  const codeInput = useRef<InputRef>(null);
  const [validation, setValidation] = useState<"send" | "claim" | null>(null);
  const normalizedPhone = phone
    .replace(/[\s-]/g, "")
    .replace(/^\+?86(?=1\d{10}$)/, "");
  const phoneError = !phone.trim()
    ? t("eventClaim.phoneRequired")
    : !/^1\d{10}$/.test(normalizedPhone)
    ? t("eventClaim.phoneFormat")
    : "";
  const smsCode = code.trim();
  const codeError = !smsCode
    ? t("eventClaim.codeRequired")
    : !/^\d{6}$/.test(smsCode)
    ? t("eventClaim.codeFormat")
    : "";
  const [platform, selectPlatform] = useState<DownloadPlatform | null>(null);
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
  const [action, setAction] = useState<"send" | "claim" | "open" | null>(null);
  const busy = action !== null;
  const [sentTo, setSentTo] = useState("");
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

  function validate(action: "send" | "claim") {
    setError("");
    setValidation(action);
    if (phoneError) {
      phoneInput.current?.focus();
      return false;
    }
    if (action === "claim" && codeError) {
      codeInput.current?.focus();
      return false;
    }
    return true;
  }

  function formError(exc: unknown, fallback: string) {
    return parseApiError(exc) ? apiErrorMessage(exc, fallback, t) : fallback;
  }

  async function sendCode() {
    if (!validate("send")) return;
    setAction("send");
    try {
      const res = await request<{ next_send_in: number }>(
        "/auth/phone/send-code",
        {
          method: "POST",
          body: JSON.stringify({
            phone: normalizedPhone,
            purpose: "event_claim",
            qr_token: qrToken,
            captcha_token: view?.captcha.mock ? "mock-ok" : captchaToken,
          }),
        },
      );
      setSentTo(normalizedPhone);
      setCooldown(res.next_send_in);
      resetCaptcha();
    } catch (exc: unknown) {
      setCooldown(smsCooldownSeconds(exc));
      setError(formError(exc, t("eventClaim.sendFailed")));
      resetCaptcha();
    } finally {
      setAction(null);
    }
  }

  async function claim() {
    if (!validate("claim")) return;
    setAction("claim");
    try {
      const payload = await request<ClaimResult>("/public/events/claim", {
        method: "POST",
        body: JSON.stringify({
          qr_token: qrToken,
          phone: normalizedPhone,
          code: smsCode,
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
      setError(formError(exc, t("eventClaim.claimFailed")));
    } finally {
      setAction(null);
    }
  }

  async function openWeb(claim: ClaimResult) {
    if (exchanging.current) return;
    exchanging.current = true;
    setAction("open");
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
      setAction(null);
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

  const currentStep = result ? 2 : sentTo && sentTo === normalizedPhone ? 1 : 0;
  const amount = (
    result?.amount_cny ??
    view?.campaign.amount_cny ??
    ""
  ).replace(/\.0+$/, "");
  return (
    <main className={styles.page}>
      <section className={styles.card}>
        <img
          className={styles.logo}
          src={loginLogo}
          data-brand={shubaoBrand ? "shubao" : undefined}
          alt={shubaoBrand ? t("app.shubaoBrand") : t("app.productName")}
        />
        <h1 className={styles.title}>{t("eventClaim.shubao.title")}</h1>
        {view && (
          <div className={styles.benefit}>
            <strong>{amount}</strong>
            <span>{t("eventClaim.shubao.creditUnit")}</span>
            <small>
              {t("eventClaim.shubao.duration", {
                days: view.campaign.valid_days,
              })}
            </small>
          </div>
        )}
        {!view && !result && !error && !missing && (
          <Spin className={styles.loading} />
        )}
        {(showForm || result) && (
          <ol
            className={styles.steps}
            aria-label={t("eventClaim.shubao.progress")}
          >
            {(["stepsPhone", "stepsVerify", "stepsResult"] as const).map(
              (step, i) => (
                <li
                  key={step}
                  aria-current={currentStep === i ? "step" : undefined}
                >
                  <span aria-hidden="true">{["①", "②", "③"][i]}</span>{" "}
                  {t(`eventClaim.shubao.${step}`)}
                </li>
              ),
            )}
          </ol>
        )}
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
            <h2 className={styles.resultTitle}>
              {result.status === "redeemed"
                ? t("eventClaim.shubao.credited", { amount })
                : t("eventClaim.shubao.pending")}
            </h2>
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
            <div className={styles.actions}>
              <Button
                className={styles.primary}
                type="primary"
                size="large"
                block
                href={result.web_login_url}
                loading={action === "open"}
                onClick={(event) => {
                  event.preventDefault();
                  void openWeb(result);
                }}
              >
                {t(
                  result.status === "redeemed"
                    ? "eventClaim.shubao.openWeb"
                    : "eventClaim.shubao.redeemWeb",
                )}
              </Button>
              {result.client_downloads.macos_url &&
              result.client_downloads.windows_url ? (
                <>
                  <Button
                    size="large"
                    block
                    onClick={() => selectPlatform("macos")}
                    style={{ borderRadius: 8 }}
                  >
                    {t("eventClaim.downloadMac")}
                  </Button>
                  <Button
                    size="large"
                    block
                    onClick={() => selectPlatform("windows")}
                    style={{ borderRadius: 8 }}
                  >
                    {t("eventClaim.downloadWindows")}
                  </Button>
                  {platform && (
                    <DownloadVerification
                      platform={platform}
                      version={result.client_downloads.version}
                      onClose={() => selectPlatform(null)}
                    />
                  )}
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
            noValidate
            className={styles.form}
            onSubmit={(event) => {
              event.preventDefault();
              void claim();
            }}
          >
            {view?.voucher.can_recover && (
              <p className={styles.lead}>{t("eventClaim.recoverHint")}</p>
            )}
            <Input
              aria-label={t("eventClaim.name")}
              autoComplete="name"
              maxLength={80}
              placeholder={t("eventClaim.name")}
              size="large"
              value={name}
              onChange={(event) => setName(event.target.value)}
              style={{ borderRadius: 8 }}
            />
            <Input
              ref={phoneInput}
              required
              aria-invalid={Boolean(validation && phoneError)}
              aria-describedby={
                validation && phoneError ? "phone-error" : undefined
              }
              aria-label={t("eventClaim.phone")}
              autoComplete="tel"
              placeholder={t("eventClaim.phone")}
              inputMode="tel"
              size="large"
              value={phone}
              onChange={(event) => setPhone(event.target.value)}
              style={{ borderRadius: 8 }}
            />
            {validation && phoneError && (
              <p id="phone-error" role="alert" className={styles.fieldError}>
                {phoneError}
              </p>
            )}
            {view?.captcha.provider === "turnstile" ? (
              <div id="turnstile-host" className={styles.captcha} />
            ) : null}
            <div className={styles.smsRow}>
              <Input
                ref={codeInput}
                required
                aria-invalid={Boolean(validation === "claim" && codeError)}
                aria-describedby={
                  validation === "claim" && codeError ? "code-error" : undefined
                }
                aria-label={t("eventClaim.smsCode")}
                placeholder={t("eventClaim.smsCode")}
                autoComplete="one-time-code"
                inputMode="numeric"
                size="large"
                value={code}
                onChange={(event) => setCode(event.target.value)}
              />
              <Button
                htmlType="button"
                size="large"
                block
                disabled={busy || cooldown > 0}
                loading={action === "send"}
                onClick={() => void sendCode()}
              >
                {cooldown > 0
                  ? t("eventClaim.resend", { seconds: cooldown })
                  : t("eventClaim.sendCode")}
              </Button>
            </div>
            {validation === "claim" && codeError && (
              <p id="code-error" role="alert" className={styles.fieldError}>
                {codeError}
              </p>
            )}
            <p className={styles.privacy}>{t("eventClaim.shubao.privacy")}</p>
            {error ? <Alert type="error" showIcon message={error} /> : null}
            <Button
              className={styles.primary}
              htmlType="submit"
              type="primary"
              size="large"
              block
              disabled={busy}
              loading={action === "claim"}
            >
              {view?.voucher.can_recover
                ? t("eventClaim.shubao.recover")
                : t("eventClaim.shubao.claim", { amount })}
            </Button>
            <p className={styles.terms}>{t("eventClaim.shubao.terms")}</p>
          </form>
        ) : null}
        {error && !result && !showForm && !exception ? (
          <Alert type="error" showIcon message={error} />
        ) : null}
      </section>
    </main>
  );
}

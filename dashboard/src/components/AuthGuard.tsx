import {
  CanonicalIdentityProvider,
  useCanonicalAuthMode,
  useCanonicalIdentity,
} from "../hooks/useCanonicalIdentity";
import {
  CanonicalAccountScreen,
  CanonicalMemberLogin,
} from "../pages/Login/CanonicalLogin";
import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Alert, Spin } from "antd";
import { useTranslation } from "react-i18next";
import { canonicalIdentityApi } from "../api/modules/canonicalIdentity";
import {
  AUTH_TOKEN_CHANGED_EVENT,
  FORBIDDEN_EVENT,
  clearAuthToken,
  getAuthToken,
} from "../api/request";
import { authApi, type MossworkUser } from "../api/modules/auth";
import { applyUserLocale } from "../utils/locale";
import { isNetworkFetchError } from "../utils/networkError";
import { CurrentUserProvider } from "../hooks/useCurrentUser";
import BootOfflinePanel from "./BootOfflinePanel";
import { tokenSessionIdentity } from "../utils/authSession";

interface AuthGuardProps {
  children: React.ReactNode;
  canonicalReview?: boolean;
}

function CanonicalReviewContent({
  children,
  phoneLoginAvailable,
  passwordLoginAvailable,
}: {
  children: React.ReactNode;
  phoneLoginAvailable: boolean;
  passwordLoginAvailable: boolean;
}) {
  const session = useCanonicalIdentity();
  if (session.isLoading || session.isPending) return <Spin fullscreen />;
  if (!session.hasAccessToken || !session.identity || session.error) {
    return (
      <CanonicalAccountScreen
        phoneLoginAvailable={phoneLoginAvailable}
        passwordLoginAvailable={passwordLoginAvailable}
      />
    );
  }
  // This profile permits displaying the page. Each original review request
  // still requires its independent current full-model and projection grants.
  return children;
}

/**
 * Gate every protected route on (a) the initial admin existing and
 * (b) a valid JWT in localStorage. mosswork always requires auth — there is
 * no "password protection disabled" mode like finnie had.
 *
 * Always wait for ``/api/setup/status`` (and ``/auth/me`` when a token
 * exists) before mounting children. Optimistic shell render with a stale
 * token would fire ``/api/agents`` / capabilities / update probes and get
 * 503'd by setup lockdown on first boot.
 *
 * When unauthenticated we must NOT render children: MainLayout / AgentProvider
 * would fire authenticated APIs, trip the 401 interceptor, and race the
 * navigate back to ``/login``.
 *
 * When the backend is unreachable (offline / Failed to fetch), show an
 * explicit offline panel with Retry instead of mounting a blank shell.
 *
 * Auth is checked on mount, session changes and explicit offline retry. Do not put
 * ``navigate`` in the effect deps: under ``BrowserRouter``, React Router's
 * navigate identity changes with the location, which would re-run the gate
 * on every sidebar click and flash a full-page spinner.
 */
export default function AuthGuard({
  children,
  canonicalReview,
}: AuthGuardProps) {
  const { t } = useTranslation();
  const { status, error, retry } = useCanonicalAuthMode();
  if (error) return <BootOfflinePanel onRetry={retry} />;
  if (!status) return <Spin fullscreen />;
  if (status.mode === "canonical") {
    if (canonicalReview) {
      return (
        <CanonicalIdentityProvider
          passwordLogin={canonicalIdentityApi.passwordLogin}
        >
          <CanonicalReviewContent
            phoneLoginAvailable={status.phone_login_available}
            passwordLoginAvailable={status.password_login_available === true}
          >
            {children}
          </CanonicalReviewContent>
        </CanonicalIdentityProvider>
      );
    }
    // The account shell has its own UUID profile. Integer runtime children
    // remain unmounted until their real canonical/resource adapters are ready.
    return (
      <CanonicalMemberLogin
        phoneLoginAvailable={status.phone_login_available}
        passwordLoginAvailable={status.password_login_available === true}
      />
    );
  }
  if (canonicalReview) {
    return <Alert type="error" message={t("humanReview.unavailable")} />;
  }
  return <StandaloneAuthGuard>{children}</StandaloneAuthGuard>;
}

export function StandaloneAuthGuard({ children }: AuthGuardProps) {
  const navigate = useNavigate();
  const navigateRef = useRef(navigate);
  navigateRef.current = navigate;

  const [checking, setChecking] = useState(true);
  const [authed, setAuthed] = useState(false);
  const [user, setUser] = useState<MossworkUser | null>(null);
  const [offline, setOffline] = useState(false);
  const [retryKey, setRetryKey] = useState(0);
  const [identity, setIdentity] = useState(() =>
    tokenSessionIdentity(getAuthToken()),
  );

  useEffect(() => {
    const changed = () => {
      const next = tokenSessionIdentity(getAuthToken());
      if (next === identity) return;
      setChecking(true);
      setAuthed(false);
      setUser(null);
      setIdentity(next);
    };
    window.addEventListener(AUTH_TOKEN_CHANGED_EVENT, changed);
    window.addEventListener("storage", changed);
    return () => {
      window.removeEventListener(AUTH_TOKEN_CHANGED_EVENT, changed);
      window.removeEventListener("storage", changed);
    };
  }, [identity]);

  useEffect(() => {
    let cancelled = false;

    const check = async () => {
      setOffline(false);
      try {
        const status = await authApi.getAuthStatus();

        // No admin yet → push to setup wizard; drop any leftover JWT from a
        // previous install so background prefetch cannot stampede lockdown.
        if (status.setup_required) {
          clearAuthToken();
          if (!cancelled) navigateRef.current("/setup", { replace: true });
          return;
        }

        // Setup done. Need a token.
        const token = getAuthToken();
        if (!token) {
          if (!cancelled) {
            setAuthed(false);
            // Stay on the spinner until navigation away completes — do not
            // flip ``checking`` off or children would mount and 401→/login.
            navigateRef.current("/login", { replace: true });
          }
          return;
        }

        // Validate the token by hitting /auth/me. On 401 the request.ts
        // interceptor already kicks the user back to /login, so we just
        // need to swallow the throw here.
        try {
          const me = await authApi.me();
          await applyUserLocale(me.locale);
          if (!cancelled && tokenSessionIdentity(getAuthToken()) === identity) {
            setUser(me);
            setAuthed(true);
            setChecking(false);
          }
        } catch (err) {
          if (cancelled) return;
          if (isNetworkFetchError(err)) {
            setOffline(true);
            setChecking(false);
            setAuthed(false);
            return;
          }
          setAuthed(false);
          navigateRef.current("/login", { replace: true });
        }
      } catch (err) {
        if (cancelled) return;
        // Backend unreachable (or setup/status otherwise failed) — do not
        // mount MainLayout with a null user (that produced a blank white
        // shell with no recovery action).
        void err;
        setOffline(true);
        setChecking(false);
        setAuthed(false);
      }
    };

    void check();
    return () => {
      cancelled = true;
    };
  }, [retryKey, identity]);

  useEffect(() => {
    if (!authed) return;
    let cancelled = false;
    let inFlight = false;
    const refresh = async () => {
      if (inFlight || document.visibilityState === "hidden") return;
      inFlight = true;
      try {
        const me = await authApi.me();
        if (!cancelled && tokenSessionIdentity(getAuthToken()) === identity) {
          setUser((previous) =>
            JSON.stringify(previous) === JSON.stringify(me) ? previous : me,
          );
        }
      } catch {
        // The API handles expired sessions. Retry on the next focus.
      } finally {
        inFlight = false;
      }
    };
    window.addEventListener("focus", refresh);
    window.addEventListener(FORBIDDEN_EVENT, refresh);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      cancelled = true;
      window.removeEventListener("focus", refresh);
      window.removeEventListener(FORBIDDEN_EVENT, refresh);
      document.removeEventListener("visibilitychange", refresh);
    };
  }, [authed, identity]);

  if (offline) {
    return (
      <BootOfflinePanel
        onRetry={() => {
          setChecking(true);
          setAuthed(false);
          setOffline(false);
          setRetryKey((k) => k + 1);
        }}
      />
    );
  }

  if (checking || !authed) {
    return (
      <div
        style={{
          height: "100dvh",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          background: "var(--fn-bg-layout)",
        }}
      >
        <Spin size="large" />
      </div>
    );
  }

  return (
    <CurrentUserProvider user={user} setUser={setUser}>
      {children}
    </CurrentUserProvider>
  );
}

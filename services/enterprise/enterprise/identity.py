import logging
import time
from dataclasses import dataclass
from functools import wraps
from urllib.parse import urlencode, urlsplit

import requests
from authlib.integrations.base_client.errors import OAuthError
from authlib.integrations.django_client import OAuth
from django.conf import settings
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET, require_POST
from joserfc.errors import JoseError


class ServiceError(Exception):
    def __init__(self, message, status=503):
        super().__init__(message)
        self.status = status


def bridge(path, data):
    base = settings.MOSS_RUNTIME_URL
    if not base or not settings.MOSS_RUNTIME_SECRET:
        raise ServiceError("请配置 moss-server 运行时连接。")
    if urlsplit(base).scheme != "https" and urlsplit(base).hostname not in {
        "localhost",
        "127.0.0.1",
        "moss-server",
        "mosswork",
    }:
        raise ServiceError("运行时连接需要 HTTPS。")
    try:
        response = requests.post(
            base + "/" + path,
            json=data,
            headers={"Authorization": "Bearer " + settings.MOSS_RUNTIME_SECRET},
            timeout=(3, 110),
            allow_redirects=False,
        )
        if response.status_code in {403, 404}:
            raise ServiceError("当前账号或资源授权不可用。", 403)
        if path in {"preview-skill", "install-skill", "connector-key"} and response.status_code in {
            400,
            409,
            422,
        }:
            if path == "connector-key":
                raise ServiceError(
                    "连接器凭证未保存，请检查实例名称和所选连接器的凭据字段。", response.status_code
                )
            envelope = response.json()
            message = envelope.get("error", {}).get("message") or "配置参数无效，请检查后重试。"
            raise ServiceError(message, response.status_code)
        response.raise_for_status()
        return response.json()
    except (requests.RequestException, ValueError):
        raise ServiceError("moss-server 响应异常，请检查服务连接。") from None


@dataclass(frozen=True)
class Actor:
    id: int
    name: str
    department: str
    admin: bool
    manager: bool


def identity(uid, session_ref=None):
    data = bridge("identity", {"user_id": uid, "session_ref": session_ref})
    if data.get("id") != uid:
        raise ServiceError("用户身份不匹配。", 403)
    return Actor(uid, data["name"], data["department"], data["admin"], data["manager"])


def protected(view):
    @wraps(view)
    def check(request, *args, **kwargs):
        uid = request.session.get("moss_id")
        if not uid:
            return (
                JsonResponse({"error": "请登录。"}, status=401)
                if request.path.startswith("/api/")
                else redirect("/")
            )
        try:
            request.actor = identity(uid, request.session.get("session_ref"))
            return view(request, *args, **kwargs)
        except ServiceError as exc:
            return JsonResponse({"error": str(exc)}, status=exc.status)

    return check


def oidc():
    if settings.MOSS_LOGIN_URL:
        base = settings.MOSS_LOGIN_URL
        if (
            urlsplit(base).scheme != "https"
            and urlsplit(base).hostname not in {"localhost", "127.0.0.1", settings.LAN_HOST}
        ) or len(settings.MOSS_OAUTH_SECRET) < 32:
            raise ServiceError("mosswork OAuth 客户端尚未配置。")
        return OAuth().register(
            "mosswork",
            client_id="moss-enterprise",
            client_secret=settings.MOSS_OAUTH_SECRET,
            authorize_url=base + "/enterprise-oauth/authorize",
            access_token_url=settings.MOSS_BACKCHANNEL_URL + "/enterprise-oauth/token",
            client_kwargs={
                "scope": "mosswork.identity",
                "code_challenge_method": "S256",
                "token_endpoint_auth_method": "client_secret_basic",
            },
        )

    if not all([settings.OIDC_ISSUER, settings.OIDC_CLIENT_ID, settings.OIDC_CLIENT_SECRET]):
        raise ServiceError("统一登录尚未配置，请联系管理员。")
    return OAuth().register(
        "enterprise",
        client_id=settings.OIDC_CLIENT_ID,
        client_secret=settings.OIDC_CLIENT_SECRET,
        server_metadata_url=settings.OIDC_ISSUER + "/.well-known/openid-configuration",
        client_kwargs={"scope": "openid profile", "code_challenge_method": "S256"},
    )


@require_GET
def login(request):
    try:
        client = oidc()
        if (
            not settings.MOSS_LOGIN_URL
            and client.load_server_metadata()["issuer"] != settings.OIDC_ISSUER
        ):
            raise ServiceError("统一登录签发方不匹配。")
        response = client.authorize_redirect(request, settings.ORIGIN + "/auth/callback")
        if settings.MOSS_LOGIN_URL and (
            request.GET.get("prompt") == "login" or request.session.get("signed_out")
        ):
            target = urlsplit(response["Location"])
            return_to = target.path + "?" + target.query
            return redirect(
                settings.MOSS_LOGIN_URL + "/login?" + urlencode({"return_to": return_to})
            )
        return response
    except (ServiceError, OAuthError, requests.RequestException, ValueError, KeyError):
        return render(
            request,
            "login.html",
            {"error": "统一登录未就绪，请联系管理员检查 OIDC 配置。"},
            status=503,
        )


@require_GET
def callback(request):
    try:
        client = oidc()
        token = client.authorize_access_token(request)
        session_ref = None
        expires = None
        if settings.MOSS_LOGIN_URL:
            response = requests.get(
                settings.MOSS_BACKCHANNEL_URL + "/enterprise-oauth/userinfo",
                headers={"Authorization": "Bearer " + token["access_token"]},
                timeout=5,
                allow_redirects=False,
            )
            response.raise_for_status()
            profile = response.json()
            uid = int(profile["moss_user_id"])
            session_ref = profile["session_ref"]
            expires = int(profile["expires_at"]) - int(time.time())
            if not session_ref or expires <= 0:
                raise ValueError("expired session")
        else:
            claims = token["userinfo"]
            if (
                not token.get("id_token")
                or claims["iss"] != settings.OIDC_ISSUER
                or not claims["sub"]
            ):
                raise ValueError("invalid identity")
            binding = bridge("resolve", {"issuer": claims["iss"], "subject": claims["sub"]})
            uid = int(binding["id"])
        identity(uid, session_ref)
    except (
        JoseError,
        OAuthError,
        requests.RequestException,
        ValueError,
        KeyError,
        TypeError,
        ServiceError,
    ) as exc:
        logging.getLogger(__name__).warning(
            "Identity callback rejected: %s %s %s",
            type(exc).__name__,
            getattr(exc, "error", ""),
            getattr(getattr(exc, "response", None), "status_code", ""),
        )
        return render(
            request,
            "login.html",
            {"error": "身份验证失败，请确认账号已关联 mosswork 并重新登录。"},
            status=403,
        )
    request.session.flush()
    request.session["moss_id"] = uid
    if session_ref:
        request.session["session_ref"] = session_ref
        request.session.set_expiry(min(expires, settings.SESSION_COOKIE_AGE))
    return redirect("/")


@require_POST
def logout(request):
    request.session.flush()
    if settings.MOSS_LOGIN_URL:
        request.session["signed_out"] = True
    return redirect("/")

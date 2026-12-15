"""Company-origin Turnstile frame for the native sign-in panel."""

import html
import secrets

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from octop.infra.auth.turnstile import load_turnstile

router = APIRouter()


@router.get(
    "/phone/challenge",
    response_class=HTMLResponse,
    summary="Verify desktop phone login on the company hostname",
)
def phone_challenge() -> HTMLResponse:
    config = load_turnstile()
    nonce = secrets.token_urlsafe(24)
    headers = {
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": (
            "default-src 'none'; frame-src https://challenges.cloudflare.com; "
            f"script-src 'nonce-{nonce}' https://challenges.cloudflare.com; "
            "connect-src https://challenges.cloudflare.com; base-uri 'none'; form-action 'none'; "
            "frame-ancestors wails: http://wails.localhost https://wails.localhost"
        ),
    }
    if config.mock or not config.configured:
        return HTMLResponse("", status_code=503, headers=headers)
    # The embedding panel validates both the selected company origin and frame window.
    return HTMLResponse(
        f"""<!doctype html><html><head><meta charset="utf-8"></head><body>
        <div id="challenge" data-sitekey="{html.escape(config.site_key, quote=True)}"></div>
        <script nonce="{nonce}">
        function notify(token) {{ parent.postMessage({{type:'mosswork-phone-challenge', token}}, '*'); }}
        function renderChallenge() {{
            const host = document.getElementById('challenge');
            turnstile.render(host, {{sitekey:host.dataset.sitekey, callback:notify,
              'expired-callback':()=>notify(''), 'error-callback':()=>notify('')}});
        }}
        </script>
        <script nonce="{nonce}" src="https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit&amp;onload=renderChallenge" async defer></script>
        </body></html>""",
        headers=headers,
    )

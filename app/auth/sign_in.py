"""
app/auth/sign_in.py
-------------------
One-time (or after refresh-token expiry) interactive sign-in that creates
the token file used by the worker.

    python -m app.auth.sign_in

1. Open the printed URL in a browser and sign in as the mailbox account
   (or an account with access to it).
2. After sign-in, the browser is sent to your redirect URI. Copy the
   FULL address from the browser bar (it contains ?code=...) and paste
   it here, even if the page itself shows an error.
"""

from __future__ import annotations

import secrets
import sys
from urllib.parse import parse_qs, urlencode, urlparse

from app.auth.token_store import GRAPH_SCOPES, TokenError, request_token, save_tokens
from app.settings import SecretsConfigError, get_settings


def main() -> int:
    try:
        settings = get_settings()
    except SecretsConfigError as exc:
        print(f"[CONFIG ERROR] {exc}", file=sys.stderr)
        return 1

    state = secrets.token_urlsafe(16)
    authorize_url = (
        f"https://login.microsoftonline.com/{settings.tenant_id}"
        "/oauth2/v2.0/authorize?"
        + urlencode({
            "client_id": settings.client_id,
            "response_type": "code",
            "redirect_uri": settings.redirect_uri,
            "response_mode": "query",
            "scope": GRAPH_SCOPES,
            "state": state,
            "login_hint": settings.mailbox,
            "prompt": "select_account",
        })
    )

    print("\nOpen this URL in a browser and sign in:\n")
    print(authorize_url)
    pasted = input("\nPaste the full redirected URL here: ").strip()

    query = parse_qs(urlparse(pasted).query)
    if "error" in query:
        print(f"Sign-in failed: {query.get('error_description', query['error'])[0]}",
              file=sys.stderr)
        return 1
    if query.get("state", [""])[0] != state:
        print("State mismatch - please start again.", file=sys.stderr)
        return 1
    code = query.get("code", [""])[0]
    if not code:
        print("No ?code= found in the pasted URL.", file=sys.stderr)
        return 1

    try:
        data = request_token({
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": settings.redirect_uri,
        })
    except TokenError as exc:
        print(f"Token exchange failed: {exc}", file=sys.stderr)
        return 1

    if not data.get("refresh_token"):
        print("Warning: no refresh token returned - check that the app "
              "requests offline_access.", file=sys.stderr)

    save_tokens(data)
    print(f"\nSaved tokens to {settings.token_file}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

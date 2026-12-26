"""The device side: how each browser in the house gets its own Netflix session.

VA holds the account. Each device signs itself in with it — its own session,
its own cookies, its own rotation — the way a TV in the house would. The
renderer asks for a **login recipe** (what to fill, where it lands when it
works) and reports back how it went.

The door is a device token: minted by an admin, kept in the renderer's own
environment, and never carried in a Home Assistant command argument, because
those get logged. It is a bearer secret for the LAN: rotate it by asking for a
new one, and clear it to shut the door.
"""
from __future__ import annotations

import hmac
import secrets

# What the renderer needs to know about Netflix's login page, and nothing
# else. The site is CLCS (see RESEARCH-netflix.md): the fields are filled the
# way a keyboard would fill them, and the page itself decides where a
# successful sign-in lands.
RECIPE = {
    "profile": "netflix",
    "login_url": "https://www.netflix.com/login",
    "user_field": 'input[name="userLoginId"]',
    "pass_field": 'input[name="password"]',
    "submit": 'button[type="submit"]',
    # The page answers in the visitor's language (/es/login, /fr/login…), so
    # "still not in" is a fragment, not an address.
    "success_prefix": "https://www.netflix.com/",
    "still_on": "login",
}


def mint() -> str:
    return secrets.token_urlsafe(32)


def matches(got: str | None, want: str | None) -> bool:
    """Constant-time, and a missing token on either side is a refusal."""
    return bool(got) and bool(want) and hmac.compare_digest(str(got), str(want))


def recipe(email: str, password: str) -> dict:
    return {**RECIPE, "user": email, "password": password}

"""The Netflix web session: login, health, and the catalog's GraphQL calls.

Everything here is what a browser does, done quietly:

* **Login** is the site's own form (`POST /login`, fields `userLoginId` and
  `password` — live-verified 26-dic: the page is a plain HTML form, no CSRF
  token). Success is not judged by the POST's status: Netflix answers 200 with
  the login page again when it is not happy. What decides is whether the
  session can open a member page (`GET /browse` answers 200 for a member and
  302 to /login for an anonymous one).
* **The catalog** rides the site's own persisted GraphQL queries (see
  `ops/`): the same documents the web app sends, replayed with the session's
  cookies. Live-verified: a search returns the gallery section with 48 cards.
* **The cookies** are the session, so they are sealed in the vault and reloaded
  on startup: VA restarts without asking for the password again, and Netflix's
  own rotation of `NetflixId` is followed because we keep whatever it sets.

What this does **not** do: no DRM, no license, no device emulation. Playback
is the browser's job (route A), see RESEARCH-netflix.md.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import httpx

from .vault import Vault, VaultUnavailable

log = logging.getLogger("va-nfl")

BASE = "https://www.netflix.com"
# A desktop Chrome: Netflix derives the ESN from the UA and answers member
# pages accordingly; a python UA gets a nonmember treatment.
DEFAULT_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
OPS_DIR = Path(__file__).parent / "ops"
COOKIE_ITEM = "cookies"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class NetflixError(RuntimeError):
    """Netflix said no, in a way the user can be told about."""


def _cookie_items(raw: str) -> dict:
    """Sealed cookies come back as a JSON jar; a bare `Cookie:` header works
    too, which is what a human has when the session is being rescued by hand."""
    try:
        return json.loads(raw)
    except ValueError:
        out = {}
        for pair in raw.split(";"):
            name, _, value = pair.strip().partition("=")
            if name:
                out[name] = value
        return out


class Session:
    """One member session for the whole plugin (the catalog's, not a device's)."""

    def __init__(self, vault: Vault | None = None, ua: str = DEFAULT_UA) -> None:
        self.vault = vault or Vault()
        self.ua = ua
        self._client: httpx.AsyncClient | None = None
        self.state: dict = {"logged_in": False, "checked_at": None,
                            "detail": "not started", "needs_human": False}

    # -- plumbing ----------------------------------------------------------

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=BASE, timeout=20.0, follow_redirects=False,
                headers={"User-Agent": self.ua,
                         "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
                         "Origin": BASE, "Referer": BASE + "/"})
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _save_cookies(self) -> None:
        jar = dict(self._http().cookies.items())
        try:
            self.vault.set(COOKIE_ITEM, json.dumps(jar))
        except VaultUnavailable as e:
            log.warning("va-nfl: cookies could not be sealed: %s", e)

    async def restore(self) -> bool:
        """Reload a sealed session and prove it still opens a member page."""
        raw = None
        try:
            raw = self.vault.get(COOKIE_ITEM)
        except VaultUnavailable as e:
            self.state.update(logged_in=False, checked_at=_now(),
                               detail=str(e), needs_human=False)
            return False
        if not raw:
            self.state.update(logged_in=False, checked_at=_now(),
                              detail="no credentials stored yet",
                              needs_human=False)
            return False
        for name, value in _cookie_items(raw).items():
            self._http().cookies.set(name, value, domain=".netflix.com", path="/")
        return await self.health()

    # -- the member test ---------------------------------------------------

    async def _is_member(self) -> bool:
        """200 on a member page; Netflix 302s anonymous sessions to /login."""
        r = await self._http().get("/browse")
        return r.status_code == 200

    async def health(self) -> bool:
        """Is the session still alive? Cheap, one request, no side effects."""
        try:
            ok = await self._is_member()
        except httpx.HTTPError as e:
            self.state.update(logged_in=False, checked_at=_now(),
                               detail=f"netflix unreachable: {e}",
                               needs_human=False)
            return False
        self.state.update(logged_in=ok, checked_at=_now(), needs_human=False,
                          detail="session alive" if ok
                          else "session expired: Netflix wants the password again")
        return ok

    # -- login -------------------------------------------------------------

    async def login(self, email: str, password: str) -> bool:
        """Sign in with the site's own form. Honest about what came back."""
        if not (email and password):
            raise NetflixError("no credentials to log in with")
        if not self.vault.available():
            raise NetflixError(f"credentials cannot be stored: {self.vault.error}")
        c = self._http()
        c.cookies.clear()
        await c.get("/login")                      # device cookies (nfvdid…)
        r = await c.post("/login", data={"userLoginId": email,
                                         "password": password,
                                         "rememberMe": "true"},
                         headers={"Referer": BASE + "/login",
                                  "Content-Type": "application/x-www-form-urlencoded"})
        if await self._is_member():
            self._save_cookies()
            self.state.update(logged_in=True, checked_at=_now(),
                              detail="logged in", needs_human=False)
            log.info("va-nfl: netflix session opened for %s", email)
            return True
        why = self._classify(r)
        self.state.update(logged_in=False, checked_at=_now(), detail=why,
                          needs_human="one-time code" in why)
        raise NetflixError(why)

    @staticmethod
    def _classify(r: httpx.Response) -> str:
        """Best honest guess at why the login did not land.

        Netflix answers 200 with the login page for almost every refusal, and
        that page always carries the reCAPTCHA and OTP field definitions — so
        their presence proves nothing and must not be reported as a challenge.
        What is said is what is seen.
        """
        body = (r.text or "").lower()
        if r.status_code in (403, 429):
            return f"netflix is rate-limiting this host (HTTP {r.status_code})"
        if "otp" in body and "navigationmarker\":\"otp" in body:
            return ("netflix is asking for a one-time code: VA cannot read it, "
                    "sign in once in a browser and re-run the check")
        if "field-userloginid" in body:
            return ("netflix sent the login page back: it did not accept the "
                    "form as sent (the site drives its own login flow, and it "
                    "may want a captcha or a code) — the plugin's login path "
                    "needs to be verified against a real account")
        return f"netflix did not open a session (HTTP {r.status_code})"

    async def logout(self) -> None:
        self._http().cookies.clear()
        try:
            self.vault.delete(COOKIE_ITEM)
        except VaultUnavailable:
            pass
        self.state.update(logged_in=False, checked_at=_now(),
                          detail="signed out", needs_human=False)

    # -- the catalog -------------------------------------------------------

    async def graphql(self, op: str, **variables) -> dict:
        """Replay one of the site's persisted queries (see `ops/`)."""
        doc = json.loads((OPS_DIR / f"{op}.json").read_text())
        body = {"operationName": doc["operationName"],
                "variables": {**doc["variables"], **variables},
                "extensions": doc["extensions"]}
        r = await self._http().post("/graphql", json=body,
                                     headers={"Content-Type": "application/json",
                                              "Accept": "*/*"})
        if r.status_code == 302 or r.status_code >= 400:
            await self.health()
            raise NetflixError(f"{op}: netflix answered HTTP {r.status_code} "
                               "(the session is probably dead)")
        data = r.json()
        if data.get("errors"):
            raise NetflixError(f"{op}: {json.dumps(data['errors'])[:200]}")
        return data.get("data") or {}

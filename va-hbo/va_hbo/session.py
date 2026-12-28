"""The HBO Max (Europe) session: one member session for the whole house.

The truth is in RESEARCH-hbomax.md §4 (live-proven 28-dic): the identity is
WBD's «GI» SDK and Arkose guards the password POST (httpx gets
`arkose.required` even with a good pair), so the login rides a real browser
(login.py). The loot is the `st` JWT — and it lives ~10 years, so there is
no refresh dance: a 401 simply means re-login, and the credentials are in
the vault for the watchdog to do exactly that. Everything else (catalogue,
profile, playback) answers to that JWT as a plain Bearer with the web
client's x-disco headers.

The profile is a config field (empty = the account's default): switching it
is a server-side call tied to the session, done at login and whenever the
owner changes the field.

Not logged in is a state, not an error: the providers answer empty and
/status carries the reason.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
import uuid

import httpx

from .vault import Vault

log = logging.getLogger("va-hbo")

BEAM = "https://default.beam-emea.prd.api.hbomax.com"      # the market (users, profiles)
ANY = "https://default.any-any.prd.api.hbomax.com"        # playback, tokens
EMEA = "https://default.any-emea.prd.api.hbomax.com"      # the CMS (catalogue)
CMS = f"{EMEA}/cms"
APP_VERSION = "22.2.2"

# the headers the web client stamps on every call (proven 28-dic: without
# x-disco-params the token endpoint routes you into a 500 «no request
# context», and Akamai watches the UA anyway)
BASE = {
    "user-agent": ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"),
    "origin": "https://www.hbomax.com",
    "referer": "https://www.hbomax.com/",
    "accept": "application/json",
    "accept-language": "es-ES",
    "content-type": "application/json",
    "x-disco-params": "realm=bolt,bid=beam,features=ar",
    "x-disco-client": f"WEB:0.0.0:hbomax:{APP_VERSION}",
    "x-wbd-preferred-language": "es-ES",
    "x-wbd-time-zone": "Europe/Madrid",
    "x-wbd-device-consent": "gpc=0",
}


class HBOError(RuntimeError):
    """The login or a call the plugin cannot recover from, in one line."""


def _claims(token: str) -> dict:
    """The JWT claims, unverified (we only read who we are)."""
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return json.loads(base64.urlsafe_b64decode(part))
    except Exception:  # noqa: BLE001
        return {}


class Session:
    """One HBO Max session shared by both providers (and the playback leg).

    `state` is the SPA-facing truth: logged_in, email, reason. The `st`
    token and the device id live in the vault, never in the KV.
    """

    def __init__(self, vault: Vault) -> None:
        self.vault = vault
        self.state: dict = {"logged_in": False, "email": ""}
        self.profile_name = ""        # config: which profile to ride
        self._token = ""
        self._device = ""
        self._client = httpx.AsyncClient(timeout=25.0)

    # ── the client every module uses ──────────────────────────────────────
    def _device_id(self) -> str:
        """A stable identity for this VA install (the web keeps one too, in
        localStorage): sealed once, reused forever."""
        if not self._device:
            d = self.vault.get("device_id") if self.vault.available() else ""
            if not d:
                d = str(uuid.uuid4())
                if self.vault.available():
                    self.vault.set("device_id", d)
            self._device = d
        return self._device

    def headers(self) -> dict:
        h = dict(BASE)
        dev = self._device_id()
        h["x-device-info"] = (f"hbomax/{APP_VERSION} (desktop/desktop; "
                              f"Linux/0.0.0; {dev}/{dev})")
        if self._token:
            h["authorization"] = f"Bearer {self._token}"
        return h

    async def api(self, method: str, url: str, **kw) -> httpx.Response:
        """One call with the bearer on. A 401 is the session dying: there is
        no refresh chain (the token lives ~10 years), so we say so and the
        watchdog re-logs in with the sealed credentials."""
        if not self._token:
            raise HBOError("no estás conectado a HBO Max")
        r = await self._client.request(method, url, headers=self.headers(), **kw)
        if r.status_code == 401:
            self._token = ""
            self.state.update(logged_in=False,
                              reason="la sesión caducó: vuelve a iniciar sesión")
            raise HBOError("HBO Max session expired")
        return r

    # ── the proven dance ──────────────────────────────────────────────────
    async def login(self, email: str, password: str) -> None:
        """Sign in the way the web app does: the real login page driven by
        headful Chrome under a private Xvfb (Arkose solves itself there).
        The loot is the `st` JWT — validated, profile baked in, sealed."""
        if not (email and password):
            raise HBOError("no hay credenciales con las que conectar")
        if not self.vault.available():
            raise HBOError(f"las credenciales no se pueden guardar: {self.vault.error}")
        from .login import LoginRefused, browser_login
        try:
            st = await asyncio.to_thread(browser_login, email, password,
                                         self._device_id())
        except LoginRefused as e:
            self.state.update(logged_in=False, reason=str(e))
            raise HBOError(str(e)) from e
        self._token = st
        try:
            await self._after_token()
        except HBOError:
            self._token = ""
            raise
        if self.vault.available():
            self.vault.set("tokens", st)
            self.vault.set("email", email)
        self.state.update(logged_in=True, email=email, since=time.time(),
                          reason="")
        log.info("va-hbo: hbo max session opened for %s", email)

    async def restore(self) -> None:
        """Pick the sealed token back after a restart: it is a 10-year JWT,
        so a live /users/me is all the proof we need."""
        raw = self.vault.get("tokens") if self.vault.available() else ""
        if not raw:
            self.state.update(logged_in=False, reason="sin credenciales")
            return
        self._token = raw
        try:
            await self._after_token()
            self.state.update(logged_in=True,
                              email=self.vault.get("email") or "",
                              since=time.time(), reason="")
        except HBOError as e:
            self._token = ""
            self.state.update(logged_in=False, reason=str(e))

    async def _after_token(self) -> None:
        """Prove the token lives and bake the configured profile in."""
        r = await self.api("GET", f"{BEAM}/users/me")
        if r.status_code != 200:
            raise HBOError(f"HBO Max no reconoció la sesión ({r.status_code})")
        await self.switch_profile()

    async def switch_profile(self) -> None:
        """Point the session at the configured profile (the catalogue and
        the default audio follow the profile). Empty name = the account's
        own default. Tied to the session server-side, so once is enough —
        cheap enough to redo at every login."""
        r = await self.api("GET", f"{BEAM}/users/me/profiles")
        r.raise_for_status()
        profs = r.json().get("data") or []
        if not profs:
            raise HBOError("la cuenta no tiene perfiles")
        want = self.profile_name.strip().lower()

        def pname(p: dict) -> str:
            return str((p.get("attributes") or {}).get("profileName") or "").strip().lower()

        pick = next((p for p in profs if want and pname(p) == want), None) \
            or next((p for p in profs
                     if (p.get("attributes") or {}).get("isDefault")), profs[0])
        r = await self.api(
            "POST", f"{BEAM}/users/me/profiles/switchProfile",
            json={"data": {"attributes": {"selectedProfileId": pick["id"],
                                          "profilePin": ""},
                           "id": _claims(self._token).get("sub", ""),
                           "type": "user"}})
        if r.status_code not in (200, 204):
            log.warning("va-hbo: switchProfile answered %s", r.status_code)
        log.info("va-hbo: riding profile %r",
                 (pick.get("attributes") or {}).get("profileName"))

    async def logout(self) -> None:
        if self.vault.available():
            self.vault.delete("tokens")
        self._token = ""
        self.state.update(logged_in=False, email="", reason="desconectado")

    async def close(self) -> None:
        await self._client.aclose()

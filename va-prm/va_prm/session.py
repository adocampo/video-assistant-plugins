"""The Prime Video session: one Amazon session for the whole house.

The truth is in RESEARCH-primevideo.md §3b (live-proven 29-dic): Amazon
only opens its door for a real browser (the signin is a CrossDomainSSOUrl
the SPA itself publishes), and the first sign-in of a new device answers
with an SMS code — so the login rides headful Chrome under a private Xvfb
(login.py), and the code arrives through the plugin's own page: the state
says `awaiting_otp`, the owner POSTs it to /otp, the browser types it.
Nothing is bypassed: the plugin asks once, like any TV would.

The loot is the cookie jar (at-main-av, sess-at-main-av, session-id…),
and with it every catalogue call answers to plain httpx: storefront,
search (`phrase`), detail. A dead session is a redirect to
/offers/nonprimehomepage — the honest anonymous home — which is what
`api()` watches for to declare the session dead and let the watchdog
re-login with the sealed credentials.

Not logged in is a state, not an error: the providers answer empty and
/status carries the reason.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid

import httpx

from .vault import Vault

log = logging.getLogger("va-prm")

BASE = "https://www.primevideo.com"
# the AV marketplace per Amazon domain (es proven live 29-dic; the others
# are the well-known ids, unverified until someone logs in there)
MARKETPLACES = {"es": "A3K6Y4MI8GDYMT", "de": "A1PACEYQ1KZ9T5",
                "it": "APJ6JRA9NG5V4", "uk": "A1F83G8C2ARO7P",
                "us": "ATVPDKIKX0DER"}
DEVICE_TYPE = "AOAGZA014O5RE"        # the web client's own deviceTypeID

BASE_HEADERS = {
    "user-agent": ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
    "accept": "application/json",
    "accept-language": "es-ES,es;q=0.9",
    "referer": f"{BASE}/",
}


class PRMError(RuntimeError):
    """The login or a call the plugin cannot recover from, in one line."""


class Session:
    """One Prime Video session shared by both providers (and the playback leg).

    `state` is the SPA-facing truth: logged_in, email, reason. The cookie
    jar and the password live in the vault, never in the KV.
    """

    def __init__(self, vault: Vault) -> None:
        self.vault = vault
        self.state: dict = {"logged_in": False, "email": ""}
        self.region = "es"            # config: which Amazon marketplace
        self._cookies: list[dict] = []
        self._device = ""
        self._otp: dict = {}          # {"event": asyncio.Event, "code": ""}
        self._client = httpx.AsyncClient(timeout=25.0, follow_redirects=False)

    # ── the client every module uses ──────────────────────────────────────
    def device_id(self) -> str:
        """A stable identity for this VA install (the web keeps one too, in
        localStorage): sealed once, reused forever. The browser courier
        injects it as pvweb-<uuid> so the license call can repeat it."""
        if not self._device:
            d = self.vault.get("device_id") if self.vault.available() else ""
            if not d:
                d = str(uuid.uuid4())
                if self.vault.available():
                    self.vault.set("device_id", d)
            self._device = d
        return self._device

    @property
    def marketplace(self) -> str:
        return MARKETPLACES.get(self.region, MARKETPLACES["es"])

    def cookie_header(self) -> str:
        return "; ".join(f"{c['name']}={c['value']}" for c in self._cookies)

    async def api(self, method: str, url: str, **kw) -> httpx.Response:
        """One call with the jar on. Prime Video doesn't 401: a dead session
        falls into the anonymous offers page, so that redirect (or a 4xx on
        a page that answered 200 when we were in) is the session dying."""
        if not self._cookies:
            raise PRMError("no estás conectado a Prime Video")
        kw.setdefault("headers", {})["cookie"] = self.cookie_header()
        r = await self._client.request(method, url, headers={**BASE_HEADERS,
                                                             **kw.pop("headers", {})},
                                        **kw)
        loc = r.headers.get("location") or ""
        if r.status_code in (301, 302, 303, 307, 308) and "nonprimehomepage" in loc:
            self._dead_session()
            raise PRMError("la sesión de Prime Video caducó: vuelve a iniciar sesión")
        return r

    def _dead_session(self) -> None:
        self._cookies = []
        if self.vault.available():
            self.vault.delete("cookies")
        self.state.update(logged_in=False,
                          reason="la sesión caducó: vuelve a iniciar sesión")

    # ── the OTP channel (Amazon's SMS, through the plugin's own page) ─────
    def submit_otp(self, code: str) -> bool:
        """The owner's answer to an `awaiting_otp` state: hand the code to
        the login that is waiting for it. The browser thread polls this
        dict, so a plain write is all the handshake it needs. True if
        anyone was listening."""
        if "code" not in self._otp:
            return False
        self._otp["code"] = (code or "").strip()
        return bool(self._otp["code"])

    # ── the proven dance ──────────────────────────────────────────────────
    async def login(self, email: str, password: str) -> None:
        """Sign in the way the web app does: the real signin page (the
        CrossDomainSSOUrl the SPA publishes) driven by headful Chrome under
        a private Xvfb, SMS code included. The loot is the cookie jar —
        validated against the storefront, sealed."""
        if not (email and password):
            raise PRMError("no hay credenciales con las que conectar")
        if not self.vault.available():
            raise PRMError(f"las credenciales no se pueden guardar: {self.vault.error}")
        from .login import LoginRefused, browser_login

        def otp_cb() -> str:
            # called inside the browser thread: say the code is wanted and
            # poll the shared dict the /otp route fills. Five minutes,
            # like a TV waiting for someone to read the SMS.
            self.state.update(awaiting_otp=True,
                              reason="Amazon ha enviado un código por SMS: "
                                     "escríbelo en Plugins → Prime Video")
            deadline = time.monotonic() + 300
            code = ""
            while time.monotonic() < deadline:
                code = self._otp.get("code") or ""
                if code:
                    break
                time.sleep(1)
            self.state.update(awaiting_otp=False)
            if not code:
                raise LoginRefused("no llegó el código SMS a tiempo")
            return code

        self._otp = {"code": ""}
        try:
            cookies = await asyncio.to_thread(browser_login, email, password,
                                              self.region, self.device_id(),
                                              otp_cb)
        except LoginRefused as e:
            self.state.update(logged_in=False, awaiting_otp=False, reason=str(e))
            raise PRMError(str(e)) from e
        self._cookies = cookies
        try:
            await self._after_jar()
        except PRMError:
            self._cookies = []
            raise
        if self.vault.available():
            self.vault.set("cookies", json.dumps(cookies))
            self.vault.set("email", email)
        self.state.update(logged_in=True, email=email, since=time.time(),
                          reason="", awaiting_otp=False)
        log.info("va-prm: prime video session opened for %s", email)

    async def restore(self) -> None:
        """Pick the sealed jar back after a restart: one storefront call is
        all the proof we need that it still lives."""
        raw = self.vault.get("cookies") if self.vault.available() else ""
        if not raw:
            self.state.update(logged_in=False, reason="sin credenciales")
            return
        try:
            self._cookies = json.loads(raw)
            await self._after_jar()
            self.state.update(logged_in=True,
                              email=self.vault.get("email") or "",
                              since=time.time(), reason="")
        except (PRMError, ValueError):
            self._cookies = []
            self.state.update(logged_in=False,
                              reason="la sesión guardada ya no vale: "
                                     "vuelve a iniciar sesión")

    async def _after_jar(self) -> None:
        """Prove the jar lives: the storefront must answer 200 JSON, not
        bounce to the anonymous offers page."""
        r = await self.api("GET", f"{BASE}/region/eu/storefront")
        if r.status_code != 200:
            self._dead_session()
            raise PRMError(f"Prime Video no reconoció la sesión ({r.status_code})")

    async def logout(self) -> None:
        if self.vault.available():
            self.vault.delete("cookies")
        self._cookies = []
        self.state.update(logged_in=False, email="", reason="desconectado")

    async def close(self) -> None:
        await self._client.aclose()

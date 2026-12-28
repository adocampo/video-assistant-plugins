"""The Disney+ session: one member session for the whole house.

The shape is va-nfl's (RESEARCH-netflix.md §0) and the truth is in
RESEARCH-disneyplus.md — everything below is live-proven (28-dic):

* the account's tokens come from a real-browser login (identity moved to
  login.disney.com; the bamgrid login mutation alone refuses even a good
  password). The loot: access + refresh JWTs in localStorage;
* refresh rides POST login.disney.com/token — and it BURNS the browser's own
  session that shares the refresh chain, so the plugin owns its login and
  never refreshes a token borrowed from the owner's browser;
* bamgrid's public endpoints accept the identity access_token as Bearer;
  switchProfile bakes the profile into a fresh token, and the catalogue
  (explore v1.7) only answers with that profile context on.

Not logged in is a state, not an error: the providers answer empty and
/status carries the reason.
"""
from __future__ import annotations

import json
import logging
import time

import httpx

from .vault import Vault

log = logging.getLogger("va-dsn")

# The house's profile (owner, 28-dic: «perfil Moddocx»). The plugin switches
# to it after every fresh login; the id is stable per account.
PROFILE_NAME = "Moddocx"

IDENTITY_TOKEN = "https://login.disney.com/token"
PUBLIC_GRAPHQL = "https://disney.api.edge.bamgrid.com/v1/public/graphql"
EXPLORE = "https://disney.api.edge.bamgrid.com/explore/v1.7"
CLIENT_ID = "DTCI-DISNEY-OP-TOKEN.GC.SERVER"
UA = ("Mozilla/5.0 (X11; Linux x86_64; rv:132.0) Gecko/20100101 Firefox/132.0")

TOKEN_EVERY = 40 * 60.0     # the access token lives ~1 h; refresh early


class DisneyError(RuntimeError):
    """A Disney+ call failed in a way the caller must hear about."""


def _claims(token: str) -> dict:
    """The JWT claims, unverified (we only read expiry and type)."""
    import base64
    try:
        part = token.split('.')[1]
        part += '=' * (-len(part) % 4)
        return json.loads(base64.urlsafe_b64decode(part))
    except Exception:  # noqa: BLE001
        return {}


class Session:
    """The house's one member session: tokens, profile, and the polite
    client every other module rides on."""

    def __init__(self, vault: Vault):
        self.vault = vault
        self.state: dict = {}          # {logged_in, email, since, reason?}
        self._client = httpx.AsyncClient(timeout=25.0,
                                         headers={"user-agent": UA,
                                                  "accept": "application/json"})
        self._access = ""              # the profile-context bearer
        self._access_at = 0.0
        self._refresh_token = ""

    # ── the client every module uses ──────────────────────────────────────
    async def api(self, method: str, url: str, **kw) -> httpx.Response:
        """One call with the bearer on. A 401 refreshes once and retries;
        a second 401 means the session itself died."""
        await self.ensure_token()
        headers = dict(kw.pop("headers", {}))
        headers["authorization"] = f"Bearer {self._access}"
        r = await self._client.request(method, url, headers=headers, **kw)
        if r.status_code == 401:
            log.warning("va-dsn: 401 on %s — refreshing", url[:80])
            await self.refresh(force=True)
            headers["authorization"] = f"Bearer {self._access}"
            r = await self._client.request(method, url, headers=headers, **kw)
        return r

    async def ensure_token(self) -> None:
        if not self._access or time.monotonic() - self._access_at > TOKEN_EVERY:
            await self.refresh()

    # ── the proven dance ──────────────────────────────────────────────────
    async def adopt(self, access_token: str, refresh_token: str,
                    email: str = "") -> None:
        """Take a fresh browser login's loot, bake the profile in, and seal
        the pair in the vault. The browser login itself lives in login.py
        (identity needs a real browser, like Netflix's CLCS)."""
        self._refresh_token = refresh_token
        self._access = access_token
        self._access_at = time.monotonic()
        await self.switch_profile()
        if self.vault.available():
            self.vault.set("tokens", json.dumps(
                {"access": access_token, "refresh": refresh_token}))
        self.state.update(logged_in=True, email=email, since=time.time(),
                          reason="")

    async def restore(self) -> None:
        """Pick the sealed tokens back after a restart and re-bake the profile."""
        raw = self.vault.get("tokens") if self.vault.available() else None
        if not raw:
            self.state.update(logged_in=False, reason="no credentials")
            return
        try:
            d = json.loads(raw)
            await self.adopt(d["access"], d["refresh"])
        except Exception as e:  # noqa: BLE001 — a stale vault is a cold start
            log.warning("va-dsn: restore failed: %s", e)
            self.state.update(logged_in=False, reason=f"restore: {e}")

    async def refresh(self, force: bool = False) -> None:
        """POST login.disney.com/token with the refresh chain (proven 200).
        The answer carries a NEW refresh_token: the chain must be re-sealed
        every time (a refresh token is single-use in spirit — and refreshing
        burns the browser session that shares it, so we never share)."""
        rt = getattr(self, "_refresh_token", "")
        if not rt:
            raise DisneyError("not logged in")
        r = await self._client.post(IDENTITY_TOKEN, data={
            "grant_type": "refresh_token", "refresh_token": rt,
            "client_id": CLIENT_ID})
        if r.status_code in (400, 401):
            self.state.update(logged_in=False, reason="refresh refused")
            raise DisneyError("refresh refused (relogin needed)")
        r.raise_for_status()
        d = r.json()
        self._refresh_token = d.get("refresh_token", rt)
        self._access = d["access_token"]
        self._access_at = time.monotonic()
        await self.switch_profile()
        if self.vault.available():
            self.vault.set("tokens", json.dumps(
                {"access": self._access, "refresh": self._refresh_token}))

    async def switch_profile(self, profile_name: str = PROFILE_NAME) -> None:
        """Find the house's profile by name and bake it into a fresh bearer
        (the catalogue only answers with the profile in context)."""
        r = await self._client.post(PUBLIC_GRAPHQL, headers={
            "authorization": f"Bearer {self._access}"},
            json={"query": "query { me { account { profiles { id name } } } }"})
        r.raise_for_status()
        profs = (r.json().get("data") or {}).get("me", {}) \
            .get("account", {}).get("profiles", [])
        pid = next((p["id"] for p in profs if p.get("name") == profile_name),
                   next((p["id"] for p in profs if p.get("name")), ""))
        if not pid:
            raise DisneyError("no profiles on the account")
        r = await self._client.post(PUBLIC_GRAPHQL, headers={
            "authorization": f"Bearer {self._access}"},
            json={"query": f'mutation {{ switchProfile(switchProfile: '
                           f'{{profileId: "{pid}"}}) {{ __typename }} }}'})
        r.raise_for_status()
        new = (r.json().get("extensions") or {}).get("sdk", {}) \
            .get("token", {}).get("accessToken")
        if new:
            self._access = new
            self._access_at = time.monotonic()

    # ── the catalogue's front door ────────────────────────────────────────
    async def explore(self, path: str, **params) -> dict:
        r = await self.api("GET", f"{EXPLORE}/{path}", params=params)
        r.raise_for_status()
        return r.json()

    async def close(self) -> None:
        await self._client.aclose()

"""va-dsn: Disney+ as a Video Assistant provider.

The plan is va-nfl's, learned in the field (RESEARCH-disneyplus.md):

* the account lives in VA (one place for the whole house). The identity
  login needs a real browser (login.disney.com — see login.py), so the
  plugin drives one once, adopts the access/refresh pair, seals it in its
  own vault and from then on rides its own refresh chain (refreshing burns
  the browser session that shares the token, so the plugin never shares);
* the catalogue rides bamgrid's explore v1.7 with a profile of the account
  baked in (config `profile`; empty = the account's own default);
* playback: the relay (courier only: manifest + license, never a bypass)
  for the embedded web player, and va-webplayer for the Echo Shows. The
  Widevine dance lands with the playback work.

The rule the whole plugin is built to obey: if Disney+ breaks tomorrow, this
plugin is disabled and Video Assistant does not notice.
"""
from __future__ import annotations

import asyncio
import logging
import time

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from .play import Playback
from .provider import DisneyMoviesProvider, DisneySeriesProvider
from .session import DisneyError, Session
from .vault import Vault

__version__ = "0.0.2"

log = logging.getLogger("va-dsn")

# the password leaves the KV quickly (SCRUB). The sign-in itself is manual
# since 2-ene: Disney+'s door is a one-time code over email, and nothing
# gets to knock on it without a human reading the mail.
SCRUB_EVERY = 15.0
CHECK_EVERY = 15 * 60.0        # the access token lives ~1 h; refresh early

try:  # pragma: no cover - depends on where the plugin is loaded from
    from vass.auth import require_admin as _require_admin
except Exception:  # pragma: no cover
    _require_admin = None

_tasks: set[asyncio.Task] = set()


def _stored_password(vault: Vault) -> str | None:
    try:
        return vault.get("password")
    except Exception as e:  # noqa: BLE001 — an unreadable vault is no vault
        log.warning("va-dsn: vault unreadable: %s", e)
        return None


def _status(session: Session, vault: Vault) -> dict:
    """The SPA's login convention: `logged`, `user`, `login_error` (see
    PluginConfigView). A cold session is a state, not an error: the reason
    only shows when it actually hurt. `awaiting_code` is the Disney+ beat:
    the browser waits on the one-time-code page and the SPA must ask the
    human for the digits of the mail (2-ene: the password door is gone)."""
    reason = session.state.get("reason", "")
    if reason in ("", "no credentials", "logged out"):
        reason = ""
    flow = getattr(session, "_flow", None)
    return {"logged": bool(session.state.get("logged_in")),
            "user": session.state.get("email", ""),
            "awaiting_code": bool(flow is not None
                                  and flow.stage == "awaiting_code"),
            "login_error": reason,
            "version": __version__,
            "vault": vault.available()}


def _build_router(api, session: Session, vault: Vault, watch: dict,
                  playback: Playback) -> APIRouter:
    deps = [Depends(_require_admin)] if _require_admin else []
    router = APIRouter(prefix="/api/x-dsn", tags=["va-dsn"])

    @router.get("/status")
    async def status():
        return _status(session, vault)

    @router.post("/login", dependencies=deps)
    async def login():
        """Start the sign-in (the SPA's «Iniciar sesión» lives here). Since
        2-ene Disney+ emails a one-time code instead of asking for a
        password: this drives the browser to the code page and the status
        flips to `awaiting_code`; /login/code hands the digits over."""
        cfg = api.config() or {}
        secret = _stored_password(vault) or ""
        if not cfg.get("email"):
            raise HTTPException(400, "no email set: set it in "
                                     "Video Assistant → Plugins → Disney+")
        try:
            await session.begin_login(cfg["email"], secret)
            watch.clear()                       # a human asked: try again fresh
        except DisneyError as e:
            raise HTTPException(502, str(e)) from e
        return _status(session, vault)

    class Code(BaseModel):
        code: str

    @router.post("/login/code", dependencies=deps)
    async def login_code(body: Code = Body(...)):
        """The 6 digits the human read from the mail, typed into the VA UI:
        the waiting browser types them into disney+ and the session lands."""
        try:
            await session.submit_code(body.code)
        except DisneyError as e:
            raise HTTPException(502, str(e)) from e
        return _status(session, vault)

    @router.post("/logout", dependencies=deps)
    async def logout():
        await session.logout()
        return _status(session, vault)

    class Loot(BaseModel):
        access_token: str
        refresh_token: str
        email: str = ""

    @router.post("/loot", dependencies=deps)
    async def loot(body: Loot = Body(...)):
        """Adopt a browser login's tokens from outside (recon door; the
        plugin's own door is /login). Admin only."""
        await session.adopt(body.access_token, body.refresh_token, body.email)
        return _status(session, vault)

    @router.post("/license")
    async def license_proxy(request: Request):
        """The Widevine leg the core's relay posts the browser's CDM challenge
        to (server-side, no user cookie — hence outside the admin deps). We
        stamp a fresh bearer and pass Disney's answer through untouched."""
        body = await request.body()
        if not body:
            raise HTTPException(400, "empty license request")
        if len(body) > 1 << 20:
            raise HTTPException(413, "license request too large")
        try:
            st, raw, ctype = await playback.license(body)
        except Exception as e:  # noqa: BLE001 — the player sees a clean refusal
            log.warning("va-dsn: license forward failed: %s", e)
            raise HTTPException(502, f"the license server didn't respond: {e}")
        if st != 200:
            log.info("va-dsn: licensor answered %s", st)
        return Response(content=raw, status_code=st, media_type=ctype)

    return router


async def _sync(api, session: Session, vault: Vault, watch: dict,
                playback: Playback) -> None:
    """Housekeeping every SCRUB_EVERY: move a plaintext password out of the
    KV and keep the profile/language fresh.

    It no longer logs in by itself (2-ene): Disney+'s door is a one-time code
    over email now, and an auto-login would fill the owner's inbox every
    quarter hour. The sign-in is manual — /login starts it, /login/code ends
    it — and the refresh chain keeps the session alive on its own after that.
    """
    cfg = api.config() or {}
    email = (cfg.get("email") or "").strip()
    profile = (cfg.get("profile") or "").strip()
    playback.language = (cfg.get("language") or "").strip()
    if profile != session.profile_name:
        session.profile_name = profile
        if session.state.get("logged_in"):
            await session.switch_profile()   # the catalogue follows at once
    plain = cfg.get("password") or ""
    if plain and vault.available():
        vault.set("password", plain)
        api.set_config({"password": ""})          # wipe it from the KV
        plain = ""
    if not email and vault.available():
        # the account was cleared in the UI: the secret and the session go with it
        vault.delete("password")
        vault.delete("tokens")
        return
    if session.state.get("logged_in") and email and not session.state.get("email"):
        session.state["email"] = email       # the SPA shows who is signed in


def register(api) -> None:
    vault = Vault()
    session = Session(vault)
    session.profile_name = ((api.config() or {}).get("profile") or "").strip()
    watch: dict = {}
    playback = Playback(session)
    playback.language = ((api.config() or {}).get("language") or "").strip()
    movies = DisneyMoviesProvider(session)
    series = DisneySeriesProvider(session)
    movies.play = series.play = playback
    api.add_provider(movies, timeout=25)
    api.add_provider(series, timeout=25)
    api.add_router(_build_router(api, session, vault, watch, playback))

    async def startup():
        await session.restore()
        task = asyncio.create_task(_watchdog(api, session, vault, watch, playback))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)

    async def shutdown():
        for task in list(_tasks):
            task.cancel()
        await session.close()

    api.on_startup(startup)
    api.on_shutdown(shutdown)


async def _watchdog(api, session: Session, vault: Vault, watch: dict,
                    playback: Playback) -> None:
    while True:
        await asyncio.sleep(SCRUB_EVERY)
        try:
            await _sync(api, session, vault, watch, playback)
        except Exception as e:  # a plugin never takes the host down
            log.warning("va-dsn: sync failed: %s", e)
        if session.state.get("logged_in") \
                and time.monotonic() - getattr(session, "_access_at", 0) > CHECK_EVERY:
            try:
                await session.refresh()
            except DisneyError as e:
                log.warning("va-dsn: refresh: %s", e)

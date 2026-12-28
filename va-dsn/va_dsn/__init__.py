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
import hashlib
import logging
import time

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from .play import Playback
from .provider import DisneyMoviesProvider, DisneySeriesProvider
from .session import DisneyError, Session
from .vault import Vault

__version__ = "0.0.1"

log = logging.getLogger("va-dsn")

# the password leaves the KV quickly (SCRUB) and a refused pair is not
# hammered (RETRY_AFTER) — same manners as va-nfl: Disney+ locks accounts.
SCRUB_EVERY = 15.0
CHECK_EVERY = 15 * 60.0        # the access token lives ~1 h; refresh early
RETRY_AFTER = 30 * 60.0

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
    only shows when it actually hurt."""
    reason = session.state.get("reason", "")
    if reason in ("", "no credentials", "logged out"):
        reason = ""
    return {"logged": bool(session.state.get("logged_in")),
            "user": session.state.get("email", ""),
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
        """Sign in with what VA holds. The SPA's «Iniciar sesión» lives here."""
        cfg = api.config() or {}
        secret = _stored_password(vault)
        if not (cfg.get("email") and secret):
            raise HTTPException(400, "no credentials stored: set them in "
                                     "Video Assistant → Plugins → Disney+")
        try:
            await session.login(cfg["email"], secret)
            watch.clear()                       # a human asked: try again fresh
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
    """Move a plaintext password out of the KV and log in if we are not in.

    The SPA writes the form straight into the core's KV, so the window is
    short, not zero: the password lands in the KV and leaves it on the next
    pass (sealing it in the core is the proper fix, noted for that lane).
    A refused pair is remembered and only retried after RETRY_AFTER, or at
    once when the credentials change — no account-hammering.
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
    secret = _stored_password(vault) if vault.available() else None
    if session.state.get("logged_in") and email and not session.state.get("email"):
        session.state["email"] = email       # the SPA shows who is signed in
    if not (email and secret) or session.state.get("logged_in"):
        return
    fp = hashlib.sha256(f"{email}\n{secret}".encode()).hexdigest()[:16]
    if watch.get("failed") == fp and time.monotonic() < watch.get("retry_at", 0):
        return
    try:
        await session.login(email, secret)
        watch.clear()
    except DisneyError as e:
        watch.update(failed=fp, retry_at=time.monotonic() + RETRY_AFTER)
        log.info("va-dsn: login refused (retrying in %d s): %s",
                 int(RETRY_AFTER), e)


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

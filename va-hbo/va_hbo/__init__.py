"""va-hbo: HBO Max (Europe) for Video Assistant.

The door is here (config, vault, providers, status); the rails are proven
in RESEARCH-hbomax.md §4. The rules are va-dsn's: credentials once in VA
(sealed in the plugin's vault), the signin invisible to the devices (real
Chrome under a private Xvfb — Arkose asks, the browser answers), no DRM
bypass (courier only: manifest + license), failures visible, plugin
isolation.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time

from fastapi import APIRouter, Depends, HTTPException

from .play import Playback
from .provider import HBOMoviesProvider, HBOSeriesProvider
from .session import HBOError, Session
from .vault import Vault

log = logging.getLogger("va-hbo")

SCRUB_EVERY = 15.0          # s: how fast a plaintext password leaves the KV
RETRY_AFTER = 30 * 60.0     # s: a refused pair is not hammered
VERSION = "0.1.0"

_require_admin = None
try:                                    # wired by the core at import time
    from vass.auth import require_admin as _require_admin
except Exception:                       # pragma: no cover - standalone tests
    pass


def _stored_password(vault: Vault) -> str | None:
    if vault.available():
        return vault.get("password")
    return None


def _status(session: Session, vault: Vault) -> dict:
    return {
        "logged": bool(session.state.get("logged_in")),
        "user": session.state.get("email", ""),
        "login_error": session.state.get("reason", ""),
        "version": VERSION,
        "vault": vault.available(),
    }


def _build_router(api, session: Session, vault: Vault, watch: dict) -> APIRouter:
    deps = [Depends(_require_admin)] if _require_admin else []
    router = APIRouter(prefix="/api/x-hbo", tags=["va-hbo"], dependencies=deps)

    @router.get("/status")
    async def status():
        return _status(session, vault)

    @router.post("/login")
    async def login():
        """Sign in with what VA holds. The SPA's «Iniciar sesión» lives here."""
        cfg = api.config() or {}
        secret = _stored_password(vault)
        if not (cfg.get("email") and secret):
            raise HTTPException(400, "no credentials stored: set them in "
                                     "Video Assistant → Plugins → HBO Max")
        try:
            await session.login(cfg["email"], secret)
            watch.clear()
        except HBOError as e:
            raise HTTPException(502, str(e)) from e
        return _status(session, vault)

    @router.post("/logout")
    async def logout():
        await session.logout()
        return _status(session, vault)

    return router


async def _sync(api, session: Session, vault: Vault, watch: dict,
                playback: Playback) -> None:
    """Move a plaintext password out of the KV and log in if we are not in.

    Same short window as va-dsn: the SPA writes the form straight into the
    core's KV, so the password lands there and leaves on the next pass. A
    refused pair is remembered and only retried after RETRY_AFTER.
    """
    cfg = api.config() or {}
    email = (cfg.get("email") or "").strip()
    profile = (cfg.get("profile") or "").strip()
    playback.language = (cfg.get("language") or "").strip()
    if profile != session.profile_name:
        session.profile_name = profile
        if session.state.get("logged_in"):
            try:
                await session.switch_profile()   # the catalogue follows at once
            except HBOError as e:
                log.info("va-hbo: profile switch failed: %s", e)
    plain = cfg.get("password") or ""
    if plain and vault.available():
        vault.set("password", plain)
        api.set_config({"password": ""})          # wipe it from the KV
        plain = ""
    if not email and vault.available():
        vault.delete("password")
        vault.delete("tokens")
        return
    secret = _stored_password(vault) if vault.available() else None
    if session.state.get("logged_in") and email and not session.state.get("email"):
        session.state["email"] = email
    if not (email and secret) or session.state.get("logged_in"):
        return
    fp = hashlib.sha256(f"{email}\n{secret}".encode()).hexdigest()[:16]
    if watch.get("failed") == fp and time.monotonic() < watch.get("retry_at", 0):
        return
    try:
        await session.login(email, secret)
        watch.clear()
    except HBOError as e:
        watch.update(failed=fp, retry_at=time.monotonic() + RETRY_AFTER)
        log.info("va-hbo: login refused (retrying in %d s): %s",
                 int(RETRY_AFTER), e)


def register(api) -> None:
    vault = Vault()
    session = Session(vault)
    session.profile_name = ((api.config() or {}).get("profile") or "").strip()
    watch: dict = {}
    _tasks: set = set()
    playback = Playback(session)
    playback.language = ((api.config() or {}).get("language") or "").strip()
    movies = HBOMoviesProvider(session)
    series = HBOSeriesProvider(session)
    movies.play = series.play = playback
    api.add_provider(movies, timeout=25)
    api.add_provider(series, timeout=25)
    api.add_router(_build_router(api, session, vault, watch))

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
            log.warning("va-hbo: sync failed: %s", e)

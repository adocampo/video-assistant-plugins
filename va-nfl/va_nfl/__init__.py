"""va-nfl: Netflix as a Video Assistant provider.

v0.1 is the **credentials + catalogue** step of the plan in
RESEARCH-netflix.md:

* the account lives in VA (one place for the whole house), sealed in the
  plugin's own vault — never in the clear in the database;
* the plugin keeps a member session of its own and serves the catalogue
  (search + ficha) by replaying Netflix's own persisted GraphQL documents;
* playback is deliberately not here yet: it goes through the browser of the
  device that asked (route A), and until that handoff exists `resolve` says
  so instead of pretending.

The rule the whole plugin is built to obey: if Netflix breaks tomorrow, this
plugin is disabled and Video Assistant does not notice.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel

from . import device
from .play import Playback, build_play_router
from .provider import (NetflixMoviesProvider, NetflixSeriesProvider,
                       warm as warm_shelves)
from .session import NetflixError, Session
from .vault import Vault, VaultUnavailable

__version__ = "0.4.0"

log = logging.getLogger("va-nfl")

# how often the plugin looks at its own config (a password typed in the SPA
# has to leave the database fast) and at the session (Netflix expires it).
SCRUB_EVERY = 15.0
CHECK_EVERY = 900.0
# a refused login is retried this often at most: a typo must not turn into a
# lockout, and Netflix does rate-limit.
RETRY_AFTER = 900.0

# Plugin routers are mounted by the core with no auth of its own, so the
# plugin guards its own endpoints. The core's dependency is the right tool
# when the plugin runs inside the core; a standalone import falls back to an
# open router (dev harness only) rather than to a crash.
try:  # pragma: no cover - depends on where the plugin is loaded from
    from vass.auth import require_admin as _require_admin
except Exception:  # pragma: no cover
    _require_admin = None

_tasks: set[asyncio.Task] = set()


def _status(api, session: Session, vault: Vault) -> dict:
    cfg = api.config() or {}
    return {"version": __version__,
            "vault": {"available": vault.available(), "error": vault.error},
            "email": cfg.get("email") or "",
            "configured": bool(cfg.get("email")) and vault.available()
                           and bool(_stored_password(vault)),
            "session": session.state,
            "playback": "catalogue only: playback rides the device's own "
                        "browser (route A) and is not wired yet"}


def _stored_password(vault: Vault) -> str | None:
    try:
        return vault.get("password")
    except VaultUnavailable as e:
        log.warning("va-nfl: vault unreadable: %s", e)
        return None


def _build_router(api, session: Session, vault: Vault, watch: dict) -> APIRouter:
    deps = [Depends(_require_admin)] if _require_admin else []
    router = APIRouter(prefix="/api/x-nfl", tags=["va-nfl"], dependencies=deps)

    @router.get("/status")
    async def status():
        return _status(api, session, vault)

    @router.post("/login")
    async def login():
        """Sign in with what VA holds. The SPA's 'check' button lives here."""
        cfg = api.config() or {}
        secret = _stored_password(vault)
        if not (cfg.get("email") and secret):
            raise HTTPException(400, "no credentials stored: set them in "
                                     "Video Assistant → Plugins → Netflix")
        try:
            ok = await session.login(cfg["email"], secret)
            watch.clear()                       # a human asked: try again fresh
        except NetflixError as e:
            raise HTTPException(502, str(e)) from e
        return session.state

    @router.post("/check")
    async def check():
        return await session.health(), session.state

    @router.post("/logout")
    async def logout():
        await session.logout()
        return session.state

    return router


class _Report(BaseModel):
    provider: str = ""
    ok: bool = False
    detail: str = ""


def _build_device_router(api, session: Session, vault: Vault) -> APIRouter:
    """The door the household's browsers knock on. Guarded by the device token,
    not by a VA login: a renderer is a machine, and its secret lives in its own
    environment — never in a Home Assistant command argument."""
    router = APIRouter(prefix="/api/x-nfl/device", tags=["va-nfl-device"])

    def guard(header: str | None) -> None:
        if not device.matches(header, (api.config() or {}).get("device_token")):
            raise HTTPException(403, "the device token was not accepted")

    @router.get("/login-recipe")
    async def login_recipe(x_va_device: str | None = Header(None), provider: str = ""):
        guard(x_va_device)
        if provider and provider != device.RECIPE["profile"]:
            raise HTTPException(404, "this plugin only knows netflix")
        cfg = api.config() or {}
        secret = _stored_password(vault)
        if not (cfg.get("email") and secret):
            raise HTTPException(503, "no netflix account configured yet")
        return device.recipe(cfg["email"], secret)

    @router.post("/login-report")
    async def login_report(body: _Report, x_va_device: str | None = Header(None)):
        guard(x_va_device)
        session.state["device_signin"] = {"provider": body.provider, "ok": body.ok,
                                          "detail": body.detail[:300],
                                          "at": datetime.now(timezone.utc)
                                          .isoformat(timespec="seconds")}
        log.info("va-nfl: device %s reported: %s", body.provider, body.detail[:160])
        return session.state["device_signin"]

    @router.post("/token")
    async def rotate_token(user=Depends(_require_admin) if _require_admin else None):
        """Mint a device token. It is a bearer secret: it goes into the
        renderer's environment, and rotating it is how an old one dies."""
        token = device.mint()
        api.set_config({"device_token": token})
        return {"token": token}

    return router


async def _sync(api, session: Session, vault: Vault, watch: dict) -> None:
    """Move a plaintext password out of the KV and log in if we are not in.

    The SPA writes the form straight into the core's KV (the core has no
    hook for a plugin to intercept it), so the window is short, not zero:
    the password lands in the KV and leaves it on the next pass. Sealing it
    in the core is the proper fix and is noted for that lane.

    A refused login is **not** retried on every pass: hammering Netflix with a
    typo would get the account locked. The pair that failed is remembered and
    only retried after `RETRY_AFTER`, or at once when the credentials change.
    """
    cfg = api.config() or {}
    email = (cfg.get("email") or "").strip()
    plain = cfg.get("password") or ""
    if plain and vault.available():
        vault.set("password", plain)
        api.set_config({"password": ""})          # wipe it from the KV
        plain = ""
    if not email and vault.available():
        # the account was cleared in the UI: the secret and the session go with it
        vault.delete("password")
        vault.delete("cookies")
        return
    secret = _stored_password(vault) if vault.available() else None
    if not (email and secret) or session.state.get("logged_in"):
        return
    fp = hashlib.sha256(f"{email}\n{secret}".encode()).hexdigest()[:16]
    if watch.get("failed") == fp and time.monotonic() < watch.get("retry_at", 0):
        return
    try:
        await session.login(email, secret)
        watch.clear()
    except NetflixError as e:
        watch.update(failed=fp, retry_at=time.monotonic() + RETRY_AFTER)
        log.info("va-nfl: login refused (retrying in %d s): %s",
                 int(RETRY_AFTER), e)


def _watchdog(api, session: Session, vault: Vault, watch: dict):
    async def loop():
        since_check = 0.0
        warmed = False
        while True:
            await asyncio.sleep(SCRUB_EVERY)
            try:
                await _sync(api, session, vault, watch)
            except Exception as e:  # a plugin never takes the host down
                log.warning("va-nfl: sync failed: %s", e)
            if not warmed and session.state.get("logged_in"):
                # once per process: every shelf built in the background so
                # every apartado wears its count (provider.warm)
                warmed = True
                t = asyncio.create_task(warm_shelves(session))
                _tasks.add(t)
                t.add_done_callback(_tasks.discard)
            since_check += SCRUB_EVERY
            if since_check >= CHECK_EVERY:
                since_check = 0.0
                if session.state.get("logged_in"):
                    try:
                        await session.health()
                    except Exception as e:
                        log.warning("va-nfl: health check failed: %s", e)
    return loop


def register(api) -> None:
    vault = Vault()
    session = Session(vault)
    watch: dict = {}
    playback = Playback(session, vault)
    movies = NetflixMoviesProvider(session)
    series = NetflixSeriesProvider(session)
    movies.play = series.play = playback
    api.add_provider(movies, timeout=25)
    api.add_provider(series, timeout=25)
    api.add_router(_build_router(api, session, vault, watch))
    api.add_router(_build_device_router(api, session, vault))
    api.add_router(build_play_router(playback))

    async def startup():
        await session.restore()
        task = asyncio.create_task(_watchdog(api, session, vault, watch)())
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)

    async def shutdown():
        for task in list(_tasks):
            task.cancel()
        await session.close()

    api.on_startup(startup)
    api.on_shutdown(shutdown)

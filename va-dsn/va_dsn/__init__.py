"""va-dsn: Disney+ as a Video Assistant provider.

The plan is va-nfl's, learned in the field (RESEARCH-disneyplus.md):

* the account lives in VA (one place for the whole house); the identity login
  needs a real browser (login.disney.com), so the loot — the access/refresh
  pair — is adopted once through an admin door and lives sealed in the
  plugin's own vault; from then on the plugin rides its own refresh chain
  (refreshing burns the browser session that shares the token, so the plugin
  never shares);
* the catalogue rides bamgrid's explore v1.7 with the house profile baked
  in (Moddocx);
* playback: the relay (courier only: manifest + license, never a bypass) for
  the embedded web player, and va-webplayer for the Echo Shows. The Widevine
  dance lands with the playback work.

The rule the whole plugin is built to obey: if Disney+ breaks tomorrow, this
plugin is disabled and Video Assistant does not notice.
"""
from __future__ import annotations

import asyncio
import logging
import time

from fastapi import APIRouter, Body, Depends
from pydantic import BaseModel

from .provider import DisneyMoviesProvider, DisneySeriesProvider
from .session import DisneyError, Session
from .vault import Vault

__version__ = "0.0.1"

log = logging.getLogger("va-dsn")

# how often the session is looked at: the access token lives ~1 h and the
# refresh is cheap, so the plugin renews well before the hour.
CHECK_EVERY = 15 * 60.0

try:  # pragma: no cover - depends on where the plugin is loaded from
    from vass.auth import require_admin as _require_admin
except Exception:  # pragma: no cover
    _require_admin = None

_tasks: set[asyncio.Task] = set()


def _status(session: Session, vault: Vault) -> dict:
    return {"logged_in": bool(session.state.get("logged_in")),
            "reason": session.state.get("reason", ""),
            "vault": vault.available()}


def _build_router(api, session: Session, vault: Vault) -> APIRouter:
    r = APIRouter(prefix="/api/x-dsn", tags=["va-dsn"])

    class Loot(BaseModel):
        access_token: str
        refresh_token: str
        email: str = ""

    @r.get("/status")
    async def status():
        return _status(session, vault)

    @r.post("/loot", dependencies=[Depends(_require_admin)] if _require_admin else [])
    async def loot(body: Loot = Body(...)):
        """Adopt a fresh browser login's tokens (the identity flow needs a
        real browser; see RESEARCH-disneyplus.md §5). Admin only."""
        await session.adopt(body.access_token, body.refresh_token, body.email)
        return _status(session, vault)

    return r


def register(api) -> None:
    vault = Vault()
    session = Session(vault)
    movies = DisneyMoviesProvider(session)
    series = DisneySeriesProvider(session)
    api.add_provider(movies, timeout=25)
    api.add_provider(series, timeout=25)
    api.add_router(_build_router(api, session, vault))

    async def startup():
        await session.restore()
        task = asyncio.create_task(_watchdog(session)())
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)

    async def shutdown():
        for task in list(_tasks):
            task.cancel()
        await session.close()

    api.on_startup(startup)
    api.on_shutdown(shutdown)


def _watchdog(session: Session):
    async def loop():
        while True:
            await asyncio.sleep(CHECK_EVERY)
            if not session.state.get("logged_in"):
                continue
            try:
                await session.refresh()
            except DisneyError as e:
                log.warning("va-dsn: refresh: %s", e)
            except Exception as e:  # a plugin never takes the host down
                log.warning("va-dsn: sync failed: %s", e)
    return loop

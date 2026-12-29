"""va-prm: Prime Video for Video Assistant.

The skeleton is up; the rails are NOT proven yet — RESEARCH-primevideo.md
carries the recon checklist and every endpoint here waits for its §. The
rules are the family's: credentials once in VA (sealed in the plugin's
vault), the signin invisible to the devices (the first one may need one SMS
code from the owner, through the plugin's own page), no DRM bypass (courier
only: manifest + license), failures visible, plugin isolation.

Until §1-§3 of the RESEARCH close, register() wires only the vault and a
status route: no providers, no half-truths in the grids.
"""
from __future__ import annotations

import asyncio
import logging
import time

from fastapi import APIRouter, Depends

from .vault import Vault

log = logging.getLogger("va-prm")

VERSION = "0.0.1"
SCRUB_EVERY = 15.0          # s: how fast a plaintext password leaves the KV

_require_admin = None
try:                                    # wired by the core at import time
    from vass.auth import require_admin as _require_admin
except Exception:                       # pragma: no cover - standalone tests
    pass


def _status(vault: Vault, state: dict) -> dict:
    return {
        "logged": False,
        "user": state.get("email", ""),
        "login_error": state.get("reason", "")
                       or "recon pending: see RESEARCH-primevideo.md",
        "version": VERSION,
        "vault": vault.available(),
    }


def _sync(api, vault: Vault, state: dict) -> None:
    """Move a plaintext password out of the KV (va-hbo's proven window: the
    SPA writes the form straight into the core's KV, so the password lands
    there and leaves on the next pass). Login itself waits for the recon."""
    cfg = api.config() or {}
    state["email"] = (cfg.get("email") or "").strip()
    plain = cfg.get("password") or ""
    if plain and vault.available():
        vault.set("password", plain)
        api.set_config({"password": ""})          # wipe it from the KV
    if not state["email"] and vault.available():
        vault.delete("password")


def register(api) -> None:
    vault = Vault()
    state: dict = {}
    deps = [Depends(_require_admin)] if _require_admin else []
    router = APIRouter(prefix="/api/x-prm", tags=["va-prm"], dependencies=deps)

    @router.get("/status")
    async def status():
        return _status(vault, state)

    api.add_router(router)

    _tasks: set = set()

    async def _watchdog():
        while True:
            await asyncio.sleep(SCRUB_EVERY)
            try:
                _sync(api, vault, state)
            except Exception as e:  # a plugin never takes the host down
                log.warning("va-prm: sync failed: %s", e)

    async def startup():
        task = asyncio.create_task(_watchdog())
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)

    async def shutdown():
        for task in list(_tasks):
            task.cancel()

    api.on_startup(startup)
    api.on_shutdown(shutdown)

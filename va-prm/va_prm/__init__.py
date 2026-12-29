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

import logging

from fastapi import APIRouter, Depends

from .vault import Vault

log = logging.getLogger("va-prm")

VERSION = "0.0.1"

_require_admin = None
try:                                    # wired by the core at import time
    from vass.auth import require_admin as _require_admin
except Exception:                       # pragma: no cover - standalone tests
    pass


def _status(vault: Vault) -> dict:
    return {
        "logged": False,
        "user": "",
        "login_error": "recon pending: see RESEARCH-primevideo.md",
        "version": VERSION,
        "vault": vault.available(),
    }


def register(api) -> None:
    vault = Vault()
    deps = [Depends(_require_admin)] if _require_admin else []
    router = APIRouter(prefix="/api/x-prm", tags=["va-prm"], dependencies=deps)

    @router.get("/status")
    async def status():
        return _status(vault)

    api.add_router(router)

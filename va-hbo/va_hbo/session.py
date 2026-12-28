"""The HBO Max (Europe) session: bearer + refresh, sealed in the vault.

Skeleton v0.0.1: the shape is here (restore/adopt/logout, state dict) but
the auth legs are pending live recon — see RESEARCH-hbomax.md. The rules
are va-dsn's: credentials once in VA (sealed in the plugin's vault), the
signin invisible to the devices, no DRM bypass (the plugin is a courier:
manifest + license), failures visible.
"""
from __future__ import annotations

import logging

from .vault import Vault

log = logging.getLogger("va-hbo")


class HBOError(RuntimeError):
    """The login or a call the plugin cannot recover from, in one line."""


class Session:
    """One HBO Max session shared by both providers (and the license door).

    `state` is the SPA-facing truth: logged_in, email, and whatever the
    recon proves the refresh chain needs (access/refresh tokens live in
    the vault under `tokens`, never in the KV).
    """

    def __init__(self, vault: Vault) -> None:
        self.vault = vault
        self.state: dict = {"logged_in": False, "email": ""}

    async def restore(self) -> None:
        """Adopt a sealed session from a previous run, if it still lives."""
        # pending recon: the token shape and the refresh call are unknown
        return

    async def login(self, email: str, password: str) -> None:
        """Sign in the way the web app does (proven by recon, then wired)."""
        raise HBOError("HBO Max login is not wired yet: live recon pending "
                       "(see RESEARCH-hbomax.md)")

    async def logout(self) -> None:
        self.state.update(logged_in=False, email="")
        if self.vault.available():
            self.vault.delete("tokens")

    async def close(self) -> None:
        return

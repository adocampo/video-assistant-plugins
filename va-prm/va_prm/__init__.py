"""va-prm: Prime Video for Video Assistant.

The door is here (config, vault, providers, status, OTP channel); the
rails are proven in RESEARCH-primevideo.md §3b. The rules are the family's:
credentials once in VA (sealed in the plugin's vault), the signin invisible
to the devices (real Chrome under a private Xvfb; the first sign-in of the
device may need one SMS code from the owner, through this page — never
bypassed), no DRM bypass (courier only: the browser player's own manifest
read over its shoulder + the license relay), failures visible, plugin
isolation.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from .play import Playback
from .provider import PRMMoviesProvider, PRMSeriesProvider
from .session import PRMError, Session
from .vault import Vault

log = logging.getLogger("va-prm")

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
        "awaiting_otp": bool(session.state.get("awaiting_otp")),
        "version": VERSION,
        "vault": vault.available(),
    }


def _build_router(api, session: Session, vault: Vault, watch: dict,
                  playback: Playback) -> APIRouter:
    deps = [Depends(_require_admin)] if _require_admin else []
    # no router-wide deps: the mpd and license doors are called by the core's
    # relay server-side (no user cookie), like va-dsn's license
    router = APIRouter(prefix="/api/x-prm", tags=["va-prm"])

    @router.get("/status", dependencies=deps)
    async def status():
        return _status(session, vault)

    @router.post("/login", dependencies=deps)
    async def login():
        """Sign in with what VA holds. The SPA's «Iniciar sesión» lives here.
        When Amazon answers with an SMS the state flips to awaiting_otp and
        this call waits (up to 5 min) for /otp."""
        cfg = api.config() or {}
        secret = _stored_password(vault)
        if not (cfg.get("email") and secret):
            raise HTTPException(400, "no credentials stored: set them in "
                                     "Video Assistant → Plugins → Prime Video")
        try:
            await session.login(cfg["email"], secret)
            watch.clear()
        except PRMError as e:
            raise HTTPException(502, str(e)) from e
        return _status(session, vault)

    @router.post("/logout", dependencies=deps)
    async def logout():
        await session.logout()
        return _status(session, vault)

    class Code(BaseModel):
        code: str

    @router.post("/otp", dependencies=deps)
    async def otp(body: Code = Body(...)):
        """Hand Amazon's SMS code to the login that is waiting for it."""
        if not session.submit_otp(body.code):
            raise HTTPException(409, "no hay ningún login esperando código")
        return _status(session, vault)

    @router.get("/mpd/{mpd_token}.mpd")
    async def mpd_door(mpd_token: str):
        """The manifest door the core's relay fetches (server-side, hence
        outside the admin deps): the courier's MPD with its Widevine PSSH
        boxes repaired."""
        st, raw = await playback.serve_mpd(mpd_token)
        media = "application/dash+xml" if st == 200 else "text/plain"
        return Response(content=raw, status_code=st, media_type=media)

    @router.post("/license")
    async def license_proxy(request: Request):
        """The Widevine leg the core's relay posts the browser's CDM challenge
        to (server-side, no user cookie — hence outside the admin deps). We
        stamp the session jar and pass Amazon's answer through untouched."""
        body = await request.body()
        if not body:
            raise HTTPException(400, "empty license request")
        if len(body) > 1 << 20:
            raise HTTPException(413, "license request too large")
        try:
            st, raw, ctype = await playback.license(
                body, request.query_params.get("s", ""))
        except Exception as e:  # noqa: BLE001 — the player sees a clean refusal
            log.warning("va-prm: license forward failed: %s", e)
            raise HTTPException(502, f"the license server didn't respond: {e}")
        if st != 200:
            log.info("va-prm: licensor answered %s", st)
        return Response(content=raw, status_code=st, media_type=ctype)

    return router


async def _sync(api, session: Session, vault: Vault, watch: dict,
                playback: Playback) -> None:
    """Move a plaintext password out of the KV and log in if we are not in.

    Same short window as va-hbo: the SPA writes the form straight into the
    core's KV, so the password lands there and leaves on the next pass. A
    refused pair is remembered and only retried after RETRY_AFTER — no
    account-hammering (Amazon watches, and an SMS storm would be worse).
    """
    cfg = api.config() or {}
    email = (cfg.get("email") or "").strip()
    session.region = (cfg.get("region") or "es").strip().lower()[:2] or "es"
    playback.language = (cfg.get("language") or "").strip()
    plain = cfg.get("password") or ""
    if plain and vault.available():
        vault.set("password", plain)
        api.set_config({"password": ""})          # wipe it from the KV
        plain = ""
    if not email and vault.available():
        vault.delete("password")
        vault.delete("cookies")
        return
    secret = _stored_password(vault) if vault.available() else None
    if session.state.get("logged_in") and email and not session.state.get("email"):
        session.state["email"] = email
    if not (email and secret) or session.state.get("logged_in") \
            or session.state.get("awaiting_otp"):
        return
    fp = hashlib.sha256(f"{email}\n{secret}".encode()).hexdigest()[:16]
    if watch.get("failed") == fp and time.monotonic() < watch.get("retry_at", 0):
        return
    try:
        await session.login(email, secret)
        watch.clear()
    except PRMError as e:
        watch.update(failed=fp, retry_at=time.monotonic() + RETRY_AFTER)
        log.info("va-prm: login refused (retrying in %d s): %s",
                 int(RETRY_AFTER), e)


def register(api) -> None:
    vault = Vault()
    session = Session(vault)
    session.region = ((api.config() or {}).get("region") or "es").strip().lower()[:2] or "es"
    watch: dict = {}
    _tasks: set = set()
    playback = Playback(session)
    playback.language = ((api.config() or {}).get("language") or "").strip()
    movies = PRMMoviesProvider(session)
    series = PRMSeriesProvider(session)
    movies.play = series.play = playback
    # 90 s: a resolve drives the browser courier (page + play + capture),
    # which honestly takes half a minute (the core now honors this timeout)
    api.add_provider(movies, timeout=90)
    api.add_provider(series, timeout=90)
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
            log.warning("va-prm: sync failed: %s", e)

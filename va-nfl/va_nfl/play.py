"""Playback for the browser: MSL manifest + Widevine license relay.

The owner's ask (27-dic): the VA web player should play Netflix the way it
plays Movistar — Shaka in the browser, the plugin as courier. The device
route (route A: netflix.com in the renderer's own browser) stays untouched;
this module only answers `resolve`, which the browser player is the only one
to ask.

The shape mirrors va-movistar's contract: `resolve` hands the core a loopback
MPD URL and a loopback license URL, each carrying an unguessable one-shot
`play=` handle (the core fetches both server-side, so they can't sit behind
the admin dependency). The browser never talks to Netflix: the MPD arrives
through the core's relay, segments ride the seg relay (Range included), and
the Widevine challenge goes raw to `/license`, where MSL wraps it, Netflix
answers, and the license goes back byte for byte to the browser's own CDM.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import secrets
import time
import uuid
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from .dash import announce_tracks, build_mpd
from .msl import CLIENT_INFO, MSLClient, MSLError

log = logging.getLogger("va-nfl.play")

# The encoding profiles the MSL manifest understands (Kodi's list, MIT):
# H264 + HE-AAC + webvtt — everything a browser Widevine L3 decodes.
PROFILES = ["heaac-2-dash", "heaac-2hq-dash", "BIF240", "BIF320",
            "playready-h264mpl30-dash", "playready-h264mpl31-dash",
            "playready-h264mpl40-dash", "playready-h264hpl22-dash",
            "playready-h264hpl30-dash", "playready-h264hpl31-dash",
            "playready-h264hpl40-dash", "webvtt-lssdh-ios8"]

ESN_ITEM, MSL_ITEM = "esn", "msl_data"
ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"


def _loopback_base() -> str:
    """Where the core can reach us from itself. PORT wins (production sets
    it); the dev box runs uvicorn on a CLI port, so fall back to the port
    of VASS_PUBLIC_URL before the 8098 default."""
    port = os.environ.get("PORT")
    if not port:
        pub = os.environ.get("VASS_PUBLIC_URL", "")
        port = str(urlparse(pub).port or "8098")
    return f"http://127.0.0.1:{port}"


class PlayCtx:
    """One playback: its license session (sid/xid) and the license URL the
    manifest published. Released or expired, it dies."""

    def __init__(self, viewable_id: str) -> None:
        self.viewable_id = viewable_id
        self.sid = str(uuid.uuid4())
        self.xid = str(time.time_ns())[:18]
        self.license_href = ""
        self.release_href = ""
        self.drm_context_id = ""
        self.exp = time.monotonic() + 6 * 3600

    def expired(self) -> bool:
        return time.monotonic() > self.exp


class Playback:
    def __init__(self, session, vault) -> None:
        self.session = session
        self.vault = vault
        self.plays: dict[str, PlayCtx] = {}
        self._last: PlayCtx | None = None      # license to release on next play
        self._msl: MSLClient | None = None
        self._manifests: dict[str, tuple[float, dict]] = {}
        self._mpds: dict[str, tuple[float, str]] = {}
        self._lock = asyncio.Lock()

    # -- MSL identity ---------------------------------------------------------

    def _esn(self, info: dict | None = None) -> str:
        info = info or {}
        stored = None
        try:
            stored = self.vault.get(ESN_ITEM)
        except Exception:
            pass
        # a stored ESN wins (it may be one we deliberately pinned); otherwise
        # the device the site itself issued for this session — Netflix always
        # knows that one, while a self-made prefix may not match our coat
        esn = stored or info.get("esn")
        if not esn:
            esn = (info.get("esn_prefix") or "NFCDCH-02-") + \
                  "".join(secrets.choice(ALPHABET) for _ in range(30))
        if esn != stored:
            try:
                self.vault.set(ESN_ITEM, esn)
                self.vault.delete(MSL_ITEM)  # keys belonged to the old device
            except Exception:
                pass
        return esn

    async def msl(self) -> MSLClient:
        if self._msl is None:
            info = await self.session.client_info()
            esn = self._esn(info)
            state: dict = {}
            try:
                raw = self.vault.get(MSL_ITEM)
                if raw:
                    state["msl"] = json.loads(raw)
            except Exception:
                pass
            self._msl = MSLClient(self.session._http(), esn, state,
                                  client_info=info)
        return self._msl

    async def _persist_msl(self) -> None:
        msl = self._msl
        if msl and msl.state.get("msl"):
            try:
                self.vault.set(MSL_ITEM, json.dumps(msl.state["msl"]))
            except Exception as e:
                log.warning("va-nfl: MSL state could not be sealed: %s", e)

    # -- the manifest, cached ---------------------------------------------------

    async def manifest(self, viewable_id: str) -> dict:
        hit = self._manifests.get(viewable_id)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        async with self._lock:
            hit = self._manifests.get(viewable_id)   # someone won the race
            if hit and hit[0] > time.monotonic():
                return hit[1]
            msl = await self.msl()
            await msl.ensure_keys()
            await self._persist_msl()
            out = await msl.manifest(viewable_id, PROFILES)
            res = out.get("result", out)
            if res.get("error"):
                err = res["error"]
                raise MSLError(str(err.get("display") or err)[:200],
                               str(err.get("code", "")))
            life = min(int(res.get("expiration") or 0) / 1000 - time.time(),
                       3600.0)
            self._manifests[viewable_id] = (time.monotonic() + max(60.0, life),
                                            res)
            return res

    async def _fetch(self, url: str, start: int, end: int) -> bytes:
        """One byte range from a Netflix CDN (the ssix index boxes)."""
        http = self.session._http()
        r = await http.get(url, headers={"Range": f"bytes={start}-{end}"},
                           timeout=30.0)
        if r.status_code not in (200, 206):
            raise MSLError(f"CDN refused the index ({r.status_code})")
        return r.content

    # -- resolve (the browser's play) ---------------------------------------------

    async def resolve(self, ref: str, title: str = "", thumb: str = "",
                      duration: int | None = None) -> dict:
        viewable = ref.split(":", 1)[-1]
        if not viewable.isdigit():
            raise LookupError(f"not a Netflix viewableId: {ref}")
        # prove the manifest exists before promising a stream (a bad ref
        # fails here, honestly, not as a black screen)
        man = await self.manifest(viewable)
        if not (man.get("video_tracks") or []):
            raise LookupError("Netflix gave no video tracks for this title")
        self._release_previous()
        ctx = PlayCtx(viewable)
        pid = secrets.token_urlsafe(18)
        self.plays[pid] = ctx
        self._gc()
        base = _loopback_base()
        # the .mpd extension is the core's signal to serve it as DASH
        # (dash+xml + the named-hosts allow-list), not as a raw pipe
        out = {"url": f"{base}/api/x-nfl/stream.mpd?play={pid}",
               "license_url": f"{base}/api/x-nfl/license?play={pid}",
               "keySystem": "com.widevine.alpha",
               "title": title or f"Netflix {viewable}",
               "thumbnail": thumb,
               "file": {"container": "dash", "duration": duration}}
        # the manifest's tracks, announced so the ficha can offer its
        # selectors and the chosen index rides back on play (the web player
        # maps it to a language and lets Shaka switch)
        auds, subs = announce_tracks(man)
        if auds:
            out["audio"] = auds
        if subs:
            out["subs"] = subs
        return out

    def _gc(self) -> None:
        for pid in [p for p, c in self.plays.items() if c.expired()]:
            self.plays.pop(pid, None)

    def _release_previous(self) -> None:
        """Netflix counts concurrent licenses: free the last one before
        asking for a new one (best effort — a missed release dies with the
        license's own timeout)."""
        last, self._last = self._last, None
        if last and last.release_href:
            asyncio.create_task(self._release(last))

    async def _release(self, ctx: PlayCtx) -> None:
        try:
            msl = await self.msl()
            await msl.release(ctx.release_href, ctx.sid, ctx.xid)
        except Exception as e:
            log.info("va-nfl: license release failed (harmless): %s", e)

    def ctx(self, play: str) -> PlayCtx:
        ctx = self.plays.get(play or "")
        if not ctx or ctx.expired():
            self.plays.pop(play, None)
            raise HTTPException(404, "playback session expired: hit play again")
        return ctx


def build_play_router(playback: Playback) -> APIRouter:
    """The endpoints the core's relays call — no admin dependency: the
    `play=` handle is the auth, one-shot and unguessable."""
    router = APIRouter(prefix="/api/x-nfl", tags=["va-nfl-play"])

    @router.get("/stream.mpd")
    async def mpd(play: str):
        ctx = playback.ctx(play)
        try:
            man = await playback.manifest(ctx.viewable_id)
        except MSLError as e:
            raise HTTPException(502, f"netflix refused the manifest: {e}")
        href = ((man.get("links") or {}).get("license") or {}).get("href", "")
        if not href:
            raise HTTPException(502, "netflix manifest carries no license link")
        ctx.license_href = href
        ctx.drm_context_id = str(man.get("drmContextId") or "")
        cached = playback._mpds.get(ctx.viewable_id)
        if cached and cached[0] > time.monotonic():
            return Response(cached[1], media_type="application/dash+xml")
        try:
            xml = await build_mpd(man, playback._fetch)
        except Exception as e:
            log.exception("va-nfl: MPD build failed")
            raise HTTPException(502, f"could not build the stream: {e}")
        # the MPD carries the manifest's signed URLs: it must never outlive it
        hit = playback._manifests.get(ctx.viewable_id)
        ttl = max(0.0, (hit[0] if hit else 0) - time.monotonic())
        playback._mpds[ctx.viewable_id] = (time.monotonic() + ttl, xml)
        return Response(xml, media_type="application/dash+xml")

    @router.post("/license")
    async def license(play: str, request: Request):
        ctx = playback.ctx(play)
        body = await request.body()
        if not (16 < len(body) < 1 << 20):
            raise HTTPException(400, "that is not a Widevine challenge")
        if not ctx.license_href:
            raise HTTPException(409, "the manifest has not been served yet")
        try:
            msl = await playback.msl()
            if not msl.crypto.useridtoken:
                # the license must ride the useridtoken aleProvision issues
                try:
                    await msl.provision()
                except MSLError as e:
                    log.warning("va-nfl: aleProvision failed: %s", e)
            b64 = base64.standard_b64encode(body).decode()
            # the fork's live flow (PR #1811): the manifest carries the CDM
            # challenge so the server reads the CDM's security level from it
            # (full resolution) and may answer the license inline
            man = await msl.manifest(ctx.viewable_id, PROFILES,
                                     challenge=b64, sid=ctx.sid, xid=ctx.xid)
            res = man.get("result", man)
            raw = ""
            links: dict = {}
            vt = (res.get("video_tracks") or [{}])[0].get("license") or {}
            if vt.get("licenseResponseBase64"):
                raw = vt["licenseResponseBase64"]
                links = vt.get("links") or {}
            if not raw:
                href = (((res.get("links") or {}).get("license") or {})
                        .get("href") or ctx.license_href)
                out = await msl.license(href, b64, ctx.sid, ctx.xid,
                                        viewable_id=ctx.viewable_id,
                                        drm_context_id=(res.get("drmContextId")
                                                        or ctx.drm_context_id))
                raw = out.get("licenseResponseBase64")
                links = out.get("links") or links
            ctx.release_href = ((links.get("releaseLicense") or {})
                                .get("href", "")) or ctx.release_href
            await playback._persist_msl()
        except MSLError as e:
            log.warning("va-nfl: license refused: %s", e)
            raise HTTPException(502, f"netflix refused the license: {e}")
        if not raw:
            raise HTTPException(502, "netflix answered without a license")
        playback._last = ctx
        return Response(base64.standard_b64decode(raw),
                        media_type="application/octet-stream")

    @router.post("/release")
    async def release(play: str):
        """Best-effort license release (the SPA can beacon it on stop; the
        next playback releases anyway)."""
        ctx = playback.plays.pop(play or "", None)
        if ctx and ctx.release_href:
            await playback._release(ctx)
        return {"ok": True}

    return router

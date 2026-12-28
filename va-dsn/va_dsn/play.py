"""The playback leg: manifest + Widevine license, courier only.

Live-proven end to end (28-dic, RESEARCH-disneyplus.md §4): the manifest
comes from the mediaPayload chain — entity page → playback action →
getDeeplink(action=playback) → resourceId → POST mediaPayload → the signed
HLS URL. The license is the browser's own Widevine challenge forwarded to
bamgrid's obtain-license with the session bearer (a dummy challenge answers
400 bad-license-request, not 401: the bearer is what it wants).

The rule holds: the CDM lives in the browser (Shaka in the web player). VA
never holds a CDM and never decrypts anything — it is the courier that hands
the manifest and carries the challenge to Disney and the license back. The
bearer rides only on the license call (the manifest CDN is signed by URL),
so resolve hands the core an empty header set for the stream and points the
license at our own /license door, which stamps the bearer at send time —
fresh even for a renewal an hour into a film.
"""
from __future__ import annotations

import logging
import os
import uuid

from .session import Session

log = logging.getLogger("va-dsn")

PLAYBACK = "https://disney.playback.edge.bamgrid.com"
LICENSE = f"{PLAYBACK}/widevine/v1/obtain-license"
SCENARIO = "ctr-regular"
# The SDK headers the web client stamps on every bamgrid call; mediaPayload
# refuses without them (400 "header x-application-version was not found").
SDK = {
    "x-application-version": "1.1.2",
    "x-bamsdk-client-id": "disney-svod-3d9324fc",
    "x-bamsdk-version": "36.0.8",
    "x-bamsdk-platform": "javascript/linux/desktop",
    "x-bamsdk-platform-id": "browser",
}
# the mediaPayload body: the web client's Chrome session shape (omniplay
# disney_play.rs) — H.264/AAC, 720p, fMP4, AES-CTR (Widevine).
MEDIA_ATTRS = {
    "resolution": {"max": ["1280x720"]},
    "protocol": "HTTPS",
    "assetInsertionStrategies": {"point": "SGAI", "range": "SGAI"},
    "playbackInitiationContext": "ONLINE",
    "videoSegmentTypes": ["FMP4"],
    "encryption": ["ctr"],
    "codecs": {"video": ["h.264"], "audio": [{"name": "aac", "muxed": False}]},
    "supportsPlaylistFiltering": True,
    "iframe": False,
}


class Playback:
    def __init__(self, session: Session) -> None:
        self.session = session
        self.language = ""            # preferred audio language (config)

    def _announce(self, rends: dict) -> dict:
        """The mediaPayload's rendition list → the core's track announcement
        (`audio`/`subs` lists of {name, language, default}). The ficha
        preselects the track marked default — with none marked it preselects
        the first, which on Disney+ can be Croatian (owner, 28-dic); the
        language tag is what bridges to the player's own track list. Only
        audio gets the configured preference (never an audio-description
        track); subtitles are listed but never marked: they don't switch
        themselves on, whoever wants them picks one."""
        want = (self.language or "").strip().lower().split("-")[0]
        out: dict = {}
        for kind, key in (("audio", "audio"), ("subs", "subtitles")):
            lst, seen = [], set()
            for x in rends.get(key) or []:
                lang = str(x.get("language") or "")
                name = str(x.get("name") or lang)
                if not lang or (lang, name) in seen:
                    continue
                seen.add((lang, name))
                lst.append({"name": name, "language": lang, "default": False,
                            "_ad": str(x.get("role") or "") == "NARRATION"})
            if kind == "audio" and want:
                pool = [t for t in lst if not t["_ad"]
                        and t["language"].lower().split("-")[0] == want]
                if pool:
                    # closest to what was asked: exact code, then the bare
                    # language, then a country variant (es-ES), then a
                    # numeric macro-region (es-419): «es» is the Castilian
                    # track even when Disney lists the Latino first
                    def rank(t: dict) -> int:
                        lang = t["language"].lower()
                        if lang == want:
                            return 0
                        region = lang.split("-")[1:]
                        return 1 if not region else (2 if region[0].isalpha() else 3)
                    min(pool, key=rank)["default"] = True
            for t in lst:
                del t["_ad"]
            if lst:
                out[kind] = lst
        return out

    async def _resource_id(self, content_id: str) -> tuple[str, dict]:
        """The mediaPayload playbackId for a content id — and the entity
        page it came from, whose details container holds the ficha's facts
        (the round trip is already paid, so the metadata rides free)."""
        ep = await self.session.explore(f"page/entity-{content_id}")
        page = (ep.get("data") or {}).get("page", {})
        acts = page.get("actions", [])
        pb = next((a for a in acts if a.get("type") == "playback"), None)
        if not pb or not pb.get("deeplinkId"):
            raise LookupError("this title has no playback action")
        d = await self.session.explore("deeplink", refId=pb["deeplinkId"],
                                       refIdType="deeplinkId", action="playback")
        acts2 = (d.get("data") or {}).get("deeplink", {}).get("actions", [])
        pb2 = next((a for a in acts2 if a.get("type") == "playback"), None)
        rid = (pb2 or {}).get("resourceId")
        if not rid:
            raise LookupError("Disney+ gave no playback resourceId")
        return rid, page

    @staticmethod
    def _summary(page: dict) -> dict:
        """The entity page's own facts for the ficha: its title, the
        synopsis, when the title is from, its genres and its runtime. The
        Disney web client paints its hero with exactly these; VA's card
        reads the same announcement (title/year/genres/description/duration
        — without the title the card would fall back to the bare ref)."""
        out: dict = {}
        title = str((page.get("visuals") or {}).get("title") or "").strip()
        if title:
            out["title"] = title
        for c in page.get("containers") or []:
            if c.get("type") != "details":
                continue
            v = c.get("visuals") or {}
            desc = v.get("description") or {}
            if desc.get("medium") or desc.get("brief"):
                out["description"] = desc.get("medium") or desc.get("brief")
            year = str((v.get("releaseYearRange") or {}).get("startYear") or "")
            if year:
                out["year"] = year
            gen = ((v.get("genres") or {}).get("values") or [])
            if gen:
                out["genres"] = [str(g) for g in gen]
            try:                                # the card counts in seconds
                out["duration"] = int(int(v["duration"]["runtimeMs"]) / 1000)
            except (KeyError, TypeError, ValueError):
                pass
            return out
        return out

    async def resolve(self, ref: str) -> dict:
        """The core's play contract: a manifest URL the browser can load and
        a license door that carries the CDM's challenge to Disney."""
        if not self.session.state.get("logged_in"):
            raise LookupError("not logged in to Disney+")
        content_id = ref.split(":", 1)[1]
        rid, page = await self._resource_id(content_id)
        body = {"playbackId": rid,
                "playback": {"attributes": MEDIA_ATTRS,
                             "tracking": {"playbackSessionId": str(uuid.uuid4())}}}
        r = await self.session.api(
            "POST", f"{PLAYBACK}/v7/playback/{SCENARIO}", json=body,
            headers={**SDK, "accept": "application/vnd.media-service+json",
                     "x-disney-playbackid": rid})
        if r.status_code != 200:
            log.warning("va-dsn: mediaPayload %s: %s",
                        r.status_code, r.text[:160])
            raise LookupError(f"Disney+ refused the manifest ({r.status_code})")
        try:
            data = r.json()
            url = data["stream"]["sources"][0]["complete"]["url"]
        except (KeyError, IndexError, ValueError) as e:
            raise LookupError(f"mediaPayload had no playlist URL: {e}")
        port = os.environ.get("PORT", "8098")
        out = {"url": url,
               "license_url": f"http://127.0.0.1:{port}/api/x-dsn/license",
               "keySystem": "com.widevine.alpha",
               "headers": {},                       # the CDN is signed by URL
               "file": {"container": "hls", "drm": "widevine"}}
        # the real track list rides free in the mediaPayload: announce it so
        # the ficha offers the languages (with the preferred one pre-picked)
        out.update(self._announce(
            (data.get("stream") or {}).get("renditions") or {}))
        # and the ficha's facts from the entity page the chain already visited
        out.update(self._summary(page))
        return out

    async def license(self, challenge: bytes) -> tuple[int, bytes, str]:
        """Forward the browser's Widevine challenge to bamgrid with a fresh
        bearer; pass Disney's answer through untouched."""
        await self.session.ensure_token()
        r = await self.session.api(
            "POST", LICENSE, content=challenge,
            headers={**SDK, "content-type": "application/octet-stream"})
        return (r.status_code, r.content,
                r.headers.get("content-type") or "application/octet-stream")

"""The playback leg: DASH manifest + Widevine license, courier only.

Live-proven end to end (28-dic, RESEARCH-hbomax.md §4): entity page → the
main `edit` (the longest for a movie, S1E1 for a series) → POST
playbackInfo → a signed DASH manifest and a **pre-authenticated** license
URL (the auth rides its own query, no bearer needed at license time). A
dummy challenge answers 400 bad-format, not 401: the door is open.

The rule holds: the CDM lives in the browser (Shaka in the web player). VA
never holds a CDM and never decrypts anything — it is the courier that
hands the manifest and carries the challenge to WBD and the license back.

The playbackInfo body is the web client's own shape (captured 28-dic): the
API validates it like a contract — capabilities with the DASH format and
the browser's decoder list, a deviceInfo with player sdk/mediaEngine/
playerView. It answers the same without advertisingInfo (the plan has no
ads), so we send the honest minimum around that shape.
"""
from __future__ import annotations

import copy
import logging
import uuid

from .session import ANY, CMS, Session

log = logging.getLogger("va-hbo")

ROUTE_PARAMS = {"include": "default",
                "decorators": "viewingHistory,isFavorite,contentAction,badges"}

# the web client's playback body minus the volatile fields (editId, session
# ids) — proven 200 with a real token (RESEARCH-hbomax.md §4.5)
PBI_BODY = {
    "appBundle": "hbomax",
    "consumptionType": "streaming",
    "firstPlay": False,
    "gdpr": False,
    "userPreferences": {"videoQuality": "best", "uiLanguage": "es-ES"},
    "features": ["mlp"],
    "playbackContext": "watch",
    "preload": True,
    "deviceInfo": {
        "make": "desktop", "model": "desktop", "platform": "WEB",
        "deviceType": "web",
        "os": {"name": "Linux", "version": "0.0.0"},
        "browser": {"name": "Chrome", "version": "159.0.0.0"},
        "player": {
            "sdk": {"name": "Beam Player Desktop", "version": "22.2.2"},
            "mediaEngine": {"name": "GLUON_BROWSER", "version": "12.1.0"},
            "playerView": {"width": 1280, "height": 720},
        },
    },
    "capabilities": {
        "manifests": {"formats": {"dash": {}}},
        "codecs": {
            "audio": {"decoders": [{"codec": "aac", "profiles": ["lc", "hev", "hev2"]}]},
            "video": {"decoders": [
                {"codec": "h264", "profiles": ["high", "main", "baseline"],
                 "maxLevel": "5.2",
                 "levelConstraints": {"width": {"min": 0, "max": 1280},
                                      "height": {"min": 0, "max": 800},
                                      "framerate": {"min": 0, "max": 60}}},
                {"codec": "av1", "profiles": ["main"], "maxLevel": "5.2",
                 "levelConstraints": {"width": {"min": 0, "max": 1280},
                                      "height": {"min": 0, "max": 800},
                                      "framerate": {"min": 0, "max": 60}}},
                {"codec": "vp9", "profiles": ["profile0", "profile2"],
                 "maxLevel": "5.1",
                 "levelConstraints": {"width": {"min": 0, "max": 1280},
                                      "height": {"min": 0, "max": 800},
                                      "framerate": {"min": 0, "max": 60}}}],
                "hdrFormats": []},
        },
        "contentProtection": {"contentDecryptionModules": [
            {"drmKeySystem": "clearkey"},
            {"drmKeySystem": "widevine", "maxSecurityLevel": "l3"}]},
        "devicePlatform": {
            "memory": {"allocatedMemory": 0, "freeAvailableMemory": 1e308},
            "network": {"capabilities": {
                "protocols": {"http": {"byteRangeRequests": True}}},
                "lastKnownStatus": {"networkTransportType": "unknown"}},
            "videoSink": {"capabilities": {"colorGamuts": ["standard"],
                                           "hdrFormats": []},
                          "lastKnownStatus": {"height": 720, "width": 1280}}},
    },
}


def _genres(show: dict, by_id: dict) -> list[str]:
    out = []
    for g in ((show.get("relationships") or {}).get("txGenres") or {}).get("data") or []:
        nm = str((by_id.get(g.get("id"), {}).get("attributes") or {}).get("name") or "")
        if nm:
            out.append(nm)
    return out


class Playback:
    def __init__(self, session: Session) -> None:
        self.session = session
        self.language = ""            # fallback preference (config)

    async def _entity(self, kind: str, cid: str) -> tuple[dict, dict, dict]:
        """(included, by_id, show element) for an entity route. The ref's
        kind says movie|show; a 404 tries the other door (the platform
        sometimes lists a movie as a SERIES and back)."""
        segs = ("movie", "show") if kind != "series" else ("show", "movie")
        for seg in segs:
            r = await self.session.api("GET", f"{CMS}/routes/{seg}/{cid}",
                                        params=ROUTE_PARAMS)
            if r.status_code != 200:
                continue
            d = r.json()
            inc = d.get("included") or []
            by_id = {e["id"]: e for e in inc}
            show = next((e for e in inc if e.get("type") == "show"
                         and (e.get("attributes") or {}).get("alternateId") == cid),
                        next((e for e in inc if e.get("type") == "show"), None))
            if show:
                return inc, by_id, show
        raise LookupError("HBO Max no encontró ese título")

    @staticmethod
    def _pick_edit(inc: list, by_id: dict, show: dict) -> tuple[str, dict]:
        """The edit to play: for a series the first real episode (lowest
        season+episode among videoType EPISODE), for a movie the longest
        edit (trailers and clips are the short ones hanging off the page)."""
        if (show.get("attributes") or {}).get("showType") == "SERIES":
            eps = [v for v in inc if v.get("type") == "video"
                   and (v.get("attributes") or {}).get("videoType") == "EPISODE"
                   and ((v.get("relationships") or {}).get("edit") or {}).get("data")]
            if eps:
                ep = min(eps, key=lambda v: ((v["attributes"].get("seasonNumber")
                                              or 999,
                                              v["attributes"].get("episodeNumber")
                                              or 999)))
                eid = ep["relationships"]["edit"]["data"]["id"]
                return eid, by_id.get(eid, {})
        edits = [e for e in inc if e.get("type") == "edit"]
        if not edits:
            raise LookupError("este título no tiene edición reproducible")
        main = max(edits, key=lambda e: (e.get("attributes") or {}).get("duration") or 0)
        return main["id"], main

    @staticmethod
    def _summary(show: dict, by_id: dict, edit: dict) -> dict:
        """The ficha's facts, from the entity the chain already visited
        (the core's announced_card road: title/year/genres/description/
        duration — without the title the card falls back to the bare ref)."""
        a = show.get("attributes") or {}
        out: dict = {}
        if a.get("name"):
            out["title"] = str(a["name"])
        if a.get("description") or a.get("longDescription"):
            out["description"] = str(a.get("description") or a.get("longDescription"))
        year = str(a.get("premiereDate") or a.get("firstAvailableDate") or "")[:4]
        if year:
            out["year"] = year
        gen = _genres(show, by_id)
        if gen:
            out["genres"] = gen
        try:                                # the card counts in seconds
            out["duration"] = int((edit.get("attributes") or {})["duration"] / 1000)
        except (KeyError, TypeError):
            pass
        return out

    @staticmethod
    def _announce(video: dict, language: str) -> dict:
        """playbackInfo's own track list → the core's announcement. HBO
        marks the profile's language itself (defaultAudioSelection): that
        is what gets the default flag, with the config language as the
        fallback and the first non-audio-description track as the last
        resort. Subtitles are listed but never marked: they don't switch
        themselves on."""
        out: dict = {}
        want_default = str((video.get("defaultAudioSelection") or {})
                           .get("language") or "")
        want = (want_default.lower() or (language or "").strip().lower())
        base = want.split("-")[0]
        auds = []
        for x in video.get("audioTracks") or []:
            lang = str(x.get("language") or "")
            if not lang:
                continue
            name = str(x.get("displayName") or lang)
            ad = str(x.get("type") or "") != "program" or "descrip" in name.lower() \
                or "audiodesc" in name.lower()
            auds.append({"name": name, "language": lang, "default": False, "_ad": ad})
        if auds and want:
            pool = [t for t in auds if not t["_ad"]
                    and (t["language"].lower() == want
                         or t["language"].lower().split("-")[0] == base)]
            if pool:
                exact = [t for t in pool if t["language"].lower() == want]
                (exact or pool)[0]["default"] = True
        if auds and not any(t["default"] for t in auds):
            next((t for t in auds if not t["_ad"]), auds[0])["default"] = True
        for t in auds:
            del t["_ad"]
        out["audio"] = auds
        subs, seen = [], set()
        for x in video.get("textTracks") or []:
            lang = str(x.get("language") or "")
            name = str(x.get("displayName") or lang)
            if not lang or (lang, name) in seen:
                continue
            seen.add((lang, name))
            subs.append({"name": name, "language": lang, "default": False})
        if subs:
            out["subs"] = subs
        return out

    async def resolve(self, ref: str) -> dict:
        """The core's play contract: a DASH manifest the browser can load
        (signed by URL, no headers) and the pre-authenticated license door."""
        if not self.session.state.get("logged_in"):
            raise LookupError("no estás conectado a HBO Max")
        try:
            _, kind, cid = ref.split(":", 2)
        except ValueError:
            raise LookupError(f"referencia HBO Max sin sentido: {ref!r}")
        inc, by_id, show = await self._entity(kind, cid)
        eid, edit = self._pick_edit(inc, by_id, show)
        body = copy.deepcopy(PBI_BODY)
        body["editId"] = eid
        body["applicationSessionId"] = str(uuid.uuid4())
        body["playbackSessionId"] = str(uuid.uuid4())
        body["deviceInfo"]["deviceId"] = self.session._device_id()
        r = await self.session.api("POST", f"{ANY}/any/playback/v1/playbackInfo",
                                    json=body)
        if r.status_code != 200:
            log.warning("va-hbo: playbackInfo %s: %s", r.status_code, r.text[:160])
            raise LookupError(f"HBO Max no dio el manifiesto ({r.status_code})")
        data = r.json()
        try:
            url = data["manifest"]["url"]
            lic = data["drm"]["schemes"]["widevine"]["licenseUrl"]
        except (KeyError, TypeError) as e:
            raise LookupError(f"playbackInfo no traía manifiesto/licencia: {e}")
        video = (data.get("videos") or [{}])[0]
        out = {"url": url, "license_url": lic,
               "keySystem": "com.widevine.alpha",
               "headers": {},                       # the CDN is signed by URL
               "file": {"container": "dash",
                        "duration": self._summary(show, by_id, edit)
                        .get("duration")}}
        out.update(self._announce(video, self.language))
        out.update(self._summary(show, by_id, edit))
        return out

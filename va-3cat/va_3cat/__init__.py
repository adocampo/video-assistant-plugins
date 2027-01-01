"""va-3cat — 3Cat (CCMA) for Video Assistant.

Catalonia's public broadcaster: five live channels with a now/next EPG and
the portal's programs on demand. No account, no DRM — the streams are clear
HLS/DASH, geo-split per viewer (CATALUNYA / ESPANYA / TOTS), so the geo
check runs where the VA server lives and the plugin is only a messenger.

The API surface (verified live 2027-01-01, see RESEARCH-3cat.md):

* geo            https://dinamics.ccma.cat/geo.json
* media          https://api-media.3cat.cat/pvideo/media.jsp
* catalog blocks https://api.3cat.cat/v2/tot?frontal=<bloc>
* episodes       https://api.3cat.cat/videos?programatv_id=<id>

Login is optional and rides the portal's own TV pairing (device flow over
CCMA's Firebase, see the login section). Verified live 2027-01-02.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import secrets
import string
import time
import unicodedata
import urllib.parse

import httpx
from fastapi import APIRouter, HTTPException

log = logging.getLogger("va_3cat")

__version__ = "0.1.0"

GEO_URL = "https://dinamics.ccma.cat/geo.json"
MEDIA_URL = "https://api-media.3cat.cat/pvideo/media.jsp"
API = "https://api.3cat.cat"
PROFILE = "pc_3cat"

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
BASE_HEADERS = {"User-Agent": UA, "Accept-Language": "ca,es;q=0.8"}

_api = None  # the core's PluginApi (scoped to this plugin)


def _cfg() -> dict:
    try:
        return (_api.config() if _api else {}) or {}
    except Exception:  # noqa: BLE001 — config must never take a lookup down
        return {}


def _continue_watching() -> bool:
    """The owner's switch for the core's «Continue watching» row: unset
    means ON; 'off' keeps this plugin's rows out while it stays alive
    for everything else (the va-pluto house pattern)."""
    v = ("on" if _cfg().get("continue_watching") in (None, "")
           else str(_cfg().get("continue_watching")).strip().lower())
    return v not in ("off", "0", "false", "no", "n")


def _sync_resume() -> bool:
    """The owner's checkbox (manifest config, default OFF): whether the
    account's «Estic veient» rides the hub and lends the continue row.
    One-way by nature — 3Cat into VA: the portal's own web never writes
    progress back either, the official apps keep that API private."""
    v = _cfg().get("sync_resume")
    if isinstance(v, str):
        return v.strip().lower() in ("on", "true", "1", "yes", "si", "sí")
    return bool(v)

# The live channels, in the portal's own order. The idents are the media
# API's; the names are what the channels wear on screen (Spanish/Catalan
# literals: data, not prose).
LIVE_CHANNELS = [
    ("tv3", "TV3"),
    ("c33", "El 33"),
    ("sx3", "SX3"),
    ("esport3", "Esport3"),
    ("324", "324"),
]

# The channel logos, verified by name on the portal's own statics host:
# the media API's own logo field is a moving target (SVGs renamed, some
# PNG variants missing), so the five known-good files win and the API's
# logo is only the fallback for a channel nobody mapped.
LOGO_HOST = "https://statics.3cat.cat/img/logos"
CHANNEL_LOGOS = {
    "tv3": f"{LOGO_HOST}/tv3_colorBgNegre.png",
    "c33": f"{LOGO_HOST}/33.png",
    "sx3": f"{LOGO_HOST}/super3.png",
    "esport3": f"{LOGO_HOST}/esport3.png",
    "324": f"{LOGO_HOST}/324.png",
}

# The portal's catalog blocks (its own shelves, see RESEARCH-3cat.md).
BLOC_FEATURED = "trescat-tresplay-carrouhome"
BLOC_ALL = "trescat-tresplay-novtotweb"
BLOC_SERIES = "trescat-tresplseri-prodesweb"
# The movies page is built from shelves; the shelves themselves come from
# this block through the tiracontinguts endpoint (note the portal's own
# typo in the name — it is the name).
BLOC_MOVIES = "trescat-tresplwapp-pelicules"

TTL_GEO = 3600.0        # where we stand: an hour is plenty
TTL_CHANNEL = 120.0     # one channel's now/next: 2 min
TTL_CATALOG = 6 * 3600.0   # the A–Z shelf: it changes with the seasons
TTL_EPISODES = 30 * 60.0   # a program's episode list
TTL_RESOLVE = 60.0      # resolved URLs: 1 min (they carry expiring tokens)

_client: httpx.AsyncClient | None = None
_cache: dict[str, tuple[float, object]] = {}


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(headers=BASE_HEADERS, timeout=15.0,
                                    follow_redirects=True)
    return _client


async def _close_http() -> None:
    global _client
    if _client is not None and not _client.is_closed:
        await _client.aclose()
    _client = None


async def _get_json(url: str, params: dict | None = None):
    r = await _http().get(url, params=params)
    r.raise_for_status()
    return r.json()


async def _cached(key: str, ttl: float, fn):
    """One flight of fn(), remembered for ttl seconds."""
    now = time.monotonic()
    hit = _cache.get(key)
    if hit and hit[0] > now:
        return hit[1]
    out = await fn()
    _cache[key] = (now + ttl, out)
    return out


def _norm(s: str) -> str:
    """Fold for matching: lowercase, no accents, no punctuation."""
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore")
    return re.sub(r"[^a-z0-9 ]", " ", s.decode().lower())


# ── geo ────────────────────────────────────────────────────────────────

async def my_geo() -> str:
    async def fetch():
        d = await _get_json(GEO_URL)
        return (d.get("geo") or "ESPANYA").strip().upper()
    return await _cached("geo", TTL_GEO, fetch)


def _pick_geo(media: list[dict], geo: str) -> dict | None:
    """The entry for our geo, falling back the way the portal does:
    ESPANYA settles for TOTS, anything settles for the first entry."""
    by = {str(m.get("geo", "")).strip().upper(): m for m in media}
    for g in (geo, "ESPANYA", "TOTS"):
        if g in by:
            return by[g]
    return media[0] if media else None


def _stream_url(entry: dict) -> str | None:
    """The playable URL of a media.jsp entry: a plain string (live HLS)
    or a labeled list (VOD). HLS wins over DASH: the VA relay rewrites
    m3u8 playlists and their segments ride the relay same-origin, while
    DASH segments would leave the relay for the CDN and die on CORS and
    geo away from home."""
    url = entry.get("url")
    if isinstance(url, str) and url:
        return url
    if isinstance(url, list):
        files = [f for f in url if isinstance(f, dict) and f.get("file")]
        for want in ("HLS", "DASH"):
            for f in files:
                if str(f.get("label", "")).upper() == want:
                    return f["file"]
        for f in files:
            if f.get("active"):
                return f["file"]
        return files[0]["file"] if files else None
    return None


async def media_for(idint: str) -> dict:
    """What the media API says about a channel ident or a video id."""
    async def fetch():
        return await _get_json(MEDIA_URL, {
            "media": "video", "versio": "vast", "idint": idint,
            "profile": PROFILE, "format": "hls"})
    return await fetch()


# ── images ─────────────────────────────────────────────────────────────

def _best_image(item: dict) -> str | None:
    """The largest of an item's `imatges` (they come labeled WxH)."""
    best, best_px = None, -1
    for im in item.get("imatges") or []:
        url = im.get("text") if isinstance(im, dict) else None
        if not url:
            continue
        m = re.match(r"(\d+)x(\d+)", str(im.get("mida") or ""))
        px = int(m.group(1)) * int(m.group(2)) if m else 0
        if px > best_px:
            best, best_px = url, px
    return best


def _age(item: dict) -> str | None:
    """The age code as a bare number for the core's `age` field."""
    codes = item.get("codis_etics") or []
    if isinstance(codes, dict):
        codes = [codes]
    for c in codes:
        m = re.search(r"(\d{2})", str((c or {}).get("id") or ""))
        if m:
            n = int(m.group(1))
            return str(n) if n else None
    return None


# ── live ───────────────────────────────────────────────────────────────

def _listing(info: dict | None) -> dict | None:
    """A media.jsp arafem/despresfem as the core's EPG block
    (va-tve's wire keys: titulo/inicio/fin/sinopsis)."""
    if not info or not info.get("titol"):
        return None
    out = {"titulo": info.get("titol_complet") or info.get("titol")}
    if info.get("data_emissio", {}).get("utc"):
        out["inicio"] = info["data_emissio"]["utc"]
    if info.get("data_caducitat", {}).get("utc"):
        out["fin"] = info["data_caducitat"]["utc"]
    if info.get("descripcio") and info["descripcio"] != "Sense Descripció":
        out["sinopsis"] = info["descripcio"]
    return out


async def channel_info(ident: str) -> dict:
    async def fetch():
        d = await media_for(ident)
        geo = await my_geo()
        media = d.get("media") or []
        if isinstance(media, dict):
            media = [media]
        entry = _pick_geo(media, geo)
        info = d.get("informacio") or {}
        now = _listing(info.get("arafem"))
        nxt = _listing(info.get("despresfem"))
        # the mapped file wins; the API's own logo (an SVG the browsers
        # render fine) is the fallback for an unmapped channel
        logo = CHANNEL_LOGOS.get(ident) or info.get("logo")
        return {
            "url": _stream_url(entry) if entry else None,
            "now": now, "next": nxt,
            "nom": info.get("nom") or ident,
            "logo": logo,
        }
    return await _cached(f"chan:{ident}", TTL_CHANNEL, fetch)


class Cat3LiveProvider:
    id = "cat3_live"
    title = "3Cat Directe"
    media = "tv"

    @property
    def continue_watching(self) -> bool:
        return _continue_watching()

    async def sections(self) -> list[dict]:
        return [{"id": "directe", "title": "Directe", "main": True}]

    async def section(self, sid: str, limit: int, offset: int = 0) -> list[dict]:
        chans = await self.channels()
        return chans[offset:offset + limit]

    async def channels(self) -> list[dict]:
        infos = await asyncio.gather(*(channel_info(i) for i, _ in LIVE_CHANNELS),
                                     return_exceptions=True)
        out = []
        for (ident, name), info in zip(LIVE_CHANNELS, infos):
            if isinstance(info, BaseException) or not info.get("url"):
                continue  # a channel the API is not serving: skip, don't hide the rest
            item = {
                "ref": f"live:{ident}",
                "title": name,
                "channel": name,
                "live": True,
                "epg": {"now": info["now"], "next": info["next"]},
            }
            if info.get("logo"):
                item["poster"] = info["logo"]
            out.append(item)
        return out

    async def search(self, query: str, limit: int) -> list[dict]:
        n = _norm(query)
        chans = await self.channels()
        hits = [c for c in chans if n and n in _norm(c["channel"])]
        return hits[:limit]

    async def browse(self, query: str | None, limit: int,
                     offset: int = 0) -> list[dict]:
        chans = await self.channels()
        if query:
            n = _norm(query)
            chans = [c for c in chans if n in _norm(c["channel"])]
        return chans[offset:offset + limit]

    async def resolve(self, ref: str) -> dict:
        if not ref.startswith("live:"):
            raise ValueError(f"va-3cat: unknown ref {ref!r}")
        ident = ref.split(":", 1)[1]
        info = await channel_info(ident)
        if not info.get("url"):
            raise RuntimeError(f"3Cat is not serving {ident} to this region")
        return {"url": info["url"]}


# ── catalog (programs on demand) ───────────────────────────────────────

def _program_item(x: dict) -> dict | None:
    """A program shelf item as a playable entry. The blocks mix types
    (loose videos, audio, highlights): only programs get a ficha."""
    if x.get("tipologia") != "PTVC_PROGRAMA":
        return None
    pid = x.get("id")
    title = x.get("titol") or x.get("nombonic")
    if not pid or not title:
        return None
    return {
        "ref": f"prog:{pid}",
        "title": title,
        "poster": _best_image(x),
        "slug": x.get("nombonic"),
    }


async def _shelf(frontal: str) -> list[dict]:
    """One catalog block, walked to its end (the pages are stable)."""
    async def fetch():
        out, page = [], 1
        while page <= 10:
            d = await _get_json(f"{API}/v2/tot", {
                "_format": "json", "frontal": frontal, "perfil": "pc",
                "per_page": 50, "page": page})
            items = ((d.get("resposta") or {}).get("items") or {}).get("item") or []
            out.extend(items)
            pages = ((d.get("resposta") or {}).get("paginacio") or {}).get("total_pagines") or 1
            if page >= pages:
                break
            page += 1
        return out
    return await _cached(f"shelf:{frontal}", TTL_CATALOG, fetch)


async def catalog() -> list[dict]:
    """The series shelf as playable items, featured first when it answers."""
    async def fetch():
        try:
            featured = await _shelf(BLOC_FEATURED)
        except Exception:  # noqa: BLE001 — the showcase works without the carousel
            featured = []
        try:
            series = await _shelf(BLOC_SERIES)
        except Exception:  # noqa: BLE001 — the new-arrivals block is the floor
            series = await _shelf(BLOC_ALL)
        items = [_program_item(x) for x in featured + series]
        seen, out = set(), []
        for it in items:
            if it and it["ref"] not in seen:
                seen.add(it["ref"])
                out.append(it)
        return out
    return await _cached("catalog", TTL_CATALOG, fetch)


async def episodes(programatv_id: str) -> list[dict]:
    async def fetch():
        d = await _get_json(f"{API}/videos", {
            "_format": "json", "perfil": "pc", "ordre": "capitol",
            "origen": "llistat", "tipus_contingut": "PPD",
            "programatv_id": programatv_id, "per_page": 200})
        out = []
        for x in ((d.get("resposta") or {}).get("items") or {}).get("item") or []:
            if not x.get("id"):
                continue
            item = {"ref": f"vod:{x['id']}", "title": x.get("titol") or x.get("permatitle") or ""}
            m = re.match(r"T(\d+)xC(\d+)", item["title"] or "")
            if m:
                item["season"], item["episode"] = int(m.group(1)), int(m.group(2))
            img = _best_image(x)
            if img:
                item["poster"] = img
            out.append(item)
        return out
    return await _cached(f"eps:{programatv_id}", TTL_EPISODES, fetch)


class Cat3VodProvider:
    id = "cat3_vod"
    title = "3Cat Play"
    media = "show"

    @property
    def continue_watching(self) -> bool:
        return _continue_watching()

    async def sections(self) -> list[dict]:
        secs = []
        if _session() and _sync_resume():
            # the account's own resume list: this is the apartado the core's
            # «Continue watching» row lends its rows to
            secs.append({"id": "estic-veient", "title": "Estic veient",
                         "main": True, "discover": True})
        secs.append({"id": "destacats", "title": "Destacats", "main": not secs})
        # Novetats wears `discover` too: the portal has no public search, and
        # this shelf is where 3Cat itself announces what just landed.
        secs.append({"id": "novetats", "title": "Novetats", "discover": True})
        return secs

    async def section(self, sid: str, limit: int, offset: int = 0) -> list[dict]:
        if sid == "estic-veient":
            return (await resume_items())[offset:offset + limit]
        bloc = BLOC_ALL if sid == "novetats" else BLOC_FEATURED
        items = [it for it in (_program_item(x) for x in await _shelf(bloc)) if it]
        return items[offset:offset + limit]

    async def search(self, query: str, limit: int) -> list[dict]:
        n = _norm(query)
        if not n:
            return []
        items = await catalog()
        hits = [it for it in items if n in _norm(it["title"])][:limit]
        return hits

    async def browse(self, query: str | None, limit: int,
                     offset: int = 0) -> list[dict]:
        items = await catalog()
        if query:
            n = _norm(query)
            items = [it for it in items if n in _norm(it["title"])]
        return items[offset:offset + limit]

    async def detail(self, ref: str, page: int = 0) -> dict:
        if not ref.startswith("prog:"):
            raise ValueError(f"va-3cat: unknown ref {ref!r}")
        pid = ref.split(":", 1)[1]
        prog = None
        for bloc in (BLOC_SERIES, BLOC_ALL, BLOC_FEATURED):
            try:
                prog = next((x for x in await _shelf(bloc)
                             if str(x.get("id")) == pid), None)
            except Exception:  # noqa: BLE001 — one shelf answering is enough
                prog = None
            if prog:
                break
        out: dict = {"ref": ref}
        if prog:
            out["title"] = prog.get("titol") or ""
            if prog.get("entradeta"):
                out["synopsis"] = prog["entradeta"]
            poster = _best_image(prog)
            if poster:
                out["poster"] = poster
            age = _age(prog)
            if age:
                out["age"] = age
        eps = await episodes(pid)
        out["episodes"] = eps
        if eps:
            out["title"] = out.get("title") or eps[0]["title"]
        return out

    async def resolve(self, ref: str) -> dict:
        kind, _, ident = ref.partition(":")
        if kind == "prog":
            # A program asked to play directly: start it at its first
            # episode, the way a viewer would want a series to begin.
            eps = await episodes(ident)
            if not eps:
                raise LookupError(f"program {ident} has no episodes")
            ident = eps[0]["ref"].split(":", 1)[1]
        elif kind != "vod":
            raise ValueError(f"va-3cat: unknown ref {ref!r}")
        return await resolve_video(ident)


async def resolve_video(vid: str) -> dict:
    """The playable URL of a video id, for our geo, remembered a minute."""
    async def fetch():
        d = await media_for(vid)
        geo = await my_geo()
        media = d.get("media") or []
        if isinstance(media, dict):
            media = [media]
        entry = _pick_geo(media, geo)
        url = _stream_url(entry) if entry else None
        if not url:
            raise RuntimeError("3Cat is not serving this video to this region")
        return {"url": url}
    return await _cached(f"res:{vid}", TTL_RESOLVE, fetch)


# ── movies ─────────────────────────────────────────────────────────────

async def movie_items() -> list[dict]:
    """The portal's movie shelves (tiracontinguts), walked and deduped in
    shelf order. One shelf failing hides no rest."""
    async def fetch():
        d = await _get_json(f"{API}/tiracontinguts", {
            "_format": "json", "origen": "frontal", "frontal": BLOC_MOVIES,
            "items_pagina": 20, "pagina": 1, "sdom": "img", "version": "2.0"})
        shelves = ((d.get("resposta") or {}).get("items") or {}).get("item") or []
        urls = [s["url_dades"] for s in shelves if s.get("url_dades")]
        # the shelves are fetched at once: walked one by one the cold browse
        # would crawl past the core's timeout and the provider would look dead
        answers = await asyncio.gather(*(_get_json(u) for u in urls),
                                       return_exceptions=True)
        out, seen = [], set()
        for shelf, d in zip(shelves, answers):
            if isinstance(d, BaseException):
                log.warning("va-3cat: shelf %s failed", shelf.get("nom"))
                continue
            for x in ((d.get("resposta") or {}).get("items") or {}).get("item") or []:
                mid = str(x.get("id") or "")
                if not mid or mid in seen or not x.get("titol"):
                    continue
                seen.add(mid)
                out.append(x)
        return out
    return await _cached("movie:items", TTL_CATALOG, fetch)


def _movie_item(x: dict) -> dict:
    item = {"ref": f"vod:{x['id']}", "title": x["titol"]}
    poster = _best_image(x)
    if poster:
        item["poster"] = poster
    return item


class Cat3MoviesProvider:
    id = "cat3_cine"
    title = "3Cat Cinema"
    media = "movie"

    @property
    def continue_watching(self) -> bool:
        return _continue_watching()

    async def sections(self) -> list[dict]:
        # the shelf order starts with what the portal itself bills as new,
        # so the head of the catalog is the premiere row Discover lends.
        return [{"id": "estrenes", "title": "Estrenes", "main": True,
                 "discover": True}]

    async def section(self, sid: str, limit: int, offset: int = 0) -> list[dict]:
        items = [_movie_item(x) for x in await movie_items()]
        return items[offset:offset + limit]

    async def search(self, query: str, limit: int) -> list[dict]:
        n = _norm(query)
        if not n:
            return []
        return [_movie_item(x) for x in await movie_items()
                if n in _norm(x["titol"])][:limit]

    async def browse(self, query: str | None, limit: int,
                     offset: int = 0) -> list[dict]:
        items = [_movie_item(x) for x in await movie_items()]
        if query:
            n = _norm(query)
            items = [it for it in items if n in _norm(it["title"])]
        return items[offset:offset + limit]

    async def detail(self, ref: str, page: int = 0) -> dict:
        if not ref.startswith("vod:"):
            raise ValueError(f"va-3cat: unknown ref {ref!r}")
        mid = ref.split(":", 1)[1]
        out: dict = {"ref": ref}
        movie = next((x for x in await movie_items() if str(x.get("id")) == mid), None)
        if movie:
            out["title"] = movie.get("titol") or ""
            if movie.get("entradeta"):
                out["synopsis"] = movie["entradeta"]
            poster = _best_image(movie)
            if poster:
                out["poster"] = poster
            age = _age(movie)
            if age:
                out["age"] = age
        return out

    async def resolve(self, ref: str) -> dict:
        if not ref.startswith("vod:"):
            raise ValueError(f"va-3cat: unknown ref {ref!r}")
        return await resolve_video(ref.split(":", 1)[1])


# ── «Estic veient»: 3Cat's own continue watching ─────────────────────

# The portal keeps the account's resume list server-side (the official apps
# write it; the web only reads — resume.js has no POST). The list answers
# bare video ids and positions; the token rides the usuari_id query param,
# the portal's own quirk (verified live 2027-01-02 with the owner's session).

RESUME_TTL = 300.0


def _dur_s(d: str | None) -> int:
    """'HH:MM:SS:FF' (or shorter) to whole seconds; 0 when unparseable."""
    try:
        parts = [int(p) for p in (d or "").split(":")]
    except ValueError:
        return 0
    parts = parts[:3]
    while len(parts) < 3:
        parts.insert(0, 0)
    return parts[0] * 3600 + parts[1] * 60 + parts[2]


async def resume_items() -> list[dict]:
    """The account's «Estic veient» as resumable items, newest first.
    Titles and art come from the videos API in bulk (the list itself only
    carries ids and positions); anything finished there is out."""
    sess = _session()
    if not sess:
        return []

    async def fetch():
        d = await _get_json(f"{API}/usuaris/llistes/obtenircontinguts", {
            "_format": "json", "tipus_llista": "continuareproduint",
            "vista": "HISTORIC", "usuari_id": sess["access"],
            "uuid": "", "items_pagina": 50, "pagina": 1})
        raw = ((d.get("resposta") or {}).get("items") or {}).get("item") or []
        vids = [x for x in raw
                if x.get("tipologia") == "DTY_VIDEO_MM" and x.get("contingut_id")]
        ids = [str(x["contingut_id"]) for x in vids]
        meta: dict[str, dict] = {}
        for i in range(0, len(ids), 20):   # the videos API takes id lists
            try:
                dd = await _get_json(f"{API}/videos", {
                    "_format": "json", "perfil": "pc",
                    "id": ",".join(ids[i:i + 20])})
                for v in ((dd.get("resposta") or {}).get("items") or {}).get("item") or []:
                    meta[str(v.get("id"))] = v
            except Exception:  # noqa: BLE001 — an unresolved id still rides bare
                pass
        out = []
        for x in vids:
            vid = str(x["contingut_id"])
            v = meta.get(vid) or {}
            dur = _dur_s(v.get("durada"))
            tc = int(x.get("tc") or 0)
            if dur and tc >= dur - 30:
                continue        # finished there: nothing to resume
            item = {"ref": f"vod:{vid}", "title": v.get("titol") or vid,
                    "resume_seconds": tc}
            if dur:
                item["duration"] = dur
            poster = _best_image(v)
            if poster:
                item["poster"] = poster
            out.append(item)
        return out
    return await _cached("resume", RESUME_TTL, fetch)


# ── login: the portal's own TV pairing (device flow) ──────────────────

# The Smart TV apps pair with an account without typing a password on the
# remote: the device writes a code on CCMA's Firebase, the user types it
# at https://www.3cat.cat/login-tv/ with their credentials, and the page
# —after logging into Azure B2C— hangs the session on the same node for
# the device to pick up. Verified live 2027-01-02 reading the portal's
# own tv/login/app.min.js: the pairing nodes answer plain REST (PUT/GET/
# PATCH), no Firebase SDK needed.

PAIR_HOST = "https://apps-de-la-ccma.firebaseio.com/pairing"
LOGIN_HINT = "https://www.3cat.cat/login-tv/"
PAIR_TTL = 10 * 60.0     # a code lives ten minutes, like the TV apps'
POLL_EVERY = 4.0         # seconds between Firebase polls

_login_flow: dict | None = None   # pairing in flight (memory only)
_pair_debug: dict = {}            # what the last Firebase poll actually saw

router = APIRouter(prefix="/api/x-3cat", tags=["va-3cat"])


def _session() -> dict | None:
    s = _cfg().get("cat3_session")
    return s if isinstance(s, dict) and s.get("access") else None


def _b64(v: str) -> str:
    try:
        return base64.b64decode(v).decode("utf-8")
    except Exception:  # noqa: BLE001 — a broken field is an empty one
        return ""


def _parse_cookie(raw: str) -> dict | None:
    """The session the login page leaves on the pairing node: URL-encoded
    JSON whose fields the page base64'd (c=name, i=ccma id, a=access
    token, r=refresh token, n/e/u=display name and email)."""
    try:
        d = json.loads(urllib.parse.unquote(raw))
    except Exception:  # noqa: BLE001
        return None
    if not d.get("a"):
        return None
    return {"name": _b64(d.get("n") or "") or _b64(d.get("c") or ""),
            "email": _b64(d.get("e") or ""),
            "ccma_id": _b64(d.get("i") or ""),
            "access": d["a"], "refresh": d.get("r") or "",
            "ts": time.time()}


def _pair_public() -> dict:
    f = _login_flow or {}
    return {"state": "pending", "logged": bool(_session()),
            "url": f"{LOGIN_HINT}?a={f.get('code', '')}",
            "code": f.get("code", ""),
            "expires_in": max(0, int(f.get("until", 0) - time.time())),
            "debug": dict(_pair_debug)}


async def _pair_start(fresh: bool = False) -> dict:
    """Write a fresh pairing node and offer its code, the way the TV apps
    do. A live flow is reused unless fresh (an explicit «Iniciar sesión»)."""
    global _login_flow
    if fresh:
        _login_flow = None
    if _login_flow and time.time() < _login_flow["until"]:
        return _pair_public()
    code = "".join(secrets.choice(string.ascii_uppercase + string.digits)
                   for _ in range(8))
    try:
        r = await _http().put(f"{PAIR_HOST}/{code}.json",
                              json={"data": int(time.time() * 1000)})
        r.raise_for_status()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"3Cat no respondió al emparejamiento: {e}")
    _login_flow = {"code": code, "until": time.time() + PAIR_TTL, "next": 0.0}
    log.info("va-3cat: pairing code %s offered", code)
    return _pair_public()


async def _pair_poll(force: bool = False) -> dict:
    """Has anyone typed the code yet? When the page leaves a session on the
    node it is ours: store it and mark the node success — the page watches
    for that to tell the user «connectat» — and close the flow."""
    global _login_flow
    if not _login_flow:
        return {"state": "none", "logged": bool(_session())}
    now = time.time()
    if now > _login_flow["until"]:
        _login_flow = None
        return {"state": "expired", "logged": bool(_session()),
                "error": "el código caducó sin que nadie lo teclease",
                "debug": dict(_pair_debug)}
    if not force and now < _login_flow["next"]:
        return _pair_public()
    _login_flow["next"] = now + POLL_EVERY
    try:
        d = (await _http().get(
            f"{PAIR_HOST}/{_login_flow['code']}.json")).json()
    except Exception as e:  # noqa: BLE001 — a lost poll is just a pending poll
        _pair_debug.update({"code": _login_flow["code"], "error": str(e)[:120],
                            "ts": time.time()})
        return _pair_public()
    _pair_debug.update({"code": _login_flow["code"],
                        "node": type(d).__name__,
                        "cookie": bool(isinstance(d, dict) and d.get("cookie")),
                        "keys": sorted(d)[:6] if isinstance(d, dict) else None,
                        "ts": time.time()})
    if not isinstance(d, dict):     # the node vanished: dead code
        _login_flow = None
        return {"state": "expired", "logged": bool(_session()),
                "debug": dict(_pair_debug)}
    if not d.get("cookie"):
        return _pair_public()
    sess = _parse_cookie(d["cookie"])
    _pair_debug["parse"] = "ok" if sess else "fail"
    try:
        await _http().patch(f"{PAIR_HOST}/{_login_flow['code']}.json",
                            json={"success": True})
    except Exception:  # noqa: BLE001 — the login is won even if the node misses it
        pass
    _login_flow = None
    if not sess:
        return {"state": "error", "logged": False,
                "error": "3Cat devolvió una sesión ilegible"}
    if _api:
        _api.set_config({"cat3_session": sess})
    log.info("va-3cat: logged in as %s", sess.get("name") or sess.get("email"))
    return {"state": "authorized", "logged": True,
            "user": sess.get("name") or sess.get("email")}


@router.post("/login/start")
async def login_start():
    """Start (or reuse) the pairing: {url, code} is what the core shows."""
    return await _pair_start()


@router.get("/login/status")
async def login_status():
    """Poll the pairing while the code is on screen."""
    return await _pair_poll()


@router.post("/login/finish")
async def login_finish():
    """Poll right now, without respecting the interval."""
    return await _pair_poll(force=True)


@router.post("/login")
async def login_generic():
    """The core's generic <router>/login convention: a fresh code, and a
    425 carrying the message so even the plain UI shows what to type."""
    pub = await _pair_start(fresh=True)
    raise HTTPException(425, f"Teclea el código {pub['code']} en "
                             f"{LOGIN_HINT} para completar el inicio de sesión")


@router.get("/status")
async def status():
    """The generic convention: this poll drives the flow to completion for
    screens that only ever call /login once and then /status."""
    if _login_flow:
        return await _pair_poll()
    sess = _session()
    return {"logged": bool(sess), "debug": dict(_pair_debug),
            "user": (sess or {}).get("name") or (sess or {}).get("email") or ""}


@router.post("/logout")
async def logout():
    global _login_flow
    _login_flow = None
    if _api:
        _api.set_config({"cat3_session": {}})
    return {"logged": False}


# ── registration ───────────────────────────────────────────────────────

def register(api) -> None:
    global _api
    _api = api
    api.add_provider(Cat3LiveProvider())
    api.add_provider(Cat3VodProvider())
    api.add_provider(Cat3MoviesProvider())
    api.add_router(router)
    api.on_startup(_arranque)
    api.on_shutdown(_close_http)


async def _arranque() -> None:
    try:
        geo = await my_geo()
        log.info("va-3cat up and running: geo %s", geo)
    except Exception as e:  # noqa: BLE001 — without network the plugin is still registrable
        log.warning("va-3cat: could not read the geo: %s", e)
    # Warm the shelves the UI filters ask for, so the first browse never
    # pays for the walk. A failure here only delays, it does not degrade.
    for name, fn in (("movies", movie_items), ("series", catalog)):
        try:
            n = len(await fn())
            log.info("va-3cat: %s shelf warmed: %d items", name, n)
        except Exception as e:  # noqa: BLE001
            log.warning("va-3cat: warming %s failed: %s", name, e)
    if _session() and _sync_resume():
        try:
            log.info("va-3cat: resume warmed: %d items", len(await resume_items()))
        except Exception as e:  # noqa: BLE001
            log.warning("va-3cat: warming resume failed: %s", e)

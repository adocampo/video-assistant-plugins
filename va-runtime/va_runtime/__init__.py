"""va-runtime: Runtime TV (Sony's free, ad-supported FAST service) as a Video
Assistant provider.

Exposes three providers:

  * ``runtime_live``   — the live channels of the market (21 in ES) with
    now/next EPG in va-tve's wire format.
  * ``runtime_movies`` — VOD movies: the portal's own shelves as a real
    paginated showcase + search + full ficha.
  * ``runtime_series`` — VOD series: same showcase + search + ficha with
    season markers and per-season paging.

The VOD showcase (``browse`` without a query) walks the home shelves the
portal itself renders (the ``items`` of ``getconfiguration``'s home section,
each a ``getreferencedobjects`` collection), asks each for ``order=position``,
filters by type and serves the exact ``[offset, offset+limit)`` the core's
contract asks for (see RESEARCH-runtimetv-api.md §2 for the live evidence).

Plus its own router (``/api/x-runtime``) with channel listing, EPG and status.

How the Runtime API works (researched live, December 2026 — see
RESEARCH-runtimetv-api.md next to this package): runtime.tv is a Drupal site
over the **Ottera** platform. Everything is anonymous GETs against
``https://api-ott.runtime.tv/{action}`` with two headers the portal itself
sends since API v13 (``ottera-cs-auth`` — a public per-site token read from
runtime.tv's HTML — and ``ottera-referrer``):

  * Data: ``getconfiguration`` (the home shelves), ``getreferencedobjects``
    (shelves, categories, a show's episodes), ``getvideosegments`` (the live
    EPG schedule), ``search`` (``key=`` is the query parameter).
  * Streams: ``embeddedVideoPlayer?id={video_id}`` answers *JavaScript* with
    the Kaltura PlayKit config; the master HLS rides inside it as
    ``playerSources.hls = [{ url: '…' }]`` — live channels come from the SSAI
    ad-server (``stream.ads.ottera.tv``), VOD from a signed API-Gateway
    wrapper around Kaltura. Both masters expire (~25 min) and are bound to
    the IP that asked, so every play resolves fresh from the VA server.

**Ads.** Runtime is AVOD: breaks are stitched server-side into the HLS
itself (live rides out of the ad-server; VOD fichas even announce their
``ad_breaks[]`` in seconds and the stream opens with Ottera's bumper). The
plugin passes the master through untouched — the free model is the deal.

No login is needed for anything here (live, VOD, EPG, search, streams). The
optional Runtime account only adds favorites/watchlist — not shipped in
0.1.0, see the README.

The module is deliberately self-contained: the same file can be copied as a
drop-in to ``<VASS_DATA_DIR>/plugins/va_runtime.py`` (with its
``va_runtime.manifest.json`` next to it) and hot-loads without restarting.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import unicodedata
from datetime import datetime
from urllib.parse import quote, unquote
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, HTTPException

__version__ = "0.1.1"

log = logging.getLogger("va.runtime")

_api = None  # the core's PluginApi (scoped to this plugin)


def _cfg() -> dict:
    try:
        return (_api.config() if _api else {}) or {}
    except Exception:  # noqa: BLE001 — config must never take a lookup down
        return {}

# ---- Runtime (Ottera) endpoints (verified live, December 2026) ------------------

API = "https://api-ott.runtime.tv"

# The public per-site token the portal embeds in every page
# (codesBasePublic.options.cs_auth_token). If runtime.tv ever rotates it,
# re-read it from the HTML — RESEARCH §0.
CS_AUTH = "yhCZviqLb7pvesmf22YPBkGWzXp"
REFERRER = "runtime.tv"

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
BASE_HEADERS = {"User-Agent": UA, "Accept-Language": "es-ES,es;q=0.9"}

# the two live-channel collections of the ES portal (their union is the grid:
# 6315 carries «Runtime», 6423 carries «Rebelde» — RESEARCH §2)
LIVE_COLLECTIONS = ("6423", "6315")

TTL_CONFIG = 6 * 3600.0      # the shelf list barely moves
TTL_LIVE = 600.0             # channel grid + EPG now/next: 10 min
TTL_SEARCH = 300.0           # search results: 5 min
TTL_DETAIL = 3600.0          # a VOD ficha: 1 h
TTL_EPS = 6 * 3600.0         # a season's episode list: it doesn't change
TTL_CATALOG = 45 * 60.0      # the VOD showcase: rebuilt before the portal
                             # reshuffles its shelves; the cache is what
                             # pins the offset windows (RESEARCH §2)

_MADRID = ZoneInfo("Europe/Madrid")


def _language() -> str:
    cfg = _api.config() if _api else {}
    return (cfg.get("language") or "es").strip() or "es"


def _norm(s: str) -> str:
    """Lowercase, stripped and accent-free: search must answer «pocoyo» for
    «Pocoyó» the same way a viewer types it."""
    s = unicodedata.normalize("NFD", (s or "").lower().strip())
    return "".join(c for c in s if not unicodedata.combining(c))


def _clean(s) -> str | None:
    """Ottera ships some titles decomposed (NFD: «o» + combining accent).
    NFC keeps them whole for the UI and for the core's TMDB title+year
    enrichment, which compares strings."""
    if not s or not isinstance(s, str):
        return None
    return unicodedata.normalize("NFC", s).strip() or None


# ---- HTTP -----------------------------------------------------------------------

_client: httpx.AsyncClient | None = None
_client_loop = None


def _http() -> httpx.AsyncClient:
    """Shared client, bound to the loop that created it: if the loop changes
    (tests, rescan in another context) it is rebuilt before blowing up."""
    global _client, _client_loop
    loop = asyncio.get_running_loop()
    if _client is None or _client.is_closed or _client_loop is not loop:
        _client = httpx.AsyncClient(headers=BASE_HEADERS,
                                    timeout=httpx.Timeout(20.0),
                                    follow_redirects=False)
        _client_loop = loop
    return _client


async def _close_http() -> None:
    global _client, _client_loop
    if _client is not None and not _client.is_closed:
        await _client.aclose()
    _client, _client_loop = None, None


async def _get(action: str, params: dict) -> dict:
    """One anonymous GET to the Ottera API; answers JSON, errors as exceptions."""
    p = dict(params)
    p.update({"version": "13", "platform": "web", "language": _language(),
              "timestamp": str(int(time.time()))})
    r = await _http().get(f"{API}/{action}", params=p,
                          headers={"ottera-cs-auth": CS_AUTH,
                                   "ottera-referrer": REFERRER})
    r.raise_for_status()
    d = r.json()
    if isinstance(d, dict) and d.get("error"):
        e = d["error"]
        raise RuntimeError(f"runtime {action}: {e.get('message') or e}")
    if isinstance(d, dict) and d.get("code") == 401:
        raise RuntimeError(f"runtime {action}: {d.get('message')}")
    return d


async def _get_js(action: str, params: dict) -> str:
    """Same, for the actions that answer JavaScript (embeddedVideoPlayer)."""
    p = dict(params)
    p.update({"version": "13", "platform": "web", "language": _language(),
              "timestamp": str(int(time.time()))})
    r = await _http().get(f"{API}/{action}", params=p,
                          headers={"ottera-cs-auth": CS_AUTH,
                                   "ottera-referrer": REFERRER})
    r.raise_for_status()
    return r.text


# ---- TTL cache --------------------------------------------------------------------

_cache: dict[str, tuple[float, object]] = {}


async def _cached(key: str, ttl: float, fn):
    now = time.monotonic()
    hit = _cache.get(key)
    if hit and hit[0] > now:
        return hit[1]
    value = await fn()
    _cache[key] = (now + ttl, value)
    return value


# ---- playback resolution -------------------------------------------------------------

_HLS_URL_RE = re.compile(r"playerSources\.hls\s*=\s*\[\{\s*url:\s*'([^']+)'")


async def _master(video_id: str, page: str = "") -> str:
    """The master HLS of any video object (live channel, movie or episode):
    embeddedVideoPlayer answers PlayKit JS and the master rides inside it.
    The URL is signed for the asking IP and expires in ~25 min — resolve
    fresh on every play, never cache it."""
    js = await _get_js("embeddedVideoPlayer", {
        "id": video_id, "object_type": "video", "device_type": "desktop",
        "content_page_url": page or "https://www.runtime.tv/",
        "image_width": "1280"})
    m = _HLS_URL_RE.search(js)
    if not m:
        raise RuntimeError(f"embeddedVideoPlayer({video_id}): no HLS source in the player")
    return m.group(1)


def _master_headers() -> dict:
    return {"User-Agent": UA, "Referer": "https://www.runtime.tv/"}


# ---- live: channels + EPG --------------------------------------------------------------

def _rt_str(ts: float | int | None) -> str | None:
    """epoch seconds in the wire format the VA TV view reads for now/next
    (same shape va-tve ships: «20-12-2026 21:57:00», Madrid time)."""
    if not ts:
        return None
    return datetime.fromtimestamp(float(ts), _MADRID).strftime("%d-%m-%Y %H:%M:%S")


def _listing(seg: dict | None) -> dict | None:
    """One EPG segment as the block the core's TV view expects (va-tve's wire
    keys: titulo/inicio/fin/sinopsis)."""
    if not seg:
        return None
    out = {"titulo": _clean(seg.get("name")) or "",
           "inicio": _rt_str(seg.get("segment_start_time")),
           "fin": _rt_str(seg.get("segment_end_time"))}
    if _clean(seg.get("short_description")):
        out["sinopsis"] = _clean(seg["short_description"])
    return out


def _now_next(segments: list[dict], now: float | None = None) -> tuple[dict | None, dict | None]:
    """(now, next) of a schedule: the segment covering `now` and its follower."""
    now = now if now is not None else time.time()
    for i, s in enumerate(segments):
        try:
            start, end = float(s["segment_start_time"]), float(s["segment_end_time"])
        except (KeyError, TypeError, ValueError):
            continue
        if start <= now < end:
            nxt = segments[i + 1] if i + 1 < len(segments) else None
            return s, nxt
    return None, None


async def channel_epg(linear_channel_id: str) -> dict:
    """now/next of one channel (cached 10 min)."""
    async def fetch():
        d = await _get("getvideosegments",
                       {"parent_type": "linear_channel",
                        "linear_channel_id": linear_channel_id, "max": 36})
        now_seg, next_seg = _now_next(d.get("objects") or [])
        return {"now": _listing(now_seg), "next": _listing(next_seg)}

    return await _cached(f"epg:{linear_channel_id}", TTL_LIVE, fetch)


def _live_item(o: dict) -> dict | None:
    vid, name = o.get("id"), _clean(o.get("name"))
    if not vid or not name or o.get("video_type") != "linear":
        return None
    return {"ref": f"live:{vid}",
            "title": name,
            "poster": o.get("thumbnail_url") or o.get("screencap_widescreen"),
            "logo": o.get("logo"),
            "channel": name,
            "linear_channel_id": o.get("linear_channel_id"),
            "description": _clean(o.get("short_description")),
            "live": True,
            "epg": {"now": None, "next": None}}


async def live_channels() -> list[dict]:
    """The live grid (union of the portal's two channel collections) with the
    now/next EPG filled in. Cached 10 min; the per-channel EPG fetches run in
    parallel and a dead schedule never kills the grid."""
    async def fetch():
        pages = await asyncio.gather(*(_get("getreferencedobjects", {
            "parent_id": cid, "parent_type": "collection", "max": 100})
            for cid in LIVE_COLLECTIONS), return_exceptions=True)
        out, seen = [], set()
        for p in pages:
            if isinstance(p, BaseException):
                continue
            for o in p.get("objects") or []:
                item = _live_item(o)
                if item and item["ref"] not in seen:
                    seen.add(item["ref"])
                    out.append(item)
        if not out:
            raise RuntimeError("runtime returned no TV channels")

        async def fill(item: dict) -> None:
            lid = item.get("linear_channel_id")
            if not lid:
                return
            try:
                item["epg"] = await channel_epg(lid)
            except Exception as e:  # noqa: BLE001 — a dead schedule is not a dead channel
                log.warning("va-runtime: EPG for %s failed: %s", item["channel"], e)

        await asyncio.gather(*(fill(c) for c in out))
        for c in out:                       # the TV view likes the now-title inline
            now = c["epg"].get("now") or {}
            if now.get("titulo") and _norm(now["titulo"]) != _norm(c["channel"]):
                c["title"] = f"{c['channel']} · {now['titulo']}"
        return out

    return await _cached("live_channels", TTL_LIVE, fetch)


# ---- VOD: parsing ------------------------------------------------------------------------

def _year(o: dict) -> str | None:
    y = str(o.get("year") or "")
    return y if re.fullmatch(r"\d{4}", y) else None


def _age(o: dict) -> str | None:
    """The cleanest age line the ficha can offer: the recommended age when the
    multi-system ratings carry one, else the raw TV rating string."""
    ratings = o.get("content_ratings") or {}
    best = None
    for r in ratings.values():
        low = r.get("rec_age_low")
        if low and (best is None or low > best):
            best = low
    if best:
        return f"+{best}"
    return o.get("tv_rating") or o.get("mpaa_rating") or None


def _names(items) -> list | None:
    out = [_clean(i.get("name")) for i in (items or [])
           if isinstance(i, dict) and _clean(i.get("name"))]
    return out or None


def _genres(o: dict) -> list | None:
    return _names(((o.get("meta") or {}).get("categories")))


def _vod_item(o: dict) -> dict | None:
    """One shelf/search object → a VA item (movie or show ref). The title
    rides inside the ref: Runtime has no get-by-id, so a cold detail() re-finds
    the object through search?key=title (RESEARCH §8)."""
    oid, name = o.get("id"), o.get("name")
    if not oid or not name:
        return None
    meta = o.get("meta") or {}
    is_show = o.get("type") == "show"
    groups = o.get("groups") or []
    name = _clean(name)
    if not name:
        return None
    item = {"ref": f"{'show' if is_show else 'movie'}:{oid}:{quote(name)}",
            "title": name,
            "year": _year(o),
            "poster": o.get("thumbnail_url"),
            "backdrop": o.get("widescreen_thumbnail_url") or o.get("screencap_widescreen"),
            "synopsis": _clean(o.get("short_description")) or _clean(o.get("long_description")),
            "genres": _genres(o),
            "cast": _names(meta.get("actors")),
            "age": _age(o)}
    if is_show:
        item["seasons"] = len(groups) or 1
    else:
        item["duration_ms"] = int(float(o["duration"]) * 1000) if o.get("duration") else None
    return item


def _episode_item(o: dict) -> dict | None:
    oid = o.get("id")
    if not oid:
        return None
    si = o.get("show_info") or {}
    sn, en = si.get("season_num"), si.get("episode_num")
    name = _clean(o.get("name")) or "(episodio)"
    title = f"T{sn} · E{en} — {name}" if sn and en else name
    return {"ref": f"ep:{si.get('show_id', '')}:{sn or ''}:{en or ''}:{oid}",
            "title": title,
            "poster": o.get("thumbnail_url") or o.get("thumb_show_widescreen"),
            "synopsis": _clean(o.get("short_description")) or _clean(o.get("long_description")),
            "duration_ms": int(float(o["duration"]) * 1000) if o.get("duration") else None,
            "season": sn, "episode": en,
            "program": _clean(si.get("show_name") or o.get("parent_name"))}


# ---- VOD: the showcase (browse without a query) -------------------------------------

async def _shelves() -> list[dict]:
    """The home shelves the portal itself renders: each item of the home
    section is a getreferencedobjects call over a collection. Cached 6 h."""
    async def fetch():
        d = await _get("getconfiguration", {})
        for sec in d.get("sections") or []:
            if sec.get("section") != "home":
                continue
            out = []
            for it in sec.get("items") or []:
                if (it.get("endpoint") == "getreferencedobjects"
                        and not it.get("authenticated")
                        and (it.get("parameters") or {}).get("parent_type") == "collection"):
                    out.append({"title": it.get("title"),
                                "parent_id": it["parameters"]["parent_id"]})
            if out:
                return out
        raise RuntimeError("runtime answered no home shelves")

    return await _cached("shelves", TTL_CONFIG, fetch)


async def _shelf_items(parent_id: str) -> list[dict]:
    """One shelf, whole, in the portal's curated order (order=position is
    stable between calls on curated shelves; the catalog cache pins the rest)."""
    d = await _get("getreferencedobjects",
                   {"parent_id": parent_id, "parent_type": "collection",
                    "order": "position", "max": 1000,
                    "image_format": "poster", "image_width": 366})
    return d.get("objects") or []


async def vod_catalog() -> dict:
    """The real on-demand catalog: every public shelf of the home section,
    walked in the portal's shelf order, split by kind and deduped by id. This
    is what browse() without a query slices — the same shelves runtime.tv
    renders, not a search slice."""
    shelves = await _shelves()
    groups = await asyncio.gather(*(_shelf_items(s["parent_id"]) for s in shelves),
                                  return_exceptions=True)
    out: dict[str, list] = {"movie": [], "show": []}
    seen: dict[str, set] = {"movie": set(), "show": set()}
    for g in groups:
        if isinstance(g, BaseException):
            continue
        for o in g:
            vt = o.get("video_type")
            if o.get("type") == "show":
                kind = "show"
            elif o.get("type") == "video" and vt == "feature":
                kind = "movie"
            else:
                continue
            item = _vod_item(o)
            if item and o["id"] not in seen[kind]:
                seen[kind].add(o["id"])
                out[kind].append(item)
    if not out["movie"] and not out["show"]:
        raise RuntimeError("runtime returned no VOD catalog")
    log.info("va-runtime: showcase built: %d movies / %d series (%d shelves)",
             len(out["movie"]), len(out["show"]), len(shelves))
    return out


async def _catalog(kind: str) -> list[dict]:
    cat = await _cached("vod_catalog", TTL_CATALOG, vod_catalog)
    return cat[kind]


# ---- VOD: finding a ficha cold -----------------------------------------------------------

async def _find_object(kind: str, obj_id: str, title: str) -> dict:
    """The full object behind a ref, cold: Runtime has no get-by-id, so the
    title carried inside the ref goes through search?key=title and the object
    with the matching id wins. Falls back to the built showcase."""
    if title:
        try:
            d = await _get("search", _search_params(kind, title, 20))
            for o in d.get("objects") or []:
                if o.get("id") == obj_id:
                    return o
        except Exception as e:  # noqa: BLE001 — the catalog is the next door
            log.warning("va-runtime: cold search for %s:%s failed: %s", kind, obj_id, e)
    for o in await _catalog_raw(kind):
        if o.get("id") == obj_id:
            return o
    raise LookupError(f"unknown {kind}: {obj_id}")


def _search_params(kind: str, query: str, limit: int) -> dict:
    p = {"key": query, "max": max(limit, 10),
         "image_format": "poster", "image_width": 366}
    if kind == "show":
        p["object_type"] = "show"
    else:
        p.update({"object_type": "video", "video_type": "non_episode"})
    return p


async def _catalog_raw(kind: str) -> list[dict]:
    """The showcase as raw objects (for _find_object); built with the items."""
    async def fetch():
        shelves = await _shelves()
        groups = await asyncio.gather(*(_shelf_items(s["parent_id"]) for s in shelves),
                                      return_exceptions=True)
        out, seen = [], set()
        for g in groups:
            if isinstance(g, BaseException):
                continue
            for o in g:
                is_show = o.get("type") == "show"
                if (is_show if kind == "show"
                        else o.get("type") == "video" and o.get("video_type") == "feature"):
                    if o.get("id") not in seen:
                        seen.add(o["id"])
                        out.append(o)
        return out

    return await _cached(f"catalog_raw:{kind}", TTL_CATALOG, fetch)


# ---- providers -------------------------------------------------------------------------------

class RuntimeLiveProvider:
    id = "runtime_live"
    title = "Runtime TV · Live TV"
    media = "tv"

    @property
    def continue_watching(self) -> bool:
        """The owner's switch for the core's «Continue watching» row: unset
        means ON (everything left half-watched here belongs on the home);
        'off' keeps this plugin's rows out of the row while the provider
        stays alive for everything else. The core reads it on every row
        build, so a config change takes effect on the next minute."""
        v = ("on" if _cfg().get("continue_watching") in (None, "")
           else str(_cfg().get("continue_watching")).strip().lower())
        return v not in ("off", "0", "false", "no", "n")

    async def search(self, query: str, limit: int) -> list[dict]:
        chans = await live_channels()
        q = _norm(query)
        if not q:
            return chans[:limit]
        words = q.split()
        out = []
        for c in chans:
            hay = _norm(" ".join([c["channel"], c.get("description") or "",
                                  (c["epg"]["now"] or {}).get("titulo", ""),
                                  (c["epg"]["next"] or {}).get("titulo", "")]))
            if all(w in hay for w in words):
                out.append(c)
        return out[:limit]

    async def browse(self, query: str | None, limit: int,
                     offset: int = 0) -> list[dict]:
        items = await self.search(query or "", limit + offset)
        return items[offset:]

    async def resolve(self, ref: str) -> dict:
        vid = ref.split(":", 1)[1]
        chans = await live_channels()
        me = next((c for c in chans if c["ref"] == f"live:{vid}"), None)
        url = await _master(vid)
        out = {"url": url, "headers": _master_headers()}
        if me:
            now = me["epg"].get("now") or {}
            out["title"] = me["title"]
            out["thumbnail"] = me.get("poster")
            if now.get("sinopsis"):
                out["description"] = now["sinopsis"]
        out["file"] = {"live": True, "container": "hls"}
        return out

    async def detail(self, ref: str) -> dict:
        vid = ref.split(":", 1)[1]
        chans = await live_channels()
        me = next((c for c in chans if c["ref"] == f"live:{vid}"), None)
        if not me:
            raise LookupError(f"unknown channel: {vid}")
        return {"ref": me["ref"], "title": me["channel"],
                "poster": me.get("logo") or me.get("poster"),
                "backdrop": me.get("poster"),
                "synopsis": me.get("description"),
                "live": True,
                "epg": me["epg"]}


class _RuntimeVodProvider:
    """Base of the two VOD providers. Subclasses set ``id``/``title``/``kind``
    (``movie``/``show``: the shelf classification the catalog splits by)."""

    tmdb_providers = (1875,)     # TMDB's «Runtime» (ES): where-to-watch lands here
    kind = "movie"

    @property
    def continue_watching(self) -> bool:
        """The owner's switch for the core's «Continue watching» row: unset
        means ON (everything left half-watched here belongs on the home);
        'off' keeps this plugin's rows out of the row while the provider
        stays alive for everything else. The core reads it on every row
        build, so a config change takes effect on the next minute."""
        v = ("on" if _cfg().get("continue_watching") in (None, "")
           else str(_cfg().get("continue_watching")).strip().lower())
        return v not in ("off", "0", "false", "no", "n")

    async def search(self, query: str, limit: int) -> list[dict]:
        if not (query or "").strip():
            return []

        async def fetch():
            d = await _get("search", _search_params(self.kind, query, limit))
            out, seen = [], set()
            for o in d.get("objects") or []:
                ok = (o.get("type") == "show" if self.kind == "show"
                      else o.get("type") == "video" and o.get("video_type") == "feature")
                if not ok or o.get("id") in seen:
                    continue
                v = _vod_item(o)
                if v:
                    seen.add(o["id"])
                    out.append(v)
            return out

        key = f"search:{self.kind}:{_norm(query)}"
        try:
            items = await _cached(key, TTL_SEARCH, fetch)
        except Exception as e:  # noqa: BLE001 — empty search beats an explosion
            log.warning("va-runtime: search %s failed: %s", self.kind, e)
            return []
        return items[:limit]

    async def browse(self, query: str | None, limit: int,
                     offset: int = 0) -> list[dict]:
        # With a query, the same as the search. Without one, the real catalog:
        # the portal's own shelves, sliced at the exact [offset, offset+limit)
        # the core's paging contract asks for (the 45-min cache pins the order
        # between calls, even on shelves the portal randomizes).
        if (query or "").strip():
            items = await self.search(query, limit + offset)
            return items[offset:]
        try:
            items = await _catalog(self.kind)
        except Exception as e:  # noqa: BLE001 — empty showcase beats a 500
            log.warning("va-runtime: %s showcase failed: %s", self.kind, e)
            return []
        return items[offset:offset + limit]

    async def resolve(self, ref: str) -> dict:
        kind, _, rest = ref.partition(":")
        if kind == "show":
            oid, _, title = rest.partition(":")
            detail = await self._show_detail(oid, unquote(title), 0)
            eps = detail.get("episodes") or []
            if not eps:
                raise LookupError(f"series {oid} has no playable episodes")
            return await self.resolve(eps[0]["ref"])
        if kind == "ep":
            parts = ref.split(":")
            video_id = parts[-1]
        else:  # movie
            video_id = rest.split(":", 1)[0]
        url = await _master(video_id)
        out = {"url": url, "headers": _master_headers(), "file": {"container": "hls"}}
        try:  # metadata is garnish: a ficha that doesn't answer never kills a play
            if kind == "movie":
                d = await self._movie_detail(*self._split(ref))
            else:
                parts = ref.split(":")
                d = await self._episode_detail(parts[1], parts[2], parts[3], parts[4])
            out["title"] = d.get("title")
            out["thumbnail"] = d.get("poster")
            if d.get("synopsis"):
                out["description"] = d["synopsis"]
        except Exception:  # noqa: BLE001
            pass
        return out

    async def detail(self, ref: str, page: int = 0) -> dict:
        kind, _, rest = ref.partition(":")
        if kind == "movie":
            return await self._movie_detail(*self._split(ref))
        if kind == "show":
            oid, _, title = rest.partition(":")
            return await self._show_detail(oid, unquote(title), page)
        if kind == "ep":
            parts = ref.split(":")
            if len(parts) < 5:
                raise LookupError(f"bad episode ref: {ref}")
            return await self._episode_detail(parts[1], parts[2], parts[3], parts[4])
        raise LookupError(f"unknown ref: {ref}")

    @staticmethod
    def _split(ref: str) -> tuple[str, str]:
        """movie:{id}:{quoted title} → (id, title)."""
        _, _, rest = ref.partition(":")
        oid, _, title = rest.partition(":")
        return oid, unquote(title)

    async def _find(self, obj_id: str, title: str) -> dict:
        return await _find_object(self.kind, obj_id, title)

    async def _movie_detail(self, oid: str, title: str) -> dict:
        async def fetch():
            o = await self._find(oid, title)
            item = _vod_item(o) or {}
            meta = o.get("meta") or {}
            item["ref"] = f"movie:{oid}:{quote(_clean(o.get('name')) or title)}"
            item["director"] = (_names(meta.get("directors")) or [None])[0]
            item["long_description"] = _clean(o.get("long_description"))
            return item

        return await _cached(f"detail:movie:{oid}", TTL_DETAIL, fetch)

    async def _show_detail(self, oid: str, title: str, page: int) -> dict:
        o = await _cached(f"show:{oid}", TTL_DETAIL, lambda: self._find(oid, title))
        groups = o.get("groups") or []
        base = _vod_item(o) or {}
        base["ref"] = f"show:{oid}:{quote(_clean(o.get('name')) or title)}"
        base["program_type"] = "serie"
        if not groups:  # one season without markers: everything flat
            eps = await self._season_episodes(oid, None)
            base["seasons"] = 1
            base["episodes"] = eps
            base["episodes_more"] = False
            return base
        base["seasons"] = len(groups)
        if page >= len(groups):
            base["episodes"] = []
            base["episodes_more"] = False
            return base
        g = groups[page]
        eps = await self._season_episodes(oid, g.get("group_filter"))
        base["episodes"] = eps
        base["episodes_more"] = page + 1 < len(groups)
        base["season"] = g.get("group_filter")   # the core maps page→season with it
        return base

    async def _season_episodes(self, show_id: str, season) -> list[dict]:
        async def fetch():
            p = {"parent_id": show_id, "parent_type": "show", "max": 1000}
            if season is not None:
                p.update({"group_by": "season", "group_filter": season})
            d = await _get("getreferencedobjects", p)
            out = []
            for o in d.get("objects") or []:
                e = _episode_item(o)
                if e:
                    out.append(e)
            return out

        return await _cached(f"eps:{show_id}:{season}", TTL_EPS, fetch)

    async def _episode_detail(self, show_id: str, season: str, ep: str,
                              video_id: str) -> dict:
        eps = await self._season_episodes(show_id, season or None)
        for e in eps:
            if e["ref"].split(":")[-1] == video_id:
                return e
        raise LookupError(f"unknown episode: {video_id}")


class RuntimeMoviesProvider(_RuntimeVodProvider):
    id = "runtime_movies"
    title = "Runtime TV · Movies"
    kind = "movie"
    media = "movie"


class RuntimeSeriesProvider(_RuntimeVodProvider):
    id = "runtime_series"
    title = "Runtime TV · Series"
    kind = "show"
    media = "show"


# ---- own router ----------------------------------------------------------------------------

router = APIRouter(prefix="/api/x-runtime", tags=["va-runtime"])


@router.get("/channels")
async def channels():
    """Live TV channels with now/next EPG."""
    return {"channels": await live_channels()}


@router.get("/channels/{video_id}/epg")
async def channel_epg_route(video_id: str):
    chans = await live_channels()
    me = next((c for c in chans if c["ref"] == f"live:{video_id}"), None)
    if not me:
        raise HTTPException(404, f"unknown channel: {video_id}")
    return {"ref": me["ref"], "channel": me["channel"], "epg": me["epg"]}


@router.get("/status")
async def status():
    cfg = _api.config() if _api else {}
    out = {"version": __version__, "language": _language(),
           "config_keys": sorted(k for k in cfg if k != "password")}
    try:
        d = await _get("getconfiguration", {})
        out["api"] = "ok"
        out["sections"] = [s.get("section") for s in d.get("sections") or []]
    except Exception as e:  # noqa: BLE001 — status must always answer
        out["api"] = f"failed: {e}"
    return out


@router.get("/resolve")
async def resolve(ref: str):
    """Shortcut: resolves one of the plugin's refs."""
    try:
        if ref.startswith("live:"):
            return await RuntimeLiveProvider().resolve(ref)
        if ref.startswith(("movie:", "show:", "ep:")):
            return await RuntimeMoviesProvider().resolve(ref)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(404, f"could not resolve {ref}: {e}")
    raise HTTPException(400, "unknown ref (expected live:…, movie:…, show:… or ep:…)")


@router.get("/detail")
async def detail(ref: str, page: int = 0):
    """Details of a movie, a series (episodes per season page) or an episode."""
    if not ref.startswith(("movie:", "show:", "ep:", "live:")):
        raise HTTPException(400, "unknown ref (expected live:…, movie:…, show:… or ep:…)")
    try:
        if ref.startswith("live:"):
            return await RuntimeLiveProvider().detail(ref)
        return await RuntimeMoviesProvider().detail(ref, page)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"could not fetch the details of {ref}: {e}")


# ---- registration ----------------------------------------------------------------------------

def register(api) -> None:
    global _api
    _api = api
    api.add_provider(RuntimeLiveProvider())
    api.add_provider(RuntimeMoviesProvider())
    api.add_provider(RuntimeSeriesProvider())
    api.add_router(router)
    api.on_shutdown(_paro)


async def _paro() -> None:
    await _close_http()

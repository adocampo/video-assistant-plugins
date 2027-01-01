"""va-pluto: Pluto TV (Paramount's free, ad-supported TV) as a Video Assistant provider.

Exposes three providers:

  * ``pluto_live``   — live channels (160 in the ES market) with now/next EPG,
    grouped by the portal's own categories.
  * ``pluto_movies`` — VOD movies (real paginated showcase + search + detail).
  * ``pluto_series`` — VOD series (real paginated showcase + search + detail +
    episodes per season).

The VOD showcase (``browse`` without a query) is the portal's own A-Z category
grids — the same shelves pluto.tv renders on its on-demand pages — walked
page by page and served at the exact ``[offset, offset+limit)`` the core's
contract asks for (see RESEARCH-pluto-api.md §7 for the live evidence).

Plus its own router (``/api/x-pluto``) with channel listing, EPG and status.

How the Pluto API works (researched live, December 2026 — see
RESEARCH-pluto-api.md next to this package): the classic public hosts
(``service.pluto.tv``, ``guide-api-staging.pluto.tv``) are dead (NXDOMAIN).
The new portal is a Next.js app that talks to its backend through a GraphQL
gateway, and the streams come out of a playout gateway:

  * Session: ``GET https://boot.pluto.tv/v4/start`` (anonymous) →
    ``sessionToken`` (a device JWT valid 24 h). That token doubles as the
    ``?jwt=`` the playout gateway demands.
  * Data: ``POST https://pluto.tv/api/tn/app-shell/graphql/`` with full
    queries (anonymous): ``channels`` (grid + EPG now/next),
    ``channelCategories``, ``movieDetail``, ``showHome``, ``fullEpisodes``
    and ``searchVODContent`` (VOD search; live search filters the grid
    locally — 160 channels fit in one cached page set).
  * Streams: ``GET https://ipv4.pluto.tv/api/tn/video/playout/v2/stitch/hls/
    channel/{videoContentId}/master.m3u8?jwt=…`` for live and
    ``…/episode/{contentId}/master.m3u8?jwt=…`` for VOD (movies AND episodes).
    The old boot stitcher (``servers.stitcher`` + ``stitcherParams`` +
    ``sessionToken``) still answers and rides as fallback for live.

**Ads.** Pluto is AVOD: ad breaks are stitched server-side into the live and
VOD HLS themselves (``session.json`` announces them as ``adBreaks[]``; the
segments arrive inline with their own ``#EXT-X-DISCONTINUITY``/``#EXT-X-KEY``).
The plugin passes the master through untouched — the free model is the deal.

No login is needed for anything here (live, VOD, EPG, search, streams). The
optional Pluto account (Auth0, with Arkose) only adds a watchlist — not
shipped, see the README. The core's login convention is answered honestly:
``/status`` declares ``login: false`` and ``POST /login`` answers 501.

The module is deliberately self-contained: the same file can be copied as a
drop-in to ``<VASS_DATA_DIR>/plugins/va_pluto.py`` (with its
``va_pluto.manifest.json`` next to it) and hot-loads without restarting.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from urllib.parse import quote, urljoin
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, HTTPException

__version__ = "0.1.4"

log = logging.getLogger("va.pluto")

_api = None  # the core's PluginApi (scoped to this plugin)


def _cfg() -> dict:
    try:
        return (_api.config() if _api else {}) or {}
    except Exception:  # noqa: BLE001 — config must never take a lookup down
        return {}

# ---- Pluto endpoints (verified live, December 2026) ---------------------------

BOOT_URL = "https://boot.pluto.tv/v4/start"
GATEWAY = "https://pluto.tv/api/tn/app-shell/graphql/"
PLAYOUT = "https://ipv4.pluto.tv/api/tn/video/playout"
IMG_BASE = "https://wwwimage-us.plutostatic.tv/thumbnails/photos/w400-q80/"

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
BASE_HEADERS = {"User-Agent": UA, "Accept-Language": "es-ES,es;q=0.9"}

# the params the portal's own SSR sends for anonymous adult users in a market
def _common_params() -> dict:
    cc = _country().upper()
    return {"userRegistrationCountry": cc, "userState": "ANONYMOUS",
            "packageCode": "NEW_FREE_PACKAGE", "userProfileType": "ADULT",
            "billingVendor": "cbscomp"}

TTL_BOOT = 6 * 3600.0        # the boot token lives 24 h; refresh well before
TTL_CHANNELS = 600.0         # channel grid + EPG now/next: 10 min
TTL_CATEGORIES = 3600.0      # categories barely move
TTL_SEARCH = 300.0           # search results: 5 min
TTL_DETAIL = 3600.0          # a VOD ficha: 1 h
TTL_EPISODES = 6 * 3600.0    # a season's episode list: it doesn't change
TTL_GRID = 45 * 60.0         # the VOD showcase: rebuilt well before the
                             # poster-grid tokens go stale (~1 h, measured)
TTL_NAV = 6 * 3600.0         # browseNav categories: they barely move

_MADRID = ZoneInfo("Europe/Madrid")


def _country() -> str:
    cfg = _api.config() if _api else {}
    return (cfg.get("country") or os.getenv("VASS_PLUTO_COUNTRY") or "ES").strip() or "ES"


def _language() -> str:
    cfg = _api.config() if _api else {}
    return (cfg.get("language") or os.getenv("VASS_PLUTO_LANGUAGE") or "es").strip() or "es"


def _norm(s: str) -> str:
    return (s or "").lower().strip()


# ---- HTTP ---------------------------------------------------------------------

_client: httpx.AsyncClient | None = None
_client_loop = None


def _http() -> httpx.AsyncClient:
    """Shared client, bound to the loop that created it: if the loop changes
    (tests, rescan in another context) it is rebuilt before blowing up."""
    global _client, _client_loop
    loop = asyncio.get_running_loop()
    if _client is None or _client.is_closed or _client_loop is not loop:
        _client = httpx.AsyncClient(
            headers=BASE_HEADERS, timeout=httpx.Timeout(15.0),
            follow_redirects=False)
        _client_loop = loop
    return _client


async def _close_http() -> None:
    global _client, _client_loop
    if _client is not None and not _client.is_closed:
        await _client.aclose()
    _client, _client_loop = None, None


# ---- TTL cache ------------------------------------------------------------------

_cache: dict[str, tuple[float, object]] = {}


async def _cached(key: str, ttl: float, fn):
    now = time.monotonic()
    hit = _cache.get(key)
    if hit and hit[0] > now:
        return hit[1]
    value = await fn()
    _cache[key] = (now + ttl, value)
    return value


# ---- session (boot) ----------------------------------------------------------------

async def _boot() -> dict:
    """Anonymous boot v4: sessionToken (JWT, 24 h) + the service map. Cached."""
    async def fetch():
        import uuid
        cid = str(uuid.uuid4())
        params = {
            "appName": "web", "appVersion": "12.55.0", "buildNumber": "",
            "deviceMake": "Chrome", "deviceModel": "web", "deviceType": "web",
            "deviceVersion": "131.0.0.0", "language": _language(),
            "marketCountry": _country().upper(), "model": "web", "partnerId": "",
            "featureFlags": "", "ClientModelNumber": "web", "ChannelID": "",
            "ChannelSlug": "", "ChannelNumber": "", "channelConfig": "",
            "deviceReadiness": "", "deviceLat": "", "deviceLng": "",
            "deviceDNT": "0", "deviceId": cid, "clientID": cid,
            "clientTime": str(int(time.time() * 1000)), "limit": "0", "start": "0",
        }
        r = await _http().get(BOOT_URL, params=params)
        r.raise_for_status()
        d = r.json()
        if not d.get("sessionToken"):
            raise RuntimeError("boot returned no sessionToken")
        return d

    return await _cached("boot", TTL_BOOT, fetch)


async def _token() -> str:
    return (await _boot())["sessionToken"]


def _token_exp(token: str) -> float:
    """exp (epoch s) of a boot JWT, 0 when it can't be read."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return float(json.loads(base64.urlsafe_b64decode(payload)).get("exp", 0))
    except Exception:  # noqa: BLE001 — worst case the TTL rule already covers
        return 0.0


# ---- GraphQL gateway ---------------------------------------------------------------

async def _gql(query: str, variables: dict | None = None) -> dict:
    """One POST to the portal's anonymous GraphQL gateway."""
    r = await _http().post(GATEWAY,
                           headers={"Content-Type": "application/json",
                                    "Origin": "https://pluto.tv",
                                    "Referer": "https://pluto.tv/"},
                           json={"query": query, "variables": variables or {}})
    r.raise_for_status()
    d = r.json()
    if d.get("errors"):
        codes = ",".join(sorted({(e.get("extensions") or {}).get("code") or "?"
                                 for e in d["errors"]}))
        raise RuntimeError(f"pluto graphql: {codes}")
    return d.get("data") or {}


Q_CHANNELS = """query ChannelsMany($params: ChannelParams) {
  channels(params: $params) {
    ... on ChannelResponseMany { start total success
      channels { id originId slug href channelName description
        resolvedfilePathLogo resolvedfilepathDefaultBackground
        videoContentId streamType channelCategorySlugs displayOrder
        currentListing { id title description resolvedfilePathThumb
          startTimestamp endTimestamp videoContentId movieId showId
          episodeTitle seasonNumber episodeNumber durationMins isListingLive }
        upcomingListing { id title description startTimestamp endTimestamp
          episodeTitle seasonNumber episodeNumber }
      }
    }
    ... on ChannelResponseError { message }
  }
}"""

Q_CATEGORIES = """query channelCategories($params: ChannelCategoriesParams!) {
  channelCategories(params: $params) {
    start total rows
    channelCategories { id slug href title description displayOrder }
  }
}"""

Q_MOVIE_DETAIL = """query MovieDetail($id: String!) {
  movieDetail(id: $id) {
    movie { id contentId title description shortDescription longDescription
            genre category premiereDate pubDate directors
            regionalRatings { rating }
            movieAssets { filepath_movie_poster } }
    hero { title description srcSetLandscape standardImgForAllScreens
           cast airDate duration
           regionalRating { rating } }
  }
}"""

Q_SHOW_HOME = """query ShowHomeData($slug: String!) {
  showHome(slug: $slug) {
    show { id slug title description shortDescription longDescription
           genre category numSeasons premiereDate
           regionalRatings { rating } seasons { seasonNum totalCount } }
    hero { title description standardImgForAllScreens cast airDate }
  }
}"""

Q_EPISODES = """query FullEpisodes($showId: String!, $seasonNum: String, $begin: Int) {
  fullEpisodes(showId: $showId, seasonNum: $seasonNum, begin: $begin) {
    episodes { title label seriesTitle seasonNum episodeNum airDateISO
               thumb description shortDescription duration contentId }
  }
}"""

Q_SEARCH_VOD = """query GetVODContent($query: String, $extraParams: JSON, $googleMediaSearchEnabled: Boolean) {
  searchVODContent(input: {query: $query, extraParams: $extraParams,
                           googleMediaSearchEnabled: $googleMediaSearchEnabled}) {
    total
    data {
      contentType href id thumb
      ... on ShowCarouselItem {
        title showTitle description genre castNames numSeasons premiereDate
        regionalRating { rating }
      }
      ... on MovieCarouselItem {
        title description genre castNames movieDuration airDate
        regionalRating { rating }
      }
    }
  }
}"""


# ---- helpers --------------------------------------------------------------------------

def _img(raw: str | None) -> str | None:
    """A raw CMS path (``files/ptv/…``) becomes its CDN url; absolute urls pass."""
    if not raw:
        return None
    if raw.startswith("http"):
        return raw
    return IMG_BASE + re.sub(r"^files/", "", raw)


def _pluto_str(ms: int | float | None) -> str | None:
    """epoch ms in the wire format the VA TV view reads for now/next
    (same shape va-tve ships: «13-12-2026 21:57:00», Madrid time)."""
    if not ms:
        return None
    return datetime.fromtimestamp(ms / 1000.0, _MADRID).strftime("%d-%m-%Y %H:%M:%S")


def _listing(l: dict | None) -> dict | None:
    """A Pluto listing as the EPG block the core's TV view expects (va-tve's
    wire keys: titulo/inicio/fin/sinopsis/subtitulo)."""
    if not l:
        return None
    out = {"titulo": l.get("title") or "",
           "inicio": _pluto_str(l.get("startTimestamp")),
           "fin": _pluto_str(l.get("endTimestamp"))}
    if l.get("description"):
        out["sinopsis"] = l["description"]
    ep = l.get("episodeTitle")
    if ep and _norm(ep) != _norm(l.get("title") or ""):
        out["subtitulo"] = ep
    return out


def _live_item(ch: dict) -> dict | None:
    vid = ch.get("videoContentId")
    name = ch.get("channelName") or ch.get("slug")
    if not vid or not name:
        return None
    now = (ch.get("currentListing") or [None])[0]   # the API ships a list
    nxt = (ch.get("upcomingListing") or [None])[0]
    title = name
    if now and now.get("title"):
        sub = now.get("episodeTitle") or ""
        label = sub or now["title"]
        if _norm(label) and _norm(label) != _norm(name):
            title = f"{name} · {label}"
    poster = (now or {}).get("resolvedfilePathThumb") or ch.get("resolvedfilePathLogo")
    cats = ch.get("channelCategorySlugs") or []
    return {
        "ref": f"live:{vid}",
        "title": title,
        "poster": poster,
        "backdrop": ch.get("resolvedfilepathDefaultBackground"),
        "channel": name,
        "slug": ch.get("slug"),
        "category": cats[0] if cats else None,
        "live": True,
        "epg": {"now": _listing(now), "next": _listing(nxt)},
    }


# ---- live catalog ------------------------------------------------------------------------

async def live_channels() -> list[dict]:
    """The whole live grid with EPG now/next (paginated, cached 10 min)."""
    async def fetch():
        out, seen, start = [], set(), 0
        for _ in range(12):                      # 160 channels in ES: a few pages
            params = dict(_common_params())
            params.update({"dma": 0, "stationId": None, "channelSlug": None,
                           "channelCategorySlug": None, "platformType": "Desktop",
                           "showListing": True, "hideChannelsWithoutListings": True,
                           "rows": 50, "numOfUpcomingListings": 5,
                           "filterLockedChannels": False, "start": start})
            d = await _gql(Q_CHANNELS, {"params": params})
            resp = (d.get("channels") or {})
            got = resp.get("channels") or []
            if resp.get("__typename") == "ChannelResponseError" and not got:
                raise RuntimeError(resp.get("message") or "channels error")
            for ch in got:
                item = _live_item(ch)
                if item and item["ref"] not in seen:
                    seen.add(item["ref"])
                    out.append(item)
            total = int(resp.get("total") or 0)
            start += len(got)
            if not got or (total and start >= total):
                break
        if not out:
            raise RuntimeError("Pluto returned no TV channels")
        return out

    return await _cached("live_channels", TTL_CHANNELS, fetch)


async def channel_categories() -> list[dict]:
    async def fetch():
        d = await _gql(Q_CATEGORIES, {"params": _common_params()})
        return ((d.get("channelCategories") or {}).get("channelCategories")) or []

    return await _cached("categories", TTL_CATEGORIES, fetch)


# ---- playback resolution -------------------------------------------------------------------

def _master_headers() -> dict:
    return {"User-Agent": UA, "Referer": "https://pluto.tv/"}


async def _master(kind: str, ident: str) -> dict:
    """Master HLS of a live channel (kind=``channel``) or a VOD asset
    (kind=``episode`` — Pluto stitches movies as episodes too)."""
    token = await _token()
    url = f"{PLAYOUT}/v2/stitch/hls/{kind}/{ident}/master.m3u8?jwt={token}"
    return {"url": url, "headers": _master_headers()}


async def _master_live_fallback(ident: str) -> dict:
    """The old boot stitcher still serves live masters (stitcherParams +
    sessionToken); rides as fallback if the playout gateway moves."""
    boot = await _boot()
    stitcher = (boot.get("servers") or {}).get("stitcher")
    if not stitcher:
        raise LookupError("no stitcher in boot")
    url = (f"{stitcher}/stitch/hls/channel/{ident}/master.m3u8"
           f"?{boot.get('stitcherParams', '')}&sessionToken={boot['sessionToken']}")
    return {"url": url, "headers": _master_headers()}


# ---- VOD parsing ----------------------------------------------------------------------------

def _vod_item(it: dict) -> dict | None:
    """One searchVODContent tile → a VA item (movie or show ref)."""
    ct = it.get("contentType")
    ident = it.get("id")
    if not ident:
        return None
    rating = ((it.get("regionalRating") or {}).get("rating")) or None
    year = None
    for k in ("premiereDate", "airDate"):
        m = re.match(r"(\d{4})", it.get(k) or "")
        if m:
            year = m.group(1)
            break
    if ct == "movie":
        return {"ref": f"movie:{ident}",
                "title": it.get("title") or "(untitled)",
                "poster": it.get("thumb"),
                "synopsis": it.get("description"),
                "genres": [it["genre"]] if it.get("genre") else None,
                "cast": it.get("castNames") or None,
                "year": year, "age": rating,
                "duration_ms": int(it["movieDuration"]) * 1000 if it.get("movieDuration") else None,
                "html_url": urljoin("https://pluto.tv/", it.get("href") or "")}
    if ct == "show":
        slug = ""
        m = re.search(r"/shows/([^/]+)/", it.get("href") or "")
        if m:
            slug = m.group(1)
        title = it.get("showTitle") or it.get("title") or "(untitled)"
        return {"ref": f"show:{quote(slug or str(ident))}",
                "title": title,
                "poster": it.get("thumb"),
                "synopsis": it.get("description"),
                "genres": [it["genre"]] if it.get("genre") else None,
                "cast": it.get("castNames") or None,
                "year": year, "age": rating,
                "seasons": it.get("numSeasons"),
                "html_url": urljoin("https://pluto.tv/", it.get("href") or "")}
    return None


def _episode_item(e: dict) -> dict:
    sn, en = e.get("seasonNum"), e.get("episodeNum")
    label = e.get("label") or e.get("title") or "(episodio)"
    title = f"T{sn} · E{en} — {label}" if sn and en else label
    return {"ref": f"ep:{e.get('showId', '')}:{sn or ''}:{e['contentId']}",
            "title": title,
            "poster": e.get("thumb"),
            "synopsis": e.get("description") or e.get("shortDescription"),
            "duration_ms": int(float(e["duration"]) * 1000) if e.get("duration") else None,
            "season": sn, "episode": en,
            "program": e.get("seriesTitle") or e.get("title")}


def _cast_list(v) -> list | None:
    """hero.cast arrives as a Python-repr string; the SPA wants a list."""
    if isinstance(v, list):
        return v or None
    if isinstance(v, str) and v.strip().startswith("["):
        try:
            import ast
            got = ast.literal_eval(v)
            return got if isinstance(got, list) and got else None
        except (ValueError, SyntaxError):
            return None
    return None


# ---- the VOD showcase (browse without a query) --------------------------------
#
# The portal's on-demand pages (pluto.tv/{lang}/movies/category/{cat}/…) are
# Next.js pages whose data arrives through the same GraphQL gateway. Each page
# carries a poster-grid carousel («Comedia A-Z»…) with the whole category: the
# SSR embeds its first page and an opaque token in __NEXT_DATA__, and the
# client pages through the rest with GetHybridCarouselData — a *persisted*
# document (the gateway only runs it by its bundle hash, never by full query;
# verified live 19-dic-2026, RESEARCH-pluto-api.md §7). The token is used
# as-is (URL-encoded — decoding it makes the resolver 500), rows are fixed by
# the page, start advances by rows, and the walk ends on hasMore:false. The
# order is the portal's A-Z: stable between calls, which is what the core's
# offset contract needs.
#
# The hashes live in the portal's _app bundle; if a redeploy rotates them the
# showcase degrades to the dehydrated first pages (search and playback are
# untouched). Refresh them from the bundle when that happens.

PERSISTED_HASHES = {
    "GetHybridCarouselData":
        "0a56f7811c0ccf92d504578cf6bf7178a0f18ac39752d6693a32b370269fdf36",
    "browseNav":
        "be59960ad0404c325e483ad10707728a54bb88256d38c33e8c4f94799b95db68",
}

# the hub of each kind inside the portal, and the ES categories to fall back
# on when browseNav doesn't answer (the portal's own nav, 19-dic-2026)
_GRID_HUB = {"movie": "movies", "show": "shows"}
_GRID_NAV_KEY = {"movie": "movieBrowseNav", "show": "showBrowseNav"}
_GRID_CATEGORIES = {
    "movie": ["horror", "action-adventure", "drama", "sci-fi-fantasy",
              "comedy", "thriller", "romance", "documentary"],
    "show": ["crime", "reality", "comedy", "drama", "sci-fi-fantasy",
             "kids-family", "documentary", "lifestyle"],
}
_GRID_MAX_PAGES = 40         # 960 tiles per category: no grid is that big


async def _gql_persisted(op: str, variables: dict) -> dict:
    """One POST to the gateway by persisted-document hash (anonymous)."""
    r = await _http().post(GATEWAY,
                           headers={"Content-Type": "application/json",
                                    "Origin": "https://pluto.tv",
                                    "Referer": "https://pluto.tv/"},
                           json={"operationName": op, "variables": variables,
                                 "extensions":
                                     {"tnPersistedDocumentHash": PERSISTED_HASHES[op]}})
    r.raise_for_status()
    d = r.json()
    if d.get("errors"):
        codes = ",".join(sorted({(e.get("extensions") or {}).get("code") or "?"
                                 for e in d["errors"]}))
        raise RuntimeError(f"pluto graphql({op}): {codes}")
    return d.get("data") or {}


async def _next_data(url: str) -> dict:
    """The __NEXT_DATA__ payload of a portal page: its dehydrated GraphQL."""
    r = await _http().get(url)
    r.raise_for_status()
    m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
                  r.text, re.S)
    if not m:
        raise RuntimeError(f"{url}: no __NEXT_DATA__")
    return json.loads(m.group(1))


async def _grid_categories(kind: str) -> list[str]:
    """The category slugs of the hub as browseNav lists them (featured out)."""
    async def fetch():
        d = await _gql_persisted("browseNav", {"extraParams": _common_params()})
        menu = ((d.get("browseNav") or {}).get("globalMenu")) or {}
        prefix = _GRID_HUB[kind] + "-"
        out = []
        for item in menu.get(_GRID_NAV_KEY[kind]) or []:
            slug = item.get("slug") or ""
            if slug.startswith(prefix) and slug != prefix + "featured":
                out.append(slug[len(prefix):])
        if not out:
            raise RuntimeError("browseNav answered no categories")
        return out

    try:
        return await _cached(f"gridnav:{kind}", TTL_NAV, fetch)
    except Exception as e:  # noqa: BLE001 — the ES nav is a fine fallback
        log.warning("va-pluto: browseNav(%s) failed (%s), fallback categories", kind, e)
        return list(_GRID_CATEGORIES[kind])


def _grid_first_page(next_data: dict) -> tuple[str, dict, list]:
    """(token, carouselParams, first-page tiles) of the page's poster-grid."""
    queries = ((((next_data.get("props") or {}).get("pageProps") or {})
                .get("dehydratedState") or {}).get("queries")) or []
    for q in queries:
        key = q.get("queryKey") or [""]
        if key[0] != "poster-grid-data-es":
            continue
        kp = key[1] if len(key) > 1 else {}
        token, params = kp.get("token") or "", kp.get("carouselParams") or {}
        if not (token and params):
            continue
        items = (((q.get("state") or {}).get("data")) or {}).get("items") or []
        return token, params, items
    raise RuntimeError("no poster-grid in the page")


async def _grid_page(token: str, params: dict, start: int) -> tuple[list, bool]:
    """One page of a poster-grid: (tiles, hasMore). The gateway stumbles
    occasionally (INTERNAL_SERVER_ERROR on a good token): two retries."""
    p = dict(params)
    p["start"] = str(start)
    last: Exception | None = None
    for attempt in range(3):
        try:
            d = await _gql_persisted("GetHybridCarouselData",
                                     {"carouselParams": p, "token": token})
            res = ((d.get("carouselData") or {}).get("result")) or {}
            return (res.get("data")) or [], bool(res.get("hasMore"))
        except Exception as e:  # noqa: BLE001 — retry, then give the page up
            last = e
            await asyncio.sleep(0.6 * (attempt + 1))
    raise RuntimeError(f"grid page start={start}: {last}")


async def _category_grid(kind: str, cat: str) -> list[dict]:
    """All tiles of one category grid: the SSR's first page plus the pages
    the portal itself walks behind its «Cargar más»."""
    url = f"https://pluto.tv/{_language()}/{_GRID_HUB[kind]}/category/{cat}/"
    token, params, tiles = _grid_first_page(await _next_data(url))
    rows = int(params.get("rows") or 24)
    start, pages = len(tiles), 1
    while pages < _GRID_MAX_PAGES:
        try:
            got, has_more = await _grid_page(token, params, start)
        except Exception as e:  # noqa: BLE001 — what's in hand is still the catalog
            log.warning("va-pluto: grid %s/%s stops at %d: %s", kind, cat, start, e)
            break
        if not got:
            break
        tiles += got
        start += rows
        pages += 1
        if not has_more:
            break
    return tiles


async def vod_catalog(kind: str) -> list[dict]:
    """The real on-demand catalog: every category grid of the hub, in the
    portal's nav order (A-Z inside each category), deduped by ref. This is
    what browse() without a query slices — the same shelves pluto.tv renders,
    not a search slice."""
    cats = await _grid_categories(kind)
    groups = await asyncio.gather(*(_category_grid(kind, c) for c in cats),
                                  return_exceptions=True)
    out, seen = [], set()
    for g in groups:
        if isinstance(g, BaseException):
            continue
        for tile in g:
            item = _vod_item(tile)
            if item and item["ref"] not in seen:
                seen.add(item["ref"])
                out.append(item)
    if not out:
        raise RuntimeError("pluto returned no VOD catalog")
    log.info("va-pluto: %s showcase built: %d titles (%d categories)",
             kind, len(out), len(cats))
    return out


# ---- providers -------------------------------------------------------------------------------

class PlutoLiveProvider:
    id = "pluto_live"
    title = "Pluto TV · Live TV"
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
            hay = _norm(" ".join([c["channel"], c.get("slug") or "",
                                  c.get("category") or "",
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
        try:
            out = await _master("channel", vid)
        except Exception as e:  # noqa: BLE001 — the old stitcher rides as backup
            log.warning("va-pluto: playout gateway failed (%s), old stitcher next", e)
            out = await _master_live_fallback(vid)
        if me:
            now = me["epg"].get("now") or {}
            out["title"] = me["title"]
            out["thumbnail"] = me.get("poster")
            if now.get("sinopsis"):
                out["description"] = now["sinopsis"]
        out["file"] = {"live": True, "container": "hls"}
        return out


class _PlutoVodProvider:
    """Base of the two VOD providers. Subclasses set ``id``/``title``/``kind``
    (``movie``/``show``: the ``contentType`` searchVODContent answers with)."""

    tmdb_providers = (300,)      # TMDB's «Pluto TV» (ES): where-to-watch lands here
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
            d = await _gql(Q_SEARCH_VOD, {"query": query,
                                          "googleMediaSearchEnabled": False})
            items = ((d.get("searchVODContent") or {}).get("data")) or []
            out, seen = [], set()
            for it in items:
                if it.get("contentType") != self.kind:
                    continue
                v = _vod_item(it)
                if v and v["ref"] not in seen:
                    seen.add(v["ref"])
                    out.append(v)
            return out

        key = f"vod:{self.kind}:{_norm(query)}"
        try:
            items = await _cached(key, TTL_SEARCH, fetch)
        except Exception as e:  # noqa: BLE001 — empty search beats an explosion
            log.warning("va-pluto: vod search %s failed: %s", self.kind, e)
            return []
        return items[:limit]

    async def browse(self, query: str | None, limit: int,
                     offset: int = 0) -> list[dict]:
        # With a query, the same as the search. Without one, the real catalog:
        # the portal's category grids, sliced at the exact [offset, offset+limit)
        # the core's paging contract asks for (stable A-Z order between calls).
        if (query or "").strip():
            items = await self.search(query, limit + offset)
            return items[offset:]
        try:
            items = await self._catalog()
        except Exception as e:  # noqa: BLE001 — empty showcase beats a 500
            log.warning("va-pluto: %s showcase failed: %s", self.kind, e)
            return []
        return items[offset:offset + limit]

    async def _catalog(self) -> list[dict]:
        return await _cached(f"vod:{self.kind}:catalog", TTL_GRID,
                             lambda: vod_catalog(self.kind))

    async def resolve(self, ref: str) -> dict:
        kind, _, ident = ref.partition(":")
        if kind == "show":
            slug = ident
            detail = await self._show_detail(slug, 0)
            eps = detail.get("episodes") or []
            if not eps:
                raise LookupError(f"series {slug} has no playable episodes")
            return await self.resolve(eps[0]["ref"])
        if kind == "ep":
            parts = ref.split(":", 3)
            content_id = parts[3] if len(parts) > 3 else parts[-1]
        else:  # movie
            content_id = ident
        out = await _master("episode", content_id)
        if kind == "movie":
            try:
                d = await self._movie_detail(content_id)
                out["title"] = d.get("title")
                out["thumbnail"] = d.get("poster")
                if d.get("synopsis"):
                    out["description"] = d["synopsis"]
            except Exception:  # noqa: BLE001 — metadata is garnish
                pass
        out["file"] = {"container": "hls"}
        return out

    async def detail(self, ref: str, page: int = 0) -> dict:
        kind, _, ident = ref.partition(":")
        if kind == "movie":
            return await self._movie_detail(ident)
        if kind == "show":
            return await self._show_detail(ident, page)
        if kind == "ep":
            parts = ref.split(":", 3)
            if len(parts) < 4:
                raise LookupError(f"bad episode ref: {ref}")
            return await self._episode_detail(parts[1], parts[2], parts[3])
        raise LookupError(f"unknown ref: {ref}")

    async def _movie_detail(self, content_id: str) -> dict:
        async def fetch():
            d = await _gql(Q_MOVIE_DETAIL, {"id": content_id})
            md = (d.get("movieDetail") or {}).get("movie") or {}
            hero = (d.get("movieDetail") or {}).get("hero") or {}
            if not md.get("id"):
                raise LookupError(f"unknown movie: {content_id}")
            year = None
            m = re.match(r"(\d{4})", md.get("premiereDate") or "")
            if m:
                year = m.group(1)
            ratings = md.get("regionalRatings") or []
            return {"ref": f"movie:{content_id}",
                    "title": md.get("title") or "(untitled)",
                    "poster": _img((md.get("movieAssets") or {}).get("filepath_movie_poster")),
                    "backdrop": hero.get("standardImgForAllScreens") or hero.get("srcSetLandscape"),
                    "synopsis": (md.get("description") or md.get("shortDescription")
                                 or md.get("longDescription") or hero.get("description")),
                    "genres": [md["genre"]] if md.get("genre") else None,
                    "year": year,
                    "age": (ratings[0].get("rating") if ratings else None),
                    "director": (md.get("directors") or [None])[0],
                    "cast": _cast_list(hero.get("cast")),
                    "duration_ms": int(float(hero["duration"]) * 1000) if hero.get("duration") else None}

        return await _cached(f"detail:movie:{content_id}", TTL_DETAIL, fetch)

    async def _show_detail(self, slug: str, page: int) -> dict:
        show = await _cached(f"show:{slug}", TTL_DETAIL,
                             lambda: self._show_meta(slug))
        seasons = show.get("seasons_list") or []
        season = seasons[page] if page < len(seasons) else None
        out = dict(show)
        out.pop("_id", None)
        out.pop("seasons_list", None)
        if season is not None:
            eps = await self._season_episodes(show["_id"], season)
            out["episodes"] = eps
            out["episodes_more"] = page + 1 < len(seasons)
            out["season"] = season.get("seasonNum")
        else:
            out["episodes"] = []
            out["episodes_more"] = False
        return out

    async def _show_meta(self, slug: str) -> dict:
        d = await _gql(Q_SHOW_HOME, {"slug": slug})
        sh = (d.get("showHome") or {}).get("show") or {}
        if not sh.get("id"):
            raise LookupError(f"unknown series: {slug}")
        hero = (d.get("showHome") or {}).get("hero") or {}
        year = None
        m = re.match(r"(\d{4})", sh.get("premiereDate") or "")
        if m:
            year = m.group(1)
        ratings = sh.get("regionalRatings") or []
        return {"ref": f"show:{quote(slug)}",
                "title": sh.get("title") or "(untitled)",
                "poster": hero.get("standardImgForAllScreens"),
                "backdrop": hero.get("standardImgForAllScreens"),
                "synopsis": (sh.get("description") or sh.get("shortDescription")
                             or sh.get("longDescription") or hero.get("description")),
                "genres": [sh["genre"]] if sh.get("genre") else None,
                "year": year,
                "age": (ratings[0].get("rating") if ratings else None),
                "cast": _cast_list(hero.get("cast")),
                "seasons": sh.get("numSeasons"),
                "_id": str(sh["id"]),
                "seasons_list": [{"seasonNum": s.get("seasonNum"),
                                  "totalCount": s.get("totalCount")}
                                 for s in (sh.get("seasons") or [])]}

    async def _season_episodes(self, show_id: str, season: dict) -> list[dict]:
        d = await _gql(Q_EPISODES, {"showId": show_id,
                                    "seasonNum": str(season.get("seasonNum")),
                                    "begin": 0})
        eps = ((d.get("fullEpisodes") or {}).get("episodes")) or []
        out = []
        for e in eps:
            if not e.get("contentId"):
                continue
            e = dict(e, showId=show_id)
            out.append(_episode_item(e))
        return out

    async def _episode_detail(self, show_id: str, season_num: str,
                              content_id: str) -> dict:
        async def fetch():
            d = await _gql(Q_EPISODES, {"showId": show_id, "seasonNum": season_num,
                                        "begin": 0})
            eps = ((d.get("fullEpisodes") or {}).get("episodes")) or []
            for e in eps:
                if e.get("contentId") == content_id:
                    item = _episode_item(dict(e, showId=show_id))
                    item["ref"] = f"ep:{show_id}:{season_num}:{content_id}"
                    return item
            raise LookupError(f"unknown episode: {content_id}")

        return await _cached(f"detail:ep:{content_id}", TTL_DETAIL, fetch)


class PlutoMoviesProvider(_PlutoVodProvider):
    id = "pluto_movies"
    title = "Pluto TV · Movies"
    kind = "movie"
    media = "movie"


class PlutoSeriesProvider(_PlutoVodProvider):
    id = "pluto_series"
    title = "Pluto TV · Series"
    kind = "show"
    media = "show"


# ---- own router -----------------------------------------------------------------------------

router = APIRouter(prefix="/api/x-pluto", tags=["va-pluto"])


@router.get("/channels")
async def channels():
    """Live TV channels with now/next EPG."""
    return {"channels": await live_channels()}


@router.get("/categories")
async def categories():
    return {"categories": await channel_categories()}


@router.get("/channels/{video_id}/epg")
async def channel_epg(video_id: str):
    chans = await live_channels()
    me = next((c for c in chans if c["ref"] == f"live:{video_id}"), None)
    if not me:
        raise HTTPException(404, f"unknown channel: {video_id}")
    return {"ref": me["ref"], "channel": me["channel"], "epg": me["epg"]}


@router.get("/status")
async def status():
    cfg = _api.config() if _api else {}
    # login: false — this plugin has no session to log into, and the core's
    # SPA hides the login section by this flag (0.1.3, owner capture 20-dic:
    # the button was offered by convention and died in a bare 405).
    out = {"version": __version__, "login": False,
           "country": _country(), "language": _language(),
           "config_keys": sorted(k for k in cfg if k != "password")}
    try:
        boot = await _boot()
        tok = boot["sessionToken"]
        out["boot"] = "ok"
        out["token_expires"] = _token_exp(tok)
        out["session_country"] = (boot.get("session") or {}).get("countryCode")
    except Exception as e:  # noqa: BLE001 — status must always answer
        out["boot"] = f"failed: {e}"
    return out


@router.post("/login")
async def login():
    """The core offers ``POST <router>/login`` by convention to every plugin
    with a router. Pluto has no session to log into (the account only adds a
    watchlist — README "Known limits"), so answer 501 with the reason instead
    of leaving the bare 405 a missing route would produce."""
    raise HTTPException(501, "Pluto login is not supported: a session would "
                             "only sync the watchlist (see the plugin README)")


@router.get("/resolve")
async def resolve(ref: str):
    """Shortcut: resolves one of the plugin's refs."""
    try:
        if ref.startswith("live:"):
            return await PlutoLiveProvider().resolve(ref)
        if ref.startswith(("movie:", "show:", "ep:")):
            return await PlutoMoviesProvider().resolve(ref)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(404, f"could not resolve {ref}: {e}")
    raise HTTPException(400, "unknown ref (expected live:…, movie:…, show:… or ep:…)")


@router.get("/detail")
async def detail(ref: str, page: int = 0):
    """Details of a movie, a series (episodes per season page) or an episode."""
    if not ref.startswith(("movie:", "show:", "ep:")):
        raise HTTPException(400, "unknown ref (expected movie:…, show:… or ep:…)")
    try:
        return await PlutoMoviesProvider().detail(ref, page)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"could not fetch the details of {ref}: {e}")


# ---- registration ----------------------------------------------------------------------------

def register(api) -> None:
    global _api
    _api = api
    api.add_provider(PlutoLiveProvider())
    api.add_provider(PlutoMoviesProvider())
    api.add_provider(PlutoSeriesProvider())
    api.add_router(router)
    api.on_shutdown(_paro)


async def _paro() -> None:
    await _close_http()

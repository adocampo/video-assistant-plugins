"""The Netflix providers: what VA can see of the account without a browser.

Netflix is split the way Movistar is — a movies provider and a series provider
(`media` = "movie" / "show") — so the titles land in the right grid and the
provider badges show up in the Movies/Series filters.

The catalogue is read by replaying the web app's own persisted GraphQL
documents with the plugin's session (see `ops/` and RESEARCH-netflix.md):

* `search` and `detail` are the site's real queries; a series ficha also
  walks `PreviewModalEpisodeSelector` (the seasons) and
  `PreviewModalEpisodeSelectorSeasonEpisodes` (one season's episodes), so
  the ficha wears the house series template like any Plex show.
* The full catalogue is not reachable from a plugin — Netflix's live shelves
  ride the encrypted Shakti model — so the browse-without-query showcase is
  a **deep search harvest**: every seed term paginated to the end through
  the search gallery, deduped, cached and refreshed stale-while-revalidate
  (Movistar's showcase pattern). Thousands of titles, honestly built from
  what the search API can enumerate.

Playback is deliberately not a stream: route A hands the title to the
device's own browser (Widevine in the Echo's Chrome), so `detail` carries a
`watch` URL and `resolve` refuses with the reason. The honest refusal is the
feature.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import time

from .dash import announce_tracks
from .session import NetflixError, Session

log = logging.getLogger("va-nfl.provider")

PREFIX = "nf:"
WATCH = "https://www.netflix.com/watch/"

# Genre shelves for browse(genre=)/section(): each is a search for that word
# — Netflix search is semantic, so «terror» finds horror even when the title
# never says it. Not the site's genre endpoints: those live in the encrypted
# model and are not replayable from here.
GENRES: list[tuple[str, str, str]] = [
    ("accion", "Acción", "acción"),
    ("comedia", "Comedia", "comedia"),
    ("drama", "Drama", "drama"),
    ("scifi", "Ciencia ficción", "ciencia ficción"),
    ("terror", "Terror", "terror"),
    ("romance", "Romance", "romance"),
    ("documental", "Documental", "documental"),
    ("infantil", "Infantil", "infantil"),
]

# The Infantil apartado doesn't trust the semantic search: searching «infantil»
# drags in anything that mentions children — a child-prodigy documentary, a
# war drama, a soap opera, cooking battles (the owner's list). The card's
# maturityLevel is Netflix's own age gate (verified live: 35=0+, 41=7+,
# 80=12+, 110=16+) and the shelf keeps only what the site itself rates for
# all ages.
_KIDS_SECTION = "infantil"
_KIDS_MAX_MATURITY = 35
_KIDS_TERMS = ["infantil", "dibujos animados", "bebés", "preescolar"]

# Seeds of the deep harvest (one list per media). Terms Netflix's semantic
# search fans out wide on; the harvest paginates each to its end. The list
# is the catalogue's net: the wider the terms, the fewer titles slip through
# (owner, 28-dic: «solo 852 series?» — the old twelve seeds caught 852).
_SEEDS = {
    "movie": ["acción", "comedia", "drama", "terror", "ciencia ficción",
              "thriller", "romance", "animación", "documental",
              "comedia romántica", "crimen", "familiar",
              "comedia negra", "clásicos", "bélica", "deportes",
              "naturaleza", "música", "biográfica", "independiente",
              "coreana", "infantil", "superhéroes", "adolescentes"],
    "show": ["drama", "comedia", "crimen", "ciencia ficción", "terror",
             "documental", "reality", "anime", "misterio", "romance",
             "acción", "familiar",
             "thriller", "comedia negra", "sitcom", "miniserie", "coreana",
             "española", "true crime", "clásicos", "deportes", "naturaleza",
             "música", "adolescentes"],
}
_HARVEST_PAGES = 8          # pages of 48 per seed term
_GENRE_PAGES = 6            # pages per genre shelf
_TTL_S = 6 * 3600           # the catalogue ages slowly; Netflix adds weekly
_BUILD_CONCURRENCY = 4      # never hammer Netflix: four queries at a time


def _entity(ref: str) -> str:
    """`nf:80057281` → `Video:80057281` (Netflix's own entity id)."""
    bare = _bare(ref)
    return bare if ":" in bare else f"Video:{bare}"


def _bare(ref: str) -> str:
    return ref[len(PREFIX):] if ref.startswith(PREFIX) else ref


def _cursor(offset: int) -> str:
    """The gallery's paging cursor is the base64 of the next index to serve
    (live probe: «NDg=» = "48" opens the second page of 48)."""
    return base64.b64encode(str(max(0, offset)).encode()).decode()


def _gallery(data: dict) -> list[dict]:
    """The cards of the search page's gallery section ("Películas y series")."""
    edges = (((data.get("page") or {}).get("sections") or {}).get("edges")) or []
    for edge in edges:
        node = edge.get("node") or {}
        if node.get("__typename") == "PinotGallerySection":
            return [e.get("node") or {}
                    for e in ((node.get("entities") or {}).get("edges")) or []]
    return []


def _has_next(data: dict) -> bool:
    edges = (((data.get("page") or {}).get("sections") or {}).get("edges")) or []
    for edge in edges:
        node = edge.get("node") or {}
        if node.get("__typename") == "PinotGallerySection":
            return bool(((node.get("entities") or {}).get("pageInfo") or {})
                        .get("hasNextPage"))
    return False


def _card(node: dict) -> dict | None:
    entity = node.get("unifiedEntity") or {}
    vid = (entity.get("unifiedEntityId") or "").split(":")[-1]
    if not vid:
        return None
    is_show = entity.get("__typename") == "Show"
    return {"ref": f"{PREFIX}{vid}",
            "title": node.get("displayString") or "",
            "poster": ((node.get("contextualArtwork") or {}).get("artwork") or {}).get("url"),
            "kind": "serie" if is_show else "película",
            "is_show": is_show,
            "maturity": (entity.get("contentAdvisory") or {}).get("maturityLevel"),
            "year": entity.get("releaseYear"),
            "seasons": entity.get("numSeasonsLabel")}


def _names(connection: dict | None) -> list[str]:
    return [e["node"].get("name", "") for e in ((connection or {}).get("edges")) or []
            if e.get("node")]


# --- the harvest: cached catalogues (Movistar's showcase pattern) ------------

class _Cache:
    """One shelf with stale-while-revalidate: a cold build runs inline (the
    first caller waits once), an expired one answers stale while a background
    task rebuilds. A failed rebuild keeps the stale truth, never an empty."""

    def __init__(self) -> None:
        self._items: dict[str, tuple[float, list[dict]]] = {}
        self._building: set[str] = set()
        self._tasks: set[asyncio.Task] = set()

    async def get_async(self, key: str, build) -> list[dict]:
        """The cached rows for `key`, building inline when nothing is cached.
        `build` is an async callable returning the rows."""
        hit = self._items.get(key)
        if hit is None:
            if key in self._building:
                return []
            self._building.add(key)
            try:
                items = await build()
                self._items[key] = (time.monotonic(), items)
            finally:
                self._building.discard(key)
            return items
        built, items = hit
        if time.monotonic() - built > _TTL_S and key not in self._building:
            self._spawn(key, build)
        return items

    def _spawn(self, key: str, build) -> None:
        async def refresh():
            self._building.add(key)
            try:
                items = await build()
                self._items[key] = (time.monotonic(), items)
                log.info("va-nfl: shelf %s rebuilt: %d titles", key, len(items))
            except Exception as e:            # the stale shelf stays truth
                log.warning("va-nfl: shelf %s rebuild failed: %s", key, e)
            finally:
                self._building.discard(key)
        t = asyncio.create_task(refresh())
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    def count(self, key: str) -> int | None:
        """Titles in a built shelf, None if it has never been built: the
        apartados announce what VA actually holds, never a guess."""
        hit = self._items.get(key)
        return len(hit[1]) if hit else None


_CATALOG = _Cache()


async def _harvest(session: "Session", media: str, term: str,
                   pages: int, sem: asyncio.Semaphore) -> list[dict]:
    """One seed term, paginated to its end (or `pages`): the cards of this
    media type, in search order."""
    out, offset = [], 0
    for _ in range(pages):
        async with sem:
            kw = {"searchTerm": term}
            if offset:
                kw["endCursor"] = _cursor(offset)
            data = await session.graphql("SearchPageQueryResults", **kw)
        cards = [c for c in (_card(n) for n in _gallery(data)) if c]
        out += [c for c in cards if c["is_show"] == (media == "show")]
        offset += 48
        if not cards or not _has_next(data):
            break
    return out


async def _build_shelf(session: "Session", media: str, terms: list[str],
                       pages: int) -> list[dict]:
    """Harvest every term with a shared concurrency cap and interleave the
    results round-robin: the first rows of the shelf are a mix, not one
    genre's whole tail."""
    sem = asyncio.Semaphore(_BUILD_CONCURRENCY)
    lists = await asyncio.gather(*(_harvest(session, media, t, pages, sem)
                                   for t in terms), return_exceptions=True)
    buckets = [x for x in lists if isinstance(x, list)]
    out, seen, i = [], set(), 0
    while True:
        took = False
        for b in buckets:
            if i < len(b):
                c = b[i]
                if c["ref"] not in seen:
                    seen.add(c["ref"])
                    out.append(c)
                took = True
        if not took:
            break
        i += 1
    for c in out:
        c.pop("is_show", None)
    return out


def _shelf_builder(session: "Session", media: str):
    async def build():
        return await _build_shelf(session, media, _SEEDS[media], _HARVEST_PAGES)
    return build


def _genre_builder(session: "Session", media: str, term: str,
                   kids: bool = False):
    async def build():
        if kids:
            # several seeds (one word alone leaves the shelf thin once the
            # age gate has spoken) and the gate itself: an unrated card
            # doesn't get into the children's room either
            cards = await _build_shelf(session, media, _KIDS_TERMS, _GENRE_PAGES)
            return [c for c in cards
                    if isinstance(c.get("maturity"), int)
                    and c["maturity"] <= _KIDS_MAX_MATURITY]
        sem = asyncio.Semaphore(1)
        return await _harvest(session, media, term, _GENRE_PAGES, sem)
    return build


async def warm(session: "Session") -> None:
    """Build every shelf once, in the background, right after the sign-in:
    the apartados then announce their count from the first glance (owner,
    28-dic: tabs without a number read as broken). One shelf at a time —
    the site sees a reader, not a swarm — and a failure just leaves that
    tab without its number, which is what a cold tab always looked like."""
    for media in ("show", "movie"):   # series first: the owner reads them
        try:
            await _CATALOG.get_async(f"{media}:cat", _shelf_builder(session, media))
        except Exception as e:  # noqa: BLE001 — a cold tab beats a dead warm
            log.warning("va-nfl: warm %s:cat failed: %s", media, e)
        for gid, _, term in GENRES:
            try:
                await _CATALOG.get_async(
                    f"{media}:g:{term}",
                    _genre_builder(session, media, term,
                                   kids=gid == _KIDS_SECTION))
            except Exception as e:  # noqa: BLE001
                log.warning("va-nfl: warm %s:g:%s failed: %s", media, gid, e)


class _NetflixBase:
    """Shared search + ficha; the two providers differ only in `media`."""

    ref_prefixes = [PREFIX]
    tmdb_providers = (8,)        # TMDB's «Netflix»: where-to-watch lands here

    def __init__(self, session: Session) -> None:
        self.session = session
        self.play = None            # the Playback, wired by register()

    async def _search_cards(self, term: str) -> list[dict]:
        if not self.session.state.get("logged_in"):
            raise NetflixError("Netflix is not signed in: set the account in "
                               "Video Assistant → Plugins → Netflix")
        data = await self.session.graphql("SearchPageQueryResults", searchTerm=term)
        return [c for c in (_card(n) for n in _gallery(data)) if c]

    def _of_my_type(self, cards: list[dict]) -> list[dict]:
        want_show = self.media == "show"
        return [c for c in cards if c["is_show"] == want_show]

    async def search(self, query: str, limit: int = 20) -> list[dict]:
        cards = self._of_my_type(await self._search_cards(query))
        for c in cards:
            c.pop("is_show", None)
        return cards[:max(1, limit)]

    async def browse(self, query: str | None, limit: int, offset: int = 0,
                     genre: str | None = None) -> list[dict]:
        # a real query is the site's live search; a genre or nothing rides
        # the cached shelves (built once, refreshed stale in the background)
        if query:
            cards = self._of_my_type(await self._search_cards(query))
            for c in cards:
                c.pop("is_show", None)
            return cards[offset:offset + limit] if offset else cards[:limit]
        if genre:
            term = next((t for g, _, t in GENRES if g == genre), genre)
            cards = await _CATALOG.get_async(
                f"{self.media}:g:{term}",
                _genre_builder(self.session, self.media, term,
                               kids=genre == _KIDS_SECTION))
        else:
            cards = await _CATALOG.get_async(f"{self.media}:cat",
                                             _shelf_builder(self.session, self.media))
        return cards[offset:offset + limit]

    async def sections(self) -> list[dict]:
        label = "Series" if self.media == "show" else "Películas"
        # the main shelf is what Discover's plugin-shelves row lends (the core
        # takes the `main` apartado — the owner asked to see Netflix there,
        # and the hub declaration is the opt-in). No `discover` flag: that one
        # is for continue-watching sections, and a showcase is not a resume.
        secs = [{"id": "destacados", "title": f"{label} · Destacados",
                 "main": True}]
        secs += [{"id": g, "title": g_title} for g, g_title, _ in GENRES]
        # how many titles each apartado holds in VA's hands right now (the
        # built shelf): Browse paints these counts beside the name. A shelf
        # nobody has asked for yet announces nothing — no count beats a lie
        # of zero — and it is one visit away from having one.
        for s in secs:
            if s["id"] == "destacados":
                key = f"{self.media}:cat"
            else:
                term = next((t for g, _, t in GENRES if g == s["id"]), None)
                key = f"{self.media}:g:{term}"
            n = _CATALOG.count(key)
            if n:
                s["count"] = n
        return secs

    async def section(self, section_id: str, limit: int, offset: int = 0) -> list[dict]:
        if section_id == "destacados":
            cards = await _CATALOG.get_async(
                f"{self.media}:cat", _shelf_builder(self.session, self.media))
            return cards[offset:offset + limit]
        term = next((t for g, _, t in GENRES if g == section_id), None)
        if term is None:
            raise LookupError(f"netflix has no section {section_id}")
        cards = await _CATALOG.get_async(
            f"{self.media}:g:{term}",
            _genre_builder(self.session, self.media, term,
                           kids=section_id == _KIDS_SECTION))
        return cards[offset:offset + limit]

    # ---- the ficha ----------------------------------------------------------

    async def detail(self, ref: str, page: int = 0) -> dict:
        data = await self.session.graphql("DetailModal", unifiedEntityId=_entity(ref))
        entities = data.get("unifiedEntities") or []
        if not entities:
            raise LookupError(f"netflix has nothing for {ref}")
        e = entities[0]
        typename = e.get("__typename")
        if typename == "Episode":
            return self._episode_card(ref, e)
        advisory = e.get("contentAdvisory") or {}
        is_show = typename == "Show"
        nseasons = (e.get("seasons") or {}).get("totalCount") or 0
        out = {"ref": ref,
               "title": e.get("title") or "",
               "description": ((e.get("contextualSynopsis") or {}).get("text")) or "",
               "poster": (e.get("boxart") or {}).get("url"),
               "backdrop": (e.get("storyArt") or {}).get("url"),
               "year": e.get("latestYear"),
               "rating": advisory.get("certificationValue"),
               "cast": _names(e.get("cast"))[:8],
               "genres": _names(e.get("genreTags")),
               "program_type": "serie" if is_show else "pelicula",
               "seasons": nseasons or None,
               # Netflix only speaks a departure date for licensed titles near
               # their end (broadcastAvailabilityMessage); originals carry
               # null. The house ficha has no slot for it yet — it rides in
               # the payload so the day the dialog grows one, it's free.
               "availability": ((e.get("broadcastAvailabilityMessage") or {})
                                .get("text")
                                if isinstance(e.get("broadcastAvailabilityMessage"), dict)
                                else e.get("broadcastAvailabilityMessage")) or None,
               # Route A handoff: the device's browser opens this with its own
               # signed-in session and plays it with its own Widevine.
               "watch": WATCH + _bare(ref),
               "playable": bool(e.get("isPlayable"))}
        if not is_show:
            # the movie's own tracks, straight from the (cached) manifest:
            # the ficha paints its audio/subtitle selectors with them and
            # marks the profile's preferred ones. A manifest that won't
            # answer still leaves a ficha — just without selectors.
            try:
                auds, subs = announce_tracks(await self.play.manifest(_bare(ref)))
                if auds:
                    out["audio"] = auds
                if subs:
                    out["subtitles"] = subs
            except Exception:      # noqa: BLE001 — a ficha without selectors
                pass               # beats no ficha at all
        if is_show and nseasons:
            await self._attach_seasons(out, int(_bare(ref)), nseasons, page)
        return out

    async def _attach_seasons(self, out: dict, show_id: int,
                              nseasons: int, page: int) -> None:
        """The house series shape (Movistar's contract): `page` is the season
        index; the card carries that season's episodes with clean markers and
        `episodes_more` while there are seasons left to page."""
        try:
            sel = await self.session.graphql("PreviewModalEpisodeSelector",
                                             showId=show_id, seasonCount=nseasons)
            edges = ((sel.get("videos") or [{}])[0].get("seasons") or {}).get("edges") or []
        except (NetflixError, KeyError, TypeError, ValueError) as e:
            log.warning("va-nfl: seasons for %s failed: %s", show_id, e)
            return
        seasons = [x.get("node") or {} for x in edges]
        if not seasons:
            return
        out["seasons"] = len(seasons)
        if page >= len(seasons):
            out["episodes"] = []
            out["episodes_more"] = False
            return
        node = seasons[page]
        sn = node.get("number") or page + 1
        count = ((node.get("episodes") or {}).get("totalCount")) or 30
        out["season"] = sn
        out["episodes_more"] = page + 1 < len(seasons)
        try:
            d = await self.session.graphql(
                "PreviewModalEpisodeSelectorSeasonEpisodes",
                seasonId=node.get("videoId"), count=count)
            eps = (d.get("videos") or [{}])[0].get("episodes") or []
            if isinstance(eps, dict):
                eps = [x.get("node") or x for x in (eps.get("edges") or [])] \
                    or eps.get("nodes") or []
        except (NetflixError, KeyError, TypeError, ValueError) as e:
            log.warning("va-nfl: episodes of season %s failed: %s", sn, e)
            return
        out["episodes"] = [ep for ep in (_episode_item(node, sn, x) for x in eps) if ep]

    def _episode_card(self, ref: str, e: dict) -> dict:
        """A ficha for one episode (refs opened straight from the list)."""
        show = e.get("show") or {}
        return {"ref": ref,
                "title": e.get("name") or e.get("title") or "",
                "description": ((e.get("contextualSynopsis") or {}).get("text")) or "",
                "poster": (e.get("artwork") or {}).get("url"),
                "program_type": "serie",
                "program": show.get("title") or "",
                "duration_ms": (e.get("runtimeSec") or 0) * 1000 or None,
                "watch": WATCH + _bare(ref),
                "playable": bool(e.get("isPlayable"))}

    async def playback_requirements(self, ref: str) -> dict | None:
        """Route A, declared side-effect-free: this content plays through
        the webplayer order (the core only routes when `key_system` is
        here), and the order is a handoff — the claimed page jumps the
        device's browser to Netflix's own watch URL. `profile` names the
        browser profile the renderer wakes up in: the one the invisible
        sign-in left signed in with this device's own session."""
        return {"key_system": "com.widevine.alpha",
                "navigate": WATCH + _bare(ref),
                "profile": "netflix"}

    async def resolve(self, ref: str) -> dict:
        """The browser player's road (27-dic): Shaka in the browser, the
        plugin as courier for manifest and license (play.py — MSL wrapped,
        the browser's own Widevine does the decrypting). Webplayer devices
        never come here: `navigate` above routes them to netflix.com in
        their own browser (route A), which stays the product for the Echo."""
        if self.play is None:
            raise RuntimeError(
                "va-nfl playback is not wired (the plugin's register did not "
                "run its playback half)")
        title, thumb, dur = "", "", None
        try:
            d = await self.detail(ref)
            title = d.get("title") or ""
            thumb = d.get("poster") or ""
            dur = (d.get("duration_ms") or 0) // 1000 or None
        except Exception:  # a title-less play still plays
            pass
        return await self.play.resolve(ref, title=title, thumb=thumb,
                                       duration=dur)


def _episode_item(season_node: dict, sn: int, ep: dict) -> dict | None:
    """One episode of a season → the clean markers the house template wants
    (Movistar's shape: `T{n} · E{m} — name`, season/episode numbers, art)."""
    vid = ep.get("videoId")
    if not vid:
        return None
    num = ep.get("number")
    name = ep.get("title") or ep.get("name") or ""
    title = f"T{sn} · E{num} — {name}" if name else f"T{sn} · E{num}"
    return {"ref": f"{PREFIX}{vid}",
            "title": title,
            "poster": (ep.get("artwork") or {}).get("url"),
            "synopsis": ((ep.get("contextualSynopsis") or {}).get("text")) or "",
            "duration_ms": (ep.get("runtimeSec") or 0) * 1000 or None,
            "season": sn, "episode": num,
            "program": season_node.get("title") or ""}


class NetflixMoviesProvider(_NetflixBase):
    id = "netflix_movies"
    title = "Netflix · Películas"
    media = "movie"


class NetflixSeriesProvider(_NetflixBase):
    id = "netflix_series"
    title = "Netflix · Series"
    media = "show"

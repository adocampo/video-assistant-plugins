"""The Netflix providers: what VA can see of the account without a browser.

Netflix is split the way Movistar is — a movies provider and a series provider
(`media` = "movie" / "show") — so the titles land in the right grid and the
provider badges show up in the Movies/Series filters.

The catalogue is read by replaying the web app's own persisted GraphQL
documents with the plugin's session (see `ops/` and RESEARCH-netflix.md).
`search` and `detail` are the site's real queries. `browse` and `section` are
**search-backed**: Netflix's live home shelves (Trending, Top 10, My List) are
served by the Shakti/MSL model API, which is encrypted and returns session-
scoped gallery tokens — not replayable from a plugin. Rather than fake a live
trending row, the shelves here are honest genre searches; the comment on each
says exactly what it is.

Playback is deliberately not a stream: route A hands the title to the device's
own browser (Widevine in the Echo's Chrome), so `detail` carries a `watch` URL
and `resolve` refuses with the reason. The honest refusal is the feature.
"""
from __future__ import annotations

from .session import NetflixError, Session

PREFIX = "nf:"
WATCH = "https://www.netflix.com/watch/"

# Genre shelves for browse()/section(). Netflix search understands these words
# in Spanish; each is a search, not a live shelf — labelled so in section titles.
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

# Evergreen seeds so the default (no-query) grid is not empty. Search-derived,
# refreshed on each call; a placeholder for the live trending row the plugin
# cannot read without the Shakti model API.
_SEED_MOVIES = ["acción", "comedia", "thriller", "animación", "romance"]
_SEED_SERIES = ["serie", "drama", "comedia", "crimen", "ciencia ficción"]


def _entity(ref: str) -> str:
    """`nf:80057281` → `Video:80057281` (Netflix's own entity id)."""
    bare = ref[len(PREFIX):] if ref.startswith(PREFIX) else ref
    return bare if ":" in bare else f"Video:{bare}"


def _bare(ref: str) -> str:
    return ref[len(PREFIX):] if ref.startswith(PREFIX) else ref


def _gallery(data: dict) -> list[dict]:
    """The cards of the search page's gallery section ("Películas y series")."""
    edges = (((data.get("page") or {}).get("sections") or {}).get("edges")) or []
    for edge in edges:
        node = edge.get("node") or {}
        if node.get("__typename") == "PinotGallerySection":
            return [e.get("node") or {}
                    for e in ((node.get("entities") or {}).get("edges")) or []]
    return []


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
            "year": entity.get("releaseYear"),
            "seasons": entity.get("numSeasonsLabel")}


def _names(connection: dict | None) -> list[str]:
    return [e["node"].get("name", "") for e in ((connection or {}).get("edges")) or []
            if e.get("node")]


class _NetflixBase:
    """Shared search + ficha; the two providers differ only in `media`."""

    ref_prefixes = [PREFIX]

    def __init__(self, session: Session) -> None:
        self.session = session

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
        # A real query is the site's search; a genre is a search for that word;
        # nothing at all merges the evergreen seeds so the grid has a face.
        if query:
            cards = await self._search_cards(query)
        elif genre:
            term = next((t for g, _, t in GENRES if g == genre), genre)
            cards = await self._search_cards(term)
        else:
            seeds = _SEED_SERIES if self.media == "show" else _SEED_MOVIES
            cards, seen = [], set()
            for term in seeds:
                for c in await self._search_cards(term):
                    if c["ref"] not in seen:
                        seen.add(c["ref"])
                        cards.append(c)
        mine = self._of_my_type(cards)
        out = mine[offset:offset + limit] if offset or limit else mine
        for c in out:
            c.pop("is_show", None)
        return out

    async def sections(self) -> list[dict]:
        label = "Series" if self.media == "show" else "Películas"
        secs = [{"id": "destacados", "title": f"{label} · Destacados", "main": True}]
        secs += [{"id": g, "title": g_title} for g, g_title, _ in GENRES]
        return secs

    async def section(self, section_id: str, limit: int, offset: int = 0) -> list[dict]:
        if section_id == "destacados":
            return await self.browse(None, limit, offset)
        term = next((t for g, _, t in GENRES if g == section_id), None)
        if term is None:
            raise LookupError(f"netflix has no section {section_id}")
        cards = self._of_my_type(await self._search_cards(term))
        out = cards[offset:offset + limit]
        for c in out:
            c.pop("is_show", None)
        return out

    async def detail(self, ref: str, page: int = 0) -> dict:
        data = await self.session.graphql("DetailModal", unifiedEntityId=_entity(ref))
        entities = data.get("unifiedEntities") or []
        if not entities:
            raise LookupError(f"netflix has nothing for {ref}")
        e = entities[0]
        advisory = e.get("contentAdvisory") or {}
        season = ((e.get("currentEpisode") or {}).get("parentSeason")) or {}
        is_show = e.get("__typename") == "Show"
        nseasons = (e.get("seasons") or {}).get("totalCount")
        return {"ref": ref,
                "title": e.get("title") or "",
                "description": ((e.get("contextualSynopsis") or {}).get("text")) or "",
                "poster": (e.get("boxart") or {}).get("url"),
                "backdrop": (e.get("storyArt") or {}).get("url"),
                "year": e.get("latestYear"),
                "rating": advisory.get("certificationValue"),
                "cast": _names(e.get("cast"))[:8],
                "genres": _names(e.get("genreTags")),
                "program_type": "serie" if is_show else "pelicula",
                "seasons": nseasons,
                "season_now": season.get("numberLabel"),
                "episodes_in_season": ((season.get("episodes") or {}).get("totalCount")),
                # Route A handoff: the device's browser opens this with its own
                # signed-in session and plays it with its own Widevine.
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
        """Playback is route A, not a stream — saying so is the whole point."""
        raise RuntimeError(
            "Netflix does not hand VA a stream: playback rides the device's own "
            "browser (Widevine in the Echo's Chrome, signed in per device). Send "
            f"the title's watch URL to the device web player — see "
            f"RESEARCH-netflix.md in the plugin. Watch: {WATCH + _bare(ref)}")


class NetflixMoviesProvider(_NetflixBase):
    id = "netflix_movies"
    title = "Netflix · Películas"
    media = "movie"


class NetflixSeriesProvider(_NetflixBase):
    id = "netflix_series"
    title = "Netflix · Series"
    media = "show"

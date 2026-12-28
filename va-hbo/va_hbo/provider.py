"""The HBO Max (Europe) catalogue providers (movies and series).

The catalogue rides the CMS the web itself uses (live-proven 28-dic,
RESEARCH-hbomax.md §4): the «Películas» and «Series» routes carry the
curated collections, search is the same rails with `contentFilter[query]`
(whose first collection is the real result list), and everything is
JSON:API — flat elements in `included`, relationships reassembling them:
collection → collectionItem → show. The shelves answer as the service
curated them, same order the web shows.

A show's kind (movie vs series) is its `showType`; the ref carries it
(`hbo:movie:<id>` / `hbo:series:<id>`) so playback knows which entity
door to knock on — with a fallback, because the platform sometimes lists
a movie as a SERIES (Harry Potter, Spain, 28-dic).
"""
from __future__ import annotations

import logging

from .session import CMS, Session

log = logging.getLogger("va-hbo")

PREFIX = "hbo"
ROUTE_PARAMS = {"include": "default",
                "decorators": "viewingHistory,isFavorite,contentAction,badges"}
SHELF_MAX = 30                  # the collections endpoint's own page cap


def _shows_of(collection: dict, by_id: dict) -> list[dict]:
    """The show elements behind a collection's items (each item is a
    collectionItem stub pointing at a show; sub-collection stubs pass)."""
    out = []
    for x in ((collection.get("relationships") or {}).get("items") or {}).get("data") or []:
        item = by_id.get(x.get("id"), {})
        sh = ((item.get("relationships") or {}).get("show") or {}).get("data") or {}
        tgt = by_id.get(sh.get("id", ""), {})
        if tgt.get("type") == "show":
            out.append(tgt)
    return out


def _card(show: dict, by_id: dict) -> dict | None:
    a = show.get("attributes") or {}
    name = str(a.get("name") or "").strip()
    if not name:
        return None
    poster = backdrop = ""
    for x in ((show.get("relationships") or {}).get("images") or {}).get("data") or []:
        im = by_id.get(x.get("id"), {}).get("attributes") or {}
        kind = im.get("kind")
        if kind == "poster-with-logo" and not poster:
            poster = im.get("src", "")
        elif kind == "cover-artwork-horizontal" and not backdrop:
            backdrop = im.get("src", "")
        elif kind in ("cover-artwork", "cover-artwork-square") and not poster:
            poster = im.get("src", "")
    genres = []
    for g in ((show.get("relationships") or {}).get("txGenres") or {}).get("data") or []:
        nm = str((by_id.get(g.get("id"), {}).get("attributes") or {}).get("name") or "")
        if nm:
            genres.append(nm)
    kind = "series" if a.get("showType") == "SERIES" else "movie"
    return {
        "ref": f"{PREFIX}:{kind}:{a.get('alternateId', '')}",
        "title": name,
        "year": str(a.get("premiereDate") or a.get("firstAvailableDate") or "")[:4] or None,
        "synopsis": str(a.get("description") or a.get("longDescription") or ""),
        "genres": genres,
        "age": None,
        "poster": poster,
        "backdrop": backdrop,
    }


class _HBOBase:
    """Shared search and shelves; each provider rides its own route."""

    ref_prefixes = [PREFIX]
    tmdb_providers = (1899,)      # TMDB's «HBO Max» (ES)
    capabilities = {"nav": "browse"}
    route = ""                    # 'movies' | 'series' — the top-bar tab
    media = ""                    # 'movie' | 'series' — what search keeps

    def __init__(self, session: Session) -> None:
        self.session = session
        self.play = None            # the Playback, wired by register()

    async def search(self, query: str, limit: int = 20) -> list[dict]:
        if not self.session.state.get("logged_in"):
            return []
        r = await self.session.api(
            "GET", f"{CMS}/routes/search",
            params=dict(ROUTE_PARAMS, **{"contentFilter[query]": query,
                                         "page[items.size]": str(SHELF_MAX)}))
        if r.status_code != 200:
            return []
        d = r.json()
        by_id = {e["id"]: e for e in d.get("included") or []}
        # the first collection with items is the real result list; the ones
        # after it are the service's own «recomendado para ti» shelves
        for c in d.get("included") or []:
            if c.get("type") != "collection":
                continue
            out = []
            for show in _shows_of(c, by_id):
                kind = "series" if (show.get("attributes") or {}).get("showType") == "SERIES" else "movie"
                if kind != self.media:
                    continue
                card = _card(show, by_id)
                if card:
                    out.append(card)
                if len(out) >= limit:
                    return out
            if out:
                return out
        return []

    async def browse(self, query: str | None, limit: int, offset: int = 0,
                     genre: str | None = None) -> list[dict]:
        if query:
            return (await self.search(query, limit + offset))[offset:offset + limit]
        return []                   # the shelves answer through sections

    async def sections(self) -> list[dict]:
        """The service's own rows for this tab, as the route curates them:
        titled collections with real content become apartados, the first
        one `main` so it lends the core's showcase row."""
        if not self.session.state.get("logged_in"):
            return []
        try:
            r = await self.session.api(
                "GET", f"{CMS}/routes/{self.route}",
                params=dict(ROUTE_PARAMS, **{"page[items.size]": "10"}))
            if r.status_code != 200:
                return []
            d = r.json()
        except Exception as e:  # noqa: BLE001 — an empty apartado beats a 500
            log.warning("va-hbo: %s route failed: %s", self.route, e)
            return []
        by_id = {e["id"]: e for e in d.get("included") or []}
        out = []
        for c in d.get("included") or []:
            if c.get("type") != "collection":
                continue
            title = str((c.get("attributes") or {}).get("title") or "").strip()
            if not title:
                continue
            shows = _shows_of(c, by_id)
            if len(shows) < 3:
                continue
            out.append({"id": c["id"], "title": title, "count": len(shows)})
        if out:
            out[0]["main"] = True
        return out

    async def section(self, section_id: str, limit: int,
                      offset: int = 0) -> list[dict]:
        """One shelf, filled from the collections endpoint (its page cap is
        thirty; past that the shelf honestly ends — the core reads a short
        answer as the end of the row)."""
        if not self.session.state.get("logged_in") or offset:
            return []
        try:
            r = await self.session.api(
                "GET", f"{CMS}/collections/{section_id}",
                params=dict(ROUTE_PARAMS, **{"page[items.size]":
                                             str(min(max(limit, 10), SHELF_MAX))}))
            if r.status_code != 200:
                return []
            d = r.json()
        except Exception as e:  # noqa: BLE001 — an empty apartado beats a 500
            log.warning("va-hbo: collection %s failed: %s", section_id[:12], e)
            return []
        col = d.get("data") or {}
        by_id = {e["id"]: e for e in d.get("included") or []}
        by_id.setdefault(col.get("id"), col)
        out = []
        for show in _shows_of(col, by_id):
            card = _card(show, by_id)
            if card:
                out.append(card)
        return out[:limit]

    # no detail(): the ficha is painted from what resolve announces (the
    # entity's facts + playbackInfo's track list), the core's announced_card
    # road — a stub returning None here would 404 the whole ficha.

    async def resolve(self, ref: str) -> dict:
        """The play contract, delegated to the Playback (manifest + license)."""
        if self.play is None:
            raise LookupError("playback not wired")
        return await self.play.resolve(ref)

    async def playback_requirements(self, ref: str) -> dict | None:
        """Every HBO Max stream is Widevine (DASH + cenc): declare it so the
        ficha offers only the Web player."""
        return {"key_system": "com.widevine.alpha"}


class HBOMoviesProvider(_HBOBase):
    id = "hbo_movies"
    title = "HBO Max · Películas"
    route = "movies"
    media = "movie"


class HBOSeriesProvider(_HBOBase):
    id = "hbo_series"
    title = "HBO Max · Series"
    route = "series"
    media = "series"

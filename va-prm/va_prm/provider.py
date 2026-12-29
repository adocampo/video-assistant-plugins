"""The Prime Video catalogue providers (movies and series).

The catalogue rides the JSON the web itself renders (live-proven 29-dic,
RESEARCH-primevideo.md §3b): the tabs are routes — `/region/eu/movie` and
`/region/eu/tv` answer the storefront shape, `body.containers[]` being
the shelves (`text` the title, `entities[]` the cards) exactly as the
service curated them. Search is `GET /search?phrase=…` (NOT
`field-keywords`, which bounces to an empty storefront) with the same
container shape.

A card says what it is with `entityType` («Movie» / «TV Show»), so each
provider keeps its own kind; the ref carries the detail id
(`prm:<detailId>`, from the entity's own link) so playback knows which
page to open. Only entitled titles are worth a card: a rented one has no
play button and would be a dead row (the owner would meet a 404 where a
stream should be).
"""
from __future__ import annotations

import logging
import re
import time
from urllib.parse import quote

from .session import BASE, Session

log = logging.getLogger("va-prm")

PREFIX = "prm"
SHELF_TTL = 600.0               # the route walk is good for ten minutes
_DETAIL_ID = re.compile(r"/detail/([A-Z0-9]{10,})")


def _detail_id(entity: dict) -> str:
    """The detail id from the entity's own link (the gti is a UUID and the
    playback wants the short page id)."""
    url = ((entity.get("link") or {}).get("url") or "")
    m = _DETAIL_ID.search(url)
    return m.group(1) if m else ""


def _card(entity: dict) -> dict | None:
    """One entity → the core's card. displayTitle is the show's name (the
    `title` field carries the season suffix); releaseYear and synopsis
    ride on the entity itself."""
    ent_type = str(entity.get("entityType") or "")
    if ent_type not in ("Movie", "TV Show"):
        return None
    name = str(entity.get("displayTitle") or entity.get("title") or "").strip()
    did = _detail_id(entity)
    if not name or not did:
        return None
    ent = ((entity.get("entitlementCues") or {}).get("entitlementType") or "")
    if ent and ent != "Entitled":
        return None                       # rented/club: no play button here
    age = ((entity.get("maturityRatingBadge") or {})
           .get("displayText") or None)
    return {
        "ref": f"{PREFIX}:{did}",
        "title": name,
        "year": str(entity.get("releaseYear") or "") or None,
        "synopsis": str(entity.get("synopsis") or ""),
        "genres": [],                     # the shelves don't carry them
        "age": age,
        "poster": ((entity.get("images") or {}).get("cover") or {}).get("url", ""),
        "backdrop": "",
    }


def _cards(containers: list, want: str, limit: int = 0) -> list[dict]:
    out = []
    for c in containers:
        for e in c.get("entities") or []:
            kind = "series" if str(e.get("entityType")) == "TV Show" else "movie"
            if kind != want:
                continue
            card = _card(e)
            if card:
                out.append(card)
                if limit and len(out) >= limit:
                    return out
    return out


class _PRMBase:
    """Shared search and shelves; each provider rides its own tab."""

    ref_prefixes = [PREFIX]
    tmdb_providers = (119,)        # TMDB's «Prime Video» (ES)
    capabilities = {"nav": "browse"}
    route = ""                     # 'movie' | 'tv' — the top-bar tab
    media = ""                     # 'movie' | 'series' — what search keeps

    def __init__(self, session: Session) -> None:
        self.session = session
        self.play = None            # the Playback, wired by register()
        self._shelves: list[dict] | None = None
        self._shelves_t = 0.0

    async def _route_json(self, path: str) -> dict | None:
        """One storefront-shaped GET (the tab route, or search): the JSON
        body, or None when the service didn't answer."""
        try:
            r = await self.session.api("GET", f"{BASE}{path}")
            if r.status_code != 200:
                return None
            return r.json()
        except Exception as e:  # noqa: BLE001 — an empty apartado beats a 500
            log.warning("va-prm: %s failed: %s", path[:40], e)
            return None

    async def search(self, query: str, limit: int = 20) -> list[dict]:
        if not self.session.state.get("logged_in"):
            return []
        d = await self._route_json("/search?phrase=" + quote(query))
        if not d:
            return []
        return _cards(d.get("body", {}).get("containers") or [],
                      self.media, limit)

    async def browse(self, query: str | None, limit: int, offset: int = 0,
                     genre: str | None = None) -> list[dict]:
        """The grid's one flat river: a query is the same rails as search;
        without one, the tab's own shelves flattened (dedup by ref) — the
        grid pages through what the service curated, same rows the shelves
        offer, no reordering."""
        if query:
            return (await self.search(query, limit + offset))[offset:offset + limit]
        seen: set[str] = set()
        river: list[dict] = []
        for shelf in await self._shelf_walk():
            for card in shelf["cards"]:
                if card["ref"] in seen:
                    continue
                seen.add(card["ref"])
                river.append(card)
        return river[offset:offset + limit]

    async def _shelf_walk(self) -> list[dict]:
        """The tab walked once: [{title, cards}] with real content. The
        hero carousel has no honest title («Título de Carousel») and gets
        skipped; anything under three cards is noise."""
        now = time.monotonic()
        if self._shelves is not None and now - self._shelves_t < SHELF_TTL:
            return self._shelves
        shelves: list[dict] = []
        if self.session.state.get("logged_in"):
            d = await self._route_json(f"/region/eu/{self.route}?tr=es")
            for c in (d or {}).get("body", {}).get("containers") or []:
                title = str(c.get("text") or "").strip()
                if not title or title == "Título de Carousel":
                    continue
                cards = _cards([c], self.media)
                if len(cards) >= 3:
                    shelves.append({"title": title, "cards": cards})
        self._shelves, self._shelves_t = shelves, now
        return shelves

    async def sections(self) -> list[dict]:
        """The service's own rows for this tab, as the route curates them:
        the first one `main` so it lends the core's showcase row."""
        if not self.session.state.get("logged_in"):
            return []
        out = [{"id": str(i), "title": s["title"], "count": len(s["cards"])}
               for i, s in enumerate(await self._shelf_walk())]
        if out:
            out[0]["main"] = True
        return out

    async def section(self, section_id: str, limit: int,
                      offset: int = 0) -> list[dict]:
        """One shelf, paged locally: the storefront already carries the
        whole shelf, so this is a slice."""
        if not self.session.state.get("logged_in"):
            return []
        try:
            idx = int(section_id)
        except ValueError:
            return []
        shelves = await self._shelf_walk()
        if not 0 <= idx < len(shelves):
            return []
        return shelves[idx]["cards"][offset:offset + limit]

    # no detail(): the ficha is painted from what resolve announces (the
    # headerDetail's facts + the playback's track list), the core's
    # announced_card road — a stub returning None here would 404 the whole ficha.

    async def resolve(self, ref: str) -> dict:
        """The play contract, delegated to the Playback (manifest + license)."""
        if self.play is None:
            raise LookupError("playback not wired")
        return await self.play.resolve(ref)

    async def playback_requirements(self, ref: str) -> dict | None:
        """Every Prime Video stream is Widevine (DASH + cenc): declare it so
        the ficha offers only the Web player."""
        return {"key_system": "com.widevine.alpha"}


class PRMMoviesProvider(_PRMBase):
    id = "prm_movies"
    title = "Prime Video · Películas"
    route = "movie"
    media = "movie"


class PRMSeriesProvider(_PRMBase):
    id = "prm_series"
    title = "Prime Video · Series"
    route = "tv"
    media = "series"

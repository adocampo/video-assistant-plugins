"""The Disney+ catalogue providers (movies and series).

The catalogue rides explore v1.7 (live-proven 28-dic, RESEARCH-disneyplus.md
§3): search answers views with title, synopsis, genres, year and artwork;
the entity's kind (movie vs series) hides in the action's protobuf infoBlock,
base64, where `urn:dsc:cmp:eva:movie/…` reads plain as day. The shelves
(sections) await Falcon — until then the tabs are the search and the genres
Netflix-style would be a lie, so there are none: honest empties.
"""
from __future__ import annotations

import base64
import logging

from .session import Session

log = logging.getLogger("va-dsn")

PREFIX = "dsn"
IMAGE = ("https://disney.images.edge.bamgrid.com/ripcut-delivery/v2"
         "/variant/disney/{img}/scale?width={w}&aspectRatio={r}&format=webp")


def _img(image_id: str, w: int = 665, ratio: str = "1.78") -> str:
    return IMAGE.format(img=image_id, w=w, r=ratio)


def _kind_of(item: dict) -> str:
    """movie | show | '' — read out of the action's infoBlock (base64 proto
    with the entity urn in plain text)."""
    for act in item.get("actions") or []:
        blob = act.get("infoBlock") or ""
        try:
            txt = base64.b64decode(blob).decode("latin-1", "replace")
        except Exception:  # noqa: BLE001
            continue
        if "eva:movie" in txt:
            return "movie"
        if "eva:series" in txt:
            return "show"
    return ""


def _card(item: dict) -> dict | None:
    v = item.get("visuals") or {}
    if not v.get("title"):
        return None
    art = ((v.get("artwork") or {}).get("standard") or {})
    tile = (art.get("tile") or {}).get("0.67") or (art.get("tile") or {}).get("0.66") or {}
    wide = (art.get("background") or {}).get("1.78") or {}
    meta = v.get("metastringParts") or {}
    year = ((meta.get("releaseYearRange") or {}).get("startYear") or "")
    desc = (v.get("description") or {})
    return {
        "ref": f"{PREFIX}:{item.get('id', '')}",
        "title": v["title"],
        "year": year or None,
        "synopsis": desc.get("medium") or desc.get("brief") or "",
        "genres": (meta.get("genres") or {}).get("values") or [],
        "age": ((meta.get("ratingInfo") or {}).get("rating") or {}).get("text"),
        "poster": _img(tile["imageId"], 500, "0.67") if tile.get("imageId") else "",
        "backdrop": _img(wide["imageId"], 1280, "1.78") if wide.get("imageId") else "",
    }


class _DisneyBase:
    """Shared search; the two providers differ only in `media`."""

    ref_prefixes = [PREFIX]
    tmdb_providers = (1622,)      # TMDB's «Disney Plus» (ES)
    capabilities = {"nav": "browse"}

    def __init__(self, session: Session) -> None:
        self.session = session
        self.play = None            # the Playback, wired by register()

    @property
    def media(self) -> str:
        return ""

    async def search(self, query: str, limit: int = 20) -> list[dict]:
        if not self.session.state.get("logged_in"):
            return []
        data = await self.session.explore("search", query=query)
        out = []
        for cont in (data.get("data", {}).get("page") or {}).get("containers", []):
            for item in cont.get("items", []):
                if item.get("type") != "view":
                    continue
                if self.media and _kind_of(item) != self.media:
                    continue
                c = _card(item)
                if c:
                    out.append(c)
                if len(out) >= limit:
                    return out
        return out

    async def browse(self, query: str | None, limit: int, offset: int = 0,
                     genre: str | None = None) -> list[dict]:
        if query:
            return (await self.search(query, limit + offset))[offset:offset + limit]
        return []                   # the shelves land with Falcon

    async def sections(self) -> list[dict]:
        return []

    async def section(self, section_id: str, limit: int,
                      offset: int = 0) -> list[dict]:
        return []

    async def detail(self, ref: str) -> dict | None:
        return None                 # the entity page lands with the playback work


class DisneyMoviesProvider(_DisneyBase):
    id = "disney_movies"
    title = "Disney+ · Películas"
    media = "movie"


class DisneySeriesProvider(_DisneyBase):
    id = "disney_series"
    title = "Disney+ · Series"
    media = "show"

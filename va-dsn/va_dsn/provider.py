"""The Disney+ catalogue providers (movies and series).

The catalogue rides explore v1.7 (live-proven 28-dic, RESEARCH-disneyplus.md
§3): search answers views with title, synopsis, genres, year and artwork;
the entity's kind (movie vs series) hides in the action's protobuf infoBlock,
base64, where `urn:dsc:cmp:eva:movie/…` reads plain as day. The shelves are
the service's own pages — the «Películas» and «Series» top-bar tabs each have
a deeplink whose page carries the curated rows (visuals.name is the row's
title), and getSet pages a row. Same rails the web shows, same order.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import time

from .session import Session

log = logging.getLogger("va-dsn")

PREFIX = "dsn"
IMAGE = ("https://disney.images.edge.bamgrid.com/ripcut-delivery/v2"
         "/variant/disney/{img}/scale?width={w}&aspectRatio={r}&format=webp")
PAGE_TTL = 6 * 3600.0           # the browse page id is stable per account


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
    """Shared search and shelves; the two providers ride their own page."""

    ref_prefixes = [PREFIX]
    tmdb_providers = (337, 1622)  # TMDB's «Disney Plus» (ES): 337 is the id
    #                             watch/providers actually answers with (MI:
    #                             Fallout, 29-dic); 1622 kept for old tags
    capabilities = {"nav": "browse"}
    deeplink = ""                 # 'movies' | 'series' — the top-bar tab

    def __init__(self, session: Session) -> None:
        self.session = session
        self.play = None            # the Playback, wired by register()
        self._page_id = ""
        self._page_at = 0.0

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

    async def _page_id_of(self) -> str:
        """The browse page for this tab (movies/series), cached a while: the
        deeplink is stable per account, the rows under it churn."""
        if self._page_id and time.monotonic() - self._page_at < PAGE_TTL:
            return self._page_id
        data = await self.session.explore(
            "deeplink", refId=self.deeplink, refIdType="deeplinkId",
            action="browse")
        acts = (data.get("data") or {}).get("deeplink", {}).get("actions", [])
        pid = next((a.get("pageId") for a in acts
                    if a.get("type") == "browse"), "")
        if pid:
            self._page_id, self._page_at = pid, time.monotonic()
        return pid

    async def browse(self, query: str | None, limit: int, offset: int = 0,
                     genre: str | None = None) -> list[dict]:
        if query:
            return (await self.search(query, limit + offset))[offset:offset + limit]
        return []                   # the shelves answer through sections

    async def sections(self) -> list[dict]:
        """The service's own rows for this tab (Películas / Series): each
        container with items becomes an apartado, first one `main` so it
        lends the core's showcase row. The web shows these exact shelves in
        this order."""
        if not self.session.state.get("logged_in"):
            return []
        try:
            pid = await self._page_id_of()
            if not pid:
                return []
            data = await self.session.explore(f"page/{pid}",
                                              enhancedContainersLimit="30")
        except Exception as e:  # noqa: BLE001 — an empty apartado beats a 500
            log.warning("va-dsn: %s page failed: %s", self.deeplink, e)
            return []
        out = []
        for cont in (data.get("data", {}).get("page") or {}).get("containers", []):
            items = cont.get("items") or []
            if len(items) < 3:
                continue
            title = ((cont.get("visuals") or {}).get("name")
                     or (cont.get("visuals") or {}).get("title") or "")
            if not title:
                continue
            out.append({"id": cont["id"], "title": title,
                        "count": cont.get("totalItems") or None})
        if out:
            out[0]["main"] = True
        return out

    async def section(self, section_id: str, limit: int,
                      offset: int = 0) -> list[dict]:
        """One row, filled to `limit`. getSet hands ten at a time (pageSize
        is capped server-side) and pages by `offset`, so to answer the SPA's
        hundred we walk the offsets in parallel and stop when the shelf says
        hasMore is false. The core reads `more` off a full page, so a short
        answer honestly ends the row."""
        if not self.session.state.get("logged_in"):
            return []
        SET = 10

        async def page(off: int):
            data = await self.session.explore(f"set/{section_id}",
                                              pageSize=str(SET), offset=str(off))
            st = (data.get("data") or {}).get("set", {})
            return (st.get("items", []),
                    bool((st.get("pagination") or {}).get("hasMore")))

        try:
            items, has_more = await page(offset)
        except Exception as e:  # noqa: BLE001 — an empty apartado beats a 500
            log.warning("va-dsn: set %s failed: %s", section_id[:12], e)
            return []
        raw = list(items)
        if has_more and len(raw) < limit:
            offs = [offset + SET * (i + 1)
                    for i in range((limit - len(raw) + SET - 1) // SET)]
            try:
                for its, _hm in await asyncio.gather(*(page(o) for o in offs)):
                    raw += its
            except Exception as e:  # noqa: BLE001 — the first page still stands
                log.warning("va-dsn: set %s deeper pages failed: %s",
                            section_id[:12], e)
        out = []
        for it in raw:
            if it.get("type") != "view":
                continue
            c = _card(it)
            if c:
                out.append(c)
        return out[:limit]

    # no detail(): the ficha is painted from what resolve announces (the
    # entity page's facts + the mediaPayload's track list), the core's
    # announced_card road — a stub returning None here would read as a
    # broken card and 404 the whole ficha.

    async def resolve(self, ref: str) -> dict:
        """The play contract, delegated to the Playback (manifest + license)."""
        if self.play is None:
            raise LookupError("playback not wired")
        return await self.play.resolve(ref)

    async def playback_requirements(self, ref: str) -> dict | None:
        """Every Disney+ stream is Widevine (the mediaPayload answers a CTR
        HLS): declare it so the ficha offers only the Web player."""
        return {"key_system": "com.widevine.alpha"}


class DisneyMoviesProvider(_DisneyBase):
    id = "disney_movies"
    title = "Disney+ · Películas"
    media = "movie"
    deeplink = "movies"


class DisneySeriesProvider(_DisneyBase):
    id = "disney_series"
    title = "Disney+ · Series"
    media = "show"
    deeplink = "series"

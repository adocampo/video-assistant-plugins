"""The Netflix provider: what VA can see of the account without a browser.

v0.1 is the **catalogue**: search and ficha, replaying the web app's own
persisted GraphQL documents with the plugin's session. Playback is not here
on purpose — route A hands the movie to the device's browser (the Echo's
Chrome), and until that handoff exists a `resolve` that pretended otherwise
would be a lie. The honest refusal is the feature: VA says why, the rest of
the system keeps working.
"""
from __future__ import annotations

from .session import NetflixError, Session

PREFIX = "nf:"


def _entity(ref: str) -> str:
    """`nf:80057281` → `Video:80057281` (Netflix's own entity id)."""
    bare = ref[len(PREFIX):] if ref.startswith(PREFIX) else ref
    return bare if ":" in bare else f"Video:{bare}"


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
    return {"ref": f"{PREFIX}{vid}",
            "title": node.get("displayString") or "",
            "poster": ((node.get("contextualArtwork") or {}).get("artwork") or {}).get("url"),
            "kind": "serie" if entity.get("__typename") == "Show" else "película",
            "year": entity.get("releaseYear"),
            "seasons": entity.get("numSeasonsLabel")}


def _names(connection: dict | None) -> list[str]:
    return [e["node"].get("name", "") for e in ((connection or {}).get("edges")) or []
            if e.get("node")]


class NetflixProvider:
    id = "netflix"
    title = "Netflix"
    ref_prefixes = [PREFIX]

    def __init__(self, session: Session) -> None:
        self.session = session

    async def search(self, query: str, limit: int = 20) -> list[dict]:
        if not self.session.state.get("logged_in"):
            raise NetflixError("Netflix is not signed in: set the account in "
                               "Video Assistant → Plugins → Netflix")
        data = await self.session.graphql("SearchPageQueryResults",
                                          searchTerm=query)
        cards = [c for c in (_card(n) for n in _gallery(data)) if c]
        return cards[:max(1, limit)]

    async def detail(self, ref: str, page: int = 0) -> dict:
        data = await self.session.graphql("DetailModal", unifiedEntityId=_entity(ref))
        entities = data.get("unifiedEntities") or []
        if not entities:
            raise LookupError(f"netflix has nothing for {ref}")
        e = entities[0]
        advisory = e.get("contentAdvisory") or {}
        season = ((e.get("currentEpisode") or {}).get("parentSeason")) or {}
        return {"ref": ref,
                "title": e.get("title") or "",
                "description": ((e.get("contextualSynopsis") or {}).get("text")) or "",
                "poster": (e.get("boxart") or {}).get("url"),
                "backdrop": (e.get("storyArt") or {}).get("url"),
                "year": e.get("latestYear"),
                "rating": advisory.get("certificationValue"),
                "cast": _names(e.get("cast"))[:8],
                "genres": _names(e.get("genreTags")),
                "seasons": (e.get("seasons") or {}).get("totalCount"),
                "season_now": season.get("numberLabel"),
                "episodes_in_season": ((season.get("episodes") or {}).get("totalCount")),
                "playable": bool(e.get("isPlayable"))}

    async def resolve(self, ref: str) -> dict:
        """Playback is the next milestone, and saying so is the whole point."""
        raise RuntimeError(
            "Netflix playback is not wired yet: va-nfl 0.1 is the catalogue. "
            "Playback goes through the device's own browser (Widevine in the "
            "Echo's Chrome), and that handoff is the next step — see "
            "RESEARCH-netflix.md in the plugin.")

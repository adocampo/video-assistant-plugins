"""The two catalogue faces of HBO Max (Europe): Películas and Series.

Skeleton v0.0.1: honest cold empties until the recon proves the GraphQL
contract (operations, rows, cards) — see RESEARCH-hbomax.md. The card
shape will be va-dsn's: ref, title, year, synopsis, genres, artwork.
"""
from __future__ import annotations

from .session import Session

PREFIX = "hbo"


class _HBOSBase:
    """Shared search and shelves; the two providers ride their own page."""

    ref_prefixes = [PREFIX]
    capabilities = {"nav": "browse"}
    id = ""
    title = ""

    def __init__(self, session: Session) -> None:
        self.session = session

    async def search(self, query: str, limit: int = 20) -> list[dict]:
        return []

    async def browse(self, offset: int | None, limit: int) -> list[dict]:
        return []

    async def sections(self) -> list[dict]:
        return []

    async def section(self, section_id: str, limit: int,
                      offset: int = 0) -> list[dict]:
        return []

    async def resolve(self, ref: str) -> dict:
        raise LookupError("HBO Max playback is not wired yet")

    async def playback_requirements(self, ref: str) -> dict | None:
        return {"key_system": "com.widevine.alpha"}


class HBOMoviesProvider(_HBOSBase):
    id = "hbo_movies"
    title = "HBO Max · Películas"


class HBOSeriesProvider(_HBOSBase):
    id = "hbo_series"
    title = "HBO Max · Series"

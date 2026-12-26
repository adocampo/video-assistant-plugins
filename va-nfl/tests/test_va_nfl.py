"""va-nfl tests: the vault seals what it is given, the provider parses what
Netflix answers (fixtures are trimmed from live captures, 26-dic)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from va_nfl.provider import (NetflixMoviesProvider, NetflixSeriesProvider,
                             _card, _gallery)
from va_nfl.session import NetflixError, Session
from va_nfl.vault import Vault, VaultUnavailable

FIXTURES = Path(__file__).parent / "fixtures"


# -- the vault -------------------------------------------------------------

def test_vault_roundtrip(tmp_path):
    v = Vault(tmp_path)
    if not v.available():
        pytest.skip(f"no crypto backend: {v.error}")
    v.set("password", "s3cret ñ")
    assert v.get("password") == "s3cret ñ"
    # the file on disk must not carry the secret
    assert b"s3cret" not in (tmp_path / "va-nfl.vault").read_bytes()
    v.delete("password")
    assert v.get("password") is None


def test_vault_key_is_private(tmp_path):
    v = Vault(tmp_path)
    if not v.available():
        pytest.skip(f"no crypto backend: {v.error}")
    v.set("x", "y")
    assert (tmp_path / "va-nfl.key").stat().st_mode & 0o077 == 0


def test_vault_with_another_key_does_not_open(tmp_path):
    a, b = Vault(tmp_path / "a"), Vault(tmp_path / "b")
    if not (a.available() and b.available()):
        pytest.skip("no crypto backend")
    a.set("password", "one")
    b._write_items({"password": a._read_items()["password"]})   # same blob, other key
    with pytest.raises(VaultUnavailable):
        b.get("password")


# -- the catalogue ---------------------------------------------------------

def _search_doc():
    return json.loads((FIXTURES / "search.json").read_text())


def test_gallery_picks_the_real_cards():
    cards = [c for c in (_card(n) for n in _gallery(_search_doc()["data"])) if c]
    assert cards, "the gallery section must yield cards"
    first = cards[0]
    assert first["ref"].startswith("nf:") and first["title"]
    assert first["poster"].startswith("https://")
    assert first["kind"] in ("serie", "película")


def test_gallery_ignores_the_suggestion_section():
    doc = {"page": {"sections": {"edges": [{"node": {"__typename": "PinotListSection",
                                                     "entities": {"edges": []}}}]}}}
    assert _gallery(doc) == []


@pytest.mark.asyncio
async def test_search_refuses_without_a_session():
    s = Session(Vault())
    s.state["logged_in"] = False
    with pytest.raises(NetflixError):
        await NetflixMoviesProvider(s).search("stranger")


@pytest.mark.asyncio
async def test_search_maps_the_cards(tmp_path):
    class FakeSession:
        state = {"logged_in": True}

        async def graphql(self, op, **kw):
            assert op == "SearchPageQueryResults"
            assert kw["searchTerm"] == "stranger"
            return _search_doc()["data"]

    items = await NetflixSeriesProvider(FakeSession()).search("stranger", limit=3)
    assert items and all(i["ref"].startswith("nf:") for i in items)
    # a series provider never leaks a movie into its results
    assert all(i["kind"] == "serie" for i in items)


@pytest.mark.asyncio
async def test_browse_filters_by_media():
    class FakeSession:
        state = {"logged_in": True}

        async def graphql(self, op, **kw):
            return _search_doc()["data"]

    movies = await NetflixMoviesProvider(FakeSession()).browse("stranger", 10)
    assert all(m["kind"] == "película" for m in movies)


@pytest.mark.asyncio
async def test_sections_declare_a_main_and_genres():
    secs = await NetflixSeriesProvider(Session(Vault())).sections()
    assert secs and sum(1 for s in secs if s.get("main")) == 1
    assert any(s["id"] == "accion" for s in secs)


@pytest.mark.asyncio
async def test_detail_maps_the_ficha():
    detail = json.loads((FIXTURES / "detail.json").read_text())

    class FakeSession:
        state = {"logged_in": True}

        async def graphql(self, op, **kw):
            assert op == "DetailModal" and kw["unifiedEntityId"] == "Video:80057281"
            return {"unifiedEntities": detail["data"]["unifiedEntities"]}

    card = await NetflixMoviesProvider(FakeSession()).detail("nf:80057281")
    assert card["title"] == "Stranger Things"
    assert card["description"].startswith("Bienvenidos a Hawkins")
    assert card["seasons"] == 5 and card["rating"] == "16+"
    assert card["program_type"] == "serie"
    assert card["watch"] == "https://www.netflix.com/watch/80057281"


@pytest.mark.asyncio
async def test_resolve_is_honest_about_playback():
    s = Session(Vault())
    with pytest.raises(RuntimeError, match="device's own"):
        await NetflixMoviesProvider(s).resolve("nf:80057281")


@pytest.mark.asyncio
async def test_playback_requirements_declare_the_handoff():
    """Route A, declared side-effect-free: the key_system routes the play to
    a webplayer order, `navigate` is the handoff the claimed page follows,
    and `profile` names the browser profile holding this device's sign-in."""
    req = await NetflixSeriesProvider(Session(Vault())).playback_requirements(
        "nf:80057281")
    assert req["key_system"] == "com.widevine.alpha"
    assert req["navigate"] == "https://www.netflix.com/watch/80057281"
    assert req["profile"] == "netflix"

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
            if op == "DetailModal":
                assert kw["unifiedEntityId"] == "Video:80057281"
                return {"unifiedEntities": detail["data"]["unifiedEntities"]}
            # the season walk finds nothing here (that shape has its own test):
            # the card keeps the DetailModal's own season count
            return {"videos": []}

    card = await NetflixMoviesProvider(FakeSession()).detail("nf:80057281")
    assert card["title"] == "Stranger Things"
    assert card["description"].startswith("Bienvenidos a Hawkins")
    assert card["seasons"] == 5 and card["rating"] == "16+"
    assert card["program_type"] == "serie"
    assert card["watch"] == "https://www.netflix.com/watch/80057281"


@pytest.mark.asyncio
async def test_resolve_without_playback_is_honest():
    """The browser road needs the Playback wired by register(); without it
    the refusal says exactly that, it does not pretend to stream."""
    s = Session(Vault())
    with pytest.raises(RuntimeError, match="not wired"):
        await NetflixMoviesProvider(s).resolve("nf:80057281")


@pytest.mark.asyncio
async def test_resolve_delegates_to_the_playback_relay():
    """With a Playback, resolve is its front: the ref rides through and the
    relay's answer (loopback MPD + license URLs) comes back untouched."""
    class FakePlay:
        async def resolve(self, ref, title="", thumb="", duration=None):
            return {"url": f"http://x/mpd?ref={ref}", "title": title}

    p = NetflixMoviesProvider(Session(Vault()))
    p.play = FakePlay()
    out = await p.resolve("nf:80057281")
    assert out["url"].endswith("ref=nf:80057281")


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


# -- the series shape: seasons page into episodes --------------------------------

def _seasons_doc(n=5, eps_per=2):
    return {"videos": [{"seasons": {"edges": [
        {"node": {"videoId": 80077209 + n_, "title": f"Stranger Things {n_ + 1}",
                  "episodes": {"totalCount": eps_per}}}
        for n_ in range(n)]}}]}


def _episodes_doc(sn, count=2):
    return {"videos": [{"episodes": [
        {"videoId": 90000000 + sn * 100 + i, "number": i + 1,
         "title": f"El capítulo {i + 1}", "runtimeSec": 3000,
         "contextualSynopsis": {"text": "sinopsis"},
         "artwork": {"url": f"https://x/ep{sn}{i}.jpg"}}
        for i in range(count)]}]}


class _ShowSession:
    state = {"logged_in": True}

    def __init__(self):
        self.detail = json.loads((FIXTURES / "detail.json").read_text())

    async def graphql(self, op, **kw):
        if op == "DetailModal":
            return {"unifiedEntities": self.detail["data"]["unifiedEntities"]}
        if op == "PreviewModalEpisodeSelector":
            assert kw["showId"] == 80057281 and kw["seasonCount"] == 5
            return _seasons_doc()
        if op == "PreviewModalEpisodeSelectorSeasonEpisodes":
            return _episodes_doc(kw["seasonId"] - 80077209 + 1)
        raise AssertionError(f"unexpected op {op}")


@pytest.mark.asyncio
async def test_series_ficha_pages_by_season():
    """The house series template (Movistar's contract): the card carries one
    season's episodes with clean markers, `season` says which, and
    `episodes_more` stays true while seasons remain."""
    card = await NetflixSeriesProvider(_ShowSession()).detail("nf:80057281")
    assert card["season"] == 1 and card["seasons"] == 5
    assert card["episodes_more"] is True
    eps = card["episodes"]
    assert [e["title"] for e in eps] == ["T1 · E1 — El capítulo 1",
                                         "T1 · E2 — El capítulo 2"]
    assert eps[0]["season"] == 1 and eps[0]["episode"] == 1
    assert eps[0]["duration_ms"] == 3000000
    assert eps[0]["ref"].startswith("nf:") and eps[0]["poster"].startswith("https://")


@pytest.mark.asyncio
async def test_series_ficha_last_season_closes_the_paging():
    card = await NetflixSeriesProvider(_ShowSession()).detail("nf:80057281", page=4)
    assert card["season"] == 5 and card["episodes_more"] is False
    assert card["episodes"][0]["season"] == 5


# -- the deep harvest: browse without a query -------------------------------------

def _harvest_doc(titles, has_next=False):
    import zlib
    return {"page": {"sections": {"edges": [{"node": {
        "__typename": "PinotGallerySection",
        "entities": {
            "edges": [{"node": {
                "displayString": t,
                "unifiedEntity": {"__typename": "Movie",
                                  "unifiedEntityId":
                                      f"Video:{zlib.crc32(t.encode())}",
                                  "releaseYear": 2020}}}
                for t in titles],
            "pageInfo": {"hasNextPage": has_next},
        }}}]}}}


class _HarvestSession:
    """Two pages per seed term (cursor «» then «NDg=», the base64 of 47+1
    served index); a third page must never be asked when hasNextPage is false."""
    state = {"logged_in": True}

    def __init__(self):
        self.calls = []

    async def graphql(self, op, **kw):
        assert op == "SearchPageQueryResults"
        term, cur = kw["searchTerm"], kw.get("endCursor", "")
        self.calls.append((term, cur))
        if cur == "":
            return _harvest_doc([f"{term} uno"], has_next=True)
        if cur == "NDg=":
            return _harvest_doc([f"{term} dos"], has_next=False)
        raise AssertionError(f"paged past the end: {kw}")


@pytest.fixture()
def _fresh_catalog():
    from va_nfl import provider as pmod
    pmod._CATALOG._items.clear()
    pmod._CATALOG._building.clear()
    yield
    pmod._CATALOG._items.clear()
    pmod._CATALOG._building.clear()


@pytest.mark.asyncio
async def test_browse_without_query_harvests_and_caches(monkeypatch, _fresh_catalog):
    from va_nfl import provider as pmod
    monkeypatch.setattr(pmod, "_SEEDS", {"movie": ["accion", "comedia"],
                                         "show": ["drama"]})
    monkeypatch.setattr(pmod, "_HARVEST_PAGES", 3)   # stops at hasNextPage
    s = _HarvestSession()
    prov = NetflixMoviesProvider(s)
    items = await prov.browse(None, 10)
    assert [i["title"] for i in items] == ["accion uno", "comedia uno",
                                           "accion dos", "comedia dos"]
    assert all(i["kind"] == "película" for i in items)
    n_calls = len(s.calls)
    again = await prov.browse(None, 10)              # cached: no new queries
    assert again == items and len(s.calls) == n_calls


@pytest.mark.asyncio
async def test_genre_shelf_and_section_share_the_cache(monkeypatch, _fresh_catalog):
    from va_nfl import provider as pmod
    monkeypatch.setattr(pmod, "_SEEDS", {"movie": ["x"], "show": ["x"]})
    s = _HarvestSession()
    prov = NetflixMoviesProvider(s)
    shelf = await prov.section("terror", 10)
    assert [i["title"] for i in shelf] == ["terror uno", "terror dos"]
    browsed = await prov.browse(None, 10, genre="terror")
    assert browsed == shelf                          # same cached shelf
    with pytest.raises(LookupError):
        await prov.section("no-existe", 5)

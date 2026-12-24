"""va-pluto tests: the GraphQL gateway and the boot call are mocked at their
two seams (_gql, _boot) with trimmed live responses (tests/fixtures/, captured
2026-12-19 from the ES market), so these run offline and instantly. They cover
the contract: opaque refs, the EPG wire format, pagination + dedup, the VOD
fichas, the master-HLS URLs (live and episode), the old-stitcher fallback,
the caches and the login convention (status flag + honest 501)."""
import base64
import json
import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import va_pluto as vp

FIX = Path(__file__).parent / "fixtures"


def fix(name):
    """A fixture's `data` level (what _gql returns); boot.json comes raw."""
    d = json.loads((FIX / name).read_text())
    return d.get("data", d) if name != "boot.json" else d


class FakeApi:
    def __init__(self, cfg=None):
        self.cfg = dict(cfg or {})
        self.providers = []
        self.routers = []
        self.shutdowns = []

    def add_provider(self, provider, timeout=15):
        self.providers.append(provider)

    def add_router(self, router):
        self.routers.append(router)

    def on_shutdown(self, fn):
        self.shutdowns.append(fn)

    def config(self):
        return dict(self.cfg)


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    vp._cache.clear()
    vp._api = None
    monkeypatch.delenv("VASS_PLUTO_COUNTRY", raising=False)
    monkeypatch.delenv("VASS_PLUTO_LANGUAGE", raising=False)

    def _no_net():
        raise RuntimeError("offline test: no real HTTP allowed")
    monkeypatch.setattr(vp, "_http", _no_net)


@pytest.fixture
def gateway(monkeypatch):
    """_gql answered from the fixtures, dispatching on the operation name."""
    calls = []

    async def fake_gql(query, variables=None):
        variables = variables or {}
        calls.append(query)
        if "ChannelsMany" in query:
            page = fix("channels_page.json")
            start = (variables.get("params") or {}).get("start", 0)
            if start:                      # second page: nothing left
                page = {"channels": {**page["channels"], "channels": [], "total": 3}}
            return page
        if "channelCategories" in query:
            return fix("categories.json")
        if "MovieDetail" in query:
            return fix("movie_detail.json")
        if "ShowHomeData" in query:
            return fix("show_home.json")
        if "FullEpisodes" in query:
            return fix("episodes_s1.json")
        if "GetVODContent" in query:
            return fix("search_vod.json")
        raise AssertionError("unexpected graphql query")

    monkeypatch.setattr(vp, "_gql", fake_gql)
    return calls


@pytest.fixture
def boot(monkeypatch):
    async def fake_boot():
        return fix("boot.json")
    monkeypatch.setattr(vp, "_boot", fake_boot)


# ---- live grid -----------------------------------------------------------------

async def test_live_channels_parse(gateway):
    chans = await vp.live_channels()
    assert len(chans) == 3
    c = chans[0]
    assert c["ref"].startswith("live:") and len(c["ref"]) == 5 + 24   # live:{24-hex}
    assert c["live"] is True and c["channel"]
    now = c["epg"]["now"]
    assert now and now["titulo"]
    # the wire format the TV view reads (va-tve's shape): dd-mm-yyyy HH:MM:SS
    assert re.match(r"\d{2}-\d{2}-\d{4} \d{2}:\d{2}:\d{2}$", now["inicio"])
    assert re.match(r"\d{2}-\d{2}-\d{4} \d{2}:\d{2}:\d{2}$", now["fin"])
    assert c["epg"]["next"] is not None


async def test_live_channels_cached(gateway):
    a = await vp.live_channels()
    n = len(gateway)
    b = await vp.live_channels()
    assert a is b and len(gateway) == n          # second call: no new query


async def test_live_pagination_dedup(monkeypatch):
    """Two pages, one overlapping channel: the grid must dedup by ref and stop."""
    page1 = fix("channels_page.json")["channels"]
    page1 = {**page1, "total": 4}
    page2 = {**page1, "channels": [page1["channels"][0],
                                   {**page1["channels"][1],
                                    "videoContentId": "a" * 24,
                                    "slug": "otro-canal"}]}
    seen = []

    async def fake_gql(query, variables=None):
        start = (variables or {}).get("params", {}).get("start", 0)
        seen.append(start)
        return {"channels": page1 if start == 0 else page2}

    monkeypatch.setattr(vp, "_gql", fake_gql)
    chans = await vp.live_channels()
    refs = [c["ref"] for c in chans]
    assert len(refs) == 4 and len(set(refs)) == 4
    assert seen == [0, 3]                        # stopped once the total was in


async def test_live_search_filters_grid(gateway):
    prov = vp.PlutoLiveProvider()
    everything = await prov.search("", 50)
    assert len(everything) == 3
    hits = await prov.search("ncis", 50)
    assert hits and hits[0]["channel"] == "NCIS"
    assert all("ncis" in (h["channel"] + h["title"]).lower() for h in hits)
    assert await prov.search("nada-que-ver", 50) == []


async def test_live_resolve_master(gateway, boot, monkeypatch):
    prov = vp.PlutoLiveProvider()
    chans = await vp.live_channels()
    vid = chans[0]["ref"].split(":", 1)[1]
    out = await prov.resolve(f"live:{vid}")
    assert out["url"].startswith(vp.PLAYOUT + "/v2/stitch/hls/channel/" + vid + "/master.m3u8")
    assert "jwt=" in out["url"]
    assert out["headers"]["User-Agent"] == vp.UA
    assert out["file"] == {"live": True, "container": "hls"}
    assert out["title"]                          # EPG title rides along


async def test_live_resolve_fallback_old_stitcher(gateway, boot, monkeypatch):
    """If the playout gateway 404s, the boot stitcher still serves live."""
    async def broken_master(kind, ident):
        raise RuntimeError("playout moved")
    monkeypatch.setattr(vp, "_master", broken_master)
    prov = vp.PlutoLiveProvider()
    out = await prov.resolve("live:" + "b" * 24)
    b = fix("boot.json")
    assert out["url"].startswith(b["servers"]["stitcher"] + "/stitch/hls/channel/")
    assert "sessionToken=" in out["url"] and "b" * 24 in out["url"]


# ---- VOD ------------------------------------------------------------------------

async def test_movies_search(gateway):
    prov = vp.PlutoMoviesProvider()
    items = await prov.search("south park", 10)
    assert items and all(i["ref"].startswith("movie:") for i in items)
    m = items[0]
    assert m["title"] and m["poster"].startswith("http")
    assert m["duration_ms"] and m["duration_ms"] % 1000 == 0


async def test_series_search_and_detail(gateway):
    prov = vp.PlutoSeriesProvider()
    items = await prov.search("south park", 10)
    assert items and all(i["ref"].startswith("show:") for i in items)
    detail = await prov.detail("show:south-park-es", 0)
    assert detail["title"] == "South Park"
    assert detail["age"] == "+16"
    assert detail["seasons"] == 2
    eps = detail["episodes"]
    assert eps and all(e["ref"].startswith("ep:3010223:1:") for e in eps)
    assert eps[0]["title"].startswith("T1 · E101")
    assert eps[0]["duration_ms"] == 1305000
    assert detail["episodes_more"] is True       # a second season waits


async def test_series_detail_page_1(gateway):
    prov = vp.PlutoSeriesProvider()
    detail = await prov.detail("show:south-park-es", 1)
    assert str(detail["season"]) == "2"         # fixture season 2 (same eps)
    assert detail["episodes_more"] is False
    assert (await prov.detail("show:south-park-es", 9))["episodes"] == []


async def test_movie_detail_ficha(gateway):
    prov = vp.PlutoMoviesProvider()
    d = await prov.detail("movie:6995bc0c4c119e5b3fd70840")
    assert d["title"] == "Amenazados"
    assert d["age"] == "+16"
    assert d["year"] == "2009"                  # from premiereDate
    assert d["synopsis"]
    assert d["poster"].startswith("https://wwwimage-us.plutostatic.tv/")
    assert isinstance(d["cast"], list) and d["cast"]   # hero.cast repr parsed


async def test_resolve_movie_uses_episode_stitch(gateway, boot):
    """Pluto stitches movies as episodes: /v2/stitch/hls/episode/{id}/."""
    prov = vp.PlutoMoviesProvider()
    out = await prov.resolve("movie:6995bc0c4c119e5b3fd70840")
    assert "/v2/stitch/hls/episode/6995bc0c4c119e5b3fd70840/master.m3u8" in out["url"]
    assert out["title"] == "Amenazados"
    assert out["file"] == {"container": "hls"}


async def test_resolve_show_first_episode(gateway, boot):
    prov = vp.PlutoSeriesProvider()
    out = await prov.resolve("show:south-park-es")
    eps = fix("episodes_s1.json")["fullEpisodes"]["episodes"]
    assert f"/episode/{eps[0]['contentId']}/master.m3u8" in out["url"]


async def test_resolve_episode_ref(gateway, boot):
    prov = vp.PlutoSeriesProvider()
    out = await prov.resolve("ep:3010223:1:60f7cd71cd9d6f0013a5b09c")
    assert "/v2/stitch/hls/episode/60f7cd71cd9d6f0013a5b09c/master.m3u8" in out["url"]


async def test_detail_unknown_raises(gateway):
    prov = vp.PlutoMoviesProvider()
    with pytest.raises(LookupError):
        await prov.detail("bogus:123")


# ---- showcase (browse without a query) ------------------------------------

GRID_NAV = {"browseNav": {"globalMenu": {
    "movieBrowseNav": [{"slug": "movies-featured"}, {"slug": "movies-comedy"}],
    "showBrowseNav": [{"slug": "shows-featured"}, {"slug": "shows-crime"}]}}}


@pytest.fixture
def showcase(monkeypatch):
    """The showcase seams: the category pages (500 KB Next.js pages in real
    life) and the grid pages answered from trimmed live fixtures."""
    calls = []

    async def fake_next(url):
        calls.append(("page", url))
        return fix("grid_shows_page.json") if "/shows/" in url else fix("grid_page.json")

    async def fake_persisted(op, variables):
        calls.append(("gql", op, variables))
        if op == "browseNav":
            return GRID_NAV
        if (variables.get("carouselParams") or {}).get("title") == "Crimen A-Z":
            return {"carouselData": {"result": {"total": 2, "hasMore": False, "data": []}}}
        return fix("grid_more.json")

    monkeypatch.setattr(vp, "_next_data", fake_next)
    monkeypatch.setattr(vp, "_gql_persisted", fake_persisted)
    return calls


async def test_next_data_parses_portal_page(monkeypatch):
    payload = {"props": {"pageProps": {"dehydratedState": {"queries": []}}}}
    class FakeResp:
        text = ('<html><script id="__NEXT_DATA__" type="application/json">'
                + json.dumps(payload) + "</script></html>")
        def raise_for_status(self):
            pass
    class FakeClient:
        async def get(self, url):
            return FakeResp()
    monkeypatch.setattr(vp, "_http", lambda: FakeClient())
    assert await vp._next_data("https://pluto.tv/es/movies/") == payload


async def test_movies_showcase_exact_offset_windows(showcase):
    """The catalog is the grid walk; browse answers the exact [offset,
    offset+limit) slice with no duplicates across pages."""
    prov = vp.PlutoMoviesProvider()
    p1 = await prov.browse(None, 3, 0)      # 2 dehydrated + the token page
    assert [i["title"] for i in p1] == ["3 Holiday Tails", "3 Times A Charm",
                                        "4 Wedding Planners"]
    p2 = await prov.browse(None, 3, 3)
    assert [i["title"] for i in p2] == ["50/50"]
    assert not ({i["ref"] for i in p1} & {i["ref"] for i in p2})
    # the walk continues after the SSR's first page, with the page's rows
    walks = [c for c in showcase if c[0] == "gql" and c[1] == "GetHybridCarouselData"]
    assert walks and walks[0][2]["carouselParams"]["start"] == "2"


async def test_series_showcase_show_refs(showcase):
    prov = vp.PlutoSeriesProvider()
    items = await prov.browse("", 10, 0)
    assert [i["ref"] for i in items] == ["show:acorralada-las-ptv2",
                                         "show:agatha-christie-miss-marple-es"]


async def test_showcase_walks_browsenav_categories(showcase):
    await vp.PlutoMoviesProvider().browse(None, 1, 0)
    pages = [c[1] for c in showcase if c[0] == "page"]
    assert pages == ["https://pluto.tv/es/movies/category/comedy/"]   # featured out


async def test_showcase_falls_back_to_es_categories(monkeypatch):
    """browseNav down: the hardcoded ES nav still names the categories."""
    async def broken_persisted(op, variables):
        raise RuntimeError("pluto graphql(browseNav): INTERNAL_SERVER_ERROR")
    monkeypatch.setattr(vp, "_gql_persisted", broken_persisted)
    cats = await vp._grid_categories("movie")
    assert cats == vp._GRID_CATEGORIES["movie"]


async def test_browse_with_query_delegates_to_search(gateway):
    prov = vp.PlutoMoviesProvider()
    items = await prov.browse("south park", 2, 0)
    assert items and all(i["ref"].startswith("movie:") for i in items)


async def test_showcase_empty_when_pages_fail(monkeypatch):
    """Portal and gateway down: an empty showcase, never an explosion."""
    async def broken_next(url):
        raise RuntimeError("portal down")
    async def broken_persisted(op, variables):
        raise RuntimeError("gateway down")
    monkeypatch.setattr(vp, "_next_data", broken_next)
    monkeypatch.setattr(vp, "_gql_persisted", broken_persisted)
    assert await vp.PlutoMoviesProvider().browse(None, 10, 0) == []


async def test_showcase_survives_grid_failure(showcase, monkeypatch):
    """If the token pages die (stale hash, rotated bundle), the dehydrated
    first pages are still a showcase."""
    async def broken_pages(op, variables):
        if op == "browseNav":
            return GRID_NAV
        raise RuntimeError("INTERNAL_SERVER_ERROR forever")
    monkeypatch.setattr(vp, "_gql_persisted", broken_pages)
    items = await vp.PlutoMoviesProvider().browse(None, 10, 0)
    assert [i["title"] for i in items] == ["3 Holiday Tails", "3 Times A Charm"]


# ---- session ----------------------------------------------------------------------

def test_token_exp_reads_jwt():
    """The JWT's own exp claim, read back exactly. No freshness assertion:
    the fixture is frozen evidence and its token expires like any real one
    (the 0.1.2 suite went red on 20-dic when it did)."""
    tok = fix("boot.json")["sessionToken"]
    payload = tok.split(".")[1]
    payload += "=" * (-len(payload) % 4)
    exp = float(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    assert vp._token_exp(tok) == exp
    assert vp._token_exp("garbage") == 0.0


# ---- login convention (the core offers <router>/login to every router) ----------

async def test_status_declares_login_false(boot):
    """The SPA hides the login section by this flag: the plugin has no
    session (Pluto's account would only sync a watchlist — README)."""
    out = await vp.status()
    assert out["login"] is False
    assert out["boot"] == "ok"


def test_post_login_answers_501_with_reason():
    """POST /api/x-pluto/login exists and is honest: 501 + a readable detail,
    not the bare 405 of a missing route (owner capture 20-dic)."""
    app = FastAPI()
    app.include_router(vp.router)
    r = TestClient(app).post("/api/x-pluto/login")
    assert r.status_code == 501
    assert "watchlist" in r.json()["detail"]


def test_register_wires_everything():
    api = FakeApi()
    vp.register(api)
    assert [p.id for p in api.providers] == ["pluto_live", "pluto_movies", "pluto_series"]
    assert api.routers and api.routers[0].prefix == "/api/x-pluto"
    assert api.shutdowns


def test_manifest_is_a_browsable_source():
    # 0.1.0 shipped capabilities.browse:false (search-only, like va-yt); the
    # owner asked on 19-dic for Pluto as a source in TV/Películas/Series, so
    # the opt-out must stay gone: missing key or non-false = navigable.
    m = json.loads((Path(__file__).parent.parent / "va_pluto" / "manifest.json").read_text())
    caps = m.get("capabilities") or {}
    assert caps.get("browse", True) is not False
    assert m["domain"] == "va_pluto"


# ---- la casilla del plugin en «Seguir viendo» --------------------------------

def test_continue_watching_default_on_and_off(monkeypatch):
    import va_pluto as m
    prov = m.PlutoMoviesProvider()
    monkeypatch.setattr(m, "_cfg", lambda: {})
    assert prov.continue_watching is True          # defecto: sí
    monkeypatch.setattr(m, "_cfg", lambda: {"continue_watching": "off"})
    assert prov.continue_watching is False         # el dueño dice no
    monkeypatch.setattr(m, "_cfg", lambda: {"continue_watching": "on"})
    assert prov.continue_watching is True

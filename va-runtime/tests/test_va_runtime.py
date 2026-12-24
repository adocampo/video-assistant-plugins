"""va-runtime tests: the Ottera API is mocked at its two seams (_get for the
JSON actions, _get_js for embeddedVideoPlayer) with trimmed live responses
(tests/fixtures/, captured 2026-12-20 from the ES market), so these run
offline and instantly. They cover the contract: opaque refs, the EPG wire
format (va-tve's shape), the showcase's exact offset windows + dedup, the
season markers and per-season paging, the VOD fichas, the master-HLS URLs
(live and VOD) and the caches."""
import json
import re
import time
import unicodedata
from pathlib import Path

import pytest

import va_runtime as vr

FIX = Path(__file__).parent / "fixtures"

# the EPG fixture's schedule is anchored at these epoch seconds (live capture)
EPG_NOW = 1797774000.0


def fix(name):
    return json.loads((FIX / name).read_text())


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
    vr._cache.clear()
    vr._api = None
    monkeypatch.delenv("VASS_RUNTIME_LANGUAGE", raising=False)

    def _no_net():
        raise RuntimeError("offline test: no real HTTP allowed")
    monkeypatch.setattr(vr, "_http", _no_net)
    # freeze the clock inside the EPG fixture's first segment
    monkeypatch.setattr(time, "time", lambda: EPG_NOW)


LIVE_IDS = {"10078", "11368", "11812", "2966"}


@pytest.fixture
def gateway(monkeypatch):
    """_get answered from the fixtures, dispatching on action + params."""
    calls = []

    async def fake_get(action, params):
        params = params or {}
        calls.append((action, params))
        if action == "getconfiguration":
            return fix("config_home.json")
        if action == "getreferencedobjects":
            pt = params.get("parent_type")
            if pt == "collection":
                pid = str(params.get("parent_id"))
                return {"6423": fix("live_channels.json"),
                        "6315": fix("live_channels_b.json"),
                        "11107": fix("shelf_new.json"),
                        "797": fix("shelf_popular.json"),
                        "799": fix("shelf_series.json")}[pid]
            if pt == "show":
                if params.get("group_filter") == "1":
                    return fix("show_eps_s1.json")
                return fix("show_eps.json")
            raise AssertionError(f"unexpected parent_type {pt}")
        if action == "getvideosegments":
            return fix("epg_comedia.json")
        if action == "search":
            if params.get("object_type") == "show":
                return fix("search_show.json")
            return fix("search_movie.json")
        raise AssertionError(f"unexpected action {action}")

    async def fake_get_js(action, params):
        calls.append((action, params))
        assert action == "embeddedVideoPlayer"
        if str(params.get("id")) in LIVE_IDS:
            return (FIX / "player_live.js").read_text()
        return (FIX / "player_vod.js").read_text()

    monkeypatch.setattr(vr, "_get", fake_get)
    monkeypatch.setattr(vr, "_get_js", fake_get_js)
    return calls


# ---- live grid -----------------------------------------------------------------

async def test_live_channels_union_dedup(gateway):
    chans = await vr.live_channels()
    refs = [c["ref"] for c in chans]
    # 3 from 6423 + 2 from 6315, «Runtime Christmas» shared → 4 unique
    assert len(refs) == 4 and len(set(refs)) == 4
    c = chans[0]
    assert c["ref"].startswith("live:") and c["live"] is True and c["channel"]
    assert c["linear_channel_id"]


async def test_live_epg_now_next_wire_format(gateway):
    chans = await vr.live_channels()
    now = chans[0]["epg"]["now"]
    assert now and now["titulo"] == "El Genio Simón"
    # the wire format the TV view reads (va-tve's shape): dd-mm-yyyy HH:MM:SS
    assert re.match(r"\d{2}-\d{2}-\d{4} \d{2}:\d{2}:\d{2}$", now["inicio"])
    assert re.match(r"\d{2}-\d{2}-\d{4} \d{2}:\d{2}:\d{2}$", now["fin"])
    assert now["sinopsis"]
    nxt = chans[0]["epg"]["next"]
    assert nxt and nxt["titulo"] == "El Partido Repartido"
    # the TV title carries the now-program inline
    assert chans[0]["title"].endswith("· El Genio Simón")


async def test_live_channels_cached(gateway):
    a = await vr.live_channels()
    n = len(gateway)
    b = await vr.live_channels()
    assert a is b and len(gateway) == n          # second call: no new query


async def test_live_search_filters_grid(gateway):
    prov = vr.RuntimeLiveProvider()
    everything = await prov.search("", 50)
    assert len(everything) == 4
    hits = await prov.search("pocoyó", 50)
    assert hits and hits[0]["channel"] == "Pocoyó"
    assert await prov.search("nada-que-ver", 50) == []


async def test_live_resolve_master(gateway):
    prov = vr.RuntimeLiveProvider()
    chans = await vr.live_channels()
    vid = chans[0]["ref"].split(":", 1)[1]
    out = await prov.resolve(f"live:{vid}")
    assert out["url"].startswith("https://stream.ads.ottera.tv/playlist.m3u8?")
    assert "sign=" in out["url"]                 # the SSAI signature rides along
    assert out["headers"]["User-Agent"] == vr.UA
    assert out["file"] == {"live": True, "container": "hls"}
    assert out["title"]                          # EPG title rides along


async def test_live_browse_slices_grid(gateway):
    prov = vr.RuntimeLiveProvider()
    p1 = await prov.browse(None, 2, 0)
    p2 = await prov.browse(None, 2, 2)
    assert len(p1) == 2 and len(p2) == 2
    assert not ({i["ref"] for i in p1} & {i["ref"] for i in p2})


# ---- the showcase (browse without a query) --------------------------------------

async def test_movies_showcase_exact_offset_windows(gateway):
    prov = vr.RuntimeMoviesProvider()
    p1 = await prov.browse(None, 3, 0)           # shelf «Nuevo» first, then «797»
    assert [i["title"] for i in p1] == ["A la de Tres", "Escape From Mogadishu",
                                        "The Tribes of Palos Verdes"]
    p2 = await prov.browse(None, 3, 3)
    assert [i["title"] for i in p2] == ["Ashfall", "Breaking Surface", "Palm Swings"]
    assert not ({i["ref"] for i in p1} & {i["ref"] for i in p2})
    assert p1[0]["ref"].startswith("movie:29439:")
    assert p1[0]["poster"].startswith("https://img")
    assert "poster/366x523" in p1[0]["poster"]   # vertical, asked with image_width
    # the shelves were walked with the portal's curated order
    walks = [c for c in gateway if c[0] == "getreferencedobjects"
             and c[1].get("parent_type") == "collection"
             and c[1].get("parent_id") in ("11107", "797", "799")]
    assert walks and all(c[1].get("order") == "position" for c in walks)


async def test_series_showcase_dedups_across_shelves(gateway):
    prov = vr.RuntimeSeriesProvider()
    items = await prov.browse("", 10, 0)
    # 797 brings Rebelde + Máquinas; 799 repeats both and adds La Promesa
    assert [i["title"] for i in items] == ["Rebelde", "Máquinas de Guerra Nazi",
                                           "La Promesa"]
    assert all(i["ref"].startswith("show:") for i in items)
    assert all(i["seasons"] >= 1 for i in items)


async def test_browse_with_query_delegates_to_search(gateway):
    prov = vr.RuntimeMoviesProvider()
    items = await prov.browse("oficial espía", 5, 0)
    assert [i["title"] for i in items] == ["El Oficial y el Espía"]


async def test_showcase_empty_when_api_dies(monkeypatch):
    """Portal down: an empty showcase, never an explosion."""
    async def broken_get(action, params):
        raise RuntimeError("api down")
    monkeypatch.setattr(vr, "_get", broken_get)
    assert await vr.RuntimeMoviesProvider().browse(None, 10, 0) == []


# ---- fichas ---------------------------------------------------------------------

async def test_movie_detail_ficha(gateway):
    prov = vr.RuntimeMoviesProvider()
    d = await prov.detail("movie:29432:" + vr.quote("El Oficial y el Espía"))
    assert d["title"] == "El Oficial y el Espía"
    assert d["year"] == "2019"                   # clean: the core enriches TMDB with it
    assert d["synopsis"]
    assert isinstance(d["cast"], list) and d["cast"]
    assert isinstance(d["genres"], list) and d["genres"]
    assert d["age"] and d["age"].startswith("+")
    assert "poster/366x523" in d["poster"]       # vertical poster
    assert d["backdrop"]                         # and a widescreen backdrop
    assert d["duration_ms"] and d["duration_ms"] % 1000 == 0


async def test_movie_detail_cold_falls_back_to_shelves(monkeypatch):
    """Search dead: the built showcase still knows the shelf titles."""
    async def broken_get(action, params):
        if action == "search":
            raise RuntimeError("search down")
        return await _plain_gateway(action, params)
    monkeypatch.setattr(vr, "_get", broken_get)
    d = await vr.RuntimeMoviesProvider().detail("movie:29431:Ashfall")
    assert d["title"] == "Ashfall"


async def _plain_gateway(action, params):
    """The fixture gateway, for tests that need to wrap it."""
    params = params or {}
    if action == "getconfiguration":
        return fix("config_home.json")
    if action == "getreferencedobjects":
        pid = str(params.get("parent_id"))
        if params.get("parent_type") == "show":
            return fix("show_eps_s1.json") if params.get("group_filter") == "1" else fix("show_eps.json")
        return {"11107": fix("shelf_new.json"),
                "797": fix("shelf_popular.json"),
                "799": fix("shelf_series.json")}[pid]
    if action == "search":
        return fix("search_show.json") if params.get("object_type") == "show" else fix("search_movie.json")
    raise AssertionError(action)


async def test_series_detail_seasons_and_markers(gateway):
    prov = vr.RuntimeSeriesProvider()
    d = await prov.detail("show:5537:" + vr.quote("Ana y los 7"), 0)
    assert d["title"] == "Ana y los 7"
    assert d["seasons"] == 2                     # from the show's groups
    assert d["program_type"] == "serie"
    assert d["season"] == "1"
    eps = d["episodes"]
    assert eps and all(e["ref"].startswith("ep:5537:1:") for e in eps)
    assert eps[0]["season"] == "1" and eps[0]["episode"] == "1"
    assert eps[0]["title"].startswith("T1 · E1 —")
    assert eps[0]["duration_ms"] and eps[0]["duration_ms"] % 1000 == 0
    assert d["episodes_more"] is True            # a second season waits


async def test_series_detail_page_1_is_season_2(gateway):
    prov = vr.RuntimeSeriesProvider()
    d = await prov.detail("show:5537:" + vr.quote("Ana y los 7"), 1)
    assert str(d["season"]) == "2"
    assert d["episodes_more"] is False
    assert (await prov.detail("show:5537:x", 9))["episodes"] == []


async def test_episode_detail(gateway):
    prov = vr.RuntimeSeriesProvider()
    d = await prov.detail("ep:5537:1:1:5562")
    assert d["title"] == "T1 · E1 — Episodio 01"
    assert d["program"] == "Ana y los 7"


async def test_detail_unknown_raises(gateway):
    prov = vr.RuntimeMoviesProvider()
    with pytest.raises(LookupError):
        await prov.detail("bogus:123")


# ---- VOD playback -----------------------------------------------------------------

async def test_resolve_movie_master(gateway):
    prov = vr.RuntimeMoviesProvider()
    out = await prov.resolve("movie:29439:" + vr.quote("A la de Tres"))
    assert out["url"].startswith(
        "https://of5xi6lyjh.execute-api.us-west-2.amazonaws.com/dev/master.m3u8?payload=")
    assert "sign=" in out["url"]
    assert out["file"] == {"container": "hls"}
    assert out["title"] == "A la de Tres"        # the ficha rides along


async def test_resolve_show_first_episode(gateway):
    prov = vr.RuntimeSeriesProvider()
    out = await prov.resolve("show:5537:" + vr.quote("Ana y los 7"))
    assert "/dev/master.m3u8?payload=" in out["url"]
    assert out["title"].startswith("T1 · E1")    # resolved to the first episode


async def test_resolve_episode(gateway):
    prov = vr.RuntimeSeriesProvider()
    out = await prov.resolve("ep:5537:1:1:5562")
    assert "/dev/master.m3u8?payload=" in out["url"]


# ---- wiring -----------------------------------------------------------------------

def test_master_extraction_from_player_js():
    js = (FIX / "player_live.js").read_text()
    m = vr._HLS_URL_RE.search(js)
    assert m and m.group(1).startswith("https://stream.ads.ottera.tv/playlist.m3u8")
    js = (FIX / "player_vod.js").read_text()
    m = vr._HLS_URL_RE.search(js)
    assert m and "execute-api.us-west-2.amazonaws.com" in m.group(1)


def test_now_next_selection():
    segs = fix("epg_comedia.json")["objects"]
    now, nxt = vr._now_next(segs, now=EPG_NOW)
    # _now_next hands back the raw segment; the wire block (_listing) is what NFC-cleans
    assert unicodedata.normalize("NFC", now["name"]) == "El Genio Simón"
    assert unicodedata.normalize("NFC", nxt["name"]) == "El Partido Repartido"
    assert vr._now_next(segs, now=EPG_NOW + 10 ** 7) == (None, None)


def test_register_wires_everything():
    api = FakeApi()
    vr.register(api)
    assert [p.id for p in api.providers] == ["runtime_live", "runtime_movies", "runtime_series"]
    assert [p.media for p in api.providers] == ["tv", "movie", "show"]
    assert api.routers and api.routers[0].prefix == "/api/x-runtime"
    assert api.shutdowns


def test_manifest_is_a_browsable_source():
    # the va-pluto lesson: a navigable source ships WITHOUT capabilities.browse:false
    # and declares media on every provider (checked above).
    m = json.loads((Path(__file__).parent.parent / "va_runtime" / "manifest.json").read_text())
    caps = m.get("capabilities") or {}
    assert caps.get("browse", True) is not False
    assert m["domain"] == "va_runtime"


# ---- la casilla del plugin en «Seguir viendo» --------------------------------

def test_continue_watching_default_on_and_off(monkeypatch):
    import va_runtime as m
    prov = m.RuntimeMoviesProvider()
    monkeypatch.setattr(m, "_cfg", lambda: {})
    assert prov.continue_watching is True          # defecto: sí
    monkeypatch.setattr(m, "_cfg", lambda: {"continue_watching": "off"})
    assert prov.continue_watching is False         # el dueño dice no
    monkeypatch.setattr(m, "_cfg", lambda: {"continue_watching": "on"})
    assert prov.continue_watching is True

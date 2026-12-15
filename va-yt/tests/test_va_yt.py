"""va-yt tests: yt-dlp is mocked at the single seam (_extract), so these
run offline and instantly. They cover the contract: opaque refs, headers
that travel, the caches, the live flat listing and the HLS rewrite relay."""
import re
import time

import pytest

import vass_youtube as va


class FakeApi:
    def __init__(self, cfg=None):
        self.cfg = dict(cfg or {})
        self.providers = []
        self.routers = []
        self.startups = []
        self.shutdowns = []

    def add_provider(self, provider, timeout=15):
        self.providers.append((provider, timeout))

    def add_router(self, router):
        self.routers.append(router)

    def on_startup(self, fn):
        self.startups.append(fn)

    def on_shutdown(self, fn):
        self.shutdowns.append(fn)

    def config(self):
        return dict(self.cfg)

    def set_config(self, patch):
        self.cfg.update(patch)
        return self.cfg


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    va._cache.clear()
    va._hls_sessions.clear()
    va._api = None
    monkeypatch.delenv("VASS_PUBLIC_URL", raising=False)


def thumb(url, w):
    return {"url": url, "width": w}


FLAT_SEARCH = {
    "entries": [
        {"id": "qdfXYN5kMBY", "title": "Dune: Parte Tres | Tráiler Oficial",
         "duration": 169, "channel": "Warner Bros. Pictures España",
         "live_status": None,
         "thumbnails": [thumb("https://i.ytimg.com/a.jpg", 360),
                        thumb("https://i.ytimg.com/b.jpg", 720)]},
        {"id": "rFZHOHl-L8A", "title": "lofi hip hop radio",
         "duration": None, "channel": "Lofi Girl", "live_status": "is_live",
         "thumbnails": []},
    ],
}

LIVE_STREAMS = {
    "channel": "Lofi Girl",
    "thumbnails": [thumb("https://yt3.ggpht.com/avatar.jpg", 800)],
    "entries": [
        {"id": "rFZHOHl-L8A", "title": "lofi hip hop radio",
         "duration": None, "live_status": "is_live", "channel": "Lofi Girl"},
        {"id": "4t4AQ15yj1M", "title": "christmas lofi radio",
         "duration": None, "live_status": "is_live", "channel": "Lofi Girl"},
        {"id": "inmtIsvuLQ0", "title": "cozy winter mix",
         "duration": 3948, "live_status": "was_live", "channel": "Lofi Girl"},
    ],
}


class Extracts:
    """Records calls; answers each URL with a canned payload."""

    def __init__(self, answer=None):
        self.calls = []
        self.answer = answer or (lambda url, extra: FLAT_SEARCH)

    def __call__(self, url, extra=None):
        self.calls.append((url, extra or {}))
        return self.answer(url, extra or {})


def patch_extract(monkeypatch, answer=None):
    ex = Extracts(answer)
    monkeypatch.setattr(va, "_extract", ex)
    return ex


# ---- registration --------------------------------------------------------------

def test_register_providers_timeout_and_router():
    api = FakeApi()
    va.register(api)
    ids = [p.id for p, _ in api.providers]
    assert ids == ["youtube", "youtube_live"]
    assert all(t == 20 for _, t in api.providers)   # yt-dlp is not instant
    assert api.routers and api.startups and api.shutdowns
    live = next(p for p, _ in api.providers if p.id == "youtube_live")
    assert live.media == "tv"                       # the TV grid groups by it


# ---- search ----------------------------------------------------------------------

async def test_search_items_and_ytsearch_key(monkeypatch):
    va._api = FakeApi()
    ex = patch_extract(monkeypatch)
    items = await va.search_videos("tráiler Dune", 7)
    assert ex.calls[0][0] == "ytsearch7:tráiler Dune"
    assert ex.calls[0][1]["extract_flat"] == "in_playlist"
    assert [i["ref"] for i in items] == ["yt:qdfXYN5kMBY", "yt:rFZHOHl-L8A"]
    first = items[0]
    assert first["title"] == "Dune: Parte Tres | Tráiler Oficial"
    assert first["poster"] == "https://i.ytimg.com/b.jpg"      # the widest
    assert first["duration_ms"] == 169000
    assert first["channel"] == "Warner Bros. Pictures España"
    assert first["live"] is False
    assert items[1]["live"] is True                             # is_live
    assert items[1]["poster"].endswith("rFZHOHl-L8A/hqdefault.jpg")  # fallback


async def test_search_limit_slices(monkeypatch):
    va._api = FakeApi()
    many = {"entries": [{"id": f"vid{i}", "title": f"t{i}", "duration": 10}
                        for i in range(10)]}
    patch_extract(monkeypatch, lambda url, extra: many)
    assert len(await va.search_videos("x", 3)) == 3


async def test_search_safe_on_uses_results_page(monkeypatch):
    va._api = FakeApi({"safe_search": "on"})
    ex = patch_extract(monkeypatch)
    await va.search_videos("cardi b", 12)
    url, extra = ex.calls[0]
    assert url.startswith("https://www.youtube.com/results?search_query=")
    assert "sp=EgIQAQ%3D%3D" in url          # videos-only, no uncensoring
    assert extra["playlistend"] == 12        # don't page the whole internet


async def test_search_cache(monkeypatch):
    va._api = FakeApi()
    ex = patch_extract(monkeypatch)
    await va.search_videos("dune", 5)
    await va.search_videos("dune", 5)
    assert len(ex.calls) == 1


async def test_search_empty_query_does_nothing(monkeypatch):
    va._api = FakeApi()
    ex = patch_extract(monkeypatch)
    assert await va.search_videos("   ", 5) == []
    assert ex.calls == []


def test_pref_cookie():
    va._api = FakeApi({"search_language": "es", "safe_search": "on"})
    assert va._pref() == "hl=es&f2=8000000"
    va._api = FakeApi()
    assert va._pref() == ""


# ---- resolve ---------------------------------------------------------------------

async def test_resolve_vod_progressive_and_headers(monkeypatch):
    va._api = FakeApi()

    def answer(url, extra):
        assert "watch?v=qdfXYN5kMBY" in url
        return {"id": "qdfXYN5kMBY", "live_status": "not_live",
                "formats": [
                    {"format_id": "616", "ext": "mp4", "vcodec": "vp09",
                     "acodec": "none", "tbr": 4000, "url": "https://g/vonly.mp4"},
                    {"format_id": "18", "ext": "mp4", "vcodec": "avc1",
                     "acodec": "mp4a", "tbr": 411, "url": "https://g/x.mp4"},
                    {"format_id": "251", "ext": "webm", "vcodec": "none",
                     "acodec": "opus", "tbr": 160, "url": "https://g/a.webm"},
                ]}

    ex = patch_extract(monkeypatch, answer)
    r = await va.resolve_ref("yt:qdfXYN5kMBY")
    # the muxed mp4 wins: video-only 616 and audio-only 251 are not playable
    # as a single URL
    assert r["url"] == "https://g/x.mp4"
    # headers that travel: what the relay puts on every fetch
    assert r["headers"]["User-Agent"].startswith("Mozilla/5.0")
    assert r["headers"]["Referer"] == "https://www.youtube.com/"
    # cached: a second resolve does not re-extract
    await va.resolve_ref("yt:qdfXYN5kMBY")
    assert len(ex.calls) == 1


async def test_resolve_vod_falls_back_to_android_vr(monkeypatch):
    """Recent yt-dlp default clients stopped handing out progressive
    formats: the resolver retries with android_vr, which still does."""
    va._api = FakeApi()
    dash_only = {"id": "vidvid123", "live_status": "not_live",
                 "formats": [{"format_id": "616", "ext": "mp4",
                              "vcodec": "vp09", "acodec": "none",
                              "url": "https://g/vonly.mp4"}]}
    vr_ok = {"id": "vidvid123", "live_status": "not_live",
             "formats": [{"format_id": "18", "ext": "mp4", "vcodec": "avc1",
                          "acodec": "mp4a", "url": "https://g/prog.mp4"}]}
    answers = [dash_only, vr_ok]
    ex = patch_extract(monkeypatch, lambda url, extra: answers.pop(0))
    r = await va.resolve_ref("yt:vidvid123")
    assert r["url"] == "https://g/prog.mp4"
    assert len(ex.calls) == 2
    assert ex.calls[1][1]["extractor_args"]["youtube"]["player_client"] == ["android_vr"]


async def test_resolve_cache_expires(monkeypatch):
    va._api = FakeApi()
    n = {"i": 0}

    def answer(url, extra):
        n["i"] += 1
        return {"id": "vid123",
                "formats": [{"format_id": "18", "ext": "mp4", "vcodec": "avc1",
                             "acodec": "mp4a", "url": "https://g/x.mp4"}]}

    patch_extract(monkeypatch, answer)
    await va.resolve_ref("yt:vid123")
    key = next(iter(va._cache))
    va._cache[key] = (time.monotonic() - 1, va._cache[key][1])  # past the TTL
    await va.resolve_ref("yt:vid123")
    assert n["i"] == 2


async def test_resolve_ref_is_opaque():
    for bad in ("vod:123", "yt:", "yt:not!valid", "", "yt:waytoolongwaytoolongx"):
        with pytest.raises(LookupError):
            await va.resolve_ref(bad)


LIVE_INFO = {
    "id": "rFZHOHl-L8A", "title": "lofi hip hop radio",
    "live_status": "is_live", "is_live": True,
    "requested_formats": [
        {"format_id": "270", "url": "https://manifest.googlevideo.com/v.m3u8",
         "manifest_url": "https://manifest.googlevideo.com/master.m3u8"},
        {"format_id": "234", "url": "https://manifest.googlevideo.com/a.m3u8",
         "manifest_url": "https://manifest.googlevideo.com/master.m3u8"},
    ],
}


async def test_resolve_live_goes_through_own_relay(monkeypatch):
    monkeypatch.setenv("VASS_PUBLIC_URL", "http://va.test:8099")
    patch_extract(monkeypatch, lambda url, extra: LIVE_INFO)
    r = await va.resolve_ref("yt:rFZHOHl-L8A")
    assert r["url"].startswith(
        "http://va.test:8099/api/x-yt/hls/rFZHOHl-L8A/")
    assert r["url"].endswith("/master.m3u8")
    tok = r["url"].split("/")[7]
    assert va._hls_sessions[tok][1] == "https://manifest.googlevideo.com/master.m3u8"


async def test_resolve_live_without_public_url_is_honest(monkeypatch):
    patch_extract(monkeypatch, lambda url, extra: LIVE_INFO)
    with pytest.raises(LookupError, match="VASS_PUBLIC_URL"):
        await va.resolve_ref("yt:rFZHOHl-L8A")


# ---- live channels ------------------------------------------------------------------

async def test_live_listing_flat_streams(monkeypatch):
    va._api = FakeApi({"channels": "@LofiGirl, https://www.youtube.com/@NHK/world"})
    ex = patch_extract(monkeypatch, lambda url, extra: LIVE_STREAMS)
    items = await va.live_items()
    # both channels hit the /streams tab flat
    assert all(u.endswith("/streams") for u, _ in ex.calls)
    assert all(x["extract_flat"] == "in_playlist" for _, x in ex.calls)
    # only the is_live entries survive — and the same video on both fake
    # channels is listed once (dedup by ref)
    assert len(items) == 2
    it = items[0]
    assert it["ref"] == "yt:rFZHOHl-L8A"
    assert it["live"] is True
    assert it["channel"] == "Lofi Girl"
    assert it["title"] == "Lofi Girl · lofi hip hop radio"
    assert it["epg"]["now"]["titulo"] == "lofi hip hop radio"   # the "now"
    assert it["poster"] == "https://yt3.ggpht.com/avatar.jpg"   # channel art


async def test_live_listing_cached(monkeypatch):
    va._api = FakeApi({"channels": "@LofiGirl"})
    ex = patch_extract(monkeypatch, lambda url, extra: LIVE_STREAMS)
    await va.live_items()
    await va.live_items()
    assert len(ex.calls) == 1


async def test_live_search_and_browse_offset(monkeypatch):
    va._api = FakeApi({"channels": "@LofiGirl"})
    patch_extract(monkeypatch, lambda url, extra: LIVE_STREAMS)
    prov = va.YoutubeLiveProvider()
    assert len(await prov.search("lofi", 10)) == 2
    assert await prov.search("lofi", 1) == (await prov.search("lofi", 10))[:1]
    assert await prov.search("pepe", 10) == []
    page = await prov.browse(None, 1, 1)     # contract: offset is 3rd positional
    assert len(page) == 1


def test_channel_config_parsing():
    va._api = FakeApi({"channels": (
        "@LofiGirl, https://www.youtube.com/@NHK/live, "
        "https://www.youtube.com/channel/UCJ6td3C9QlGpB2UvCP3BtLQ, "
        "UCJ6td3C9QlGpB2UvCP3BtLQ")})
    urls = va._channels_cfg()
    assert urls == [
        "https://www.youtube.com/@LofiGirl/streams",
        "https://www.youtube.com/@NHK/streams",
        "https://www.youtube.com/channel/UCJ6td3C9QlGpB2UvCP3BtLQ/streams",
    ]


# ---- the live HLS relay ---------------------------------------------------------------

MASTER = """#EXTM3U
#EXT-X-MEDIA:URI="https://manifest.googlevideo.com/audio/1.m3u8",TYPE=AUDIO
#EXT-X-STREAM-INF:BANDWIDTH=1000
https://manifest.googlevideo.com/video/1.m3u8
"""

MEDIA = """#EXTM3U
#EXT-X-TARGETDURATION:5
#EXTINF:5.0,
https://rr7.googlevideo.com/seg1.ts
#EXTINF:5.0,
https://rr7.googlevideo.com/seg2.ts
"""


def test_hls_rewrite_every_url_travels():
    text = va._rewrite_hls(MASTER, "vid1", "tok1",
                           "https://manifest.googlevideo.com/master.m3u8")
    assert "/api/x-yt/hls/vid1/tok1/seg?u=" in text
    assert "https://manifest.googlevideo.com/video" not in text
    # the URI= attribute and the bare variant line both went through
    assert text.count("/api/x-yt/hls/vid1/tok1/seg") == 2
    # and the original URL comes back out of the opaque u=
    u = re.search(r"seg\?u=([\w-]+)", text).group(1)
    assert va._unb64u(u) == "https://manifest.googlevideo.com/audio/1.m3u8"


def test_seg_host_guard():
    assert va._seg_ok_host("https://manifest.googlevideo.com/x")
    assert va._seg_ok_host("https://rr7---sn-gqn.googlevideo.com/seg.ts")
    assert not va._seg_ok_host("https://evil.com/googlevideo.com")
    assert not va._seg_ok_host("https://googlevideo.com.evil.com/x")
    assert not va._seg_ok_host("https://youtube.com/watch")

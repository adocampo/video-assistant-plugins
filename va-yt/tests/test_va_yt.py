"""va-yt tests: yt-dlp is mocked at the single seam (_extract), so these
run offline and instantly. They cover the contract: opaque refs, headers
that travel, the caches, the live flat listing, the HLS rewrite relay and
the VOD relay that normalizes ranges for the dumb players."""
import asyncio
import json
import re
import sys
import time
import types
from pathlib import Path

import pytest
from fastapi import HTTPException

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
    va._vod_sessions.clear()
    va._tv_walks.clear()
    va._tv_walk_locks.clear()
    va._recent_watched.clear()
    va._api = None
    va._login_flow = None
    va._login_error = ""
    monkeypatch.delenv("VASS_PUBLIC_URL", raising=False)

    # offline by default: any HTTP that a test forgot to stub is a bug, not
    # a silent call to Google. Tests that want a client patch _http themselves.
    def _no_net():
        raise RuntimeError("offline test: no real HTTP allowed")
    monkeypatch.setattr(va, "_http", _no_net)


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
    assert ids == ["youtube", "youtube_live", "youtube_subs",
                   "youtube_wlater", "youtube_history", "youtube_sugeridos",
                   "youtube_playlists", "youtube_liked", "youtube_continue"]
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
    assert va._hls_sessions[tok]["master"] \
        == "https://manifest.googlevideo.com/master.m3u8"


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
    assert "/api/x-yt/hls/vid1/tok1/seg.m3u8?u=" in text
    assert "https://manifest.googlevideo.com/video" not in text
    # the URI= attribute and the bare variant line both went through
    assert text.count("/api/x-yt/hls/vid1/tok1/seg.m3u8") == 2
    # and the original URL comes back out of the opaque u=
    u = re.search(r"seg\.m3u8\?u=([\w-]+)", text).group(1)
    assert va._unb64u(u) == "https://manifest.googlevideo.com/audio/1.m3u8"


def test_seg_url_carries_the_origin_extension():
    """The core's remux ffmpeg refuses extension-less segments; the seg path
    mirrors the origin's extension (.php fragments ride as .m4s)."""
    assert va._seg_url("v", "t", "https://rr7.googlevideo.com/file/seg.ts") \
        .startswith("/api/x-yt/hls/v/t/seg.ts?u=")
    assert "/seg.m4s?u=" in va._seg_url("v", "t", "https://rr7.g/seg.init.php")
    assert "/seg.bin?u=" in va._seg_url("v", "t", "https://rr7.g/noext")


def test_seg_host_guard():
    assert va._seg_ok_host("https://manifest.googlevideo.com/x")
    assert va._seg_ok_host("https://rr7---sn-gqn.googlevideo.com/seg.ts")
    assert not va._seg_ok_host("https://evil.com/googlevideo.com")
    assert not va._seg_ok_host("https://googlevideo.com.evil.com/x")
    assert not va._seg_ok_host("https://youtube.com/watch")


# ---- live listing: nothing invented, nothing duplicated ----------------------------------

async def test_live_no_channels_contributes_nothing(monkeypatch):
    """The owner's rule: with no channels configured, youtube_live adds
    ZERO items — it must not even touch yt-dlp."""
    va._api = FakeApi({})
    ex = patch_extract(monkeypatch, lambda url, extra: LIVE_STREAMS)
    assert await va.live_items() == []
    prov = va.YoutubeLiveProvider()
    assert await prov.search("lofi", 10) == []
    assert await prov.browse("lofi", 10) == []
    assert await prov.browse(None, 10) == []
    assert ex.calls == []


async def test_live_listing_dedupes_by_video_id(monkeypatch):
    """The flat playlist can hand the same live several times (variants of
    one stream): one entry per video_id, no matter how many times it comes."""
    va._api = FakeApi({"channels": "@LofiGirl"})
    dup = {"channel": "Lofi Girl", "entries": [
        {"id": "rFZHOHl-L8A", "title": "lofi hip hop radio", "duration": None,
         "live_status": "is_live", "channel": "Lofi Girl"},
        {"id": "rFZHOHl-L8A", "title": "lofi hip hop radio (variant)",
         "duration": None, "live_status": "is_live", "channel": "Lofi Girl"},
        {"id": "4t4AQ15yj1M", "title": "christmas lofi radio", "duration": None,
         "live_status": "is_live", "channel": "Lofi Girl"},
    ]}
    patch_extract(monkeypatch, lambda url, extra: dup)
    items = await va.live_items()
    assert [i["ref"] for i in items] == ["yt:rFZHOHl-L8A", "yt:4t4AQ15yj1M"]


# ---- the VOD relay: ranges the dumb players can send -------------------------------------

async def test_resolve_vod_rides_the_own_relay(monkeypatch):
    """With a public URL, VOD resolves to the plugin's own endpoint (the
    device carries no headers and googlevideo 403s its open-ended ranges);
    the origin URL and its size live in the session."""
    monkeypatch.setenv("VASS_PUBLIC_URL", "http://va.test:8099")
    patch_extract(monkeypatch, lambda url, extra: {
        "id": "qdfXYN5kMBY", "live_status": "not_live",
        "formats": [{"format_id": "18", "ext": "mp4", "vcodec": "avc1",
                     "acodec": "mp4a", "url": "https://v.googlevideo.com/x.mp4",
                     "filesize": 12345}]})
    r = await va.resolve_ref("yt:qdfXYN5kMBY")
    assert r["url"].startswith("http://va.test:8099/api/x-yt/vod/qdfXYN5kMBY/")
    assert r["url"].endswith("/media.mp4")
    assert r["headers"] == {}          # the relay carries UA/Referer itself
    tok = r["url"].split("/")[7]
    ent = va._vod_sessions[tok]
    assert ent["url"] == "https://v.googlevideo.com/x.mp4"
    # yt-dlp's filesize is a lie we won't bet a range on: the size starts
    # unknown and the endpoint probes the truth (bytes=0-0) once
    assert ent["size"] is None


async def test_resolve_vod_without_public_url_falls_back_to_origin(monkeypatch):
    va._api = FakeApi()
    patch_extract(monkeypatch, lambda url, extra: {
        "id": "vidvid123", "live_status": "not_live",
        "formats": [{"format_id": "18", "ext": "mp4", "vcodec": "avc1",
                     "acodec": "mp4a", "url": "https://g/x.mp4"}]})
    r = await va.resolve_ref("yt:vidvid123")
    assert r["url"] == "https://g/x.mp4"
    assert r["headers"]["Referer"] == "https://www.youtube.com/"


def test_bounded_range_normalization():
    assert va._bounded_range("bytes=0-999", 1000) == (0, 999)
    assert va._bounded_range("bytes=500-", 1000) == (500, 999)
    assert va._bounded_range("bytes=-100", 1000) == (900, 999)
    assert va._bounded_range(None, 1000) == (0, 999)
    assert va._bounded_range("bytes=2000-", 1000) == (999, 999)
    assert va._range_is_bounded("bytes=0-999") is True
    assert va._range_is_bounded("bytes=0-") is False
    assert va._range_is_bounded("bytes=-99") is False
    assert va._range_is_bounded(None) is False


class FakeUp:
    def __init__(self, status=206, headers=None, chunks=(b"x",), text=None):
        self.status_code = status
        self.headers = headers or {}
        self._chunks = list(chunks)
        self.closed = False
        self.text = (text if text is not None
                     else b"".join(self._chunks).decode("utf-8", "replace"))
        self.content = self.text.encode("utf-8")

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    async def aiter_bytes(self, n=0):
        for c in self._chunks:
            yield c

    async def aclose(self):
        self.closed = True


class FakeClient:
    """Answers googlevideo-style: only bounded ranges exist (206 +
    Content-Range); a probe of one byte reveals the total."""

    def __init__(self, size=1000):
        self.size = size
        self.requests = []
        self.is_closed = True   # forces _http() users to take the fake

    def build_request(self, method, url, headers=None):
        return (method, url, dict(headers or {}))

    async def send(self, req, stream=False):
        method, url, headers = req
        self.requests.append((url, headers))
        m = re.fullmatch(r"bytes=(\d+)-(\d+)", headers.get("Range") or "")
        if not m:
            return FakeUp(403, {})
        s, e = int(m.group(1)), int(m.group(2))
        n = e - s + 1
        return FakeUp(206, {"content-range": f"bytes {s}-{e}/{self.size}",
                            "content-length": str(n)}, [b"y" * min(n, 4096)])

    async def get(self, url, headers=None):
        self.requests.append((url, dict(headers or {})))
        return FakeUp(206, {"content-range": f"bytes 0-0/{self.size}"})


def _req(headers=None, method="GET"):
    return types.SimpleNamespace(headers=headers or {}, method=method)


def _vod_session(size=1000):
    tok = "toktoktoktoktok"
    va._vod_sessions[tok] = {"vid": "v1",
                             "url": "https://v.googlevideo.com/x.mp4",
                             "size": size, "ts": time.monotonic()}
    return tok


async def test_vod_relay_open_range_becomes_bounded(monkeypatch):
    """ffmpeg/ExoPlayer ask for bytes=0- and googlevideo 403s that: the
    relay must ask the origin for a bounded range and hand back a 206."""
    tok = _vod_session()
    fake = FakeClient(size=1000)
    monkeypatch.setattr(va, "_http", lambda: fake)
    r = await va.vod_media("v1", tok, "mp4", _req({"range": "bytes=0-"}))
    assert r.status_code == 206
    assert fake.requests[-1][1]["Range"] == "bytes=0-999"
    assert r.headers["content-range"] == "bytes 0-999/1000"
    assert r.headers["content-length"] == "1000"
    # the UA/Referer die at the relay: they went to the origin
    assert fake.requests[-1][1]["Referer"] == "https://www.youtube.com/"


async def test_vod_relay_no_range_is_a_plain_200(monkeypatch):
    tok = _vod_session()
    fake = FakeClient(size=1000)
    monkeypatch.setattr(va, "_http", lambda: fake)
    r = await va.vod_media("v1", tok, "mp4", _req())
    assert r.status_code == 200
    assert r.headers["content-length"] == "1000"
    assert "content-range" not in r.headers
    assert fake.requests[-1][1]["Range"] == "bytes=0-999"


async def test_vod_relay_bounded_range_passes_through(monkeypatch):
    tok = _vod_session()
    fake = FakeClient(size=1000)
    monkeypatch.setattr(va, "_http", lambda: fake)
    r = await va.vod_media("v1", tok, "mp4", _req({"range": "bytes=10-19"}))
    assert r.status_code == 206
    assert fake.requests[-1][1]["Range"] == "bytes=10-19"
    assert r.headers["content-range"] == "bytes 10-19/1000"


async def test_vod_relay_probes_size_when_unknown(monkeypatch):
    tok = _vod_session(size=None)
    fake = FakeClient(size=1000)
    monkeypatch.setattr(va, "_http", lambda: fake)
    r = await va.vod_media("v1", tok, "mp4", _req({"range": "bytes=500-"}))
    assert r.status_code == 206
    assert fake.requests[0][1]["Range"] == "bytes=0-0"      # the probe
    assert fake.requests[-1][1]["Range"] == "bytes=500-999"
    assert va._vod_sessions[tok]["size"] == 1000           # remembered


async def test_vod_relay_session_guard():
    tok = _vod_session()
    with pytest.raises(Exception):   # HTTPException 404
        await va.vod_media("other", tok, "mp4", _req())
    with pytest.raises(Exception):
        await va.vod_media("v1", "nope", "mp4", _req())


async def test_vod_relay_head_is_polite(monkeypatch):
    tok = _vod_session()
    r = await va.vod_media("v1", tok, "mp4", _req(method="HEAD"))
    assert r.status_code == 200


async def test_vod_relay_stitches_big_spans(monkeypatch):
    """googlevideo caps one Range at ~2-4 MB: a whole-file request must be
    stitched from VOD_CHUNK fetches upstream, one honest body downstream."""
    tok = _vod_session(size=1000)
    fake = FakeClient(size=1000)
    monkeypatch.setattr(va, "_http", lambda: fake)
    monkeypatch.setattr(va, "VOD_CHUNK", 400)
    r = await va.vod_media("v1", tok, "mp4", _req({"range": "bytes=0-"}))
    assert r.status_code == 206
    body = b"".join([c async for c in r.body_iterator])
    assert len(body) == 1000
    assert [h["Range"] for _, h in fake.requests] == [
        "bytes=0-399", "bytes=400-799", "bytes=800-999"]
    assert r.headers["content-range"] == "bytes 0-999/1000"


class FlakyClient(FakeClient):
    """403s the first ``fails`` requests (Google's throttle), then behaves."""

    def __init__(self, size=1000, fails=2):
        super().__init__(size)
        self.fails = fails

    async def send(self, req, stream=False):
        if self.fails > 0:
            self.fails -= 1
            self.requests.append((req[1], req[2]))
            return FakeUp(403, {})
        return await super().send(req, stream)


async def test_vod_relay_backs_off_on_throttle(monkeypatch):
    """A 403 is often a token bucket refilling: the relay retries the same
    Range once with backoff before it gives the device a 502. The FIRST
    chunk is strict (owner's rule, 2026-12-15): a device frozen at 00:00
    eating backoffs is worse than an honest error in ~6 s."""
    tok = _vod_session()
    fake = FlakyClient(size=1000, fails=1)
    monkeypatch.setattr(va, "_http", lambda: fake)

    async def no_sleep(_):
        return None
    monkeypatch.setattr(va.asyncio, "sleep", no_sleep)
    r = await va.vod_media("v1", tok, "mp4", _req({"range": "bytes=0-"}))
    assert r.status_code == 206
    assert fake.fails == 0          # the 403 was eaten, then the chunk came


async def test_vod_relay_first_chunk_fails_fast(monkeypatch):
    """Two 403s on the first chunk: 502 with the friendly message, no
    forty-second silent backoff while the device stares at 00:00."""
    tok = _vod_session()
    fake = FlakyClient(size=1000, fails=2)
    monkeypatch.setattr(va, "_http", lambda: fake)

    async def no_sleep(_):
        return None
    monkeypatch.setattr(va.asyncio, "sleep", no_sleep)
    with pytest.raises(HTTPException) as ei:
        await va.vod_media("v1", tok, "mp4", _req({"range": "bytes=0-"}))
    assert ei.value.status_code == 502
    assert "Google" in str(ei.value.detail)


# ---- resolve metadata + honest tracks (owner: the device must show WHAT) --------

VOD_INFO = {"id": "vid123", "live_status": "not_live",
            "title": "Charisteas #196", "duration": 1446,
            "thumbnails": [{"url": "https://i.ytimg.com/max.jpg", "width": 1280}],
            "formats": [{"format_id": "18", "ext": "mp4", "vcodec": "avc1",
                         "acodec": "mp4a", "tbr": 411, "url": "https://g/x.mp4"}]}

SUBS_MANUAL = {"es-ES": [{"ext": "json3", "url": "https://tt/x.json3"},
                         {"ext": "vtt", "url": "https://tt/es.vtt"}]}
SUBS_AUTO = {c: [{"ext": "vtt", "url": f"https://tt/{c}.vtt"}]
             for c in ("es-ES", "en", "ab", "aa", "af")}


async def test_resolve_carries_metadata_and_honest_tracks(monkeypatch):
    """The core re-sends title/thumb/duration to dumb devices: the resolve
    must carry them, and announce the tracks per the contract (top-level
    audio/subs) — the honest truth: one muxed audio, manual subs first,
    only the automatic ones worth showing."""
    va._api = FakeApi()
    monkeypatch.setenv("VASS_PUBLIC_URL", "http://srv:8099")
    patch_extract(monkeypatch, lambda url, extra: dict(
        VOD_INFO, subtitles=SUBS_MANUAL, automatic_captions=SUBS_AUTO))
    r = await va.resolve_ref("yt:vid123")
    assert r["title"] == "Charisteas #196"
    assert r["thumb"] == "https://i.ytimg.com/max.jpg"
    assert r["duration"] == 1446
    assert len(r["audio"]) == 1 and r["audio"][0]["default"] is True
    # es-ES manual wins (the auto of the same code doesn't repeat); the
    # auto list is filtered to the languages a human can choose
    assert [s["name"] for s in r["subs"]] == ["Español", "Auto · English"]
    tok = next(iter(va._vod_sessions))
    assert va._vod_sessions[tok]["subs"] == ["https://tt/es.vtt",
                                             "https://tt/en.vtt"]
    assert r["subs"][0]["vtt"] == \
        f"http://srv:8099/api/x-yt/vod/vid123/{tok}/subs/0.vtt"


async def test_resolve_no_subs_announces_empty(monkeypatch):
    """Empty-honest when the video truly has no subtitles — and only then."""
    va._api = FakeApi()
    patch_extract(monkeypatch, lambda url, extra: dict(VOD_INFO))
    r = await va.resolve_ref("yt:vid123")
    assert r["subs"] == []


# ---- sidecar VTT: no overlapping cues, no per-cue positioning -------------------------

# the shape YouTube's timedtext hands for automatic captions: every cue
# carries the TV player's own positioning and stays open into the next
# one (the teleprompter of the owner's 18-dic capture)
YT_AUTO_VTT = """WEBVTT
Kind: captions
Language: es

1
00:00:00.480 --> 00:00:03.989 align:start position:0%
Hola a todos

2
00:00:02.989 --> 00:00:06.489 align:start position:0% line:78%
hoy montamos un Sonoff

3
00:00:05.989 --> 00:00:08.000 vertical:rl region:banner
en menos de diez minutos
"""


def _vtt_cues(text):
    """(start, end, text) per cue, straight from the served file."""
    out, blocks = [], re.split(r"\n\s*\n", text.strip())
    for b in blocks[1:]:
        lines = b.splitlines()
        ti = next((k for k, ln in enumerate(lines) if "-->" in ln), None)
        if ti is None:
            continue
        a, _, rest = lines[ti].partition(" --> ")
        end = rest.split()[0]
        out.append((va._vtt_ts_secs(a), va._vtt_ts_secs(end),
                    "\n".join(lines[ti + 1:])))
    return out


def test_normalize_vtt_never_leaves_two_cues_active():
    out = _vtt_cues(va._normalize_vtt(YT_AUTO_VTT))
    assert len(out) == 3
    for (_s0, e0, _t0), (s1, _e1, _t1) in zip(out, out[1:]):
        assert e0 <= s1          # cue N closes where N+1 opens
    assert out[0][1] == 2.989 and out[1][1] == 5.989   # clipped to the next open
    assert out[2][1] == 8.000                          # the last one keeps its close


def test_normalize_vtt_strips_every_per_cue_positioning():
    out = va._normalize_vtt(YT_AUTO_VTT)
    for ln in out.splitlines():
        if "-->" in ln:
            assert ln.split("-->")[1].strip().split()[-1].startswith("00:"), ln
            for flag in ("align", "position", "line", "vertical", "region"):
                assert f"{flag}:" not in ln


def test_normalize_vtt_keeps_header_text_and_cue_count():
    out = va._normalize_vtt(YT_AUTO_VTT)
    assert out.startswith("WEBVTT\nKind: captions\nLanguage: es")
    cues = _vtt_cues(out)
    assert len(cues) == 3                              # same number of phrases…
    assert [c[2] for c in cues] == ["Hola a todos",
                                    "hoy montamos un Sonoff",
                                    "en menos de diez minutos"]   # …same text


def test_normalize_vtt_keeps_multiline_cues_and_ids():
    src = ("WEBVTT\n\nold-id\n00:00:01.000 --> 00:00:04.000 align:start\n"
           "línea una\nlínea dos\n\n00:00:03.000 --> 00:00:05.000\nsiguiente\n")
    out = va._normalize_vtt(src)
    cues = _vtt_cues(out)
    assert cues[0][2] == "línea una\nlínea dos"       # the roll-up text stays whole
    assert "old-id" in out                              # cue ids ride along
    assert cues[0][1] == 3.000                          # clipped to the next open


def test_normalize_vtt_passes_non_vtt_through():
    assert va._normalize_vtt("not a subtitle file\nat all\n") == \
        "not a subtitle file\nat all\n"


def test_normalize_vtt_is_idempotent():
    once = va._normalize_vtt(YT_AUTO_VTT)
    assert va._normalize_vtt(once) == once


def test_normalize_vtt_kills_the_timedtext_rollup_echo():
    """The real timedtext shape (live file, 18-dic): preview cues open
    with the previous phrase as their first line and add the new one
    below (roll-up), and a 10 ms final cue commits it. The echo line IS
    the teleprompter of the capture — it goes; the cue count and every
    phrase stay, and the padded single-space lines die with it."""
    src = ("WEBVTT\nKind: captions\nLanguage: es\n\n"
           "00:00:00.000 --> 00:00:02.190 align:start position:0%\n \n"
           "Muchas veces me preguntáis\n\n"
           "00:00:02.190 --> 00:00:02.200 align:start position:0%\n"
           "Muchas veces me preguntáis\n \n\n"
           "00:00:02.200 --> 00:00:04.510 align:start position:0%\n"
           "Muchas veces me preguntáis\nquiero domotizar una luz\n\n"
           "00:00:04.510 --> 00:00:04.520 align:start position:0%\n"
           "quiero domotizar una luz\n")
    cues = _vtt_cues(va._normalize_vtt(src))
    assert len(cues) == 4                              # cue count untouched
    assert cues[0][2] == "Muchas veces me preguntáis"  # the ' ' padding dies
    assert cues[2][2] == "quiero domotizar una luz"    # echo gone: one line
    assert cues[3][2] == "quiero domotizar una luz"    # the final cue keeps it


async def test_serve_sub_serves_the_normalized_track(monkeypatch):
    """The sidecar endpoint is where the fix rides: what the <track> gets
    has no overlaps and no positioning, whatever the origin served."""
    class Resp:
        status_code = 200
        content = YT_AUTO_VTT.encode()
        def raise_for_status(self): pass
    class TT:
        async def get(self, url, headers=None):
            return Resp()
    monkeypatch.setattr(va, "_http", lambda: TT())
    resp = await va._serve_sub({"subs": ["https://tt/es.vtt"]}, "0")
    body = resp.body.decode()
    assert body.startswith("WEBVTT")
    cues = _vtt_cues(body)
    assert len(cues) == 3
    for (_s0, e0, _t0), (s1, _e1, _t1) in zip(cues, cues[1:]):
        assert e0 <= s1
    assert "position:" not in body and "align:" not in body


async def test_resolve_live_announces_title_and_thumb(monkeypatch):
    """Directos too: the device shows the live's own title and poster."""
    va._api = FakeApi()
    monkeypatch.setenv("VASS_PUBLIC_URL", "http://srv:8099")
    patch_extract(monkeypatch, lambda url, extra: {
        "id": "live123", "live_status": "is_live", "is_live": True,
        "title": "lofi hip hop radio", "duration": None,
        "thumbnails": [{"url": "https://i.ytimg.com/live.jpg", "width": 720}],
        "formats": [], "manifest_url": "https://g/master.m3u8"})
    r = await va.resolve_ref("yt:live123")
    assert r["title"] == "lofi hip hop radio"
    assert r["thumb"] == "https://i.ytimg.com/live.jpg"
    assert r["duration"] == 0
    assert r["url"].endswith("/master.m3u8")
    assert "subs" not in r            # live: the core probes the master itself


# ---- VTT sidecar through the relay -----------------------------------------------

class VttClient(FakeClient):
    """get() answers like Google's timedtext: a WebVTT body."""

    async def get(self, url, headers=None):
        self.requests.append((url, dict(headers or {})))
        return FakeUp(200, {}, text="WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nhola")


async def test_vod_subs_sidecar(monkeypatch):
    tok = _vod_session()
    va._vod_sessions[tok]["subs"] = ["https://tt/es.vtt"]
    fake = VttClient(size=1000)
    monkeypatch.setattr(va, "_http", lambda: fake)
    r = await va.vod_subs("v1", tok, "0")
    assert r.status_code == 200
    assert "WEBVTT" in r.body.decode()
    # the timedtext origin needs the headers the browser can't put on a <track>
    assert fake.requests[-1][1]["Referer"] == "https://www.youtube.com/"
    with pytest.raises(HTTPException):
        await va.vod_subs("v1", tok, "1")       # no such track
    with pytest.raises(HTTPException):
        await va.vod_subs("v1", "expiredtok", "0")


# ---- seek: a jump is just another Range -------------------------------------------

async def test_vod_relay_seek_from_midfile_offset(monkeypatch):
    """After 2 min of viewing the device's player jumps: bounded or
    open-ended, the relay stitches from wherever the jump landed."""
    tok = _vod_session(size=1000)
    fake = FakeClient(size=1000)
    monkeypatch.setattr(va, "_http", lambda: fake)
    r = await va.vod_media("v1", tok, "mp4", _req({"range": "bytes=500-999"}))
    assert r.status_code == 206
    assert fake.requests[-1][1]["Range"] == "bytes=500-999"
    assert r.headers["content-range"] == "bytes 500-999/1000"
    # ffmpeg-style open-ended jump: the cached size bounds it
    r = await va.vod_media("v1", tok, "mp4", _req({"range": "bytes=400-"}))
    assert r.status_code == 206
    assert fake.requests[-1][1]["Range"] == "bytes=400-999"
    assert r.headers["content-range"] == "bytes 400-999/1000"


# ---- the dumb-device seek: ?start= cuts through ffmpeg ----------------------------

class FakeStdout:
    def __init__(self, chunks):
        self._chunks = list(chunks)

    async def read(self, n):
        return self._chunks.pop(0) if self._chunks else b""


class FakeProc:
    def __init__(self, chunks=(b"TSdata",)):
        self.stdout = FakeStdout(chunks)
        self.returncode = None

    def kill(self):
        self.returncode = -9

    async def wait(self):
        return self.returncode


async def test_vod_cut_seeks_the_relaunch(monkeypatch):
    """A dumb device can't jump: the bar relaunches the same URL with
    ?start=N and the relay cuts — ffmpeg index-seek, copy, TS out."""
    monkeypatch.setenv("VASS_PUBLIC_URL", "http://srv:8099")
    tok = _vod_session()
    seen = {}
    proc = FakeProc()

    async def fake_exec(*cmd, stdout=None, stderr=None):
        seen["cmd"] = list(cmd)
        return proc
    monkeypatch.setattr(va.asyncio, "create_subprocess_exec", fake_exec)
    r = await va.vod_media("v1", tok, "mp4", _req(), start=120)
    assert r.status_code == 200
    assert r.media_type == "video/mp2t"
    cmd = seen["cmd"]
    assert cmd[cmd.index("-ss") + 1] == "120"      # before -i: index seek
    assert "copy" in cmd and "mpegts" in cmd       # no re-encode
    # ffmpeg reads the file through this very relay over loopback (the box
    # can't hairpin to its own LAN IP), without a start of its own
    assert cmd[cmd.index("-i") + 1] == \
        f"http://127.0.0.1:8099/api/x-yt/vod/v1/{tok}/media.mp4"
    assert b"".join([c async for c in r.body_iterator]) == b"TSdata"


async def test_vod_cut_without_ffmpeg_is_honest(monkeypatch):
    monkeypatch.setenv("VASS_PUBLIC_URL", "http://srv:8099")
    tok = _vod_session()

    async def boom(*a, **k):
        raise FileNotFoundError("ffmpeg")
    monkeypatch.setattr(va.asyncio, "create_subprocess_exec", boom)
    with pytest.raises(HTTPException) as e:
        await va.vod_media("v1", tok, "mp4", _req(), start=120)
    assert e.value.status_code == 502


def test_pace_sleep_matches_the_bitrate():
    """The stitching must look like a browser tab, not a download: ~2x the
    stream's own bitrate (Google's bucket punishes the greedy burst)."""
    ent = {"size": 89_000_000, "duration": 1446}      # itag-18: ~61 KB/s
    assert 16 < va._pace_sleep(ent) < 18              # 2 MB / 123 KB/s ≈ 17 s
    assert va._pace_sleep({}) == 1.0                  # unknown: patient default
    assert va._pace_sleep({"size": 20_000_000, "duration": 10}) == 1.0  # floor


# ---- VOD goes HLS-first (the shape Google never throttles) ------------------------

HLS_INFO = {"id": "vidhls", "live_status": "not_live",
            "title": "Con HLS", "duration": 600,
            "formats": [
                {"format_id": "18", "ext": "mp4", "vcodec": "avc1",
                 "acodec": "mp4a", "tbr": 411, "url": "https://g/x.mp4"},
                {"format_id": "247", "ext": "mp4", "vcodec": "avc1",
                 "acodec": "none", "protocol": "m3u8_native",
                 "manifest_url": "https://manifest.googlevideo.com/m.m3u8"},
                {"format_id": "140", "ext": "m4a", "vcodec": "none",
                 "acodec": "mp4a", "protocol": "m3u8_native",
                 "manifest_url": "https://manifest.googlevideo.com/m.m3u8"},
            ]}


async def test_resolve_vod_prefers_hls_master(monkeypatch):
    """The stitched progressive mp4 dies at ~3-4 MB (Google cuts the giant
    file by Range, web included); the HLS master — short segments at
    browser pace — is what a tab plays and what the bucket never punishes."""
    va._api = FakeApi()
    monkeypatch.setenv("VASS_PUBLIC_URL", "http://srv:8099")
    patch_extract(monkeypatch, lambda url, extra: dict(
        HLS_INFO, subtitles=SUBS_MANUAL))
    r = await va.resolve_ref("yt:vidhls")
    assert r["url"].endswith("/master.m3u8")
    assert r["title"] == "Con HLS" and r["duration"] == 600
    # the master announces its own audio renditions: the resolve only fills
    # the subs gap, sidecar VTT through the hls session
    assert "audio" not in r
    assert "/hls/" in r["subs"][0]["vtt"] and r["subs"][0]["vtt"].endswith("/subs/0.vtt")
    tok = next(iter(va._hls_sessions))
    assert va._hls_sessions[tok]["vod"] is True
    assert va._hls_sessions[tok]["subs"] == ["https://tt/es.vtt"]


MASTER_TEXT = """#EXTM3U
#EXT-X-INDEPENDENT-SEGMENTS
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="low",URI="https://m/aud.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=1200000,CODECS="avc1.4d401f,mp4a.40.2",AUDIO="a"
https://m/v720.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=9000000,CODECS="vp09.00.40.08,mp4a.40.2",AUDIO="a"
https://m/v1080vp9.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=600000,CODECS="avc1.4d401e,mp4a.40.2",AUDIO="a"
https://m/v360.m3u8
"""


def test_filter_master_avc1_keeps_h264_lowest_first():
    out = va._filter_master_avc1(MASTER_TEXT)
    assert "vp09" not in out
    assert out.index("v360") < out.index("v720")      # dumb-safe first
    assert 'TYPE=AUDIO' in out                        # the renditions stay


def test_filter_master_avc1_without_h264_hands_it_whole():
    text = MASTER_TEXT.replace("avc1", "av99")
    assert va._filter_master_avc1(text) == text


def test_filter_master_avc1_keeps_the_tall_rungs():
    """The owner's 19-dic lot: the ladder must reach the source, not stop
    at 720 — 1080p h264 stays in the master, and the oven still maps the
    LOWEST variant first (the Show's decoder is the floor's job, not the
    ceiling's). The cannibalization that justified the old 720 cap is
    answered by the serialization guard (one stream at a time)."""
    text = ('#EXTM3U\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=7500000,CODECS="avc1.64002A",'
            'RESOLUTION=1920x1080\nhttps://m/v1080.m3u8\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=2500000,CODECS="avc1.4D4020",'
            'RESOLUTION=1280x720\nhttps://m/v720.m3u8\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=800000,CODECS="avc1.4D401E",'
            'RESOLUTION=640x360\nhttps://m/v360.m3u8\n')
    out = va._filter_master_avc1(text)
    assert "v1080" in out                             # the ceiling is gone
    assert out.index("v360") < out.index("v720") < out.index("v1080")
    # a master whose only h264 is 1080p still goes through (codec > size)
    big = text.replace("v720.m3u8", "v720x.m3u8").replace("1280x720", "1920x1080") \
              .replace("v360.m3u8", "v360x.m3u8").replace("640x360", "1920x1080")
    assert "v720x" in va._filter_master_avc1(big)


def test_filter_master_avc1_adds_vp9_rungs_above_the_h264_ceiling():
    """1440p/4K exist on YouTube only as VP9/AV1 (verified live 19-dic):
    the rungs above the tallest h264 ride along so a browser can reach
    them; the VP9 rungs BELOW the h264 ceiling stay out (h264 covers them
    and dumb devices must not meet a codec they can't mux)."""
    text = ('#EXTM3U\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360,'
            'CODECS="avc1.4D401E"\nhttps://m/v360.m3u8\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720,'
            'CODECS="avc1.4D4020"\nhttps://m/v720.m3u8\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=2400000,RESOLUTION=1920x1080,'
            'CODECS="avc1.640028"\nhttps://m/v1080.m3u8\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=2425000,RESOLUTION=1920x1080,'
            'CODECS="vp09.00.40.08"\nhttps://m/v1080vp9.m3u8\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=5584000,RESOLUTION=2560x1440,'
            'CODECS="vp09.00.50.08"\nhttps://m/v1440vp9.m3u8\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=18372000,RESOLUTION=3840x2160,'
            'CODECS="vp09.00.50.08"\nhttps://m/v2160vp9.m3u8\n')
    out = va._filter_master_avc1(text)
    assert "v1080vp9" not in out          # redundant with the h264 rung
    assert "v1440vp9" in out and "v2160vp9" in out
    # the oven's entry point stays the lowest h264 rung
    assert out.index("v360") < out.index("v2160vp9")
    # a floor above the h264 ceiling lifts the entry INTO the VP9 rungs
    up = va._filter_master_avc1(text, floor=2160)
    assert up.index("v2160vp9") < up.index("v360")


async def test_hls_master_filters_for_vod_sessions(monkeypatch):
    monkeypatch.setenv("VASS_PUBLIC_URL", "http://srv:8099")
    res = va._own_master_url("v1", "https://m/master.m3u8", vod=True)
    tok = res["url"].split("/hls/v1/")[1].split("/")[0]

    class MasterClient(FakeClient):
        async def get(self, url, headers=None):
            self.requests.append((url, dict(headers or {})))
            up = FakeUp(200, {"content-type": "application/vnd.apple.mpegurl"},
                        text=MASTER_TEXT)
            up.url = url
            return up
    monkeypatch.setattr(va, "_http", lambda: MasterClient())
    r = await va.hls_master("v1", tok)
    body = r.body.decode()
    assert "vp09" not in body
    assert "/seg.m3u8?u=" in body      # every URI went through the relay


async def test_hls_seg_forwards_range(monkeypatch):
    """BYTERANGE segments (or a byte seek inside a chunk): the player's
    Range rides through to the origin — the relay is a pipe, not a cache."""
    monkeypatch.setenv("VASS_PUBLIC_URL", "http://srv:8099")
    res = va._own_master_url("v1", "https://m/master.m3u8", vod=True)
    tok = res["url"].split("/hls/v1/")[1].split("/")[0]

    class SegClient(FakeClient):
        async def get(self, url, headers=None):
            self.requests.append((url, dict(headers or {})))
            return FakeUp(206, {"content-range": "bytes 100-199/1000",
                                "content-type": "video/mp4"})
    monkeypatch.setattr(va, "_http", lambda: SegClient())
    u = va._b64u("https://rr5.googlevideo.com/seg-1.m4s")
    r = await va.hls_seg("v1", tok, u, _req({"range": "bytes=100-199"}))
    assert r.status_code == 206
    assert r.headers.get("content-range") == "bytes 100-199/1000"


async def test_hls_subs_sidecar(monkeypatch):
    monkeypatch.setenv("VASS_PUBLIC_URL", "http://srv:8099")
    res = va._own_master_url("v1", "https://m/m.m3u8", vod=True,
                             subs=[{"code": "es", "name": "Español",
                                    "url": "https://tt/es.vtt"}])
    tok = res["url"].split("/hls/v1/")[1].split("/")[0]
    monkeypatch.setattr(va, "_http", lambda: VttClient())
    r = await va.hls_subs("v1", tok, "0")
    assert "WEBVTT" in r.body.decode()


# ---- one YouTube at a time (owner's durable rule, 2026-12-16) ---------------------


async def test_guard_rejects_second_stream(monkeypatch):
    """Two Google streams from one IP cannibalize the bucket and die (field
    data): while a session shows traffic, a new play gets the honest no."""
    va._api = FakeApi()
    monkeypatch.setenv("VASS_PUBLIC_URL", "http://srv:8099")
    patch_extract(monkeypatch, lambda url, extra: dict(
        HLS_INFO, subtitles=SUBS_MANUAL))
    r = await va.resolve_ref("yt:vidhls")       # first play: through
    assert r["url"].endswith("/master.m3u8")
    with pytest.raises(LookupError, match="un YouTube a la vez"):
        await va.resolve_ref("yt:otrovideo1")         # second device: honest no


async def test_guard_lets_autoheal_relaunch_through(monkeypatch):
    """Same video whose traffic just died (core's autoheal, hot swap): the
    old stream is already gone — let the relaunch in."""
    va._api = FakeApi()
    monkeypatch.setenv("VASS_PUBLIC_URL", "http://srv:8099")
    patch_extract(monkeypatch, lambda url, extra: dict(
        HLS_INFO, subtitles=SUBS_MANUAL))
    await va.resolve_ref("yt:vidhls")
    for ent in va._hls_sessions.values():
        ent["last"] = time.monotonic() - (va.STALE_RELAUNCH + 1)
    r = await va.resolve_ref("yt:vidhls")
    assert r["url"].endswith("/master.m3u8")


async def test_guard_releases_after_silence(monkeypatch):
    """A stream nobody pulled for ACTIVE_WINDOW is over: the next play wins."""
    va._api = FakeApi()
    monkeypatch.setenv("VASS_PUBLIC_URL", "http://srv:8099")
    patch_extract(monkeypatch, lambda url, extra: dict(
        HLS_INFO, subtitles=SUBS_MANUAL))
    await va.resolve_ref("yt:vidhls")
    for ent in va._hls_sessions.values():
        ent["last"] = time.monotonic() - (va.ACTIVE_WINDOW + 1)
    r = await va.resolve_ref("yt:otrovideo1")
    assert r["url"].endswith("/master.m3u8")


async def test_hls_seg_rides_through_403(monkeypatch):
    """A 403 mid-stream is the bucket running dry, not the video ending:
    the relay holds the device's request and retries — resurrection, never
    an ExoPlayer (1,-1) in the user's face."""
    monkeypatch.setenv("VASS_PUBLIC_URL", "http://srv:8099")
    res = va._own_master_url("v1", "https://m/master.m3u8", vod=True)
    tok = res["url"].split("/hls/v1/")[1].split("/")[0]

    class Throttled(FakeClient):
        n = 0

        async def get(self, url, headers=None):
            self.requests.append((url, dict(headers or {})))
            Throttled.n += 1
            if Throttled.n == 1:
                return FakeUp(403, {})
            return FakeUp(200, {"content-type": "video/mp4"}, chunks=(b"seg",))
    monkeypatch.setattr(va, "_http", lambda: Throttled())

    async def no_sleep(_):
        return None
    monkeypatch.setattr(va.asyncio, "sleep", no_sleep)
    u = va._b64u("https://rr5.googlevideo.com/seg-1.ts")
    r = await va.hls_seg("v1", tok, u, _req({}))
    assert r.status_code == 200


# ---- login: OAuth device flow → cookiefile ---------------------------------------

CHAN = "UC" + "x" * 22


class OAuthResp:
    def __init__(self, status=200, json_data=None, set_cookies=None, text=""):
        self.status_code = status
        self._json = json_data if json_data is not None else {}
        self.text = text
        sc = list(set_cookies or [])
        self.headers = types.SimpleNamespace(
            get_list=lambda k: sc if k == "set-cookie" else [])

    def json(self):
        return self._json


class OAuthClient:
    """Scripts the TV device flow: device/code, token polls, the cookie
    exchange and the account page."""

    def __init__(self, token_script=(), cookies=("SID=s3cr3t; Domain=.youtube.com; "
                                                 "Secure; Path=/",), account=""):
        self.token_script = list(token_script)
        self.cookies = list(cookies) if cookies is not None else None
        self.account = account
        self.calls = []

    async def post(self, url, json=None, headers=None):
        self.calls.append(("POST", url, json))
        if url == va._DEVICE_CODE_URL:
            return OAuthResp(json_data={
                "device_code": "DEV", "user_code": "ABCD-1234",
                "verification_url": "https://www.youtube.com/activate",
                "expires_in": 1800, "interval": 5})
        if url == va._TOKEN_URL:
            if (json or {}).get("grant_type") == "refresh_token":
                return OAuthResp(json_data={"access_token": "AT2",
                                            "expires_in": 3600})
            return OAuthResp(json_data=self.token_script.pop(0)
                             if self.token_script
                             else {"error": "authorization_pending"})
        raise AssertionError(url)

    async def get(self, url, params=None, headers=None):
        self.calls.append(("GET", url, params))
        if url == va._COOKIE_EXCHANGE_URL:
            if self.cookies is None:
                return OAuthResp(status=404)
            return OAuthResp(set_cookies=self.cookies)
        if url.startswith("https://www.youtube.com/account"):
            assert (headers or {}).get("Cookie"), "the account page needs the session"
            return OAuthResp(text=self.account)
        raise AssertionError(url)


async def test_login_start_shows_url_and_code(monkeypatch):
    """The core shows {url, code}; re-calling while the flow lives reuses it
    (Google's codes are single-use and rate-limited)."""
    va._api = FakeApi()
    fake = OAuthClient()
    monkeypatch.setattr(va, "_http", lambda: fake)
    r = await va.login_start()
    assert r["state"] == "pending" and r["logged"] is False
    assert r["code"] == "ABCD-1234"
    assert r["url"] == "https://www.youtube.com/activate"
    await va.login_start()
    codes = [c for c in fake.calls if c[1] == va._DEVICE_CODE_URL]
    assert len(codes) == 1


async def test_login_poll_pending_then_authorized(monkeypatch):
    """The poll says pending until the code is typed; then the token is
    traded for web cookies and the session persists in the plugin config."""
    va._api = FakeApi()
    fake = OAuthClient(
        token_script=[{"error": "authorization_pending"},
                      {"access_token": "AT", "expires_in": 3600,
                       "refresh_token": "RT"}],
        account=f'"channelId":"{CHAN}","title":"Mi Canal"')
    monkeypatch.setattr(va, "_http", lambda: fake)
    await va.login_start()
    assert (await va._oauth_poll(force=True))["state"] == "pending"
    r = await va._oauth_poll(force=True)
    assert r["state"] == "authorized" and r["logged"] and r["user"] == "Mi Canal"
    acct = va._api.cfg["yt_accounts"][0]
    assert ".youtube.com\tTRUE\t/\tTRUE\t0\tSID\ts3cr3t" in acct["cookies"]
    assert acct["user"] == "Mi Canal" and acct["channel"] == CHAN
    assert acct["tokens"]["refresh_token"] == "RT"
    assert acct["name"] == "Mi Canal"
    assert va._logged_in()


async def test_login_falls_back_to_token_when_exchange_dies(monkeypatch):
    """If the cookie exchange is dead the token is kept: logged in, feeds in
    innertube mode — an honest degraded session, not a failed login."""
    va._api = FakeApi()
    fake = OAuthClient(token_script=[{"access_token": "AT", "expires_in": 3600,
                                      "refresh_token": "RT"}], cookies=None)
    monkeypatch.setattr(va, "_http", lambda: fake)
    await va.login_start()
    r = await va._oauth_poll(force=True)
    assert r["state"] == "authorized"
    acct = va._api.cfg["yt_accounts"][0]
    assert acct["cookies"] == ""
    assert acct["tokens"]["access_token"] == "AT"
    assert acct["name"] == "Cuenta 1"     # no cookies: an honest placeholder
    assert va._logged_in()


async def test_login_poll_expired_and_denied(monkeypatch):
    va._api = FakeApi()
    monkeypatch.setattr(va, "_http",
                        lambda: OAuthClient([{"error": "expired_token"}]))
    await va.login_start()
    assert (await va._oauth_poll(force=True))["state"] == "expired"
    assert va._login_flow is None and va._login_error
    monkeypatch.setattr(va, "_http",
                        lambda: OAuthClient([{"error": "access_denied"}]))
    await va.login_start()
    assert (await va._oauth_poll(force=True))["state"] == "denied"


async def test_generic_login_answers_425_with_the_code(monkeypatch):
    """The core's generic POST <router>/login can't wait for a human: it
    starts the flow and answers with the code in the message. And when a
    session already exists the click is how you ADD an account: still a
    flow, still a code — never a silent «ya estás dentro»."""
    va._api = FakeApi()
    monkeypatch.setattr(va, "_http", lambda: OAuthClient())
    with pytest.raises(HTTPException) as ei:
        await va.login_generic()
    assert ei.value.status_code == 425
    assert "ABCD-1234" in ei.value.detail
    # already logged in: the click starts a fresh flow to add another
    va._api.cfg.update({"yt_accounts": [{"id": "a1", "name": "Mi Canal",
                                         "tokens": {"access_token": "AT"}}],
                        "yt_active": "a1"})
    with pytest.raises(HTTPException) as ei2:
        await va.login_generic()
    assert ei2.value.status_code == 425


async def test_logout_clears_the_session():
    va._api = FakeApi({"yt_cookies": "x", "yt_user": "U",
                       "yt_tokens": {"access_token": "A"}})
    assert (await va.logout()) == {"logged": False}
    assert not va._logged_in()


async def test_status_reports_login():
    va._api = FakeApi({"yt_cookies": "x", "yt_user": "Mi Canal"})
    st = await va.status()
    assert st["logged"] is True and st["user"] == "Mi Canal"
    assert st["login"] is None


def test_netscape_parses_set_cookie():
    out = va._netscape([
        "SID=abc; expires=Wed, 01 Jan 2026 00:00:00 GMT; path=/; "
        "domain=.youtube.com; secure; HttpOnly",
        "SAPISID=def; Domain=youtube.com; Path=/",
        "junk",
    ])
    lines = out.splitlines()
    assert len(lines) == 2
    assert lines[0].startswith(".youtube.com\tTRUE\t/\tTRUE\t1767225600\tSID\tabc")
    assert lines[1].startswith(".youtube.com\tTRUE\t/\tFALSE\t0\tSAPISID\tdef")


def test_cookie_text_merges_session_and_pref():
    """Session cookies ride every extraction; our PREF (hl/f2) wins over a
    PREF that came with the session."""
    va._api = FakeApi({"yt_cookies": ".youtube.com\tTRUE\t/\tTRUE\t0\tSID\tabc\n"
                                      ".youtube.com\tTRUE\t/\tFALSE\t0\tPREF\thl=en",
                       "search_language": "es"})
    text = va._cookie_text()
    assert "SID\tabc" in text and "PREF\thl=es" in text and "hl=en" not in text


def test_cookie_text_none_when_nothing():
    va._api = FakeApi()
    assert va._cookie_text() is None


async def test_resolve_login_ref_points_at_the_button():
    """The row a logged-out section leaves behind resolves to an honest
    instruction, not a fake video."""
    with pytest.raises(LookupError) as ei:
        await va.resolve_ref("yt:login")
    assert "Iniciar sesión" in str(ei.value)


async def test_access_token_refreshes_when_aged(monkeypatch):
    va._api = FakeApi({"yt_tokens": {"access_token": "old", "refresh_token": "RT",
                                     "expires": time.time() - 10}})
    monkeypatch.setattr(va, "_http", lambda: OAuthClient())
    assert await va._access_token() == "AT2"
    # the refresh rides into the account (the legacy keys migrated on read)
    assert va._api.cfg["yt_accounts"][0]["tokens"]["access_token"] == "AT2"


# ---- login: the generic convention must drive the flow to completion ------------------

async def test_status_poll_completes_the_flow(monkeypatch):
    """The core's settings page only ever calls POST /login + GET /status:
    that status poll must be what exchanges the approved code. Without it
    Google says «continue on the television», nobody asks for the token, and
    the settings stay «Iniciar sesión» until the code rots (owner's live
    bug, 2026-12-16)."""
    va._api = FakeApi()
    patch_extract(monkeypatch)
    monkeypatch.setattr(va, "_http", lambda: OAuthClient(
        token_script=[{"access_token": "AT", "refresh_token": "RT",
                       "expires_in": 3600}]))
    await va.login_start()
    st = await va.status()                      # the poll every screen does
    assert st["logged"] is True
    assert st["login"] is None                  # the flow is over
    assert st["accounts"] and st["accounts"][0]["active"] is True
    assert va._api.cfg["yt_accounts"][0]["tokens"]["access_token"] == "AT"


async def test_status_without_flow_never_touches_google(monkeypatch):
    va._api = FakeApi()

    def boom():
        raise AssertionError("status must not open a client without a flow")
    monkeypatch.setattr(va, "_http", boom)
    assert (await va.status())["logged"] is False


async def test_login_generic_forces_a_fresh_code(monkeypatch):
    """A retry after a dead attempt must never re-offer a burned code: the
    explicit click starts a new flow (Google already consumed the old one
    when the owner typed it)."""
    va._api = FakeApi()
    seq = iter([("DEV1", "AAA-AAA-AAA"), ("DEV2", "BBB-BBB-BBB")])

    class CodeClient:
        async def post(self, url, json=None, headers=None):
            assert url == va._DEVICE_CODE_URL
            dev, user = next(seq)
            return OAuthResp(json_data={"device_code": dev, "user_code": user,
                                        "verification_url": "https://x/activate",
                                        "expires_in": 1800, "interval": 5})

        async def get(self, url, params=None, headers=None):
            raise AssertionError(url)
    monkeypatch.setattr(va, "_http", lambda: CodeClient())
    with pytest.raises(HTTPException) as first:
        await va.login_generic()
    with pytest.raises(HTTPException) as second:
        await va.login_generic()
    assert "AAA-AAA-AAA" in first.value.detail
    assert "BBB-BBB-BBB" in second.value.detail    # not the burned one


async def test_web_cookies_demands_a_real_session(monkeypatch):
    """Since late 2025 get_cookies answers the TV token with visitor crumbs
    (SOCS, VISITOR_*) instead of a session: storing those as cookies would
    fake a logged-in house that extracts logged-out. Only SID is a session."""
    crumbs = OAuthClient(cookies=["SOCS=CAA; Domain=.youtube.com; Path=/",
                                  "VISITOR_INFO1_LIVE=x; Domain=.youtube.com"])
    monkeypatch.setattr(va, "_http", lambda: crumbs)
    assert await va._web_cookies("AT") == ""
    real = OAuthClient(cookies=["SID=s3cr3t; Domain=.youtube.com; Secure",
                                "__Secure-1PSID=x; Domain=.youtube.com"])
    monkeypatch.setattr(va, "_http", lambda: real)
    assert "SID" in await va._web_cookies("AT")


# ---- innertube: the token path for the personal feeds ---------------------------------

TILE = {"onSelectCommand": {"watchEndpoint": {"videoId": "aaa111aaa111"}},
        "header": {"tileHeaderRenderer": {
            "thumbnails": [{"url": "https://i.ytimg.com/tile.jpg", "width": 480}],
            "thumbnailOverlays": [
                {"thumbnailOverlayTimeStatusRenderer":
                     {"text": {"simpleText": "13:05"}}},
                {"thumbnailOverlayResumePlaybackRenderer":
                     {"percentDurationWatched": 42}}]}},
        "metadata": {"tileMetadataRenderer": {
            "title": {"simpleText": "Vídeo de un canal"},
            "lines": [{"lineRenderer": {"items": [{"lineItemRenderer": {
                "text": {"runs": [{"text": "Canal Uno"}]}}}]}}]}}}


def test_tile_item_reads_the_tv_shape():
    it = va._tile_item(TILE)
    assert it["ref"] == "yt:aaa111aaa111"
    assert it["title"] == "Vídeo de un canal"
    assert it["channel"] == "Canal Uno"
    assert it["duration_ms"] == 785_000
    assert it["poster"] == "https://i.ytimg.com/tile.jpg"
    assert it["live"] is False
    assert va._tile_item({"metadata": {}}) is None      # nothing playable


def test_innertube_tiles_walks_the_nesting_and_dedupes():
    payload = {"contents": {"shelf": {"horizontalListRenderer":
                 {"items": [{"tileRenderer": TILE}, {"tileRenderer": TILE}]}}}}
    assert [it["ref"] for it in va._innertube_tiles(payload)] == ["yt:aaa111aaa111"]


async def test_innertube_browse_rides_the_token(monkeypatch):
    va._api = FakeApi({"yt_tokens": {"access_token": "AT", "refresh_token": "R",
                                     "expires": time.time() + 3600}})
    seen = []

    class ItubeClient:
        async def post(self, url, json=None, headers=None):
            seen.append((url, json, headers))
            return OAuthResp(json_data={"contents": {"x": [{"tileRenderer": TILE}]}})

        async def get(self, url, params=None, headers=None):
            raise AssertionError(url)
    monkeypatch.setattr(va, "_http", lambda: ItubeClient())
    items = await va._innertube_browse("FEsubscriptions")
    assert [it["ref"] for it in items] == ["yt:aaa111aaa111"]
    url, body, headers = seen[0]
    assert url == va._INNERTUBE_BROWSE
    assert headers["Authorization"] == "Bearer AT"
    assert body["browseId"] == "FEsubscriptions"
    await va._innertube_browse("FEsubscriptions")   # 5-min cache: one ask
    assert len(seen) == 1


async def test_innertube_without_token_is_quiet():
    va._api = FakeApi()
    assert await va._innertube_browse("FEsubscriptions") == []


# ---- TV feed pagination: the feeds' own «cargar más» ------------------------------------

def _tv_tile(vid, *meta, title="Vídeo"):
    """One TV tile in the shape the TV feeds carry: title + metadata words."""
    lines = [{"lineRenderer": {"items": [{"lineItemRenderer":
              {"text": {"runs": [{"text": t}]}}}]}} for t in meta]
    return {"tileRenderer": {
        "onSelectCommand": {"watchEndpoint": {"videoId": vid}},
        "metadata": {"tileMetadataRenderer": {
            "title": {"simpleText": title}, "lines": lines}}}}


def _tv_payload(tiles, token=None):
    page = {"x": list(tiles)}
    if token:
        page["nextContinuationData"] = {"continuation": token}
    return {"contents": page}


def test_tile_item_reads_views_and_date_from_its_words():
    t = _tv_tile("aaa111aaa111", "Rubén Hood", "152\xa0K visualizaciones",
                 "•", "hace 5 días")["tileRenderer"]
    it = va._tile_item(t)
    assert it["view_count"] == 152_000
    import datetime as dt
    assert it["upload_date"] == (dt.date.today()
                                 - dt.timedelta(days=5)).strftime("%Y%m%d")


def test_tile_item_without_date_words_carries_none():
    """The history tiles say channel and views and nothing more: the row
    honestly carries no date (the 0.8.3 rule: never invent one)."""
    t = _tv_tile("aaa111aaa111", "Wyatt H", "601 K visualizaciones")["tileRenderer"]
    it = va._tile_item(t)
    assert it["view_count"] == 601_000
    assert "upload_date" not in it


def test_tile_item_opens_shorts_too():
    """Shorts ride a reelWatchEndpoint instead of a watchEndpoint: same
    videoId, same plain yt: ref — they play like any other video."""
    t = {"onSelectCommand": {"reelWatchEndpoint": {"videoId": "shortvid12"}},
         "metadata": {"tileMetadataRenderer": {
             "title": {"simpleText": "Un short"}, "lines": []}}}
    assert va._tile_item(t)["ref"] == "yt:shortvid12"


async def test_tv_feed_pages_the_continuation_chain(monkeypatch):
    """Page 0 browses, page N replays the token page N-1 left behind: the
    feed's real next videos, one request per page, walk ends with the
    chain."""
    va._api = FakeApi({"yt_tokens": {"access_token": "AT",
                                     "expires": time.time() + 3600}})
    seen = []

    class TvFeed:
        async def post(self, url, json=None, headers=None):
            seen.append(json)
            if "continuation" not in json:
                return OAuthResp(json_data=_tv_payload(
                    [_tv_tile("vid00000001"), _tv_tile("vid00000002")], "TOK1"))
            if json["continuation"] == "TOK1":
                return OAuthResp(json_data=_tv_payload(
                    [_tv_tile("vid00000003")], "TOK2"))
            return OAuthResp(json_data=_tv_payload([_tv_tile("vid00000004")]))

        async def get(self, url, params=None, headers=None):
            raise AssertionError(url)
    monkeypatch.setattr(va, "_http", lambda: TvFeed())
    items = await va._tv_feed_pages("VLWL", 4)
    assert [it["ref"] for it in items] == [f"yt:vid0000000{n}" for n in (1, 2, 3, 4)]
    assert len(seen) == 3          # page 0 + two replays, then the chain ends
    await va._tv_feed_pages("VLWL", 4)   # cached: no new asks
    assert len(seen) == 3


async def test_tv_feed_page_without_session_raises(monkeypatch):
    va._api = FakeApi()
    with pytest.raises(LookupError):
        await va._tv_feed_page("VLWL", 0)


async def test_paged_section_walks_past_the_first_page(monkeypatch):
    """Ver más tarde used to stop at fifteen tiles: now the section's offset
    walks the continuation chain, so «cargar más» brings the next page."""
    va._api = FakeApi({"yt_tokens": {"access_token": "AT",
                                     "expires": time.time() + 3600}})

    def page(n, token=None):
        return _tv_payload([_tv_tile(f"vid{p:04d}{n}") for p in range(15)], token)

    class TvFeed:
        async def post(self, url, json=None, headers=None):
            if "continuation" not in json:
                return OAuthResp(json_data=page(1, "TOK1"))
            return OAuthResp(json_data=page(2))

        async def get(self, url, params=None, headers=None):
            raise AssertionError(url)
    monkeypatch.setattr(va, "_http", lambda: TvFeed())
    items = await va.YoutubeWatchLaterProvider().browse(None, 5, 15)
    assert [it["ref"] for it in items] == [f"yt:vid{p:04d}2" for p in range(5)]


# ---- the deep walk: the Historial's real bottom (18-dic bug) -------------------------

async def test_history_walk_pages_past_the_old_ceiling(monkeypatch):
    """The 18-dic bug: Historial stopped at ~181 — the 8-page ceiling.
    The history has a real bottom (the last page answers without a
    token), so the section walks to it: a deep offset costs one request
    per new page and brings its rows instead of an empty page."""
    va._api = FakeApi({"yt_tokens": {"access_token": "AT",
                                     "expires": time.time() + 3600}})
    asks = []

    class DeepFeed:
        async def post(self, url, json=None, headers=None):
            if "continuation" not in json:
                asks.append(0)
                return OAuthResp(json_data=_tv_payload(
                    [_tv_tile(f"v{n:04d}0") for n in range(15)], "T0"))
            n = int(json["continuation"][1:]) + 1
            asks.append(n)
            tiles = [_tv_tile(f"v{p:04d}{n}") for p in range(15)]
            tok = f"T{n}" if n < 20 else None    # then the feed says stop
            return OAuthResp(json_data=_tv_payload(tiles, tok))

        async def get(self, url, params=None, headers=None):
            raise AssertionError(url)
    monkeypatch.setattr(va, "_http", lambda: DeepFeed())
    items = await va.YoutubeHistoryProvider().browse(None, 60, 150)
    assert len(items) == 60                       # the window is filled…
    assert items[0]["ref"] == "yt:v000010"        # …with the real deep rows
    assert max(asks) >= 10                        # the old ceiling was 8


async def test_tv_feed_walk_dedups_keeping_the_most_recent(monkeypatch):
    """YouTube's history repeats a video per viewing session: the walk
    keeps ONE row per video — the first occurrence, which in a newest-
    first feed is the most recent watch — and stops when the last page
    answers without a token (the feed's real bottom)."""
    va._api = FakeApi({"yt_tokens": {"access_token": "AT",
                                     "expires": time.time() + 3600}})

    class DupFeed:
        async def post(self, url, json=None, headers=None):
            if "continuation" not in json:
                return OAuthResp(json_data=_tv_payload(
                    [_tv_tile("dup0000001", title="hoy"),
                     _tv_tile("vid00000002")], "T1"))
            if json["continuation"] == "T1":
                return OAuthResp(json_data=_tv_payload(
                    [_tv_tile("dup0000001", title="ayer"),   # older repeat
                     _tv_tile("vid00000003")]))             # no token: bottom
            raise AssertionError(json)

        async def get(self, url, params=None, headers=None):
            raise AssertionError(url)
    monkeypatch.setattr(va, "_http", lambda: DupFeed())
    items = await va._tv_feed_walk("FEhistory", 100)   # need > what exists
    assert [it["ref"] for it in items] == ["yt:dup0000001", "yt:vid00000002",
                                           "yt:vid00000003"]
    assert items[0]["title"] == "hoy"    # the most recent watch wins


async def test_tv_feed_walk_continues_from_the_cursor(monkeypatch):
    """Deep pages are slow, so the scroll must not re-walk from zero:
    the walk is cumulative — each call fetches only the pages missing to
    fill its window (the tokens ride the per-page cache like the channel
    tab's), and a window already in hand costs nothing at all."""
    va._api = FakeApi({"yt_tokens": {"access_token": "AT",
                                     "expires": time.time() + 3600}})
    asks = []

    class CursorFeed:
        async def post(self, url, json=None, headers=None):
            if "continuation" not in json:
                asks.append(0)
                return OAuthResp(json_data=_tv_payload(
                    [_tv_tile(f"w{n:04d}0") for n in range(10)], "T0"))
            n = int(json["continuation"][1:]) + 1
            asks.append(n)
            return OAuthResp(json_data=_tv_payload(
                [_tv_tile(f"w{p:04d}{n}") for p in range(10)], f"T{n}"))

        async def get(self, url, params=None, headers=None):
            raise AssertionError(url)
    monkeypatch.setattr(va, "_http", lambda: CursorFeed())
    first = await va._tv_feed_walk("FEhistory", 15)     # 2 pages to fill 15
    assert len(first) == 20 and asks == [0, 1]
    second = await va._tv_feed_walk("FEhistory", 25)    # continues at page 2
    assert len(second) == 30 and asks == [0, 1, 2]
    again = await va._tv_feed_walk("FEhistory", 25)     # window in hand: 0 asks
    assert [it["ref"] for it in again] == [it["ref"] for it in second]
    assert asks == [0, 1, 2]


async def test_tv_feed_walk_rebuilds_when_the_scroll_ages_out(monkeypatch):
    """Short TTL on purpose: when the scroll session dies the next call
    rebuilds from page 0 — the honest moment for freshly watched videos
    to ride at the head of the history."""
    va._api = FakeApi({"yt_tokens": {"access_token": "AT",
                                     "expires": time.time() + 3600}})
    asks = []

    class AgingFeed:
        async def post(self, url, json=None, headers=None):
            if "continuation" not in json:
                asks.append(0)
                return OAuthResp(json_data=_tv_payload(
                    [_tv_tile(f"a{n:04d}0") for n in range(10)], "T0"))
            n = int(json["continuation"][1:]) + 1
            asks.append(n)
            return OAuthResp(json_data=_tv_payload(
                [_tv_tile(f"a{p:04d}{n}") for p in range(10)], f"T{n}"))

        async def get(self, url, params=None, headers=None):
            raise AssertionError(url)
    monkeypatch.setattr(va, "_http", lambda: AgingFeed())
    assert len(await va._tv_feed_walk("FEhistory", 10)) == 10
    assert asks == [0]
    for st in va._tv_walks.values():       # the scroll session dies
        st["ts"] -= va.TV_WALK_TTL + 1
    va._cache.clear()                      # the page cache ages with it
    assert len(await va._tv_feed_walk("FEhistory", 10)) == 10
    assert asks == [0, 0]                   # rebuilt from page 0, fresh view


async def test_tv_feed_walk_ceiling_stops_honest(monkeypatch):
    """A feed that never says stop would fan out forever: the ceiling
    ends the walk with a warning instead of hammering innertube."""
    monkeypatch.setattr(va, "_TV_WALK_CEILING", 2)
    va._api = FakeApi({"yt_tokens": {"access_token": "AT",
                                     "expires": time.time() + 3600}})
    asks = []

    class EndlessFeed:
        async def post(self, url, json=None, headers=None):
            if "continuation" not in json:
                asks.append(0)
                return OAuthResp(json_data=_tv_payload(
                    [_tv_tile(f"e{n:04d}0") for n in range(10)], "T0"))
            n = int(json["continuation"][1:]) + 1
            asks.append(n)
            return OAuthResp(json_data=_tv_payload(
                [_tv_tile(f"e{p:04d}{n}") for p in range(10)], f"T{n}"))

        async def get(self, url, params=None, headers=None):
            raise AssertionError(url)
    monkeypatch.setattr(va, "_http", lambda: EndlessFeed())
    items = await va._tv_feed_walk("FEhistory", 1000)
    assert len(items) == 20                    # exactly the ceiling's pages
    assert await va._tv_feed_walk("FEhistory", 1000) is not None
    assert asks == [0, 1]                      # done: the walk stopped for good


def _pl_tile(bid, title):
    return {"tileRenderer": {
        "onSelectCommand": {"browseEndpoint": {"browseId": bid}},
        "metadata": {"tileMetadataRenderer": {"title": {"simpleText": title}}}}}


async def test_playlist_list_and_paged_detail(monkeypatch):
    """The aggregation's tiles are the playlists themselves (saved shorts
    stay out: their card would open empty); each pl: ref opens its videos
    and pages them through the feed's own continuation."""
    va._api = FakeApi({"yt_tokens": {"access_token": "AT",
                                     "expires": time.time() + 3600}})
    agg = {"contents": {"x": [_pl_tile("VLLL", "Vídeos que me gustan"),
                              _pl_tile("VLYS", "Shorts guardados"),
                              _pl_tile("VLPLabc", "Cocina")]}}

    class PlClient:
        async def post(self, url, json=None, headers=None):
            if json.get("browseId") == "FEplaylist_aggregation":
                return OAuthResp(json_data=agg)
            if json.get("browseId") == "VLPLabc":
                return OAuthResp(json_data=_tv_payload(
                    [_tv_tile("vid11111111", "Canales", "12 visualizaciones",
                              "•", "hace 3 días")], "TOK"))
            if json.get("continuation") == "TOK":
                return OAuthResp(json_data=_tv_payload([_tv_tile("vid22222222")]))
            raise AssertionError(json)

        async def get(self, url, params=None, headers=None):
            raise AssertionError(url)
    monkeypatch.setattr(va, "_http", lambda: PlClient())
    pls = await va._playlist_list()
    assert [p["ref"] for p in pls] == ["pl:VLLL", "pl:VLPLabc"]
    d = await va._playlist_detail("VLPLabc", 0)
    assert d["title"] == "Cocina"
    assert [e["ref"] for e in d["episodes"]] == ["yt:vid11111111"]
    assert d["episodes"][0]["upload_date"]      # the tile's own words dated it
    assert d["episodes_more"] is True
    d2 = await va._playlist_detail("VLPLabc", 1)
    assert [e["ref"] for e in d2["episodes"]] == ["yt:vid22222222"]
    assert d2["episodes_more"] is False


def test_openable_refs_are_not_playable():
    """ch: and pl: are opened or answered, never played: each says so in
    its own words."""
    for ref, msg in [("pl:VLPLabc", "una lista no se reproduce"),
                     ("ch:UCx", "un canal no se reproduce")]:
        with pytest.raises(LookupError) as ei:
            va._video_id(ref)
        assert msg in str(ei.value)


async def test_feeds_prefer_the_token_path(monkeypatch):
    """With a device-flow session the video feeds ride innertube; yt-dlp
    must not even be reached (its cookiefile path is the fallback now)."""
    va._api = FakeApi({"yt_tokens": {"access_token": "AT",
                                     "expires": time.time() + 3600}})

    class ItubeClient:
        async def post(self, url, json=None, headers=None):
            return OAuthResp(json_data={"contents": {"x": [{"tileRenderer": TILE}]}})

        async def get(self, url, params=None, headers=None):
            raise AssertionError(url)
    monkeypatch.setattr(va, "_http", lambda: ItubeClient())
    ex = patch_extract(monkeypatch)
    items = await va.YoutubeHistoryProvider().browse(None, 20)
    assert [it["ref"] for it in items] == ["yt:aaa111aaa111"]
    assert ex.calls == []


async def test_feeds_fall_back_to_the_cookie_path(monkeypatch):
    """Innertube dry (Google says no): the yt-dlp tab page still answers for
    whoever has a cookiefile — the feeds never go dark on one dead path."""
    va._api = FakeApi({"yt_tokens": {"access_token": "AT",
                                     "expires": time.time() + 3600}})

    class DryClient:
        async def post(self, url, json=None, headers=None):
            return OAuthResp(status=403, json_data={})

        async def get(self, url, params=None, headers=None):
            raise AssertionError(url)
    monkeypatch.setattr(va, "_http", lambda: DryClient())
    patch_extract(monkeypatch, lambda url, extra: FEED_ITEMS)
    items = await va.YoutubeHistoryProvider().browse(None, 20)
    assert [it["ref"] for it in items] == ["yt:aaa111aaa111", "yt:bbb222bbb222"]


# ---- multi-account -----------------------------------------------------------------------

class FakeRequest:
    """Just enough Request for the account endpoints: a JSON body."""

    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


async def test_legacy_session_migrates_to_accounts(monkeypatch):
    """The owner's live session (single-session keys) rides the migration
    untouched: first read turns it into account one, active, cookies and
    tokens intact — no re-login, no lost session."""
    va._api = FakeApi({"yt_cookies": "SID-jar", "yt_user": "Mi Canal",
                       "yt_tokens": {"access_token": "AT", "expires": 9e12},
                       "yt_channel": CHAN})
    assert va._logged_in()
    st = await va.accounts_list()
    assert st["active"] == "acct-legacy"
    assert st["accounts"][0]["name"] == "Mi Canal"
    assert st["accounts"][0]["cookies"] is True
    assert await va._access_token() == "AT"


async def test_login_adds_account_without_losing_the_first(monkeypatch):
    """The owner's multi-account rule: a new code completes into a NEW
    account; the stored one rides untouched and the new one takes the wheel."""
    va._api = FakeApi({"yt_accounts": [{"id": "a1", "name": "Una", "user": "Una",
                                        "tokens": {"access_token": "AT1",
                                                   "expires": 9e12}}],
                       "yt_active": "a1"})
    monkeypatch.setattr(va, "_http", lambda: OAuthClient(
        token_script=[{"access_token": "AT2", "refresh_token": "RT2",
                       "expires_in": 3600}], cookies=None))
    await va.login_start()
    r = await va._oauth_poll(force=True)
    assert r["state"] == "authorized"
    accts = va._api.cfg["yt_accounts"]
    assert [a["id"] for a in accts] == ["a1", accts[1]["id"]]
    assert accts[0]["tokens"]["access_token"] == "AT1"    # untouched
    assert va._api.cfg["yt_active"] == accts[1]["id"]     # new one drives
    assert va._session_user() == "Cuenta 2"


async def test_accounts_switch_and_remove():
    two = {"yt_accounts": [{"id": "a1", "name": "Una",
                            "tokens": {"access_token": "AT1"}},
                           {"id": "a2", "name": "Dos",
                            "tokens": {"access_token": "AT2"}}],
           "yt_active": "a1"}
    va._api = FakeApi(two)
    st = await va.accounts_active(FakeRequest({"id": "a2"}))
    assert st["active"] == "a2" and va._session_user() == "Dos"
    st = await va.accounts_remove(FakeRequest({"id": "a2"}))
    assert st["active"] == "a1" and va._session_user() == "Una"
    st = await va.accounts_remove(FakeRequest({"id": "a1"}))
    assert st["accounts"] == [] and not va._logged_in()
    with pytest.raises(HTTPException):
        await va.accounts_active(FakeRequest({"id": "ghost"}))


async def test_logout_clears_every_account():
    va._api = FakeApi({"yt_accounts": [{"id": "a1", "name": "Una",
                                        "tokens": {"access_token": "AT1"}}],
                       "yt_active": "a1"})
    assert (await va.logout()) == {"logged": False}
    assert not va._logged_in()
    assert (await va.accounts_list())["accounts"] == []


# ---- channels as entities -----------------------------------------------------------------

# the shape the TV subscriptions nav really answers with (owner's account,
# 2026-12-16): name + avatar + the params that hide the UC
CHAN_TAB = {"tabRenderer": {
    "endpoint": {"browseEndpoint": {
        "browseId": "FEsubscriptions",
        "params": "igMaChhVQy1zenJXV0lVaG04SW15OXM4ZldIbmc%3D"}},
    "title": "Alán Barroso",
    "thumbnail": {"thumbnails": [
        {"url": "//yt3.googleusercontent.com/avatar.jpg"}]}}}


def test_uc_from_params_fishes_the_channel_id():
    assert va._uc_from_params(
        "igMaChhVQy1zenJXV0lVaG04SW15OXM4ZldIbmc%3D") == "UC-szrWWIUhm8Imy9s8fWHng"
    assert va._uc_from_params("not-base64-!!") == ""


def test_innertube_channels_parses_the_tv_nav():
    payload = {"contents": {"nav": [{"tabRenderer": {"title": "All"}},
                                    CHAN_TAB,
                                    {"tabRenderer": {"title": "A-Z"}}]}}
    chans = va._innertube_channels(payload)
    assert len(chans) == 1
    assert chans[0]["ref"] == "ch:UC-szrWWIUhm8Imy9s8fWHng"
    assert chans[0]["title"] == "Alán Barroso"
    assert chans[0]["poster"] == "https://yt3.googleusercontent.com/avatar.jpg"


async def test_canales_are_channels_over_the_token(monkeypatch):
    """The owner's complaint made contract: «Canales» lists channels, and
    an innertube that answers nothing says why instead of padding videos."""
    va._api = FakeApi({"yt_tokens": {"access_token": "AT",
                                     "expires": time.time() + 3600}})

    class NavClient:
        async def post(self, url, json=None, headers=None):
            return OAuthResp(json_data={"contents": {"nav": [CHAN_TAB]}})

        async def get(self, url, params=None, headers=None):
            raise AssertionError(url)
    monkeypatch.setattr(va, "_http", lambda: NavClient())
    items = await va.YoutubeSubsProvider().browse(None, 20)
    assert [it["ref"] for it in items] == ["ch:UC-szrWWIUhm8Imy9s8fWHng"]


async def test_canales_say_why_when_youtube_is_dry(monkeypatch):
    va._api = FakeApi({"yt_tokens": {"access_token": "AT",
                                     "expires": time.time() + 3600}})

    class DryClient:
        async def post(self, url, json=None, headers=None):
            return OAuthResp(status=503, json_data={})

        async def get(self, url, params=None, headers=None):
            raise AssertionError(url)
    monkeypatch.setattr(va, "_http", lambda: DryClient())
    with pytest.raises(LookupError) as ei:
        await va.YoutubeSubsProvider().browse(None, 20)
    assert "no responde" in str(ei.value)


async def test_channel_detail_lists_its_videos(monkeypatch):
    """Entering a channel opens its card: the latest videos of the public
    videos tab (public: no session needed to read them)."""
    va._api = FakeApi()
    patch_extract(monkeypatch, lambda url, extra: FEED_ITEMS)
    d = await va._channel_detail("ch:UC-szrWWIUhm8Imy9s8fWHng")
    assert d["ref"] == "ch:UC-szrWWIUhm8Imy9s8fWHng"
    assert [e["ref"] for e in d["episodes"]] == ["yt:aaa111aaa111",
                                                 "yt:bbb222bbb222"]


async def test_channel_detail_dead_channel_says_why(monkeypatch):
    va._api = FakeApi()

    def boom(url, extra=None):
        raise RuntimeError("404 private")
    monkeypatch.setattr(va, "_extract", boom)
    with pytest.raises(LookupError) as ei:
        await va._channel_detail("ch:UC-szrWWIUhm8Imy9s8fWHng")
    assert "no se pudo leer el canal" in str(ei.value)
    with pytest.raises(LookupError):
        await va._channel_detail("ch:not-a-channel")


async def test_channel_ref_is_opened_not_played():
    with pytest.raises(LookupError) as ei:
        await va.resolve_ref("ch:UC-szrWWIUhm8Imy9s8fWHng")
    assert "ábrelo y elige" in str(ei.value)


# ---- ficha announcements: description, qualities, video card ------------------------------

async def test_resolve_announces_description_and_qualities(monkeypatch):
    """The core paints in the ficha what the resolve announces: the watch
    page's own description (capped) and the heights the relay's master
    really offers — a selector must never offer a rung that isn't there."""
    monkeypatch.setenv("VASS_PUBLIC_URL", "http://va.test:8099")
    patch_extract(monkeypatch, lambda url, extra: {
        "id": "qdfXYN5kMBY", "live_status": "not_live",
        "title": "Un vídeo", "description": "sinopsis " + "x" * 5000,
        "duration": 60,
        "formats": [{"format_id": "137", "protocol": "m3u8_native",
                     "manifest_url": "https://m/master.m3u8"}]})

    class MasterGet:
        async def get(self, url, headers=None):
            up = FakeUp(200, {"content-type": "application/vnd.apple.mpegurl"},
                        text=LADDER)
            up.url = url
            return up

        async def post(self, url, **kw):
            raise AssertionError(url)
    monkeypatch.setattr(va, "_http", lambda: MasterGet())
    r = await va.resolve_ref("yt:qdfXYN5kMBY")
    assert r["description"].startswith("sinopsis")
    assert len(r["description"]) == 4000
    assert r["qualities"] == [{"q": 240, "label": "240p"},
                              {"q": 480, "label": "480p"},
                              {"q": 720, "label": "720p"}]


async def test_video_detail_card(monkeypatch):
    """The ficha of a plain video: title, poster, synopsis — read, not
    played: no stream guard, no session."""
    patch_extract(monkeypatch, lambda url, extra: {
        "id": "qdfXYN5kMBY", "title": "Un vídeo", "description": "la sinopsis",
        "duration": 60, "channel": "Canal", "live_status": "not_live",
        "thumbnails": [thumb("https://i.ytimg.com/big.jpg", 720)]})
    d = await va._video_detail("yt:qdfXYN5kMBY")
    assert d["title"] == "Un vídeo" and d["description"] == "la sinopsis"
    assert d["duration_ms"] == 60000
    assert d["poster"] == "https://i.ytimg.com/big.jpg"
    assert d["channel"] == "Canal"


async def test_video_detail_announces_the_add_actions(monkeypatch):
    """The ficha is where the ADDs are decided (owner's 19-dic: «añadir a
    Ver más tarde» and «me gusta» above all in the card): detail() carries
    the same declaration the sections ride, and the route already honors
    them under the pseudo-section ``detalle`` — the core grafts them when
    the contract lands (INBOX 19-dic)."""
    patch_extract(monkeypatch, lambda url, extra: {
        "id": "qdfXYN5kMBY", "title": "Un vídeo", "live_status": "not_live",
        "thumbnails": []})
    d = await va._video_detail("yt:qdfXYN5kMBY")
    assert d["actions"] == [
        {"action": "watch-later", "kind": "add",
         "label": "Añadir a Ver más tarde",
         "icon": "mdi-bookmark-plus-outline"},
        {"action": "like", "kind": "add", "label": "Me gusta",
         "icon": "mdi-thumb-up-outline"}]


# ---- account sections ---------------------------------------------------------------

FEED_ITEMS = {"entries": [
    {"id": "aaa111aaa111", "title": "Vídeo de un canal", "duration": 60,
     "channel": "Canal Uno", "live_status": None, "thumbnails": []},
    {"id": "bbb222bbb222", "title": "Otro vídeo", "duration": 120,
     "channel": "Canal Dos", "live_status": None, "thumbnails": []},
]}


def _logged_api():
    return FakeApi({"yt_cookies": ".youtube.com\tTRUE\t/\tTRUE\t0\tSID\tabc"})


async def test_sections_without_login_answer_with_the_hint(monkeypatch):
    """No session: the grid shows one honest row pointing at the button and
    search contributes nothing (the hint must not leak into every query)."""
    va._api = FakeApi()
    patch_extract(monkeypatch)
    for cls in (va.YoutubeSubsProvider,
                va.YoutubeWatchLaterProvider, va.YoutubeHistoryProvider,
                va.YoutubeSuggestedProvider, va.YoutubeContinueProvider):
        p = cls()
        items = await p.browse(None, 20)
        assert [it["ref"] for it in items] == ["yt:login"]
        assert "inicia sesión" in items[0]["title"]
        assert await p.search("nada", 10) == []


async def test_sections_list_the_feed(monkeypatch):
    """With a cookiefile the channel list rides yt-dlp's subscription
    extractor — channels as entities (ch: refs), not a video smoothie."""
    va._api = _logged_api()
    ex = patch_extract(monkeypatch, lambda url, extra: FEED_ITEMS)
    p = va.YoutubeSubsProvider()
    items = await p.browse(None, 20)
    assert [it["ref"] for it in items] == ["ch:aaa111aaa111", "ch:bbb222bbb222"]
    assert ex.calls[0][0] == "https://www.youtube.com/feed/channels"
    assert ex.calls[0][1]["extract_flat"] == "in_playlist"


async def test_sections_filter_and_page(monkeypatch):
    va._api = _logged_api()
    patch_extract(monkeypatch, lambda url, extra: FEED_ITEMS)
    p = va.YoutubeWatchLaterProvider()
    assert [it["ref"] for it in await p.browse("dos", 20)] == ["yt:bbb222bbb222"]
    assert [it["ref"] for it in await p.browse(None, 1, 1)] == ["yt:bbb222bbb222"]
    assert await p.browse(None, 1, 2) == []


async def test_feed_failure_says_why(monkeypatch):
    """The owner's rule: an inaccessible subscription list answers with the
    reason (the core turns it into a clear message), it never fills with
    loose videos. A dead video feed stays a quiet empty grid: the circuit
    breaker counts exceptions, and a missing history row is no news."""
    va._api = _logged_api()

    def boom(url, extra=None):
        raise RuntimeError("google says no")
    monkeypatch.setattr(va, "_extract", boom)
    with pytest.raises(LookupError) as ei:
        await va.YoutubeSubsProvider().browse(None, 20)
    assert "no se pudo leer la lista de canales" in str(ei.value)
    assert await va.YoutubeHistoryProvider().browse(None, 20) == []


# ---- hub sections (the core's Plugins tab) -----------------------------------------------

def test_hub_declares_both_halves_of_the_contract():
    """The core shows the hub card only when the provider declares sections()
    AND section() (a listed apartado nobody can fill is no apartado)."""
    p = va.YoutubeProvider()
    assert callable(p.sections) and callable(p.section)
    import inspect
    sig = inspect.signature(p.section)
    params = list(sig.parameters.values())
    assert params[2].name == "offset" and params[2].default == 0  # pages like browse


def test_ref_prefixes_declared_where_yt_resolves():
    """Every provider here resolves plain yt: refs, so every one declares the
    prefix: the core's TMDB card offers its Trailer only when some enabled
    provider declares yt:, and per-provider switches must not hide the button
    a still-alive provider could serve."""
    for cls in (va.YoutubeProvider, va.YoutubeLiveProvider, va.YoutubeSubsProvider,
                va.YoutubeWatchLaterProvider,
                va.YoutubeHistoryProvider, va.YoutubeSuggestedProvider,
                va.YoutubePlaylistsProvider, va.YoutubeLikedProvider,
                va.YoutubeContinueProvider):
        assert cls.ref_prefixes == ["yt:"]


def test_manifest_opts_out_of_navegar():
    """YouTube is searched and played, not browsed: capabilities.browse false
    hides it from Navegar and 404s /api/plugins/browse/* (core, 0c3bc01)."""
    m = json.loads(Path(va.__file__).with_name("manifest.json").read_text())
    assert m["capabilities"]["browse"] is False


async def test_hub_sections_list_the_apartados():
    """The owner's 18-dic order, tab by tab: Sugeridos first and landing
    (main: true — the core opens what declares main), then Suscripciones,
    Ver más tarde, Historial, Vídeos que me gustan and Continuar viendo
    (YouTube's own name for the half-watched rows — the 18-dic rename).
    Podcasts and Tus vídeos are gone without a trace."""
    secs = await va.YoutubeProvider().sections()
    assert [s["id"] for s in secs] == [
        "sugeridos", "suscripciones", "ver-mas-tarde", "historial",
        "me-gustan", "continuar-viendo"]
    assert [s["title"] for s in secs] == [
        "Sugeridos", "Suscripciones", "Ver más tarde", "Historial",
        "Vídeos que me gustan", "Continuar viendo"]
    assert [s["id"] for s in secs if s.get("main")] == ["sugeridos"]


async def test_hub_sections_declare_their_row_actions():
    """The core's mutation contract: a section declares mutations only for
    actions its rows support, each with an opaque action, a label and an
    icon — and the single /section/mutate route honors exactly these.
    The 19-dic lot: historial and continuar-viendo gain their own remove,
    and the two ADDs (watch-later, like) ride every section where videos
    show up without having been asked for."""
    secs = {s["id"]: s for s in await va.YoutubeProvider().sections()}
    assert secs["ver-mas-tarde"]["mutations"] == [
        {"action": "remove", "kind": "remove", "label": "Quitar de Ver más tarde",
         "icon": "mdi-bookmark-remove-outline"}]
    assert secs["me-gustan"]["mutations"] == [
        {"action": "unlike", "kind": "remove", "label": "Quitar «me gusta»",
         "icon": "mdi-thumb-down-outline"}]
    adds = [{"action": "watch-later", "kind": "add",
             "label": "Añadir a Ver más tarde",
             "icon": "mdi-bookmark-plus-outline"},
            {"action": "like", "kind": "add", "label": "Me gusta",
             "icon": "mdi-thumb-up-outline"}]
    assert secs["sugeridos"]["mutations"] == adds
    assert secs["historial"]["mutations"] == [
        {"action": "remove", "kind": "remove", "label": "Quitar del historial",
         "icon": "mdi-delete-outline"}] + adds
    assert secs["continuar-viendo"]["mutations"] == [
        {"action": "remove", "kind": "remove",
         "label": "Quitar de Continuar viendo",
         "icon": "mdi-eye-off-outline"}] + adds
    assert "mutations" not in secs["suscripciones"]
    # the ficha's pseudo-section is the route's business, never published
    # as a hub tab (sections() only walks _HUB_SECTIONS)
    assert "detalle" in va._SECTION_MUTATIONS
    assert "detalle" not in secs
    # every declared (section, action) is one the route accepts
    for sid, ms in va._SECTION_MUTATIONS.items():
        for m in ms:
            assert m.keys() == {"action", "kind", "label", "icon"}
    # the route is mounted (a declaration without the route is a lie the
    # core retires): same router as the unsubscribe
    paths = {r.path for r in va.router.routes}
    assert "/api/x-yt/section/mutate" in paths


async def test_hub_section_without_login_is_the_honest_row(monkeypatch):
    va._api = FakeApi()
    patch_extract(monkeypatch)
    items = await va.YoutubeProvider().section("suscripciones", 20)
    assert [it["ref"] for it in items] == ["yt:login"]
    assert "inicia sesión" in items[0]["title"]


async def test_hub_section_fills_and_pages_from_its_feed(monkeypatch):
    va._api = _logged_api()
    ex = patch_extract(monkeypatch, lambda url, extra: FEED_ITEMS)
    p = va.YoutubeProvider()
    items = await p.section("suscripciones", 20)
    assert [it["ref"] for it in items] == ["ch:aaa111aaa111", "ch:bbb222bbb222"]
    assert ex.calls[0][0] == "https://www.youtube.com/feed/channels"
    # offset rides the same positional contract as browse (the core pages it)
    assert [it["ref"] for it in await p.section("suscripciones", 1, 1)] == ["ch:bbb222bbb222"]
    assert await p.section("suscripciones", 1, 2) == []


async def test_hub_apartados_ride_their_own_feeds(monkeypatch):
    """Each apartado opens its own feed: Suscripciones→the subscription
    channel list, Historial→history, Ver más tarde→watch_later,
    Sugeridos→recommended. The innertube path is dead offline (no net), so
    each feed falls back to its cookie page — the designed fallback."""
    va._api = _logged_api()
    ex = patch_extract(monkeypatch, lambda url, extra: FEED_ITEMS)
    p = va.YoutubeProvider()
    for sec, url in [("suscripciones", "https://www.youtube.com/feed/channels"),
                     ("historial", "https://www.youtube.com/feed/history"),
                     ("ver-mas-tarde", "https://www.youtube.com/feed/watch_later"),
                     ("sugeridos", "https://www.youtube.com/feed/recommended")]:
        va._cache.clear()   # force a real fetch per apartado
        assert len(await p.section(sec, 5)) == 2
        assert ex.calls[-1][0] == url


async def test_hub_section_unknown_is_empty():
    """An unknown apartado answers with nothing: the core guards the call, an
    exception would count against the plugin's circuit breaker."""
    assert await va.YoutubeProvider().section("no-existe", 20) == []


# ---- quality: the master's entry point per device --------------------------------------

LADDER = ('#EXTM3U\n'
          '#EXT-X-STREAM-INF:BANDWIDTH=350000,RESOLUTION=426x240,CODECS="avc1.4d400d"\n'
          'https://m/v240.m3u8\n'
          '#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=854x480,CODECS="avc1.4d401f"\n'
          'https://m/v480.m3u8\n'
          '#EXT-X-STREAM-INF:BANDWIDTH=3000000,RESOLUTION=1280x720,CODECS="avc1.4d4020"\n'
          'https://m/v720.m3u8\n')


def test_filter_master_floor_lifts_the_entry_point():
    """?q=480: the oven maps the FIRST variant, so the first must be the
    lowest that clears the floor; the rest of the ladder stays (an ABR
    player may still ride it down)."""
    out = va._filter_master_avc1(LADDER, floor=480)
    assert out.index("v480") < out.index("v720") < out.index("v240")


def test_filter_master_floor_zero_keeps_the_show5_order():
    out = va._filter_master_avc1(LADDER, floor=0)
    assert out.index("v240") < out.index("v480") < out.index("v720")


def test_filter_master_floor_above_the_ladder_changes_nothing():
    """A floor nothing clears must not reorder anything: the safe order
    survives (better 240p than a variant the device can't decode)."""
    out = va._filter_master_avc1(LADDER, floor=1080)
    assert out.index("v240") < out.index("v480") < out.index("v720")


async def test_hls_master_q_lifts_the_first_variant(monkeypatch):
    """The relay knows the oven maps 0:v:0; ?q= is how the core (who knows
    the device) asks for a higher entry point. The STREAM-INF lines keep
    their order through the rewrite (the URIs become relay seg URLs)."""
    monkeypatch.setenv("VASS_PUBLIC_URL", "http://srv:8099")
    res = va._own_master_url("v1", "https://m/master.m3u8", vod=True)
    tok = res["url"].split("/hls/v1/")[1].split("/")[0]

    class MasterClient(FakeClient):
        async def get(self, url, headers=None):
            up = FakeUp(200, {"content-type": "application/vnd.apple.mpegurl"},
                        text=LADDER)
            up.url = url          # httpx echoes the final URL; the rewrite needs it
            return up
    monkeypatch.setattr(va, "_http", lambda: MasterClient())

    out = (await va.hls_master("v1", tok, q=480)).body.decode()
    assert out.index("BANDWIDTH=900000") < out.index("BANDWIDTH=3000000") \
        < out.index("BANDWIDTH=350000")
    # the default floor is 360 (the Show-5 trial): the entry point is the
    # lowest variant that clears it — 480 here, no 360 in this ladder
    out0 = (await va.hls_master("v1", tok)).body.decode()
    assert out0.index("BANDWIDTH=900000") < out0.index("BANDWIDTH=350000")
    # and q=240 stays the honest retreat
    out240 = (await va.hls_master("v1", tok, q=240)).body.decode()
    assert out240.index("BANDWIDTH=350000") < out240.index("BANDWIDTH=900000")


# ---- search depth -----------------------------------------------------------------------

async def test_search_cache_key_carries_the_size(monkeypatch):
    """A shallow page cached under the bare query must not silently cap the
    deeper page that follows: the fetch size rides in the cache key."""
    va._api = FakeApi()
    many = {"entries": [{"id": f"vid{i}", "title": f"t{i}", "duration": 10}
                        for i in range(60)]}
    ex = patch_extract(monkeypatch, lambda url, extra: many)
    assert len(await va.search_videos("x", 8)) == 8
    grid = await va.YoutubeProvider().browse("x", 60)
    assert len(grid) == 60
    assert [c[0] for c in ex.calls] == ["ytsearch8:x", "ytsearch60:x"]


async def test_browse_pages_deep_capped_at_100(monkeypatch):
    """ytsearchN paginates the real searcher (30 in ~1.5 s verified live);
    YouTube's own search runs out around 100, so that is where we stop too
    — no point eating the 20 s provider timeout on empty continuations."""
    va._api = FakeApi()
    many = {"entries": [{"id": f"vid{i}", "title": f"t{i}", "duration": 10}
                        for i in range(100)]}
    ex = patch_extract(monkeypatch, lambda url, extra: many)
    page2 = await va.YoutubeProvider().browse("x", 60, 60)
    assert len(page2) == 40
    assert ex.calls[-1][0] == "ytsearch100:x"


# ---- lote 3: idioma de la casa, ficha de canal, fechas, audio original ----------------

def test_yt_lang_defaults_to_the_house_and_maps_hints(monkeypatch):
    va._api = FakeApi()                       # no config → Spanish house
    assert va._yt_lang() == "es"
    va._api = FakeApi({"search_language": "en"})
    assert va._yt_lang() == "en"
    va._api = FakeApi({"search_language": "gl-ES"})   # base falls back
    assert va._yt_lang() == "gl"
    va._api = FakeApi({"search_language": "xx-YY"})   # unknown rides headers only
    assert va._yt_lang() == ""


def test_extract_pins_the_language_for_yt_dlp(monkeypatch):
    """yt-dlp forces hl=en (and rewrites our PREF hl) unless the lang
    extractor arg says otherwise — the owner's English-titled Spanish
    videos. The seam: a fake yt_dlp records the opts it was built with."""
    captured = {}

    class FakeYDL:
        def __init__(self, opts):
            captured.update(opts)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download=False):
            return {"id": "x"}

    fake = types.ModuleType("yt_dlp")
    fake.YoutubeDL = FakeYDL
    monkeypatch.setitem(sys.modules, "yt_dlp", fake)
    va._api = FakeApi({"search_language": "es"})
    assert va._extract("https://youtu.be/x") == {"id": "x"}
    assert captured["extractor_args"]["youtube"]["lang"] == ["es"]
    assert captured["extractor_args"]["youtube"]["approximate_date"] == ["true"]
    assert captured["accept_language"].startswith("es")
    assert captured["http_headers"]["Accept-Language"].startswith("es")
    # extras merge per-client: an android_vr retry must not drop the lang
    captured.clear()
    va._extract("https://youtu.be/x", {"extractor_args": {
        "youtube": {"player_client": ["android_vr"]}}})
    assert captured["extractor_args"]["youtube"]["player_client"] == ["android_vr"]
    assert captured["extractor_args"]["youtube"]["lang"] == ["es"]


def test_original_lang_finds_the_uploaders_voice():
    info = {"formats": [
        {"language": "ar", "format_note": "dubbed-auto"},
        {"language": "en-US", "format_note": "original (default)",
         "language_preference": 10}]}
    assert va._original_lang(info) == "en-US"
    # no note anywhere: the highest language_preference wins over the dubs
    info = {"formats": [{"language": "ar", "language_preference": -1},
                        {"language": "de", "language_preference": 5}]}
    assert va._original_lang(info) == "de"
    # nothing in the formats: the top-level language, or honest emptiness
    assert va._original_lang({"language": "pt", "formats": []}) == "pt"
    assert va._original_lang({"formats": []}) == ""


DUB_MASTER = ('#EXTM3U\n'
              '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud1",LANGUAGE="ar",'
              'NAME="Arabic (auto dub)",DEFAULT=NO,AUTOSELECT=YES,'
              'URI="a-ar.m3u8"\n'
              '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud1",LANGUAGE="en-US",'
              'NAME="American English - original",DEFAULT=NO,AUTOSELECT=YES,'
              'URI="a-en.m3u8"\n'
              '#EXT-X-STREAM-INF:BANDWIDTH=100,CODECS="avc1",AUDIO="aud1"\n'
              'v.m3u8\n')


def test_master_prefer_original_promotes_the_uploaders_voice():
    """The Arabic surprise (owner, 2026-12-16): a dubbed video's master
    marks NO rendition default and lists the original last, so the oven
    plays the first it sees. The original must come first and be DEFAULT."""
    out = va._master_prefer_original(DUB_MASTER, "en-US")
    auds = [l for l in out.splitlines() if "TYPE=AUDIO" in l]
    assert len(auds) == 2
    assert 'LANGUAGE="en-US"' in auds[0] and "DEFAULT=YES" in auds[0]
    assert "DEFAULT=NO" in auds[1]
    assert "BANDWIDTH" in out                       # the variants stay put
    # a language that isn't there but no original marker: as it came
    plain = DUB_MASTER.replace(" - original", "")
    assert va._master_prefer_original(plain, "fr") == plain
    # no original known: the master rides untouched
    assert va._master_prefer_original(DUB_MASTER, "") == DUB_MASTER


def test_master_prefer_original_demotes_a_rival_default():
    rival = DUB_MASTER.replace('LANGUAGE="ar",NAME="Arabic (auto dub)",'
                               'DEFAULT=NO', 'LANGUAGE="ar",NAME="Arabic",'
                               'DEFAULT=YES')
    out = va._master_prefer_original(rival, "en-US")
    auds = [l for l in out.splitlines() if "TYPE=AUDIO" in l]
    assert "DEFAULT=YES" in auds[0] and "DEFAULT=NO" in auds[1]


def test_master_prefer_original_promotes_in_every_group():
    """Google's real shape (c3p-DSKf3yo): two audio groups, each with the
    original last — every group needs its DEFAULT, not just the first."""
    lines = DUB_MASTER.splitlines()
    auds1 = [l for l in lines if "TYPE=AUDIO" in l]
    rest = [l for l in lines if "TYPE=AUDIO" not in l]
    auds2 = [l.replace("aud1", "aud2") for l in auds1]
    two = "\n".join([rest[0]] + auds1 + auds2 + rest[1:]) + "\n"
    out = va._master_prefer_original(two, "en-US")
    got = [l for l in out.splitlines() if "TYPE=AUDIO" in l]
    assert len(got) == 4
    assert "aud1" in got[0] and "en-US" in got[0] and "DEFAULT=YES" in got[0]
    assert "aud2" in got[2] and "en-US" in got[2] and "DEFAULT=YES" in got[2]
    assert sum("DEFAULT=YES" in a for a in got) == 2   # one per group


async def test_resolve_stores_the_original_language(monkeypatch):
    va._api = FakeApi()
    monkeypatch.setenv("VASS_PUBLIC_URL", "http://srv:8099")
    dubbed = dict(HLS_INFO, language="en-US", formats=HLS_INFO["formats"] + [
        {"format_id": "251", "vcodec": "none", "acodec": "opus",
         "protocol": "m3u8_native",
         "manifest_url": "https://manifest.googlevideo.com/m.m3u8",
         "language": "en-US", "format_note": "original (default)"}])
    patch_extract(monkeypatch, lambda url, extra: dubbed)
    await va.resolve_ref("yt:vidhls")
    assert va._hls_sessions[next(iter(va._hls_sessions))]["orig"] == "en-US"


async def test_hls_master_serves_the_original_as_default(monkeypatch):
    """End to end on our side: the master the players get must have the
    uploader's rendition DEFAULT and first — that is what the oven maps."""
    monkeypatch.setenv("VASS_PUBLIC_URL", "http://srv:8099")
    res = va._own_master_url("v1", "https://m/master.m3u8", vod=True,
                             orig="en-US")
    tok = res["url"].split("/hls/v1/")[1].split("/")[0]

    class DubMaster(FakeClient):
        async def get(self, url, headers=None):
            up = FakeUp(200, {"content-type": "application/vnd.apple.mpegurl"},
                        text=DUB_MASTER)
            up.url = url
            return up
    monkeypatch.setattr(va, "_http", lambda: DubMaster())
    body = (await va.hls_master("v1", tok)).body.decode()
    auds = [l for l in body.splitlines() if "TYPE=AUDIO" in l]
    assert 'LANGUAGE="en-US"' in auds[0] and "DEFAULT=YES" in auds[0]


def test_video_item_carries_dates_and_views():
    ts = 1765000000
    it = va._video_item({"id": "v1", "title": "t", "view_count": 11000,
                         "timestamp": ts, "duration": 10})
    assert it["view_count"] == 11000
    assert it["upload_date"] == time.strftime("%Y%m%d", time.gmtime(ts))
    bare = va._video_item({"id": "v2", "title": "t"})
    assert "upload_date" not in bare and "view_count" not in bare


def test_parse_count_reads_localized_counts():
    assert va._parse_count("624 K suscriptores") == 624_000
    assert va._parse_count("3,5 K vídeos") == 3_500
    assert va._parse_count("1.2M subscribers") == 1_200_000
    assert va._parse_count("123 vídeos") == 123
    assert va._parse_count("sin número") is None
    assert va._parse_count("") is None


def test_rel_time_dates_from_the_tiles_own_words():
    """The owner's rule (17-dic): every row carries the date YouTube's own
    words say — the bucket's approximate day included, approximation on
    purpose. Absence only for words that say nothing at all."""
    def days_ago(n):
        return time.strftime("%Y%m%d", time.gmtime(time.time() - n))
    # es: the buckets that pin the day
    assert va._rel_time_date("1,1 M de visualizaciones · hace 3 días") \
        == days_ago(3 * 86400)
    assert va._rel_time_date("hace 1 día") == days_ago(86400)
    # sub-day buckets: the expected day is (now − the bucket), not "today" —
    # a fixed today would flip the moment the run crosses midnight UTC
    assert va._rel_time_date("hace 1 hora") == days_ago(3600)
    assert va._rel_time_date("hace 23 horas") == days_ago(23 * 3600)
    assert va._rel_time_date("hace 30 minutos") == days_ago(1800)
    assert va._rel_time_date("hace 1 semana") == days_ago(7 * 86400)
    assert va._rel_time_date("hace 2 semanas") == days_ago(14 * 86400)
    # es: the wide buckets — the bucket's newest day (YouTube's own
    # approximation, what «hace 7 meses» says to the viewer)
    assert va._rel_time_date("hace 1 mes") == days_ago(30 * 86400)
    assert va._rel_time_date("hace 7 meses") == days_ago(7 * 30 * 86400)
    assert va._rel_time_date("hace 1 año") == days_ago(365 * 86400)
    assert va._rel_time_date("hace 2 años") == days_ago(2 * 365 * 86400)
    # en twins
    assert va._rel_time_date("2 days ago") == days_ago(2 * 86400)
    assert va._rel_time_date("1 week ago") == days_ago(7 * 86400)
    assert va._rel_time_date("5 minutes ago") == days_ago(300)
    assert va._rel_time_date("2 hours ago") == days_ago(2 * 3600)
    assert va._rel_time_date("1 month ago") == days_ago(30 * 86400)
    assert va._rel_time_date("1 year ago") == days_ago(365 * 86400)
    # the TV client's abbreviations parse to the same buckets
    assert va._rel_time_date("152 K · hace 5 d") == days_ago(5 * 86400)
    assert va._rel_time_date("hace 2 sem.") == days_ago(14 * 86400)
    assert va._rel_time_date("hace 3 h") == days_ago(3 * 3600)
    assert va._rel_time_date("hace 7 m") == days_ago(7 * 30 * 86400)
    assert va._rel_time_date("hace 1 a") == days_ago(365 * 86400)
    # the only honest absence: words that say nothing
    assert va._rel_time_date("sin fecha") is None
    assert va._rel_time_date("") is None


def test_abs_dates_from_the_tiles_own_words():
    """Wherever innertube spells the real day, that IS the row's date —
    exact, and no bucket spacing touches it."""
    assert va._rel_time_date("13 de nov. de 2025") == "20251113"
    assert va._rel_time_date("82 K visualizaciones · 3 de diciembre de 2024") \
        == "20241203"
    assert va._rel_time_date("Nov 13, 2025") == "20251113"
    assert va._rel_time_date("13 Nov 2025") == "20251113"
    assert va._rel_time_date("1 de ene. de 2026") == "20260101"
    assert va._abs_time_date("82 K visualizaciones") is None
    # an absolute date carries no bucket: nothing to re-space
    assert va._rel_time_window("13 de nov. de 2025") == ("20251113", None)


def _spreadable(n, when):
    return [va._tab_row_item(_lockup_row(f"v{i}", f"t{i}",
                                         "100 K visualizaciones", when))
            for i in range(n)]


def test_spread_spaces_a_bucket_run_across_its_window():
    """«hace 1 mes» ×5 of a weekly show must not paint 5 identical dates
    (the owner's capture): the run gets the bucket's 30-day window to
    itself, strictly decreasing at ~the channel's rhythm."""
    rows = _spreadable(5, "hace 1 mes")
    assert all(r["_win"] == (1, 2592000) for r in rows)
    va._spread_rows(rows)
    assert all("_win" not in r for r in rows)      # consumed, never travels
    ts = [va._d2ts(r["upload_date"]) for r in rows]
    assert all(a > b for a, b in zip(ts, ts[1:]))  # strictly decreasing
    steps = [(a - b) // 86400 for a, b in zip(ts, ts[1:])]
    assert steps == [5, 5, 5, 5]                  # 30 days / (5+1)
    # the run sits inside the bucket's window (30..59 days ago)
    assert abs((time.time() - ts[0]) / 86400 - 30) <= 1
    assert abs((time.time() - ts[-1]) / 86400 - 50) <= 1


def test_spread_caps_the_step_at_a_week():
    """A year-long bucket («hace 1 año») holding a whole season of weekly
    rows spaces them at the weekly rhythm, not 12 days apart."""
    rows = _spreadable(20, "hace 1 año")
    va._spread_rows(rows)
    ts = [va._d2ts(r["upload_date"]) for r in rows]
    assert all(a > b for a, b in zip(ts, ts[1:]))
    steps = [(a - b) // 86400 for a, b in zip(ts, ts[1:])]
    assert steps == [7] * 19


def test_spread_continues_from_the_previous_page():
    """A bucket run straddling the page border: the next page continues
    below the previous page's last date — the accumulated grid never
    repeats one."""
    rows = _spreadable(3, "hace 1 mes")
    prev = time.strftime("%Y%m%d", time.gmtime(time.time() - 40 * 86400))
    va._spread_rows(rows, prev)
    ts = [va._d2ts(r["upload_date"]) for r in rows]
    assert ts[0] < va._d2ts(prev)
    assert all(a > b for a, b in zip(ts, ts[1:]))


def test_spread_passes_exact_days_through_as_anchors():
    """RSS-exact or absolute-word rows keep their true day and anchor the
    buckets that follow them."""
    rows = _spreadable(2, "hace 1 mes")
    exact = time.strftime("%Y%m%d", time.gmtime(time.time() - 25 * 86400))
    rows.insert(0, {"ref": "yt:rss", "upload_date": exact})   # no _win
    va._spread_rows(rows)
    assert rows[0]["upload_date"] == exact
    ts = [va._d2ts(r["upload_date"]) for r in rows[1:]]
    assert ts[0] < va._d2ts(exact)


def test_tile_dates_itself_from_its_words():
    t = json.loads(json.dumps(TILE))
    t["metadata"]["tileMetadataRenderer"]["lines"].append(
        {"lineRenderer": {"items": [{"lineItemRenderer": {"text": {"runs": [
            {"text": "1,1 M de visualizaciones · hace 3 días"}]}}}]}})
    it = va._tile_item(t)
    assert it["channel"] == "Canal Uno"
    assert it["upload_date"] == time.strftime(
        "%Y%m%d", time.gmtime(time.time() - 3 * 86400))


async def test_innertube_browse_asks_for_the_house_language(monkeypatch):
    """Sugeridos came back titled in English: the TV browse never said hl."""
    va._api = FakeApi({"yt_tokens": {"access_token": "AT",
                                     "expires": time.time() + 3600}})
    sent = {}

    class CapClient:
        async def post(self, url, json=None, headers=None):
            sent.update(json)
            return OAuthResp(json_data={})
    monkeypatch.setattr(va, "_http", lambda: CapClient())
    await va._innertube_payload("FEsubscriptions")
    assert sent["context"]["client"]["hl"] == "es"


# the shape captured live off youtube.com (2026-12-16, Alán Barroso):
# the header carries the counts, the tiles their relative dates
CHAN_BROWSE = {
    "header": {"pageHeaderViewModel": {
        "title": {"dynamicTextViewModel": {"text": {"content": "Alán Barroso"}}},
        "image": {"decoratedAvatarViewModel": {"avatar": {"avatarViewModel": {
            "image": {"sources": [{"url": "https://yt3.example/avatar.jpg"}]}}}}},
        "description": {"descriptionPreviewViewModel": {"description": {
            "content": "Vídeos diarios. Novedades."}}},
        "metadata": {"contentMetadataViewModel": {"metadataRows": [
            {"metadataParts": [{"text": {"content": "@AlanBarrosoClips"}}]},
            {"metadataParts": [
                {"text": {"content": "624 K suscriptores"}},
                {"text": {"content": "3,5 K vídeos"}},
            ]},
        ]}},
    }},
    "contents": {"lockups": [{"lockupViewModel": {
        "contentId": "aaa111aaa111",
        "metadata": {"lockupMetadataViewModel": {
            "title": {"content": "t"},
            "metadata": {"contentMetadataViewModel": {"metadataRows": [
                {"metadataParts": [
                    {"text": {"content": "1,1 M de visualizaciones"}}]},
                {"metadataParts": [{"text": {"content": "hace 3 días"}}]},
            ]}},
        }},
    }}]},
}


def test_channel_meta_of_reads_the_header():
    meta = va._channel_meta_of(CHAN_BROWSE)
    assert meta["title"] == "Alán Barroso"
    assert meta["handle"] == "@AlanBarrosoClips"
    assert meta["subscriber_count"] == 624_000
    assert meta["video_count"] == 3_500
    assert meta["description"] == "Vídeos diarios. Novedades."
    assert meta["avatar"] == "https://yt3.example/avatar.jpg"
    assert va._channel_meta_of({}) == {}


def test_channel_tile_dates_reads_the_tiles():
    dates = va._channel_tile_dates(CHAN_BROWSE)
    assert dates["aaa111aaa111"]["view_count"] == 1_100_000
    assert dates["aaa111aaa111"]["upload_date"] == time.strftime(
        "%Y%m%d", time.gmtime(time.time() - 3 * 86400))


RSS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"
      xmlns:yt="http://www.youtube.com/xml/schemas/2015">
  <entry><yt:videoId>aaa111aaa111</yt:videoId>
    <published>2026-12-11T15:09:28+00:00</published></entry>
  <entry><yt:videoId>bbb222bbb222</yt:videoId>
    <published>2026-12-04T15:28:36+00:00</published></entry>
</feed>"""


async def test_channel_rss_dates_parses_the_exact_days(monkeypatch):
    class RssClient:
        async def get(self, url, headers=None):
            assert "channel_id=UCx" in url
            return OAuthResp(text=RSS_XML)
    monkeypatch.setattr(va, "_http", lambda: RssClient())
    assert await va._channel_rss_dates("UCx") == {
        "aaa111aaa111": "20261211", "bbb222bbb222": "20261204"}


async def test_channel_rss_dates_dry_when_youtube_quiet(monkeypatch):
    class RssClient:
        async def get(self, url, headers=None):
            return OAuthResp(status=500, text="")
    monkeypatch.setattr(va, "_http", lambda: RssClient())
    assert await va._channel_rss_dates("UCx") == {}


async def test_channel_detail_rss_exact_day_beats_the_bucket_words(monkeypatch):
    """The RSS knows the real publish time of the latest 15 uploads: on
    page 1 it overrides whatever the tab's coarse words guessed."""
    va._api = FakeApi()
    patch_extract(monkeypatch, lambda url, extra: FEED_ITEMS)

    async def fake_browse(uc):
        return CHAN_BROWSE
    monkeypatch.setattr(va, "_channel_browse", fake_browse)

    async def fake_rss(uc):
        return {"aaa111aaa111": "20251113"}
    monkeypatch.setattr(va, "_channel_rss_dates", fake_rss)
    d = await va._channel_detail("ch:UC-szrWWIUhm8Imy9s8fWHng")
    assert d["episodes"][0]["upload_date"] == "20251113"
    # the second row: the RSS doesn't know it and the tab words don't pin
    # a day either — honest absence, no fabricated date
    assert "upload_date" not in d["episodes"][1]


async def test_channel_detail_announces_metadata_and_dates(monkeypatch):
    """Lote 3 contract with the core (the «ficha de canal»): the card
    announces channel_meta — avatar, @handle, subscribers, videos,
    description. When the Videos tab doesn't answer (here: offline _http),
    the flat fallback merges the dates the header's own tiles knew."""
    va._api = FakeApi()
    patch_extract(monkeypatch, lambda url, extra: FEED_ITEMS)

    async def fake_browse(uc):
        return CHAN_BROWSE
    monkeypatch.setattr(va, "_channel_browse", fake_browse)
    d = await va._channel_detail("ch:UC-szrWWIUhm8Imy9s8fWHng")
    cm = d["channel_meta"]
    assert cm["avatar"] == "https://yt3.example/avatar.jpg"
    assert cm["handle"] == "@AlanBarrosoClips"
    assert cm["subscribers"] == 624_000
    assert cm["videos"] == 3_500
    assert cm["description"] == "Vídeos diarios. Novedades."
    first = d["episodes"][0]
    assert first["ref"] == "yt:aaa111aaa111"
    assert first["view_count"] == 1_100_000
    assert "upload_date" in first
    assert d["episodes_more"] is False


async def test_channel_pages_are_real(monkeypatch):
    """The 60-row wall was a hard cut: pages are real now, 60 at a time.
    The core's contract: detail(ref, page) with page 0-based, detected by
    signature, and episodes_more while the page came back full."""
    va._api = FakeApi()
    sixty = {"entries": [{"id": f"v{i}", "title": f"t{i}", "duration": 10}
                         for i in range(60)]}
    ex = patch_extract(monkeypatch, lambda url, extra: sixty)

    async def no_browse(uc):
        return {}
    monkeypatch.setattr(va, "_channel_browse", no_browse)
    d = await va._channel_detail("ch:UC-szrWWIUhm8Imy9s8fWHng", 1)
    url, extra = ex.calls[0]
    assert extra["playliststart"] == 61 and extra["playlistend"] == 120
    assert d["ref"] == "ch:UC-szrWWIUhm8Imy9s8fWHng"   # the page is not the ref
    assert d["episodes_more"] is True
    # the provider's detail accepts the second positional (the core's
    # signature detection for «cargar más»)
    import inspect
    sig = inspect.signature(va.YoutubeSubsProvider().detail)
    assert list(sig.parameters)[1] == "page"


# ---- channel Videos tab through innertube: every row dated (0.8.1) ----------------

def _lockup_row(vid, title, views, when, dur="20:31"):
    """One Videos-tab row as the WEB lockupViewModel answers it (shape
    captured live 2026-12-17, Alán Barroso: «82 K visualizaciones» and
    «hace 13 horas» in the metadata words, the duration as a badge)."""
    return {"richItemRenderer": {"content": {"lockupViewModel": {
        "contentId": vid,
        "contentImage": {"thumbnailViewModel": {
            "image": {"sources": [{"url": f"https://i.example/{vid}.jpg",
                                   "width": 720}]},
            "overlays": [{"thumbnailBottomOverlayViewModel": {"badges": [
                {"thumbnailBadgeViewModel": {"text": dur}}]}}]},
        },
        "metadata": {"lockupMetadataViewModel": {
            "title": {"content": title},
            "metadata": {"contentMetadataViewModel": {"metadataRows": [
                {"metadataParts": [
                    {"text": {"content": views}},
                    {"text": {"content": when}}]},
            ]}},
        }},
    }}}}


CHAN_TAB_PAGE = {"contents": {"twoColumnBrowseResultsRenderer": {"tabs": [
    {"tabRenderer": {"content": {"richGridRenderer": {"contents": [
        _lockup_row("aaa111aaa111", "POCAS HORAS...",
                    "82 K visualizaciones", "hace 13 horas"),
        _lockup_row("bbb222bbb222", "TRUMP ENLOQUECE",
                    "128 K visualizaciones", "hace 15 horas", "1:02:03"),
        {"continuationItemRenderer": {"continuationEndpoint": {
            "continuationCommand": {"token": "TOK-P2"}}}},
    ]}}}}]}}}

CHAN_TAB_CONT = {"onResponseReceivedActions": [
    {"appendContinuationItemsAction": {"continuationItems": [
        _lockup_row("ccc333ccc333", "EL JUICIO",
                    "191 K visualizaciones", "hace 2 semanas"),
    ]}}]}


class TabClient:
    """Answers the innertube calls of the tab route in request order."""

    def __init__(self, pages):
        self.pages = pages
        self.sent = []

    async def post(self, url, json=None, headers=None):
        self.sent.append(json)
        return OAuthResp(json_data=self.pages[len(self.sent) - 1])


def test_videos_tab_params_prefers_the_channels_own_endpoint():
    payload = {"tabs": [{"tabRenderer": {
        "endpoint": {
            "commandMetadata": {"webCommandMetadata": {"url": "/@x/videos"}},
            "browseEndpoint": {"browseId": "UCx", "params": "P1"}}}}]}
    assert va._videos_tab_params(payload) == "P1"
    # a dry header falls back to the known static params
    assert va._videos_tab_params({}) == va._VIDEOS_TAB_PARAMS


def test_tab_row_reads_the_video_renderer_shape():
    row = {"videoRenderer": {
        "videoId": "vid123",
        "title": {"runs": [{"text": "título"}]},
        "publishedTimeText": {"simpleText": "hace 3 días"},
        "viewCountText": {"runs": [{"text": "1,1 M de visualizaciones"}]},
        "lengthText": {"simpleText": "12:34"},
        "thumbnails": [{"url": "https://i.example/t.jpg", "width": 480}]}}
    it = va._tab_row_item({"richItemRenderer": {"content": row}})
    assert it["ref"] == "yt:vid123" and it["title"] == "título"
    assert it["upload_date"] == time.strftime(
        "%Y%m%d", time.gmtime(time.time() - 3 * 86400))
    assert it["view_count"] == 1_100_000
    assert it["duration_ms"] == (12 * 60 + 34) * 1000
    assert it["poster"] == "https://i.example/t.jpg"


def test_tab_row_live_says_live_and_keeps_the_honest_absence():
    it = va._tab_row_item(_lockup_row("live123", "DIRECTO",
                                      "1,2 K viendo ahora", "",
                                      dur="EN DIRECTO"))
    assert it["live"] is True                      # no duration: live
    assert it["view_count"] == 1_200
    assert "upload_date" not in it                 # «EN DIRECTO» dates nothing


async def test_channel_tab_pages_date_every_row(monkeypatch):
    """The owner's complaint (17-dic): only the first rows carried dates.
    The tab's own rows know theirs — page 1 AND page 2, one request each."""
    va._api = FakeApi()

    async def fake_browse(uc):
        return CHAN_BROWSE
    monkeypatch.setattr(va, "_channel_browse", fake_browse)
    client = TabClient([CHAN_TAB_PAGE, CHAN_TAB_CONT])
    monkeypatch.setattr(va, "_http", lambda: client)

    d = await va._channel_detail("ch:UC-szrWWIUhm8Imy9s8fWHng")
    eps = d["episodes"]
    assert [e["ref"] for e in eps] == ["yt:aaa111aaa111", "yt:bbb222bbb222"]
    assert all("upload_date" in e and "view_count" in e for e in eps)
    assert eps[0]["upload_date"] == time.strftime(
        "%Y%m%d", time.gmtime(time.time() - 13 * 3600))
    assert eps[0]["view_count"] == 82_000
    assert eps[1]["duration_ms"] == (3600 + 2 * 60 + 3) * 1000
    assert eps[0]["channel"] == "Alán Barroso"     # from the header meta
    assert d["episodes_more"] is True
    # the tab was opened with the params the channel's own endpoint says
    assert client.sent[0]["params"] == va._VIDEOS_TAB_PARAMS
    # page 1 rides the continuation token page 0 left behind
    d2 = await va._channel_detail("ch:UC-szrWWIUhm8Imy9s8fWHng", 1)
    assert client.sent[1]["continuation"] == "TOK-P2"
    e2 = d2["episodes"][0]
    assert e2["ref"] == "yt:ccc333ccc333"
    assert "upload_date" in e2 and e2["view_count"] == 191_000
    assert d2["episodes_more"] is False


async def test_channel_tab_dead_falls_back_to_the_flat_tab(monkeypatch):
    """innertube silent (offline _http): the yt-dlp flat tab still lists
    the videos and the header tiles date what they know — the 0.8.0 card."""
    va._api = FakeApi()
    patch_extract(monkeypatch, lambda url, extra: FEED_ITEMS)

    async def fake_browse(uc):
        return CHAN_BROWSE
    monkeypatch.setattr(va, "_channel_browse", fake_browse)
    d = await va._channel_detail("ch:UC-szrWWIUhm8Imy9s8fWHng")
    assert [e["ref"] for e in d["episodes"]] == ["yt:aaa111aaa111",
                                                 "yt:bbb222bbb222"]
    assert d["episodes"][0]["view_count"] == 1_100_000   # merged from tiles


def test_stale_module_guard(tmp_path):
    """The core's update flow (drop + rescan) reuses the module already in
    sys.modules: the manifest on disk can be newer than the code being
    registered. 17-dic, silently: the owner updated to 0.8.1, the log said
    «v0.8.1 loaded» (fresh manifest) while memory kept serving 0.8.0's
    undated flat tab. The guard makes that lie speak up at register()."""
    m = tmp_path / "manifest.json"
    m.write_text('{"version": "9.9.9"}')
    msg = va._stale_module(str(m), "0.8.1")
    assert msg and "STALE MODULE" in msg
    assert "0.8.1" in msg and "9.9.9" in msg and "restart" in msg
    # agreement: nothing to say
    m.write_text('{"version": "0.8.1"}')
    assert va._stale_module(str(m), "0.8.1") is None
    # a manifest that can't be read is never a reason to take a plugin down
    assert va._stale_module(str(tmp_path / "nowhere.json"), "0.8.1") is None
    m.write_text("not json at all")
    assert va._stale_module(str(m), "0.8.1") is None


def test_shipped_manifest_matches_the_shipped_code():
    """Repo discipline: the manifest riding next to the module must agree
    with __version__ — a bump that forgets one of the two would make every
    honest load look stale."""
    manifest = Path(va.__file__).with_name("manifest.json")
    assert va._stale_module(str(manifest), va.__version__) is None


# ---- 18-dic lot: clickable channel, file details, real unsubscribe --------------------

WATCH_INFO = {
    "id": "qdfXYN5kMBY", "title": "Dune: trailer", "duration": 169,
    "channel": "Warner Bros. Pictures España",
    "channel_id": "UCp68Fl3Nba3cH4cCrUUC-Rw",
    "live_status": "not_live",
    "formats": [{"format_id": "18", "ext": "mp4", "vcodec": "avc1.4d401f",
                 "acodec": "mp4a.40.2", "height": 360, "tbr": 411,
                 "filesize": 9_200_000, "url": "https://g/x.mp4"}],
}


async def test_resolve_announces_the_uploader_channel(monkeypatch):
    """The core paints the channel name clickable in the ficha (owner's
    18-dic lot): the UC is in the extraction, so every resolve — search,
    section, suggested, trailer — can open its channel card."""
    va._api = FakeApi()
    patch_extract(monkeypatch, lambda url, extra: WATCH_INFO)
    r = await va.resolve_ref("yt:qdfXYN5kMBY")
    assert r["channel_ref"] == "ch:UCp68Fl3Nba3cH4cCrUUC-Rw"
    assert r["channel_name"] == "Warner Bros. Pictures España"


async def test_resolve_channel_announce_is_honest_about_the_unknown(monkeypatch):
    """A video whose extraction doesn't name a UC announces no ref: the
    core keeps the name plain text rather than a dead link."""
    va._api = FakeApi()
    info = {k: v for k, v in WATCH_INFO.items()
            if k not in ("channel_id", "channel")}
    info["uploader"] = "Alguien"
    patch_extract(monkeypatch, lambda url, extra: info)
    r = await va.resolve_ref("yt:qdfXYN5kMBY")
    assert "channel_ref" not in r
    assert r["channel_name"] == "Alguien"


async def test_video_detail_announces_channel_ref(monkeypatch):
    va._api = FakeApi()
    patch_extract(monkeypatch, lambda url, extra: WATCH_INFO)
    d = await va._video_detail("yt:qdfXYN5kMBY")
    assert d["channel_ref"] == "ch:UCp68Fl3Nba3cH4cCrUUC-Rw"
    assert d["channel_name"] == "Warner Bros. Pictures España"


def test_video_item_carries_channel_ref_when_the_row_knows_it():
    e = dict(FLAT_SEARCH["entries"][0], channel_id="UCp68Fl3Nba3cH4cCrUUC-Rw")
    assert va._video_item(e)["channel_ref"] == "ch:UCp68Fl3Nba3cH4cCrUUC-Rw"
    assert "channel_ref" not in va._video_item(FLAT_SEARCH["entries"][0])


def test_codec_label_normalizes_without_lying():
    assert va._codec_label("avc1.4d401f") == "H.264"
    assert va._codec_label("mp4a.40.2") == "AAC"
    assert va._codec_label("opus") == "Opus"
    assert va._codec_label("hvc1.1.6.L153") == "H.265"
    assert va._codec_label("av01.0.14M.08") == "AV1"
    assert va._codec_label("none") is None          # a video-only slot
    assert va._codec_label(None) is None
    assert va._codec_label("fancy.1.2") == "FANCY"  # unknown: its own name


# a master with the RESOLUTION attributes the real ones carry (the shared
# MASTER_TEXT above predates them: it only feeds the avc1 filter test)
MASTER_FACTS_TEXT = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=500000,RESOLUTION=640x360,CODECS="avc1.4d401e,mp4a.40.2",AUDIO="a"
https://m/v360.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720,CODECS="avc1.4d401f,mp4a.40.2",AUDIO="a"
https://m/v720.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=9000000,RESOLUTION=1920x1080,CODECS="vp09.00.40.08,opus",AUDIO="a"
https://m/v1080vp9.m3u8
"""


async def test_master_facts_reads_ladder_and_codecs(monkeypatch):
    """The file card's ladder is what the relay actually serves (19-dic:
    the ceiling is the source's, not 720): every h264 rung plus the VP9
    rungs ABOVE the tallest h264 — and the codecs are those same served
    variants', so the labels match what the device can receive."""
    class MasterClient:
        async def get(self, url, headers=None):
            return FakeUp(200, {}, text=MASTER_FACTS_TEXT)
    monkeypatch.setattr(va, "_http", lambda: MasterClient())
    facts = await va._master_facts("https://m/master.m3u8")
    assert [q["q"] for q in facts["qualities"]] == [360, 720, 1080]
    assert facts["resolutions"] == [360, 720, 1080]
    assert facts["video_codecs"] == ["H.264", "VP9"]
    assert facts["audio_codecs"] == ["AAC", "Opus"]


async def test_resolve_file_block_progressive(monkeypatch):
    """'Detalles del archivo' wants content (owner's 18-dic lot): the
    progressive answer carries duration, height, codecs, container and
    size — all free from the extraction."""
    va._api = FakeApi()
    patch_extract(monkeypatch, lambda url, extra: WATCH_INFO)
    r = await va.resolve_ref("yt:qdfXYN5kMBY")
    assert r["file"] == {"duration": 169, "resolutions": [360],
                         "video_codec": "H.264", "audio_codec": "AAC",
                         "container": "mp4", "size_mb": 9.2}


async def test_resolve_file_block_hls(monkeypatch):
    va._api = FakeApi()
    monkeypatch.setenv("VASS_PUBLIC_URL", "http://srv:8099")
    patch_extract(monkeypatch, lambda url, extra: dict(HLS_INFO))

    class MasterClient:
        async def get(self, url, headers=None):
            return FakeUp(200, {}, text=MASTER_FACTS_TEXT)
    monkeypatch.setattr(va, "_http", lambda: MasterClient())
    r = await va.resolve_ref("yt:vidhls")
    f = r["file"]
    assert f["duration"] == 600
    assert f["resolutions"] == [1080, 720, 360]  # top-down, ceiling = source
    assert f["video_codec"] == "H.264 / VP9" and f["audio_codec"] == "AAC / Opus"
    assert f["container"] == "hls"
    assert "size_mb" not in f                  # HLS: nobody knows the size


async def test_resolve_live_file_block_is_minimal_and_honest(monkeypatch):
    monkeypatch.setenv("VASS_PUBLIC_URL", "http://va.test:8099")
    patch_extract(monkeypatch, lambda url, extra: LIVE_INFO)
    r = await va.resolve_ref("yt:rFZHOHl-L8A")
    assert r["file"] == {"live": True, "container": "hls"}


# ---- unsubscribe ------------------------------------------------------------------------

import base64 as _b64

CHAN_TAB_B = {"tabRenderer": {
    "endpoint": {"browseEndpoint": {
        "browseId": "FEsubscriptions",
        "params": _b64.b64encode(b"UC" + b"y" * 22).decode()}},
    "title": "Segundo Canal",
    "thumbnail": {"thumbnails": [{"url": "//yt3/otro.jpg"}]}}}


class UnsubClient:
    """The TV browse (subscription list) plus the unsubscribe POST; the
    list is mutable so a test can script what YouTube says afterwards."""

    def __init__(self, chans):
        self.chans = list(chans)
        self.posts = []
        self.unsub_status = 200
        self.unsub_json = {"status": "STATUS_SUCCEEDED"}

    async def post(self, url, json=None, headers=None):
        self.posts.append((url, json, headers))
        if url == va._INNERTUBE_UNSUBSCRIBE:
            self.chans = [c for c in self.chans
                          if c.get("tabRenderer", {}).get("title")
                          != "Alán Barroso"]
            return OAuthResp(status=self.unsub_status, json_data=self.unsub_json)
        return OAuthResp(json_data={"contents": {"nav": list(self.chans)}})

    async def get(self, url, params=None, headers=None):
        raise AssertionError(url)


def _session():
    va._api = FakeApi({"yt_tokens": {"access_token": "AT",
                                     "expires": time.time() + 3600}})


async def test_unsubscribe_dry_run_sends_nothing(monkeypatch):
    """The documented dry-run: everything up to the wire. Proves the wiring
    (session, list, ref) without mutating the owner's account."""
    _session()
    client = UnsubClient([CHAN_TAB, CHAN_TAB_B])
    monkeypatch.setattr(va, "_http", lambda: client)
    res = await va.unsubscribe(FakeRequest(
        {"channel": "ch:UC-szrWWIUhm8Imy9s8fWHng", "dry_run": True}))
    assert res["ok"] and res["dry_run"] and res["sent"] is False
    assert res["name"] == "Alán Barroso"
    assert all(url != va._INNERTUBE_UNSUBSCRIBE for url, _, _ in client.posts)


async def test_unsubscribe_real_is_verified_against_the_fresh_list(monkeypatch):
    """The verification the owner asked for: after the POST the list is
    re-read from YouTube (cache purged) and the channel must be gone."""
    _session()
    client = UnsubClient([CHAN_TAB, CHAN_TAB_B])
    monkeypatch.setattr(va, "_http", lambda: client)
    res = await va.unsubscribe(FakeRequest(
        {"channel": "ch:UC-szrWWIUhm8Imy9s8fWHng"}))
    assert res["ok"] and res["sent"] and res["verified"] is True
    unsubs = [p for p in client.posts if p[0] == va._INNERTUBE_UNSUBSCRIBE]
    assert len(unsubs) == 1                    # exactly one mutation
    _, body, headers = unsubs[0]
    assert body["channelIds"] == ["UC-szrWWIUhm8Imy9s8fWHng"]
    assert body["params"] == "CgIIAhgA"
    assert headers["Authorization"] == "Bearer AT"
    # the cache is re-banked with the fresh list: the purge worked and the
    # re-read is what YouTube now says — the unsubscribed channel is gone
    assert "Alán Barroso" not in str(va._cache["itube:FEsubscriptions"][1])


async def test_unsubscribe_verified_false_when_the_channel_stays(monkeypatch):
    """YouTube says SUCCEEDED but the channel is still in the list: the
    answer must not claim a success the list contradicts."""
    _session()
    client = UnsubClient([CHAN_TAB, CHAN_TAB_B])

    async def no_op_post(url, json=None, headers=None):
        client.posts.append((url, json, headers))
        if url == va._INNERTUBE_UNSUBSCRIBE:
            return OAuthResp(json_data={"status": "STATUS_SUCCEEDED"})
        return OAuthResp(json_data={"contents": {"nav": list(client.chans)}})
    client.post = no_op_post
    monkeypatch.setattr(va, "_http", lambda: client)
    res = await va.unsubscribe(FakeRequest(
        {"channel": "ch:UC-szrWWIUhm8Imy9s8fWHng"}))
    assert res["ok"] and res["verified"] is False


async def test_unsubscribe_unknown_channel_is_404_before_any_post(monkeypatch):
    _session()
    client = UnsubClient([CHAN_TAB_B])
    monkeypatch.setattr(va, "_http", lambda: client)
    with pytest.raises(HTTPException) as ei:
        await va.unsubscribe(FakeRequest({"channel": "ch:UC" + "z" * 22}))
    assert ei.value.status_code == 404
    assert all(url != va._INNERTUBE_UNSUBSCRIBE for url, _, _ in client.posts)


async def test_unsubscribe_refusal_is_502(monkeypatch):
    """innertube hides refusals in an error object with HTTP 200: the
    endpoint must surface them, not report success."""
    _session()
    client = UnsubClient([CHAN_TAB, CHAN_TAB_B])
    client.unsub_json = {"error": {"code": 401, "message": "Login Required"}}
    monkeypatch.setattr(va, "_http", lambda: client)
    with pytest.raises(HTTPException) as ei:
        await va.unsubscribe(FakeRequest({"channel": "ch:UC-szrWWIUhm8Imy9s8fWHng"}))
    assert ei.value.status_code == 502
    assert "Login Required" in ei.value.detail


async def test_unsubscribe_input_guards(monkeypatch):
    """No session → 400 with the login hint; a ref that is not a channel →
    400 saying so. Nothing reaches YouTube either way."""
    va._api = FakeApi()
    with pytest.raises(HTTPException) as ei:
        await va.unsubscribe(FakeRequest({"channel": "ch:UC" + "z" * 22}))
    assert ei.value.status_code == 400
    _session()
    for bad in ("yt:qdfXYN5kMBY", "", "pl:VL123", "ch:notachannelid"):
        with pytest.raises(HTTPException) as ei:
            await va.unsubscribe(FakeRequest({"channel": bad}))
        assert ei.value.status_code == 400


# ---- the 0.12 hub: A media, Sugeridos on the TV home, mutations, watched-sync --------

def _hist_tile(vid, pct=None, set_vid=None, dur=None, feedback=None):
    """One TV history/watch-later tile: optional resume mark (the
    «Continuar viendo» signal), optional duration overlay, optional
    playlist setVideoId (what edit_playlist removes by) and optional
    feedbackEndpoint token (the tile's own «Quitar del historial»,
    probed 19-dic), all in the shapes the live TV payloads carry."""
    overlays = []
    if pct is not None:
        overlays.append({"thumbnailOverlayResumePlaybackRenderer":
                         {"percentDurationWatched": pct}})
    if dur is not None:
        overlays.append({"thumbnailOverlayTimeStatusRenderer":
                         {"text": {"simpleText": dur}}})
    ep = {"watchEndpoint": {"videoId": vid}}
    if set_vid:
        ep["watchEndpoint"]["playlistSetVideoId"] = set_vid
    tile = {"tileRenderer": {
        "onSelectCommand": ep,
        "metadata": {"tileMetadataRenderer":
                     {"title": {"simpleText": f"V {vid}"}}},
        "header": {"tileHeaderRenderer": {"thumbnailOverlays": overlays}}}}
    if feedback:
        tile["tileRenderer"]["tileContextMenu"] = {
            "menuRenderer": {"serviceEndpointControls": [{
                "text": {"simpleText": "Quitar del historial"},
                "serviceEndpoint": {"feedbackEndpoint": {
                    "feedbackToken": feedback, "contentId": vid}}}]}}
    return tile


def test_tile_progress_reads_the_resume_marks():
    payload = {"x": {"tiles": [_hist_tile("aaa111aaa111", 10),
                               _hist_tile("bbb222bbb222"),
                               _hist_tile("ccc333ccc333", 100)]}}
    assert va._tile_progress(payload) == {"yt:aaa111aaa111": 10,
                                          "yt:ccc333ccc333": 100}


def test_tile_set_video_ids_finds_the_row_ids():
    payload = {"x": {"tiles": [_hist_tile("aaa111aaa111", set_vid="SV-A"),
                               _hist_tile("bbb222bbb222")]}}
    assert va._tile_set_video_ids(payload) == {"aaa111aaa111": "SV-A"}


async def test_continuar_viendo_is_the_half_watched_history(monkeypatch):
    """Continuar viendo = the history rows YouTube itself marks as
    resumable: no mark (untouched) and 100 % (finished) stay out; the walk
    keeps going while the feed has pages, and every row that carries the
    mark announces it (progress_pct verbatim from the tile)."""
    _session()

    async def fake_page(bid, page):
        assert bid == "FEhistory"
        if page == 0:
            return {"items": [
                {"ref": "yt:aaa111aaa111", "title": "a", "progress_pct": 10},
                {"ref": "yt:bbb222bbb222", "title": "b"},
                {"ref": "yt:ccc333ccc333", "title": "c", "progress_pct": 100}],
                "token": "t1",
                "progress": {"yt:aaa111aaa111": 10,
                             "yt:ccc333ccc333": 100},
                "promo": None}
        return {"items": [{"ref": "yt:ddd444ddd444", "title": "d",
                           "progress_pct": 5}],
                "token": None, "progress": {"yt:ddd444ddd444": 5},
                "promo": None}
    monkeypatch.setattr(va, "_tv_feed_page", fake_page)
    items = await va.YoutubeContinueProvider().browse(None, 20)
    assert [it["ref"] for it in items] == ["yt:aaa111aaa111",
                                           "yt:ddd444ddd444"]
    assert [it["progress_pct"] for it in items] == [10, 5]
    # the hub apartado rides the same feed
    hub_items = await va.YoutubeProvider().section("continuar-viendo", 20)
    assert [it["ref"] for it in hub_items] == ["yt:aaa111aaa111",
                                               "yt:ddd444ddd444"]


def test_announce_progress_marks_only_what_youtube_says():
    """progress_pct is the tile's own percentDurationWatched, verbatim;
    resume_seconds rides only when the tile also states the duration
    (pct × duration is where YouTube itself resumes — a restatement, not
    an invention). A row without the mark gets nothing: nothing is invented."""
    items = [{"ref": "yt:a", "duration_ms": 600_000},   # 10 min, marked
             {"ref": "yt:b"},                           # marked, no duration
             {"ref": "yt:c", "duration_ms": 120_000}]   # unmarked
    va._announce_progress(items, {"yt:a": 25, "yt:b": 40})
    assert items[0]["progress_pct"] == 25
    assert items[0]["resume_seconds"] == 150            # 25 % of 600 s
    assert items[1]["progress_pct"] == 40
    assert "resume_seconds" not in items[1]             # duration unknown
    assert "progress_pct" not in items[2]               # no mark, no field
    assert "resume_seconds" not in items[2]


async def test_tv_feed_page_announces_progress_on_rows(monkeypatch):
    """The annotation is not the resume section's private trick: every TV
    feed page puts YouTube's own marks on its rows as they are built, so
    Historial rows carry the bar too where the tile carries it."""
    _session()
    payload = {"tiles": [_hist_tile("aaa111aaa111", 30, dur="10:00"),
                         _hist_tile("bbb222bbb222")]}

    class C:
        async def post(self, url, json=None, headers=None):
            return OAuthResp(json_data=payload)
    monkeypatch.setattr(va, "_http", lambda: C())
    pg = await va._tv_feed_page("FEhistory", 0)
    by_ref = {it["ref"]: it for it in pg["items"]}
    assert by_ref["yt:aaa111aaa111"]["progress_pct"] == 30
    assert by_ref["yt:aaa111aaa111"]["resume_seconds"] == 180  # 30 % of 600
    assert "progress_pct" not in by_ref["yt:bbb222bbb222"]


async def test_discover_flag_on_by_default_off_on_request(monkeypatch):
    """The Discover opt-in (owner's 24-dic: one continue-watching row with
    everything half-watched): ON by default — with a live session the
    Continuar viendo section declares discover: true right away; without a
    session there are no rows to mount, so no flag; an explicit 'off' keeps
    the flag out even with a session."""
    va._api = FakeApi()                       # no config, no session
    secs = {s["id"]: s for s in await va.YoutubeProvider().sections()}
    assert "discover" not in secs["continuar-viendo"]   # default ON, no rows

    _session()                                        # session, default ON
    va._api = FakeApi({"yt_tokens": {"access_token": "AT",
                                     "expires": time.time() + 3600}})
    secs = {s["id"]: s for s in await va.YoutubeProvider().sections()}
    assert secs["continuar-viendo"]["discover"] is True

    va._api.cfg["discover_continue"] = "off"          # explicit off: no flag
    secs = {s["id"]: s for s in await va.YoutubeProvider().sections()}
    assert "discover" not in secs["continuar-viendo"]

    va._api.cfg["discover_continue"] = "on"           # ON + session: flag
    secs = {s["id"]: s for s in await va.YoutubeProvider().sections()}
    assert secs["continuar-viendo"]["discover"] is True
    # and only that section asks for Discover
    assert sum(1 for s in secs.values() if s.get("discover")) == 1


async def test_sugeridos_rides_the_tv_home_and_skips_ads(monkeypatch):
    """Sugeridos is the account's own TV home (FEwhat_to_watch): the old
    cookie path answered empty (the 18-dic bug); the TV browse is live and
    its ad slots never ride the row."""
    _session()
    payload = {"contents": {"x": {
        "tiles": [{"adSlotRenderer": {"fulfillmentContent":
                    {"renderingContent": _hist_tile("adadadadad1")}}},
                  _hist_tile("aaa111aaa111"),
                  _hist_tile("bbb222bbb222")]}}}
    posts = []

    class HomeClient:
        async def post(self, url, json=None, headers=None):
            posts.append((url, json, headers))
            return OAuthResp(json_data=payload)
    monkeypatch.setattr(va, "_http", lambda: HomeClient())
    items = await va.YoutubeSuggestedProvider().browse(None, 20)
    assert [it["ref"] for it in items] == ["yt:aaa111aaa111",
                                           "yt:bbb222bbb222"]
    assert posts[0][0] == va._INNERTUBE_BROWSE
    assert posts[0][1]["browseId"] == "FEwhat_to_watch"
    assert posts[0][1]["context"]["client"]["clientName"] == "TVHTML5"
    assert posts[0][2]["Authorization"] == "Bearer AT"


# ---- /section/mutate -------------------------------------------------------------------

async def test_mutate_guards_answer_400(monkeypatch):
    """No session → the login hint; a section that declares nothing (or an
    action it doesn't declare) → 400; a ref that is not a video → 400.
    Nothing reaches YouTube in any of these."""
    va._api = FakeApi()
    with pytest.raises(HTTPException) as ei:
        await va.section_mutate(FakeRequest(
            {"section": "me-gustan", "action": "unlike",
             "ref": "yt:aaa111aaa111"}))
    assert ei.value.status_code == 400
    _session()
    for bad in ({"section": "historial", "action": "unlike",
                 "ref": "yt:aaa111aaa111"},      # section declares nothing
                {"section": "me-gustan", "action": "remove",
                 "ref": "yt:aaa111aaa111"},      # action not declared here
                {"section": "no-existe", "action": "unlike",
                 "ref": "yt:aaa111aaa111"},
                {"section": "me-gustan", "action": "unlike",
                 "ref": "ch:UC" + "x" * 22},
                {"section": "me-gustan", "action": "unlike", "ref": ""}):
        with pytest.raises(HTTPException) as ei:
            await va.section_mutate(FakeRequest(bad))
        assert ei.value.status_code == 400


async def test_mutate_dry_run_sends_nothing(monkeypatch):
    """The test door the core's UI never uses: the answer comes from the
    declaration alone — not even a read leaves for Google."""
    _session()
    posts = []

    class NoNet:
        async def post(self, url, json=None, headers=None):
            posts.append(url)
            raise AssertionError("dry run must not touch the net")
    monkeypatch.setattr(va, "_http", lambda: NoNet())
    for body in ({"section": "ver-mas-tarde", "action": "remove",
                  "ref": "yt:aaa111aaa111", "dry_run": True},
                 {"section": "me-gustan", "action": "unlike",
                  "ref": "yt:aaa111aaa111", "dry_run": True}):
        res = await va.section_mutate(FakeRequest(body))
        assert res["ok"] and res["dry_run"] and res["sent"] is False
        assert res["verified"] is None
    assert posts == []


def _vlll_payload(vids):
    """A VLLL (liked-videos) page in the shape the live TV browse answers:
    one tile per video, in list order."""
    return {"contents": {"tiles": [_hist_tile(v) for v in vids]}}


async def test_mutate_unlike_is_verified_against_the_liked_list(monkeypatch):
    """The unlike rides like/removelike (the TV client's own action —
    live-proven 19-dic: the write lands and VLLL loses the row within
    seconds) and the verification re-reads the section's own source: VLLL
    purged and re-scanned, the video GONE is what verifies. The button
    alone is not the list — the owner's 19-dic reload bug was an honest
    button over our stale cached pages."""
    _session()
    posts = []
    state = {"gone": False}

    class C:
        async def post(self, url, json=None, headers=None):
            posts.append((url, json, headers))
            if url == va._INNERTUBE_REMOVELIKE:
                state["gone"] = True
                return OAuthResp(json_data={})
            if url == va._INNERTUBE_BROWSE:
                vids = (["bbb222bbb222"] if state["gone"]
                        else ["aaa111aaa111", "bbb222bbb222"])
                return OAuthResp(json_data=_vlll_payload(vids))
            raise AssertionError(url)
    monkeypatch.setattr(va, "_http", lambda: C())
    res = await va.section_mutate(FakeRequest(
        {"section": "me-gustan", "action": "unlike", "ref": "yt:aaa111aaa111"}))
    assert res["ok"] and res["verified"] is True
    unsubs = [p for p in posts if p[0] == va._INNERTUBE_REMOVELIKE]
    assert len(unsubs) == 1                    # exactly one mutation
    assert unsubs[0][1]["target"] == {"videoId": "aaa111aaa111"}
    assert unsubs[0][2]["Authorization"] == "Bearer AT"


async def test_mutate_unlike_verified_false_when_the_list_keeps_it(monkeypatch):
    """removelike answered 200 but VLLL still lists the video after every
    retry: the answer must not claim what the re-read contradicts."""
    _session()
    monkeypatch.setattr(va, "VERIFY_RETRY_PAUSE", 0)

    class C:
        async def post(self, url, json=None, headers=None):
            if url == va._INNERTUBE_REMOVELIKE:
                return OAuthResp(json_data={})
            return OAuthResp(json_data=_vlll_payload(
                ["aaa111aaa111", "bbb222bbb222"]))
    monkeypatch.setattr(va, "_http", lambda: C())
    res = await va.section_mutate(FakeRequest(
        {"section": "me-gustan", "action": "unlike", "ref": "yt:aaa111aaa111"}))
    assert res["ok"] and res["verified"] is False


async def test_mutate_unlike_purges_the_sections_cached_pages(monkeypatch):
    """The owner's reload bug itself: the unlike landed but the section
    served its cached VLLL pages, so the video came back on reload. Every
    unlike throws those pages (and the deep walks) away — the core's next
    read of the section is the truth, not our 5-minute-old copy."""
    _session()
    va._cache["tvfeed:VLLL:0"] = (time.monotonic() + 99, "stale page")
    va._tv_walks["VLLL:acct-legacy"] = {"items": ["stale walk"]}

    class C:
        async def post(self, url, json=None, headers=None):
            if url == va._INNERTUBE_REMOVELIKE:
                return OAuthResp(json_data={})
            return OAuthResp(json_data=_vlll_payload(["bbb222bbb222"]))
    monkeypatch.setattr(va, "_http", lambda: C())
    res = await va.section_mutate(FakeRequest(
        {"section": "me-gustan", "action": "unlike", "ref": "yt:aaa111aaa111"}))
    assert res["ok"] and res["verified"] is True
    # the stale page is gone — what the cache holds now is the fresh read
    # the verification itself made (the core's next read is the truth)
    assert va._cache["tvfeed:VLLL:0"][1] != "stale page"
    assert "VLLL:acct-legacy" not in va._tv_walks


async def test_mutate_unlike_refusal_is_502(monkeypatch):
    """innertube hides refusals in an error object (sometimes with HTTP
    200): the endpoint surfaces them, it never reports success."""
    _session()

    class C:
        async def post(self, url, json=None, headers=None):
            return OAuthResp(json_data={"error": {"code": 401,
                                                  "message": "Login Required"}})
    monkeypatch.setattr(va, "_http", lambda: C())
    with pytest.raises(HTTPException) as ei:
        await va.section_mutate(FakeRequest(
            {"section": "me-gustan", "action": "unlike",
             "ref": "yt:aaa111aaa111"}))
    assert ei.value.status_code == 502
    assert "Login Required" in ei.value.detail


def _wl_payload(removed=False):
    tiles = [_hist_tile("bbb222bbb222", set_vid="SV-B")]
    if not removed:
        tiles.insert(0, _hist_tile("aaa111aaa111", set_vid="SV-A"))
    return {"contents": {"tiles": tiles}}


async def test_mutate_watch_later_remove_is_verified_against_the_list(monkeypatch):
    """The removal needs the row's own setVideoId (found by reading the
    watch-later pages), removes with ACTION_REMOVE_VIDEO, then re-reads the
    list fresh: the video gone is what makes verified true."""
    _session()
    posts = []
    state = {"removed": False}

    class C:
        async def post(self, url, json=None, headers=None):
            posts.append((url, json, headers))
            if url == va._INNERTUBE_BROWSE:
                assert json.get("browseId") == "VLWL"
                return OAuthResp(json_data=_wl_payload(state["removed"]))
            if url == va._INNERTUBE_EDIT_PLAYLIST:
                assert json["playlistId"] == "WL"
                assert json["actions"] == [{"action": "ACTION_REMOVE_VIDEO",
                                            "setVideoId": "SV-A"}]
                state["removed"] = True
                return OAuthResp(json_data={})
            raise AssertionError(url)
    monkeypatch.setattr(va, "_http", lambda: C())
    res = await va.section_mutate(FakeRequest(
        {"section": "ver-mas-tarde", "action": "remove",
         "ref": "yt:aaa111aaa111"}))
    assert res["ok"] and res["verified"] is True
    edits = [p for p in posts if p[0] == va._INNERTUBE_EDIT_PLAYLIST]
    assert len(edits) == 1                     # exactly one mutation
    assert edits[0][2]["Authorization"] == "Bearer AT"


async def test_mutate_watch_later_unknown_video_is_404_before_any_edit(monkeypatch):
    """The row must be in the list: a video nobody sees in Ver más tarde
    is a clean 404, never a POST into the void."""
    _session()
    posts = []

    class C:
        async def post(self, url, json=None, headers=None):
            posts.append((url, json, headers))
            return OAuthResp(json_data=_wl_payload(removed=True))
    monkeypatch.setattr(va, "_http", lambda: C())
    with pytest.raises(HTTPException) as ei:
        await va.section_mutate(FakeRequest(
            {"section": "ver-mas-tarde", "action": "remove",
             "ref": "yt:aaa111aaa111"}))
    assert ei.value.status_code == 404
    assert all(p[0] != va._INNERTUBE_EDIT_PLAYLIST for p in posts)


async def test_mutate_watch_later_without_set_video_id_is_honest(monkeypatch):
    """A row the client shows but won't hand the setVideoId for: the plugin
    says so instead of POSTing guesses — nothing is sent, nothing lies."""
    _session()
    posts = []

    class C:
        async def post(self, url, json=None, headers=None):
            posts.append((url, json, headers))
            return OAuthResp(json_data={"contents": {"tiles": [
                _hist_tile("aaa111aaa111")]}})
    monkeypatch.setattr(va, "_http", lambda: C())
    with pytest.raises(HTTPException) as ei:
        await va.section_mutate(FakeRequest(
            {"section": "ver-mas-tarde", "action": "remove",
             "ref": "yt:aaa111aaa111"}))
    assert ei.value.status_code == 502
    assert "identificador" in ei.value.detail
    assert all(p[0] != va._INNERTUBE_EDIT_PLAYLIST for p in posts)


# ---- 19-dic lot: the new mutations and the cache-free verification ----------------------

def test_tile_feedback_tokens_maps_tiles_to_their_removal_token():
    """Every TV history tile hides its own «Quitar del historial» token in
    the tile's menu (probed live 19-dic: 15/15 tiles carry one): the map is
    built per tile, so each token is owned by the video whose tile carries
    it."""
    payload = {"x": {"tiles": [
        _hist_tile("aaa111aaa111", feedback="TOK-A"),
        _hist_tile("bbb222bbb222"),
        _hist_tile("ccc333ccc333", feedback="TOK-C")]}}
    assert va._tile_feedback_tokens(payload) == {
        "aaa111aaa111": "TOK-A", "ccc333ccc333": "TOK-C"}


def test_purge_tv_cache_clears_pages_and_walks():
    """A verification must read YouTube, not us: purging a feed throws its
    cached pages AND the deep walks riding it away (the walk's cumulative
    list is a cache too — the unlike bug re-read through stale copies).
    Other feeds' caches are untouched."""
    va._cache["tvfeed:FEhistory:0"] = (time.monotonic() + 99, "p0")
    va._cache["tvfeed:FEhistory:1"] = (time.monotonic() + 99, "p1")
    va._cache["tvfeed:VLWL:0"] = (time.monotonic() + 99, "keep me")
    va._cache["res:zzz"] = (time.monotonic() + 99, "keep me too")
    va._tv_walks["FEhistory:acct-legacy"] = {"items": ["stale"]}
    va._purge_tv_cache("FEhistory")
    assert "tvfeed:FEhistory:0" not in va._cache
    assert "tvfeed:FEhistory:1" not in va._cache
    assert "FEhistory:acct-legacy" not in va._tv_walks
    assert "tvfeed:VLWL:0" in va._cache
    assert "res:zzz" in va._cache


async def test_verify_fresh_retries_before_admitting_defeat(monkeypatch):
    """The rule the 19-dic unlike bug taught: one stale read must not call
    a landed change a failure — invalidate and retry (VERIFY_RETRIES times,
    the owner's «con reintentos») before giving up. Honest uncertainty
    (None) never retries into a fake answer."""
    monkeypatch.setattr(va, "VERIFY_RETRY_PAUSE", 0)
    reads = {"n": 0}

    async def flaky():
        reads["n"] += 1
        return reads["n"] >= 2          # first read stale, second sees it
    assert await va._verify_fresh(flaky) is True
    assert reads["n"] == 2

    stuck = {"n": 0}

    async def never():
        stuck["n"] += 1
        return False
    assert await va._verify_fresh(never) is False
    assert stuck["n"] == va.VERIFY_RETRIES + 1   # the retries, then honest false

    mute = {"n": 0}

    async def deaf():
        mute["n"] += 1
        return None
    assert await va._verify_fresh(deaf) is None
    assert mute["n"] == 1


async def test_mutate_unlike_lag_gets_the_retries(monkeypatch):
    """The 19-dic bug itself: the write HAD landed but YouTube's own list
    takes seconds to flip. The first fresh read still shows the video, the
    retry sees the truth, and the answer is verified — the mutation itself
    is still sent exactly once (no re-POST on a lagging read)."""
    _session()
    monkeypatch.setattr(va, "VERIFY_RETRY_PAUSE", 0)
    posts = []
    reads = {"n": 0}

    class C:
        async def post(self, url, json=None, headers=None):
            posts.append(url)
            if url == va._INNERTUBE_REMOVELIKE:
                return OAuthResp(json_data={})
            reads["n"] += 1
            vids = (["aaa111aaa111", "bbb222bbb222"] if reads["n"] == 1
                    else ["bbb222bbb222"])
            return OAuthResp(json_data=_vlll_payload(vids))
    monkeypatch.setattr(va, "_http", lambda: C())
    res = await va.section_mutate(FakeRequest(
        {"section": "me-gustan", "action": "unlike", "ref": "yt:aaa111aaa111"}))
    assert res["ok"] and res["verified"] is True
    assert posts.count(va._INNERTUBE_REMOVELIKE) == 1


def _wl_add_payload(added=False):
    tiles = [_hist_tile("bbb222bbb222", set_vid="SV-B")]
    if added:
        tiles.insert(0, _hist_tile("aaa111aaa111", set_vid="SV-A"))
    return {"contents": {"tiles": tiles}}


async def test_mutate_like_sends_and_verifies_the_liked_list(monkeypatch):
    """The like rides like/like (the counterpart of removelike — live-
    proven 19-dic: the write lands and VLLL gains the video within
    seconds). The button pre-check says it is not liked yet; the
    verification is the list itself: the video THERE is what verifies."""
    _session()
    posts = []
    state = {"liked": False}

    class C:
        async def post(self, url, json=None, headers=None):
            posts.append((url, json))
            if url == va._INNERTUBE_LIKE:
                state["liked"] = True
                return OAuthResp(json_data={})
            if url == va._INNERTUBE_NEXT:
                return OAuthResp(json_data={"x": {"likeButtonRenderer":
                                                  {"likeStatus": "INDIFFERENT"}}})
            if url == va._INNERTUBE_BROWSE:
                vids = (["aaa111aaa111", "bbb222bbb222"] if state["liked"]
                        else ["bbb222bbb222"])
                return OAuthResp(json_data=_vlll_payload(vids))
            raise AssertionError(url)
    monkeypatch.setattr(va, "_http", lambda: C())
    res = await va.section_mutate(FakeRequest(
        {"section": "sugeridos", "action": "like", "ref": "yt:aaa111aaa111"}))
    assert res["ok"] and res["verified"] is True
    likes = [p for p in posts if p[0] == va._INNERTUBE_LIKE]
    assert len(likes) == 1
    assert likes[0][1]["target"] == {"videoId": "aaa111aaa111"}


async def test_mutate_like_already_liked_is_an_honest_noop(monkeypatch):
    """An ADD on what the account already has sends nothing: the pre-check
    reads the button, sees LIKE, and answers verified true (the UI's
    action is idempotent — the row's state is what the user asked for)."""
    _session()
    posts = []

    class C:
        async def post(self, url, json=None, headers=None):
            posts.append(url)
            return OAuthResp(json_data={"x": {"likeButtonRenderer":
                                              {"likeStatus": "LIKE"}}})
    monkeypatch.setattr(va, "_http", lambda: C())
    res = await va.section_mutate(FakeRequest(
        {"section": "detalle", "action": "like", "ref": "yt:aaa111aaa111"}))
    assert res["ok"] and res["verified"] is True and res["sent"] is False
    assert va._INNERTUBE_LIKE not in posts


async def test_mutate_watch_later_add_is_verified_against_the_list(monkeypatch):
    """Añadir a Ver más tarde is the TV's own menu action — the history
    tiles carry exactly playlistEditEndpoint {WL, ACTION_ADD_VIDEO}
    (probed live 19-dic). Already there sends nothing; after a real add
    the list is purged and re-read: the video must be there."""
    _session()
    posts = []
    state = {"added": False}

    class C:
        async def post(self, url, json=None, headers=None):
            posts.append((url, json, headers))
            if url == va._INNERTUBE_BROWSE:
                return OAuthResp(json_data=_wl_add_payload(state["added"]))
            if url == va._INNERTUBE_EDIT_PLAYLIST:
                assert json["playlistId"] == "WL"
                # the field the TV's own menu uses: addedVideoId. With
                # videoId YouTube answers SUCCEEDED and adds NOTHING —
                # the live-proven 19-dic no-op the owner caught.
                assert json["actions"] == [{"addedVideoId": "aaa111aaa111",
                                             "action": "ACTION_ADD_VIDEO"}]
                state["added"] = True
                return OAuthResp(json_data={})
            raise AssertionError(url)
    monkeypatch.setattr(va, "_http", lambda: C())
    res = await va.section_mutate(FakeRequest(
        {"section": "sugeridos", "action": "watch-later",
         "ref": "yt:aaa111aaa111"}))
    assert res["ok"] and res["verified"] is True
    edits = [p for p in posts if p[0] == va._INNERTUBE_EDIT_PLAYLIST]
    assert len(edits) == 1
    assert edits[0][2]["Authorization"] == "Bearer AT"
    # idempotent: the list already has it — the wire stays silent
    posts.clear()
    res = await va.section_mutate(FakeRequest(
        {"section": "sugeridos", "action": "watch-later",
         "ref": "yt:aaa111aaa111"}))
    assert res["ok"] and res["verified"] is True and res["sent"] is False
    assert all(p[0] != va._INNERTUBE_EDIT_PLAYLIST for p in posts)


def _hist_payload(removed=False, token="TOK-A"):
    tiles = [_hist_tile("bbb222bbb222")]
    if not removed:
        tiles.insert(0, _hist_tile("aaa111aaa111", feedback=token))
    return {"contents": {"tiles": tiles}}


async def test_mutate_history_remove_rides_the_tiles_own_token(monkeypatch):
    """Quitar del historial is the tile's own command: the tile carries a
    feedbackEndpoint token (probed live 19-dic: 15/15 tiles; its toast:
    «Se ha eliminado este elemento de tu historial») and /feedback honors
    it — isProcessed is the yes. Verification re-reads the history fresh:
    the video gone is what makes verified true."""
    _session()
    posts = []
    state = {"removed": False}

    class C:
        async def post(self, url, json=None, headers=None):
            posts.append((url, json))
            if url == va._INNERTUBE_BROWSE:
                return OAuthResp(json_data=_hist_payload(state["removed"]))
            if url == va._INNERTUBE_FEEDBACK:
                assert json["feedbackTokens"] == ["TOK-A"]
                state["removed"] = True
                return OAuthResp(json_data={"feedbackResponses":
                                            [{"isProcessed": True}]})
            raise AssertionError(url)
    monkeypatch.setattr(va, "_http", lambda: C())
    res = await va.section_mutate(FakeRequest(
        {"section": "historial", "action": "remove", "ref": "yt:aaa111aaa111"}))
    assert res["ok"] and res["verified"] is True
    assert len([p for p in posts if p[0] == va._INNERTUBE_FEEDBACK]) == 1


async def test_mutate_history_remove_unknown_video_is_404_before_any_post(monkeypatch):
    """The row must be in the history: a video nobody sees there is a
    clean 404, never a POST into the void."""
    _session()
    posts = []

    class C:
        async def post(self, url, json=None, headers=None):
            posts.append(url)
            return OAuthResp(json_data=_hist_payload(removed=True))
    monkeypatch.setattr(va, "_http", lambda: C())
    with pytest.raises(HTTPException) as ei:
        await va.section_mutate(FakeRequest(
            {"section": "historial", "action": "remove",
             "ref": "yt:aaa111aaa111"}))
    assert ei.value.status_code == 404
    assert va._INNERTUBE_FEEDBACK not in posts


async def test_mutate_history_remove_unprocessed_token_is_502(monkeypatch):
    """A token YouTube won't process (already consumed, or a lie) is never
    a success: the pages are re-read for a fresh token, and if the answer
    still says isProcessed:false the endpoint says 502 — the same token is
    not POSTed twice, a refusal is deterministic."""
    _session()
    monkeypatch.setattr(va, "VERIFY_RETRY_PAUSE", 0)
    posts = []

    class C:
        async def post(self, url, json=None, headers=None):
            posts.append(url)
            if url == va._INNERTUBE_BROWSE:
                return OAuthResp(json_data=_hist_payload())
            return OAuthResp(json_data={"feedbackResponses":
                                        [{"isProcessed": False}]})
    monkeypatch.setattr(va, "_http", lambda: C())
    with pytest.raises(HTTPException) as ei:
        await va.section_mutate(FakeRequest(
            {"section": "historial", "action": "remove",
             "ref": "yt:aaa111aaa111"}))
    assert ei.value.status_code == 502
    assert posts.count(va._INNERTUBE_FEEDBACK) == 1


def _cont_payload(pct=50):
    return {"contents": {"tiles": [_hist_tile("aaa111aaa111", pct=pct),
                                   _hist_tile("bbb222bbb222")]}}


class _MarkClient:
    """Mocks the TV bookkeeping (the /player session + the stats pings)
    and the history page: the tile says pct_before until the video has
    been marked, pct_after after (the pings landing is what moves it)."""

    def __init__(self, pct_after, pct_before=50):
        self.pct_after = pct_after
        self.pct_before = pct_before
        self.marked = False
        self.calls = []

    async def post(self, url, json=None, headers=None):
        self.calls.append(("post", url))
        if url == va._INNERTUBE_PLAYER:
            self.marked = True
            return OAuthResp(json_data={
                "playbackTracking": {
                    "videostatsWatchtimeUrl": {"baseUrl":
                        "https://s.youtube.com/api/stats/watchtime"
                        "?ei=EI&vm=VM&of=OF"}},
                "videoDetails": {"lengthSeconds": "600"}})
        if url == va._INNERTUBE_BROWSE:
            return OAuthResp(json_data=_cont_payload(
                self.pct_after if self.marked else self.pct_before))
        raise AssertionError(url)

    async def get(self, url, params=None, headers=None):
        self.calls.append(("get", url))
        return OAuthResp(json_data={})


async def test_mutate_continue_remove_finishes_the_video(monkeypatch):
    """Quitar de «Continuar viendo»: the section is the history tiles
    whose resume mark says 0<pct<100, and the mechanism that takes a row
    out is the one YouTube itself uses — the video being FINISHED (the
    0.13.0 bookkeeping moved real tiles 10%→100% and 93%→100%, live
    verified 18-dic). Verification re-reads the history fresh: the mark
    must no longer sit between 0 and 100."""
    _session()
    monkeypatch.setattr(va, "VERIFY_RETRY_PAUSE", 0)
    client = _MarkClient(pct_after=100)
    monkeypatch.setattr(va, "_http", lambda: client)
    res = await va.section_mutate(FakeRequest(
        {"section": "continuar-viendo", "action": "remove",
         "ref": "yt:aaa111aaa111"}))
    assert res["ok"] and res["verified"] is True
    assert ("get", "https://www.youtube.com/api/stats/watchtime") in client.calls


async def test_mutate_continue_remove_still_watching_stays(monkeypatch):
    """The bookkeeping pinged but the tile still says half-watched (both
    reads): the answer admits the change did not land — verified false,
    never a fake success."""
    _session()
    monkeypatch.setattr(va, "VERIFY_RETRY_PAUSE", 0)
    client = _MarkClient(pct_after=40)
    monkeypatch.setattr(va, "_http", lambda: client)
    res = await va.section_mutate(FakeRequest(
        {"section": "continuar-viendo", "action": "remove",
         "ref": "yt:aaa111aaa111"}))
    assert res["ok"] and res["verified"] is False


async def test_mutate_continue_remove_already_finished_is_honest(monkeypatch):
    """A tile that is no longer half-watched is already out of the
    apartado: verified true, nothing sent."""
    _session()
    client = _MarkClient(pct_after=100, pct_before=100)
    monkeypatch.setattr(va, "_http", lambda: client)
    res = await va.section_mutate(FakeRequest(
        {"section": "continuar-viendo", "action": "remove",
         "ref": "yt:aaa111aaa111"}))
    assert res["ok"] and res["verified"] is True and res["sent"] is False
    assert not any(u == va._INNERTUBE_PLAYER for _, u in client.calls)


async def test_mutate_continue_remove_unknown_video_is_404(monkeypatch):
    """Not in the history at all: 404 before any bookkeeping."""
    _session()

    class C:
        async def post(self, url, json=None, headers=None):
            return OAuthResp(json_data={"contents": {"tiles": [
                _hist_tile("bbb222bbb222")]}})
    monkeypatch.setattr(va, "_http", lambda: C())
    with pytest.raises(HTTPException) as ei:
        await va.section_mutate(FakeRequest(
            {"section": "continuar-viendo", "action": "remove",
             "ref": "yt:aaa111aaa111"}))
    assert ei.value.status_code == 404


async def test_mutate_dry_run_covers_the_new_actions(monkeypatch):
    """The new actions honor the same door: dry_run answers from the
    declaration alone — not even a read leaves for Google."""
    _session()

    class NoNet:
        async def post(self, url, json=None, headers=None):
            raise AssertionError("dry run must not touch the net")
    monkeypatch.setattr(va, "_http", lambda: NoNet())
    for body in ({"section": "historial", "action": "remove",
                  "ref": "yt:aaa111aaa111", "dry_run": True},
                 {"section": "continuar-viendo", "action": "remove",
                  "ref": "yt:aaa111aaa111", "dry_run": True},
                 {"section": "sugeridos", "action": "watch-later",
                  "ref": "yt:aaa111aaa111", "dry_run": True},
                 {"section": "detalle", "action": "like",
                  "ref": "yt:aaa111aaa111", "dry_run": True}):
        res = await va.section_mutate(FakeRequest(body))
        assert res["ok"] and res["dry_run"] and res["sent"] is False
        assert res["verified"] is None


# ---- watched sync (sync_watched, default on) -------------------------------------------

def test_sync_watched_defaults_on_and_off():
    va._api = FakeApi()
    assert va._sync_watched_on() is True       # the owner asked for it
    for off in ("off", "no", "false", "0"):
        va._api = FakeApi({"sync_watched": off})
        assert va._sync_watched_on() is False
    va._api = FakeApi({"sync_watched": "on"})
    assert va._sync_watched_on() is True


async def test_mark_watched_mints_a_tv_session_and_pings(monkeypatch):
    """The TV app's own bookkeeping (proven live 18-dic: a history tile
    moved 10 %→100 %): /player with the downgraded TV client mints the
    account-bound session (ei/vm/of), then playback (must come first) and
    watchtime final=1 record the view. A replay inside the window is quiet."""
    _session()
    calls = []

    class C:
        async def post(self, url, json=None, headers=None):
            calls.append(("post", url, json, headers))
            return OAuthResp(json_data={
                "playbackTracking": {
                    "videostatsPlaybackUrl": {"baseUrl":
                        "https://s.youtube.com/api/stats/playback"
                        "?ei=EI&vm=VM&of=OF"},
                    "videostatsWatchtimeUrl": {"baseUrl":
                        "https://s.youtube.com/api/stats/watchtime"
                        "?ei=EI&vm=VM&of=OF"}},
                "videoDetails": {"lengthSeconds": "600"},
                "responseContext": {"visitorData": "VD"}})

        async def get(self, url, params=None, headers=None):
            calls.append(("get", url, params, headers))
            return OAuthResp(status=204)
    monkeypatch.setattr(va, "_http", lambda: C())
    va._sync_mark_watched("aaa111aaa111")
    await asyncio.sleep(0.05)
    assert [c[0:2] for c in calls] == [
        ("post", va._INNERTUBE_PLAYER),
        ("get", "https://www.youtube.com/api/stats/playback"),
        ("get", "https://www.youtube.com/api/stats/watchtime")]
    body = calls[0][2]
    assert body["videoId"] == "aaa111aaa111" and body["cpn"]
    pb_params, wt_params = calls[1][2], calls[2][2]
    # the session the server minted rides every ping, same cpn throughout
    for p in (pb_params, wt_params):
        assert p["ei"] == "EI" and p["vm"] == "VM" and p["of"] == "OF"
        assert p["cpn"] == body["cpn"]
        assert p["docid"] == "aaa111aaa111"
    assert wt_params["final"] == "1" and wt_params["len"] == "600.000"
    assert calls[1][3]["Authorization"] == "Bearer AT"
    va._sync_mark_watched("aaa111aaa111")      # replay: quiet
    await asyncio.sleep(0.05)
    assert len(calls) == 3


async def test_mark_watched_without_tracking_session_pings_nothing(monkeypatch):
    """A /player answer with no ei/vm/of: the stats server would silently
    swallow the ping, so nothing is pinged. The play never notices."""
    _session()
    gets = []

    class C:
        async def post(self, url, json=None, headers=None):
            return OAuthResp(json_data={"playbackTracking": {}})

        async def get(self, url, params=None, headers=None):
            gets.append(url)
            return OAuthResp(status=204)
    monkeypatch.setattr(va, "_http", lambda: C())
    va._sync_mark_watched("aaa111aaa111")
    await asyncio.sleep(0.05)
    assert gets == []


async def test_mark_watched_off_sends_nothing(monkeypatch):
    va._api = FakeApi({"yt_tokens": {"access_token": "AT",
                                     "expires": time.time() + 3600},
                       "sync_watched": "off"})

    class NoNet:
        async def post(self, url, json=None, headers=None):
            raise AssertionError("sync off must not touch the net")
    monkeypatch.setattr(va, "_http", lambda: NoNet())
    va._sync_mark_watched("aaa111aaa111")
    await asyncio.sleep(0.05)


async def test_mark_watched_without_session_is_quiet(monkeypatch):
    """No account: nothing to mark, nothing asked. The play never notices."""
    va._api = FakeApi()
    monkeypatch.setattr(va, "_http",
                        lambda: (_ for _ in ()).throw(AssertionError("no net")))
    va._sync_mark_watched("aaa111aaa111")
    await asyncio.sleep(0.05)
    assert not va._watched_tasks


async def test_mark_watched_failure_is_silent(monkeypatch):
    """The owner's rule: a sync that dies never breaks a play. The task's
    exception is consumed here, not left to scream in the loop."""
    _session()

    class Boom:
        async def post(self, url, json=None, headers=None):
            raise RuntimeError("network died")
    monkeypatch.setattr(va, "_http", lambda: Boom())
    va._sync_mark_watched("aaa111aaa111")
    await asyncio.sleep(0.05)
    assert not va._watched_tasks               # done, exception consumed


async def test_resolve_fires_the_watched_mark(monkeypatch):
    """The play is the trigger: a successful resolve marks the video; a
    failed one marks nothing."""
    fired = []
    monkeypatch.setattr(va, "_sync_mark_watched", fired.append)

    def answer(url, extra):
        return {"id": "qdfXYN5kMBY", "live_status": "not_live",
                "formats": [{"format_id": "18", "ext": "mp4",
                             "vcodec": "avc1", "acodec": "mp4a",
                             "url": "https://g/x.mp4"}]}
    patch_extract(monkeypatch, answer)
    await va.resolve_ref("yt:qdfXYN5kMBY")
    assert fired == ["qdfXYN5kMBY"]

    def boom(url, extra):
        raise RuntimeError("no stream")
    patch_extract(monkeypatch, boom)
    with pytest.raises(LookupError):
        await va.resolve_ref("yt:deaddeaddea")
    assert fired == ["qdfXYN5kMBY"]            # the failure marked nothing


# ---- la casilla del plugin en «Seguir viendo» --------------------------------

def test_continue_watching_default_on_and_off(monkeypatch):
    import vass_youtube as m
    monkeypatch.setattr(m, "_cfg", lambda: {})
    assert m.YoutubeProvider().continue_watching is True      # defecto: sí
    monkeypatch.setattr(m, "_cfg",
                        lambda: {"discover_continue": "off"})
    assert m.YoutubeProvider().continue_watching is False

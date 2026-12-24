"""va-movistar tests: every call the plugin makes goes through ``auth._raw``,
so that single seam is mocked with trimmed live responses (tests/fixtures/,
captured 2026-12-21 from the real account; auth fixtures sanitized). They
run offline and instantly, and the suite refuses any real HTTP.

Coverage: the OPPlus signer (structure + a hand-computed HMAC), the login
chain (token → accountInfo → device → initData, device id persisted), the
401 re-login, the live grid + EPG wire format, the VOD showcase windows and
the genre filter, the fichas (clean title/year for TMDB, cast as list,
poster/backdrop), seasons with markers, search by content type, the playback
contract (setUp → cdn, no c-token at resolve, no manifest pre-fetch), the
license endpoint (fresh initData → c-token per request, ssp for live,
honest passthrough of the licensor's refusals), the 403/40302
stream-limit error, the one-license-per-device rotation on every resolve,
the session carousel against a stateful fake of the §6 semantics (four plays
ending at zero sessions, rotation that never orphans, no zombie heartbeats,
honest full-account errors, the startup sweep of current + retired devices),
the stop endpoint, and the login convention on /status."""
import asyncio
import base64
import hashlib
import hmac
import json
import re
import time
import urllib.parse
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import va_movistar as vm
from va_movistar import opplus

FIX = Path(__file__).parent / "fixtures"


def fix(name):
    return json.loads((FIX / name).read_text())


class FakeApi:
    def __init__(self, cfg=None):
        self.cfg = dict(cfg or {})
        self.providers = []
        self.routers = []
        self.startups = []
        self.shutdowns = []

    def add_provider(self, provider, timeout=15):
        self.providers.append(provider)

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


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    vm._cache.clear()
    vm._api = None
    a = vm.auth
    a.token, a.token_exp = None, 0.0
    a.dtok, a.ssp = None, None
    a.account, a.who, a.error = "", "", ""
    for s in list(vm.sessions.slots.values()):
        s.dead = True
        if s.hb:
            s.hb.cancel()
    vm.sessions.slots.clear()
    for var in ("VASS_MOVISTAR_USER", "VASS_MOVISTAR_EMAIL", "VASS_MOVISTAR_PASSWORD"):
        monkeypatch.delenv(var, raising=False)

    def _no_net():
        raise RuntimeError("offline test: no real HTTP allowed")
    monkeypatch.setattr(vm, "_http", _no_net)


def _shifted_epg():
    """The EPG fixture with its pases re-anchored around `now`: the now/next
    logic is time-dependent, the captured times are not."""
    epg = fix("epg.json")
    now = int(time.time() * 1000)
    for e in epg:
        for i, p in enumerate(e.get("Pases") or []):
            p["FechaHoraInicio"] = str(now + (i - 1) * 1_500_000)
            p["FechaHoraFin"] = str(now + i * 1_500_000)
    return epg


@pytest.fixture
def api(monkeypatch):
    """auth._raw answered from the fixtures, dispatching on the URL. Records
    every (method, url) so tests can assert what was and was not called."""
    calls = []

    async def fake_raw(method, url, token=None, **kw):
        calls.append((method, url))
        if token is not None and not str(token):
            return 401, b"{}"

        def body(name):
            return json.dumps(fix(name)).encode()

        if "/oidc/connect/token" in url:
            return 200, body("token.json")
        if "accountInfo" in url:
            return 200, body("accountinfo.json")
        if "/service/login/devices" in url:
            return 201, json.dumps(fix("device.json")).encode()
        if "/service/login/initData" in url:
            return 200, body("initdata.json")
        if "/cdn/token/refresh" in url:
            return 200, body("cdn_token.json")
        if "/condacc/c-token" in url:
            return 200, body("c_token.json")
        if url.endswith("/session"):
            if method == "POST":
                return 201, body("setup_ok.json")
            if method == "PUT":
                return 204, b""
        if url.endswith("/sessions"):
            return 200, body("sessions.json")
        if "/session/" in url and method == "DELETE":
            return 204, b""
        if "/contents/channels" in url:
            return 200, body("channels.json")
        if "/contents/epg" in url:
            return 200, json.dumps(_shifted_epg()).encode()
        if "/contents/browse" in url:
            shelf = re.search(r"GBLCICLO(\d+)", url)
            name = "browse_series.json" if shelf and shelf.group(1) in {"45", "246", "217", "363"} \
                else "browse_movies.json"
            return 200, body(name)
        if "/users/contents/search" in url:
            return 200, body("search.json")
        m = re.search(r"contents/(\d+)/details", url)
        if m:
            fichas = {3426541: "ficha_movie.json",
                      4050335: "ficha_series.json",
                      4050338: "ficha_season.json"}
            name = fichas.get(int(m.group(1)))
            if not name:
                return 404, b"{}"
            return 200, body(name)
        if "manifest.mpd" in url or "movistarplus.emisiondof6.com" in url:
            raise AssertionError(f"the plugin must never fetch manifests: {url}")
        raise AssertionError(f"unexpected call: {method} {url}")

    monkeypatch.setattr(vm.auth, "_raw", fake_raw)
    return calls


@pytest.fixture
def logged_api(api, monkeypatch):
    """The api seam plus a session already logged in (skips the chain). The
    config carries a device_id: every resolve rotates, and rotation refuses
    to run without one."""
    monkeypatch.setattr(vm, "_api", FakeApi({"email": "u@x.es", "password": "pw",
                                             "device_id": "0123456789abcdef0123456789abcdef"}))
    vm.auth.token, vm.auth.token_exp = "TOK", time.time() + 3600
    vm.auth.dtok, vm.auth.ssp = "DTOK", "SSP"
    vm.auth.account = "00QSpTESTACCOUNT-L"
    return api


# ---- the OPPlus signer ----------------------------------------------------------

def test_opplus_header_shape():
    h = opplus.opplus_header("GET", "https://x.sve.video.telefonicaservices.com/service/a?p=1",
                             "TOKEN")
    assert h.startswith("OPPlus Bearer=TOKEN,Signature=")
    blob = base64.b64decode(h.split("Signature=", 1)[1]).decode()
    for field in ("consumer_key=", "nonce=", "signature_method=\"HMAC-SHA1\"",
                  "signature=", "timestamp=", "version=\"1.0\""):
        assert field in blob


def test_opplus_signature_matches_the_documented_base_string():
    """Independent recomputation of the HMAC over
    METHOD&enc(host+path)&enc(sorted params) — a regression tripwire for the
    private contract (RESEARCH §1)."""
    url = "https://soter-pf.sve.video.telefonicaservices.com/service/condacc/c-token"
    h = opplus.opplus_header("POST", url, "DELEGATED",
                             extra_params=["a=1"])
    blob = dict(re.findall(r'(\w+)="([^"]*)"', base64.b64decode(
        h.split("Signature=", 1)[1]).decode()))
    joined = "&".join(sorted([
        f"Bearer=DELEGATED", "a=1",
        f"consumer_key={opplus.CONSUMER_KEY}", f"nonce={blob['nonce']}",
        "signature_method=HMAC-SHA1", f"timestamp={blob['timestamp']}",
        "version=1.0"]))
    base = "POST&" + urllib.parse.quote("soter-pf.sve.video.telefonicaservices.com/service/condacc/c-token", safe="") \
        + "&" + urllib.parse.quote(joined, safe="")
    want = base64.b64encode(hmac.new(opplus.HMAC_KEY, base.encode(),
                                     hashlib.sha1).digest()).decode()
    assert blob["signature"] == want


def test_opplus_qp_extracts_raw_query_pairs():
    assert opplus.qp("https://h/p?mdrm=true&x=1") == ["mdrm=true", "x=1"]


# ---- login chain -----------------------------------------------------------------

async def test_login_walks_the_chain_and_persists_identity(api, monkeypatch):
    monkeypatch.setattr(vm, "_api", FakeApi({"email": "u@x.es", "password": "pw"}))
    assert await vm.auth.login()
    assert vm.auth.account == "00QSpTESTACCOUNT-L"
    assert vm.auth.dtok and vm.auth.ssp
    assert vm.auth.logged()
    cfg = vm._api.config()
    assert re.fullmatch(r"[0-9a-f-]{36}", cfg["did"])          # client uuid minted
    assert cfg["device_id"] == "0123456789abcdef0123456789abcdef"  # server-assigned
    urls = " ".join(u for _, u in api)
    assert "/oidc/connect/token" in urls and "accountInfo" in urls \
        and "/service/login/devices" in urls and "initData" in urls


async def test_login_without_credentials_fails_honestly(api, monkeypatch):
    monkeypatch.setattr(vm, "_api", FakeApi())
    assert not await vm.auth.login()
    assert "no credentials" in vm.auth.error


async def test_saved_device_skips_reactivation(logged_api, monkeypatch):
    """With a device_id in config the chain must not call /devices again."""
    monkeypatch.setattr(vm, "_api", FakeApi({"email": "u@x.es", "password": "pw",
                                             "device_id": "0123456789abcdef0123456789abcdef"}))
    vm.auth.token = None
    assert await vm.auth.login(force=True)
    assert not any("/service/login/devices" in u for _, u in logged_api)


async def test_401_relogs_in_and_retries(monkeypatch):
    """The 24 h token has no refresh: a 401 must re-login and retry once."""
    state = {"logged_in": False, "logins": 0}

    async def flaky(method, url, token=None, **kw):
        if "/oidc/connect/token" in url:
            state["logins"] += 1
            state["logged_in"] = True
            return 200, json.dumps(fix("token.json")).encode()
        if "accountInfo" in url:
            return 200, json.dumps(fix("accountinfo.json")).encode()
        if "/service/login/devices" in url:
            return 201, b'"dev"'
        if "initData" in url:
            return 200, json.dumps(fix("initdata.json")).encode()
        if "/contents/channels" in url:
            if not state["logged_in"]:
                return 401, b"<html>401</html>"
            return 200, json.dumps(fix("channels.json")).encode()
        raise AssertionError(url)

    monkeypatch.setattr(vm.auth, "_raw", flaky)
    monkeypatch.setattr(vm, "_api", FakeApi({"email": "u@x.es", "password": "pw"}))
    vm.auth.token, vm.auth.token_exp = "STALE", time.time() + 9999
    st, _ = await vm.auth.call("GET", f"{vm.BASEOC}/service/contents/webplayer/"
                                      f"{vm.PROFILE}/contents/channels")
    assert st == 200
    assert state["logins"] == 1


# ---- live grid + EPG ---------------------------------------------------------------

async def test_live_channels_wire_format(logged_api):
    chans = await vm.live_channels()
    assert len(chans) == 3
    la1 = next(c for c in chans if c["channel"] == "LA 1")
    assert la1["ref"] == "live:444097"
    assert la1["channel_code"] == "TVE" and la1["channel_id"] == "1"
    assert la1["mpd"].endswith("/manifest.mpd")
    now = la1["epg"]["now"]
    assert now and now["titulo"]
    # the wire format the TV view reads (va-tve's shape): dd-mm-yyyy HH:MM:SS
    assert re.match(r"\d{2}-\d{2}-\d{4} \d{2}:\d{2}:\d{2}$", now["inicio"])
    assert re.match(r"\d{2}-\d{2}-\d{4} \d{2}:\d{2}:\d{2}$", now["fin"])
    assert la1["epg"]["next"] is not None
    # the now-title rides inline for the TV view
    assert " · " in la1["title"]


async def test_live_search_and_browse_window(logged_api):
    prov = vm.MovistarLiveProvider()
    hits = await prov.search("la 1", 10)
    assert any(h["channel"] == "LA 1" for h in hits)
    all_ch = await prov.browse(None, 2, 0)
    assert len(all_ch) == 2
    rest = await prov.browse(None, 2, 2)
    assert len(rest) == 1 and rest[0]["ref"] not in [c["ref"] for c in all_ch]


async def test_live_detail(logged_api):
    d = await vm.MovistarLiveProvider().detail("live:444097")
    assert d["title"] == "LA 1" and d["live"] is True
    assert d["epg"]["now"]["titulo"]


# ---- VOD: showcase, fichas, search ----------------------------------------------------

async def test_movies_showcase_window(logged_api):
    prov = vm.MovistarMoviesProvider()
    a = await prov.browse(None, 2, 0)
    b = await prov.browse(None, 2, 2)
    assert len(a) == 2 and len(b) == 1
    assert {x["ref"] for x in a} & {x["ref"] for x in b} == set()
    assert all(x["ref"].startswith("movie:") for x in a + b)
    assert all(x["title"] and x["poster"] for x in a + b)


async def test_browse_genre_filter_at_the_source(logged_api):
    prov = vm.MovistarMoviesProvider()
    everything = await prov.browse(None, 50, 0)
    with_genre = [i for i in everything if i.get("genres")]
    assert with_genre, "the fixture tiles must carry genre data"
    g = with_genre[0]["genres"][0]
    filtered = await prov.browse(None, 50, 0, genre=g)
    assert filtered and all(g in (i.get("genres") or []) for i in filtered)
    none = await prov.browse(None, 50, 0, genre="Inexistente-9X")
    assert none == []          # honest: no row without the genre sneaks in


async def test_movie_ficha_clean_for_tmdb(logged_api):
    d = await vm.MovistarMoviesProvider().detail("movie:3426541")
    assert d["title"] == "La luz"
    assert d["year"] == "2026"                       # clean 4-digit year
    assert isinstance(d["cast"], list) and "Alberto San Juan" in d["cast"]
    assert d["director"] == "Fernando Franco"
    assert d["genres"] == ["Drama"]
    assert d["age"] == "+16"
    assert d["poster"] and d["backdrop"] and d["poster"] != d["backdrop"]
    assert d["synopsis"].startswith("Manuel")


async def test_series_ficha_seasons_and_markers(logged_api):
    prov = vm.MovistarSeriesProvider()
    d = await prov.detail("show:4050335", 0)
    assert d["title"] == "Legítima defensa" and d["year"] == "2025"
    assert d["seasons"] >= 1 and d["season"] == 1
    assert d["episodes_more"] is False               # one season in the fixture
    eps = d["episodes"]
    assert eps, "season 1 must answer its episodes"
    e = eps[0]
    assert e["season"] == 1 and e["episode"] == 1
    assert e["ref"].startswith("ep:4050335:1:")
    assert e["title"].startswith("T1 · E1 — ")       # markers parsed out of the title
    assert e["program"] == "Legítima defensa"


async def test_search_splits_by_content_type(logged_api):
    movies = await vm.MovistarMoviesProvider().search("la luz", 10)
    assert any(m["title"] == "La luz" for m in movies)
    assert all(m["ref"].startswith("movie:") for m in movies)
    series = await vm.MovistarSeriesProvider().search("la luz", 10)
    assert all(s["ref"].startswith("show:") for s in series)


# ---- playback contract -------------------------------------------------------------------

async def test_resolve_movie_returns_the_license_contract(logged_api):
    out = await vm.MovistarMoviesProvider().resolve("movie:3426541")
    assert out["url"].endswith("/manifest.mpd")
    # the license leg points at the plugin's OWN endpoint: the licensor
    # burns each c-token on first use and rots the delegated token in ~2
    # min (RESEARCH §9), so the token must be minted at license time — a
    # header frozen at resolve time (what the core's plain relay forwards)
    # could never survive a renewal.
    assert "/api/x-movistar/license?h=" in out["license_url"]
    ctx = vm.licenses.get(out["license_url"].split("h=", 1)[1])
    assert ctx == {"kind": "vod", "content": "3426541", "cas": "11486876"}
    assert out["keySystem"] == "com.widevine.alpha"
    assert out["headers"]["x-tcdn-token"] == fix("cdn_token.json")["access_token"]
    assert "nv-authorizations" not in out["headers"]   # minted per license request
    assert "license_headers" not in out                # the core doesn't read it
    assert out["title"] == "La luz"
    assert out["file"]["container"] == "dash"
    # the chain ran: setUp (AST) → cdn; the c-token was NOT minted at
    # resolve (single-use — it would be spent before the player arrives)
    # and the manifest was NOT fetched
    urls = [(m, u) for m, u in logged_api]
    assert any(m == "POST" and u.endswith("/session") for m, u in urls)
    assert any("cdn/token/refresh" in u for m, u in urls)
    assert not any("c-token" in u for m, u in urls)


async def test_resolve_live_points_at_the_own_endpoint(logged_api):
    out = await vm.MovistarLiveProvider().resolve("live:444097")
    assert out["url"] == "https://tvela1-dash-movistarplus.emisiondof6.com/manifest.mpd"
    assert out["keySystem"] == "com.widevine.alpha"
    assert "/api/x-movistar/license?h=" in out["license_url"]
    assert vm.licenses.get(out["license_url"].split("h=", 1)[1]) == {"kind": "live"}
    assert out["headers"]["x-tcdn-token"] == fix("cdn_token.json")["access_token"]
    assert "nv-authorizations" not in out["headers"]
    assert out["file"]["live"] is True


# ---- license endpoint: a fresh chain per request ------------------------------------------

async def test_license_endpoint_mints_a_fresh_chain_per_request(client, logged_api,
                                                               monkeypatch):
    out = await vm.MovistarMoviesProvider().resolve("movie:3426541")
    h = out["license_url"].split("h=", 1)[1]
    seen = []

    async def fake_licensor(body, headers):
        seen.append((body, dict(headers)))
        return 200, b"LICENSE-BYTES", "application/octet-stream"

    monkeypatch.setattr(vm, "_licensor_post", fake_licensor)
    n_init = lambda: sum(1 for _, u in logged_api if "initData" in u)
    n_ctok = lambda: sum(1 for _, u in logged_api if "c-token" in u)
    i0, c0 = n_init(), n_ctok()
    r = client.post("/api/x-movistar/license", params={"h": h}, content=b"CHALLENGE")
    assert r.status_code == 200 and r.content == b"LICENSE-BYTES"
    assert seen[0][0] == b"CHALLENGE"                    # body forwarded as-is
    assert seen[0][1]["nv-authorizations"] == fix("c_token.json")["access_token"]
    assert seen[0][1]["x-tcdn-token"] == fix("cdn_token.json")["access_token"]
    assert seen[0][1]["Content-Type"] == "application/octet-stream"
    assert n_init() == i0 + 1 and n_ctok() == c0 + 1
    # a renewal mints a NEW initData and a NEW c-token (single-use)
    r2 = client.post("/api/x-movistar/license", params={"h": h}, content=b"CHALLENGE-2")
    assert r2.status_code == 200
    assert n_init() == i0 + 2 and n_ctok() == c0 + 2


async def test_license_endpoint_live_mints_ssp_not_ctok(client, logged_api, monkeypatch):
    out = await vm.MovistarLiveProvider().resolve("live:444097")
    h = out["license_url"].split("h=", 1)[1]
    seen = []

    async def fake_licensor(body, headers):
        seen.append(dict(headers))
        return 200, b"LIVE-LIC", "application/octet-stream"

    monkeypatch.setattr(vm, "_licensor_post", fake_licensor)
    r = client.post("/api/x-movistar/license", params={"h": h}, content=b"CH")
    assert r.status_code == 200 and r.content == b"LIVE-LIC"
    assert seen[0]["nv-authorizations"] == fix("initdata.json")["sspToken"]
    assert not any("c-token" in u for _, u in logged_api)


async def test_license_endpoint_refuses_junk(client, logged_api):
    assert client.post("/api/x-movistar/license",
                       params={"h": "nope"}, content=b"X").status_code == 404
    out = await vm.MovistarMoviesProvider().resolve("movie:3426541")
    h = out["license_url"].split("h=", 1)[1]
    assert client.post("/api/x-movistar/license",
                       params={"h": h}, content=b"").status_code == 400


async def test_license_endpoint_passes_the_licensor_refusal_through(client, logged_api,
                                                                   monkeypatch):
    """The player must see the origin's honest error, not ours dressed up."""
    out = await vm.MovistarMoviesProvider().resolve("movie:3426541")
    h = out["license_url"].split("h=", 1)[1]

    async def deny(body, headers):
        return 400, b'{"errorCode":4027,"message":"Invalid request"}', "application/json"

    monkeypatch.setattr(vm, "_licensor_post", deny)
    r = client.post("/api/x-movistar/license", params={"h": h}, content=b"CH")
    assert r.status_code == 400
    assert b"4027" in r.content


async def test_rotate_device_adopts_the_new_id_and_clears_tokens(logged_api, monkeypatch):
    """Reactivation (the portal's own re-registration call) replaces the device
    slot: the plugin must adopt the returned id, re-mint dtok/ssp and drop the
    device-scoped playback tokens."""
    monkeypatch.setattr(vm, "_api", FakeApi({"device_id": "ffff000011112222333344445555aaaa"}))
    vm._cache["cdn_token"] = (time.time() + 999, "stale")
    vm._cache["ctok:1:2"] = (time.time() + 999, "stale")
    assert await vm.auth.rotate_device()
    assert vm._api.cfg["device_id"] == "0123456789abcdef0123456789abcdef"
    assert vm.auth.dtok == "DELEGATED.BBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"
    assert "cdn_token" not in vm._cache and "ctok:1:2" not in vm._cache


async def test_every_resolve_rotates_for_a_fresh_license(logged_api, monkeypatch):
    """The Nagra server grants a plain license request exactly ONCE per
    device — a second license 400/4027 even for different content with a
    fresh session and c-token (live-verified 21-dic). Every resolve must
    therefore reactivate the device so the player's license request is a
    first-time one — and still leave exactly one live session."""
    monkeypatch.setattr(vm, "_api", FakeApi({"device_id": "ffff000011112222333344445555aaaa"}))
    prov = vm.MovistarMoviesProvider()
    await prov.resolve("movie:3426541")
    await prov.resolve("movie:3426541")                    # rewatch
    await vm.MovistarLiveProvider().resolve("live:444097")  # channel switch
    react = [u for m, u in logged_api
             if m == "POST" and "/service/login/devices" in u and "deviceId=" in u]
    assert len(react) == 3, "one rotation per resolve"
    assert "deviceId=ffff000011112222333344445555aaaa" in react[0]
    assert vm._api.cfg["device_id"] == "0123456789abcdef0123456789abcdef"
    live = [s for s in vm.sessions.slots.values() if not s.dead and s.kind == "live"]
    assert len(live) == 1
    assert live[0].device == "0123456789abcdef0123456789abcdef"


async def test_sweep_closes_own_stale_sessions(monkeypatch):
    """A crash can leave a session on our device eating one of the two slots;
    the startup sweep must close it (and only it — other devices stay)."""
    deleted = []

    async def fake(method, url, token=None, **kw):
        if url.endswith("/sessions"):
            return 200, json.dumps(fix("sessions.json")).encode()
        if method == "DELETE":
            deleted.append(url)
            return 204, b""
        raise AssertionError(url)

    monkeypatch.setattr(vm.auth, "_raw", fake)
    monkeypatch.setattr(vm, "_api", FakeApi({"device_id": "0123456789abcdef0123456789abcdef"}))
    vm.auth.token, vm.auth.dtok = "T", "D"
    vm.auth.token_exp = time.time() + 999
    vm.auth.account = "A"
    assert await vm.sessions.sweep_own() == 1
    assert deleted and deleted[0].endswith("/session/0")


async def test_stream_limit_error_names_the_way_out(monkeypatch):
    async def blocked(method, url, token=None, **kw):
        if url.endswith("/session") and method == "POST":
            return 403, json.dumps({"errorCode": 40302,
                                     "message": "max concurrent streams per user "
                                                "has been reached (Out of Home)"}).encode()
        if url.endswith("/sessions"):
            return 200, b"[]"
        raise AssertionError(f"unexpected: {method} {url}")

    monkeypatch.setattr(vm.auth, "_raw", blocked)
    vm.auth.token, vm.auth.dtok = "T", "D"
    vm.auth.token_exp = time.time() + 999
    vm.auth.account = "A"
    with pytest.raises(RuntimeError) as e:
        await vm.sessions.open("vod", "movie:1", {"contentID": 1}, 60)
    msg = str(e.value)
    assert "40302" in msg and "2 concurrent" in msg and "/api/x-movistar/sessions" in msg


# ---- the session carousel: a stateful fake of the §6 semantics -------------------------------
#
# The 21-dic incident (owner): after ~3 consecutive plays everything answered
# "playback error" forever. The account's 2 Out-of-Home slots had filled with
# leaked live sessions — the plugin rotated devices while heartbeats kept
# feeding sessions of devices it no longer held tokens for, and a DELETE with
# a foreign token is refused (§6). With the slots stuffed, setUpStream AND
# initData both answer 403. FakeMovistar enforces exactly those rules so the
# carousel can be proven offline: stop closes, rotation never orphans, no
# zombie heartbeats, and a full account answers with an honest error.


class FakeMovistar:
    """Stateful stand-in for the playback-session semantics of RESEARCH §6,
    live-verified 21-dic: 2 stream slots for the whole account; a second
    setUp on the same device REPLACES its session (scope reused, proven live:
    two setUps on one device left one session at scope 0); DELETE /session/{n}
    closes the n-th session of the CALLING device (a foreign token owns no
    index — §6 "value is not valid"); a rotation retires the old device but
    initData still answers 200 for it (that is what makes its orphans
    closable); and initData itself 403s while the slots are full."""

    def __init__(self):
        self.known = {"devA"}                    # devices initData answers for
        self.dtok = {"DTOK-devA": "devA"}        # delegated token -> device
        self.sessions = []                       # [{device, body}] — the account's slots
        self.rotations = 0
        self.puts = []                           # every keepAlive: (token, device)
        self.refuse_deletes = False              # test hook: the server won't close
        self.n = 0

    def add_foreign(self, dev: str) -> None:
        """A session owned by another device (the user's TV): untouchable."""
        self.sessions.append({"device": dev, "body": None})

    async def raw(self, method, url, token=None, **kw):
        if "/service/login/initData" in url:
            dev = (kw.get("data") or {}).get("deviceId")
            if dev not in self.known:
                return 403, b'{"errorCode":40302}'
            if len(self.sessions) >= 2:          # slots full → initData 403
                return 403, json.dumps({"errorCode": 40302,
                                        "message": "max concurrent streams"}).encode()
            self.dtok[f"DTOK-{dev}"] = dev
            return 200, json.dumps({"accessToken": f"DTOK-{dev}",
                                    "sspToken": "SSP"}).encode()
        if "/service/login/devices" in url:
            self.n += 1
            new = f"dev{chr(ord('A') + self.n)}"
            if "deviceId=" in url:               # rotation: the old device retires
                self.rotations += 1
                self.known.discard(re.search(r"deviceId=([^&]+)", url).group(1))
            self.known.add(new)
            return 201, json.dumps(new).encode()
        if url.endswith("/sessions"):
            return 200, json.dumps([{"device": {"id": s["device"]}}
                                    for s in self.sessions]).encode()
        if url.endswith("/session") and method == "POST":
            dev = self.dtok.get(token or "")
            if not dev:
                return 401, b"{}"
            own = [s for s in self.sessions if s["device"] == dev]
            if len(self.sessions) >= 2 and not own:
                return 403, json.dumps({"errorCode": 40302, "message":
                                        "max concurrent streams per user has "
                                        "been reached (Out of Home)"}).encode()
            scope = str(len(own))                # the device's own numeric id
            self.sessions = [s for s in self.sessions if s["device"] != dev]
            self.sessions.append({"device": dev, "body": kw.get("data")})
            return 201, json.dumps({"scope": scope}).encode()
        if url.endswith("/session") and method == "PUT":
            self.puts.append((token, self.dtok.get(token or "")))
            return 204, b""
        m = re.search(r"/session/(\d+)$", url)
        if m and method == "DELETE":
            if self.refuse_deletes:
                return 400, b'{"message":"value is not valid"}'
            dev = self.dtok.get(token or "")
            mine = [i for i, s in enumerate(self.sessions) if s["device"] == dev]
            j = int(m.group(1))                  # per-device index (§8)
            if j >= len(mine):
                return 404, b"{}"
            self.sessions.pop(mine[j])
            return 204, b""
        raise AssertionError(f"unexpected: {method} {url}")


@pytest.fixture
def movi(monkeypatch):
    """The plugin wired to FakeMovistar, logged in on devA."""
    srv = FakeMovistar()
    monkeypatch.setattr(vm, "_api", FakeApi({"email": "u@x.es", "password": "pw"}))
    monkeypatch.setattr(vm.auth, "_raw", srv.raw)
    vm.auth.token, vm.auth.token_exp = "TOK", time.time() + 3600
    vm.auth.dtok, vm.auth.ssp = "DTOK-devA", "SSP"
    vm.auth.account = "ACCT"
    vm.auth._set_device_id("devA")
    return srv


async def play(kind: str, ref: str) -> None:
    """The session leg of a resolve: rotate for a fresh license, open the stream."""
    assert await vm.auth.rotate_device(), vm.auth.error
    await vm.sessions.open(kind, ref, {"x": 1}, 3600)


async def test_carousel_four_plays_end_at_zero_sessions(movi):
    """The owner's repro (2 live + 2 vod, stopping each): after every stop the
    account must be back at zero sessions — no leaks, no zombies."""
    for kind, ref in (("live", "live:444097"), ("vod", "movie:4205158"),
                      ("live", "live:444097"), ("vod", "movie:4205158")):
        await play(kind, ref)
        assert len(movi.sessions) == 1, f"{ref}: one stream while playing"
        assert await vm.sessions.close_all() == 1, "stop confirms the close"
        assert movi.sessions == [], f"{ref}: leaked a session after stop"


async def test_rotation_closes_the_old_device_before_minting_a_new_one(movi):
    """Never orphan: the old device's session dies with its own token BEFORE
    the server replaces it, and the retired id rides in config so a later
    sweep could still close anything it left behind."""
    await play("live", "live:444097")
    assert movi.sessions[0]["device"] == "devB"
    assert await vm.auth.rotate_device()          # the next play rotates
    assert movi.sessions == []                    # the live session died with devB
    assert "devB" not in movi.known               # retired by the server
    assert "devB" in vm.auth._device_history()    # remembered for the sweep


async def test_rotation_refuses_to_orphan_when_the_close_fails(movi):
    """If the old device's sessions can't be closed, the rotation is refused
    with an honest error — the device is NOT replaced and nothing is orphaned."""
    await play("live", "live:444097")
    movi.refuse_deletes = True
    assert not await vm.auth.rotate_device()
    assert "could not all be closed" in vm.auth.error
    assert movi.rotations == 1                    # no second rotation happened
    assert vm.auth._device_id() == "devB"         # still the old device
    assert len(movi.sessions) == 1                # the session stays, closable later


async def test_heartbeat_never_feeds_a_rotated_out_session(movi, monkeypatch):
    """The 21-dic zombie: keepAlive fed sessions of devices the plugin no
    longer held a token for. A slot whose device is no longer ours must die
    without a single PUT."""
    monkeypatch.setattr(vm, "HEARTBEAT_S", 0.01)
    await play("live", "live:444097")
    s = vm.sessions.slots["live"]
    vm.auth._set_device_id("devZombie")           # the plugin moves on, uncleanly
    await asyncio.sleep(0.05)
    assert movi.puts == []                        # not one keepAlive after the move
    assert s.dead and "live" not in vm.sessions.slots


async def test_stream_full_names_the_count_and_the_way_out(movi):
    """Both slots held by other devices (the user's TVs): the play error says
    how many are open and how to free them — never a generic playback error —
    and the sweep leaves the foreign sessions alone."""
    movi.add_foreign("tvSalon")
    movi.add_foreign("tvDormitorio")
    with pytest.raises(RuntimeError) as e:
        await vm.sessions.open("vod", "movie:1", {"x": 1}, 60)
    msg = str(e.value)
    assert "40302" in msg and "2 open" in msg and "garbage-collect" in msg
    assert "/api/x-movistar/sessions" in msg
    assert [s["device"] for s in movi.sessions] == ["tvSalon", "tvDormitorio"]


async def test_initdata_403_names_the_full_slots(movi):
    """initData 403s when the account's slots are stuffed (the 21-dic
    'initData after rotation: 403'): the error names the count and the GC."""
    movi.add_foreign("tvSalon")
    movi.add_foreign("tvDormitorio")
    assert not await vm.auth.rotate_device()
    assert "initData after rotation: 403" in vm.auth.error
    assert "stream slots are full (2 open, limit 2)" in vm.auth.error


async def test_startup_sweep_closes_current_and_history(movi):
    """Leftovers of a crash: one session on the current device (closed with
    the live token) and one on a device a rotation retired (closed with a
    token minted for it — initData still answers for retired devices, as
    long as the account has room to mint one: with both slots stuffed even
    the retired device's initData 403s and only the server GC frees them —
    documented in the README). Retired-and-empty devices are forgotten."""
    movi.sessions.append({"device": "devA", "body": None})
    movi.sessions.append({"device": "devOld", "body": None})
    movi.known.add("devOld")
    vm.auth._remember_device("devOld")
    assert await vm.sessions.sweep_own() == 2
    assert movi.sessions == []
    assert vm.auth._device_history() == []        # retired and empty: forgotten


async def test_sweep_uses_per_device_indices_with_foreign_sessions(movi):
    """DELETE /session/{n} closes the n-th session of the CALLING device
    (live-verified 21-dic: two setUps on one device share scope 0), NOT the
    position in GET /sessions: with the TV's session listed first, the sweep
    must still close ours through /session/0."""
    movi.add_foreign("tvSalon")
    movi.sessions.append({"device": "devA", "body": None})
    assert await vm.sessions.sweep_own() == 1
    assert [s["device"] for s in movi.sessions] == ["tvSalon"]


async def test_sweep_stuck_when_both_orphans_are_on_retired_devices(movi):
    """The honest limit of the sweep: with BOTH slots full, even initData for
    a retired device 403s (no room to mint a token), so orphans that the
    current device doesn't own wait for the server GC. The carousel never
    reaches this state (rotation closes before replacing the device); the
    history keeps the devices remembered until they are confirmed empty."""
    movi.sessions.append({"device": "devX", "body": None})
    movi.sessions.append({"device": "devY", "body": None})
    movi.known.update({"devX", "devY"})
    vm.auth._remember_device("devX")
    vm.auth._remember_device("devY")
    assert await vm.sessions.sweep_own() == 0     # initData 403s: slots stuffed
    assert len(movi.sessions) == 2                # the server GCs these
    assert vm.auth._device_history() == ["devX", "devY"]   # still owed


async def test_teardown_after_rotation_uses_the_slots_own_token(movi):
    """A slot torn down after its device was retired must DELETE with that
    device's token (a foreign one gets 400, §6): the plugin mints it via
    initData and the close still lands."""
    await play("live", "live:444097")             # session on devB
    s = vm.sessions.slots["live"]
    # simulate the crash state: the registry kept the slot, the plugin rotated
    s.hb.cancel()
    vm.auth._set_device_id("devC")
    vm.auth.dtok = "DTOK-devC"
    movi.known.add("devC")
    assert await vm.sessions._teardown(s) is True
    assert movi.sessions == []                    # closed with devB's own token


# ---- router: the login convention -----------------------------------------------------------

@pytest.fixture
def client(monkeypatch):
    fake = FakeApi({"email": "u@x.es", "password": "pw"})
    vm.register(fake)
    app = FastAPI()
    for r in fake.routers:
        app.include_router(r)
    return TestClient(app)


def test_status_declares_login_true_and_honest_state(client, api):
    r = client.get("/api/x-movistar/status")
    assert r.status_code == 200
    d = r.json()
    assert d["login"] is True                 # the SPA shows the login section
    assert d["logged"] is False               # …and honestly says there is no session
    assert d["has_credentials"] is True
    assert "password" not in d["config_keys"]


def test_login_endpoint_honest_without_creds(client, api, monkeypatch):
    monkeypatch.setattr(vm, "_api", FakeApi())
    r = client.post("/api/x-movistar/login")
    assert r.status_code == 401
    assert "no credentials" in r.json()["detail"]


def test_resolve_route_rejects_unknown_refs(client):
    assert client.get("/api/x-movistar/resolve", params={"ref": "bogus:1"}).status_code == 400


async def test_stop_endpoint_tears_down_every_slot(client, logged_api):
    """The core's stop will call this (INBOX): every slot torn down with its
    own device's token, the registry left empty."""
    await vm.sessions.open("live", "live:444097", {"x": 1}, 3600)
    assert vm.sessions.slots
    r = client.post("/api/x-movistar/stop")
    assert r.status_code == 200
    assert r.json()["closed"] == 1
    assert vm.sessions.slots == {}


# ---- DRM declaration (P contract, V3 §4) ----------------------------------------------

async def test_playback_requirements_declare_widevine_on_playable_refs():
    live = vm.MovistarLiveProvider()
    assert await live.playback_requirements("live:1234") == \
        {"key_system": "com.widevine.alpha"}
    assert await live.playback_requirements("movie:1") is None

    movies = vm.MovistarMoviesProvider()
    series = vm.MovistarSeriesProvider()
    for prov, ref in ((movies, "movie:3426541"), (series, "show:4050345"),
                      (series, "ep:4050345:1:4050347")):
        assert await prov.playback_requirements(ref) == \
            {"key_system": "com.widevine.alpha"}
    assert await movies.playback_requirements("nonsense") is None
    assert await movies.playback_requirements("") is None


# ---- V5/P: individually releasable playbacks --------------------------------

async def test_open_playback_binds_and_releases(movi):
    async def rf():
        await vm.sessions.open("vod", "movie:1", {"x": 1}, 3600)
        return {"url": "u"}
    d = await vm.sessions.open_playback("vod", "movie:1", rf, "pid1")
    assert d == {"url": "u"} and len(movi.sessions) == 1
    assert vm.sessions.by_playback["pid1"] is vm.sessions.slots["vod"]
    assert await vm.sessions.release_playback("pid1") == "released"
    assert movi.sessions == [] and vm.sessions.slots == {}
    # a repeat answers with the prior verdict, touching nothing (P3.5)
    assert await vm.sessions.release_playback("pid1") == "already_released"


async def test_open_playback_same_id_one_reservation(movi):
    async def rf():
        await vm.sessions.open("vod", "movie:1", {"x": 1}, 3600)
        return {"url": "u"}
    await vm.sessions.open_playback("vod", "movie:1", rf, "pid1")
    await vm.sessions.open_playback("vod", "movie:1", rf, "pid1")
    assert len(movi.sessions) == 1          # open() reuses the live stream


async def test_open_playback_busy_never_replaces(movi):
    async def rf():
        await vm.sessions.open("vod", "movie:1", {"x": 1}, 3600)
        return {"url": "u"}
    await vm.sessions.open_playback("vod", "movie:1", rf, "pidA")
    first = vm.sessions.slots["vod"]

    async def rf2():
        raise AssertionError("busy must not resolve")
    with pytest.raises(RuntimeError, match="busy"):
        await vm.sessions.open_playback("vod", "movie:2", rf2, "pidB")
    assert vm.sessions.slots["vod"] is first        # A untouched (P3.1)
    # a legacy stream (no owner) also blocks the release door: the browser's
    # playback is never replaced from the remote road
    await vm.sessions.open("live", "live:1", {"x": 1}, 3600)
    with pytest.raises(RuntimeError, match="busy"):
        await vm.sessions.open_playback("live", "live:2", rf2, "pidC")


async def test_release_unknown_and_pending(movi):
    assert await vm.sessions.release_playback("never-opened") == "unknown"

    async def rf():
        await vm.sessions.open("vod", "movie:1", {"x": 1}, 3600)
        return {"url": "u"}
    await vm.sessions.open_playback("vod", "movie:1", rf, "pid1")
    movi.refuse_deletes = True              # the server won't prove the close
    assert await vm.sessions.release_playback("pid1") == "pending"


async def test_release_after_replacement_is_already(movi):
    async def rf():
        await vm.sessions.open("vod", "movie:1", {"x": 1}, 3600)
        return {"url": "u"}
    await vm.sessions.open_playback("vod", "movie:1", rf, "pidA")
    await vm.sessions.open("vod", "movie:2", {"x": 1}, 3600)   # legacy replaces
    assert await vm.sessions.release_playback("pidA") == "already_released"


async def test_provider_delegates_to_sessions(movi, monkeypatch):
    seen = {}

    async def fake(kind, ref, resolve_fn, pid):
        seen.update(kind=kind, ref=ref, pid=pid)
        return {"url": "u"}
    monkeypatch.setattr(vm.sessions, "open_playback", fake)
    p = vm.MovistarMoviesProvider()
    assert await p.open_playback("movie:9", playback_id="p") == {"url": "u"}
    assert seen == {"kind": "vod", "ref": "movie:9", "pid": "p"}


# ---- la casilla del plugin en «Seguir viendo» --------------------------------

def test_continue_watching_default_on_and_off(monkeypatch):
    import va_movistar as m
    prov = m.MovistarMoviesProvider()
    monkeypatch.setattr(m, "_cfg", lambda: {})
    assert prov.continue_watching is True          # defecto: sí
    monkeypatch.setattr(m, "_cfg", lambda: {"continue_watching": "off"})
    assert prov.continue_watching is False         # el dueño dice no
    monkeypatch.setattr(m, "_cfg", lambda: {"continue_watching": "on"})
    assert prov.continue_watching is True

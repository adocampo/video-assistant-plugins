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
and the login convention on /status."""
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
    """The api seam plus a session already logged in (skips the chain)."""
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

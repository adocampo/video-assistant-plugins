"""va-dsn: the proven skeleton answers honest empties cold, and the card
shape reads the entity kind out of the infoBlock protobuf."""
import base64
import json

import pytest

import va_dsn
from va_dsn.play import Playback
from va_dsn.provider import (DisneyMoviesProvider, DisneySeriesProvider,
                             _card, _kind_of)
from va_dsn.session import DisneyError, Session
from va_dsn.vault import Vault


class FakeApi:
    def __init__(self, config=None):
        self.providers, self.routers = [], []
        self._cfg = dict(config or {})

    def add_provider(self, p, timeout=None):
        self.providers.append(p)

    def add_router(self, r):
        self.routers.append(r)

    def on_startup(self, fn): ...
    def on_shutdown(self, fn): ...

    def config(self):
        return dict(self._cfg)

    def set_config(self, patch):
        self._cfg.update(patch)


def test_register_wires_two_providers():
    api = FakeApi()
    va_dsn.register(api)
    ids = [p.id for p in api.providers]
    assert ids == ["disney_movies", "disney_series"]
    assert api.routers


@pytest.mark.asyncio
async def test_cold_providers_answer_empty():
    s = Session(Vault())
    for p in (DisneyMoviesProvider(s), DisneySeriesProvider(s)):
        assert await p.search("star wars") == []
        assert await p.browse(None, 10) == []
        assert await p.sections() == []
        assert await p.section("x", 10) == []
        # no detail(): the ficha rides the resolve's announcement, and
        # a stub returning None would 404 the whole card (28-dic)
        assert not callable(getattr(p, "detail", None))


class FakeSession:
    """Answers explore() with canned pages, no network."""
    def __init__(self):
        self.state = {"logged_in": True}

    async def explore(self, path, **params):
        if path.startswith("deeplink"):
            return {"data": {"deeplink": {"actions": [
                {"type": "browse", "pageId": "page-1"}]}}}
        if path.startswith("page/"):
            return {"data": {"page": {"containers": [
                {"id": "set-1", "visuals": {"name": "En primer plano"},
                 "items": [{"type": "view"}] * 4},
                {"id": "tiny", "visuals": {"name": "Corto"},
                 "items": [{"type": "view"}]},   # <3 items → descartado
            ]}}}
        if path.startswith("set/"):
            return {"data": {"set": {"items": [
                {"type": "view", "id": "abc",
                 "visuals": {"title": "Vaiana"}}]}}}
        return {}


@pytest.mark.asyncio
async def test_sections_read_the_curated_rows():
    p = DisneyMoviesProvider(FakeSession())
    secs = await p.sections()
    assert [s["id"] for s in secs] == ["set-1"]      # el de <3 items fuera
    assert secs[0]["title"] == "En primer plano"
    assert secs[0]["main"] is True
    cards = await p.section("set-1", 5, 0)
    assert cards[0]["title"] == "Vaiana" and cards[0]["ref"] == "dsn:abc"


class FakePlaySession(FakeSession):
    """Answers the playback chain: entity page → deeplink → mediaPayload."""
    async def explore(self, path, **params):
        if path.startswith("page/entity-"):
            return {"data": {"page": {
                "visuals": {"title": "El Mandalorian y Grogu"},
                "actions": [{"type": "playback", "deeplinkId": "dl-1"}],
                "containers": [{"type": "details", "visuals": {
                    "description": {"brief": "corta", "medium": "Sinopsis media"},
                    "releaseYearRange": {"startYear": "2026"},
                    "genres": {"values": ["Acción", "Ciencia ficción"]},
                    "duration": {"runtimeMs": 7951000}}}]}}}
        if path.startswith("deeplink"):
            return {"data": {"deeplink": {"actions": [
                {"type": "playback", "resourceId": "RID"}]}}}
        return {}

    async def api(self, method, url, **kw):
        class R:
            status_code = 200
            text = ""
            headers = {}
            def json(self):
                return {"stream": {
                    "sources": [{"complete": {"url": "https://cdn/x.m3u8"}}],
                    "renditions": {
                        "audio": [
                            {"name": "Hrvatski", "language": "hr"},
                            {"name": "Español (Latino)", "language": "es-419"},
                            {"name": "Español", "language": "es"},
                            {"name": "English [Audio Description]",
                             "language": "en", "role": "NARRATION"},
                            {"name": "English", "language": "en"}],
                        "subtitles": [
                            {"name": "Español", "language": "es"}]}}}
        return R()


@pytest.mark.asyncio
async def test_resolve_returns_manifest_and_license_door():
    from va_dsn.play import Playback
    pb = Playback(FakePlaySession())
    r = await pb.resolve("dsn:abc")
    assert r["url"] == "https://cdn/x.m3u8"
    assert r["keySystem"] == "com.widevine.alpha"
    assert r["license_url"].endswith("/api/x-dsn/license")
    assert r["headers"] == {}          # the CDN is signed by URL, no bearer
    assert r["audio"][0]["language"] == "hr"    # the real list rides along
    assert not any(t["default"] for t in r["audio"])   # no preference set
    assert r["subs"] == [{"name": "Español", "language": "es", "default": False}]
    # the ficha's facts, from the entity page the chain already visited
    assert r["title"] == "El Mandalorian y Grogu"
    assert r["year"] == "2026"
    assert r["genres"] == ["Acción", "Ciencia ficción"]
    assert r["description"] == "Sinopsis media"
    assert r["duration"] == 7951


@pytest.mark.asyncio
async def test_resolve_marks_the_preferred_audio_default():
    from va_dsn.play import Playback
    pb = Playback(FakePlaySession())
    pb.language = "es"
    r = await pb.resolve("dsn:abc")
    marked = [t for t in r["audio"] if t["default"]]
    assert marked == [{"name": "Español", "language": "es", "default": True}]
    pb.language = "en"                 # the AD track must not win the pick
    r = await pb.resolve("dsn:abc")
    assert [t for t in r["audio"] if t["default"]][0]["name"] == "English"
    pb.language = "xx"                 # a language the title lacks: no default
    r = await pb.resolve("dsn:abc")
    assert not any(t["default"] for t in r["audio"])


@pytest.mark.asyncio
async def test_refresh_when_cold_is_a_clean_error():
    s = Session(Vault())
    with pytest.raises(DisneyError):
        await s.refresh()
    await s.close()


def test_status_shape():
    s = Session(Vault())
    st = va_dsn._status(s, Vault())
    assert st["logged"] is False
    assert st["login_error"] == ""       # a cold session is a state, not an error
    s.state.update(reason="disney+ says: bad password")
    assert va_dsn._status(s, Vault())["login_error"].startswith("disney+")


@pytest.mark.asyncio
async def test_sync_seals_the_password_and_wipes_the_kv(tmp_path):
    vault = Vault(tmp_path)
    api = FakeApi({"email": "x@y.z", "password": "hunter2"})
    s = Session(vault)
    s.state["logged_in"] = True          # the login itself is not the subject
    await va_dsn._sync(api, s, vault, {}, Playback(s))
    assert vault.get("password") == "hunter2"
    assert api.config().get("password") == ""
    await s.close()


def test_kind_of_reads_the_infoblock():
    blob = base64.b64encode(b'x urn:dsc:cmp:eva:series/422f y').decode()
    assert _kind_of({"actions": [{"infoBlock": blob}]}) == "show"
    blob = base64.b64encode(b'x urn:dsc:cmp:eva:movie/99 y').decode()
    assert _kind_of({"actions": [{"infoBlock": blob}]}) == "movie"
    assert _kind_of({"actions": []}) == ""


def test_card_shape():
    item = {"id": "abc", "type": "view", "visuals": {
        "title": "The Mandalorian",
        "description": {"medium": "Un mandaloriano."},
        "metastringParts": {
            "genres": {"values": ["Acción"]},
            "releaseYearRange": {"startYear": "2019"},
            "ratingInfo": {"rating": {"text": "14+"}}},
        "artwork": {"standard": {
            "tile": {"0.67": {"imageId": "img1"}},
            "background": {"1.78": {"imageId": "img2"}}}}}}
    c = _card(item)
    assert c["ref"] == "dsn:abc"
    assert c["title"] == "The Mandalorian"
    assert c["year"] == "2019"
    assert c["age"] == "14+"
    assert "img1" in c["poster"] and "img2" in c["backdrop"]

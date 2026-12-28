"""va-hbo: the cold session answers honest empties, and the pure parts of
the catalogue/playback leg (card, shelf walk, track announcement, edit
choice) are tested against the JSON:API shapes proven in RESEARCH-hbomax.md."""
import pytest

import va_hbo
from va_hbo.play import Playback
from va_hbo.provider import HBOMoviesProvider, HBOSeriesProvider, _card, _shows_of
from va_hbo.session import HBOError, Session
from va_hbo.vault import Vault


class FakeApi:
    def __init__(self, config=None):
        self.providers, self.routers = [], []
        self._cfg = dict(config or {})

    def add_provider(self, p, timeout=None):
        self.providers.append(p)

    def add_router(self, r):
        self.routers.append(r)

    def config(self):
        return dict(self._cfg)

    def set_config(self, patch):
        self._cfg.update(patch)

    def on_startup(self, fn):
        pass

    def on_shutdown(self, fn):
        pass


@pytest.mark.asyncio
async def test_cold_providers_answer_empty():
    s = Session(Vault())
    for p in (HBOMoviesProvider(s), HBOSeriesProvider(s)):
        assert await p.search("dune") == []
        assert await p.browse(None, 10) == []
        assert await p.sections() == []
        assert await p.section("x", 10) == []
        assert not callable(getattr(p, "detail", None))
        with pytest.raises(LookupError):
            await p.resolve("hbo:movie:x")


@pytest.mark.asyncio
async def test_login_without_credentials_refuses():
    s = Session(Vault())
    with pytest.raises(HBOError, match="no hay credenciales"):
        await s.login("", "")


def test_status_shape():
    s = Session(Vault())
    st = va_hbo._status(s, Vault())
    assert st["logged"] is False
    assert st["login_error"] == ""


@pytest.mark.asyncio
async def test_sync_seals_the_password_and_wipes_the_kv(tmp_path):
    vault = Vault(tmp_path)
    api = FakeApi({"email": "x@y.z", "password": "hunter2"})
    s = Session(vault)
    s.state["logged_in"] = True          # the login itself is not the subject
    await va_hbo._sync(api, s, vault, {}, Playback(s))
    assert vault.get("password") == "hunter2"
    assert api.config().get("password") == ""
    await s.close()


# ── the JSON:API shapes (fixtures straight from the 28-dic capture) ──────

SHOW = {
    "type": "show", "id": "s1",
    "attributes": {"name": "Dune", "alternateId": "e7dc", "showType": "MOVIE",
                   "description": "Speicher es un joven...",
                   "premiereDate": "1984-09-17T00:00:00Z"},
    "relationships": {
        "images": {"data": [{"id": "i1"}, {"id": "i2"}]},
        "txGenres": {"data": [{"id": "g1"}]},
    },
}
BY_ID = {
    "s1": SHOW,
    "i1": {"type": "image", "id": "i1",
           "attributes": {"kind": "cover-artwork-horizontal", "src": "https://x/w.jpg"}},
    "i2": {"type": "image", "id": "i2",
           "attributes": {"kind": "poster-with-logo", "src": "https://x/p.jpg"}},
    "g1": {"type": "taxonomyNode", "id": "g1", "attributes": {"name": "Ciencia ficción"}},
    "ci1": {"type": "collectionItem", "id": "ci1",
            "relationships": {"show": {"data": {"id": "s1"}}}},
    "col": {"type": "collection", "id": "col",
            "attributes": {"title": "Acción"},
            "relationships": {"items": {"data": [{"id": "ci1"}]}}},
}


def test_card_reads_the_show_element():
    c = _card(SHOW, BY_ID)
    assert c["ref"] == "hbo:movie:e7dc"
    assert c["title"] == "Dune" and c["year"] == "1984"
    assert c["genres"] == ["Ciencia ficción"]
    assert c["poster"] == "https://x/p.jpg" and c["backdrop"] == "https://x/w.jpg"


def test_shelf_walk_follows_the_stubs():
    shows = _shows_of(BY_ID["col"], BY_ID)
    assert [s["id"] for s in shows] == ["s1"]


def test_announce_marks_the_profile_language():
    video = {"audioTracks": [
        {"type": "program", "language": "en-US", "displayName": "Inglés - Original"},
        {"type": "program", "language": "es-ES", "displayName": "Español (España)"},
        {"type": "audio-description", "language": "es-ES",
         "displayName": "Audiodescripción"},
    ], "textTracks": [{"type": "subtitles", "language": "es-ES"}],
        "defaultAudioSelection": {"language": "es-ES", "type": "program"}}
    out = Playback._announce(video, "")
    es = [t for t in out["audio"] if t["language"] == "es-ES" and not t["name"].startswith("Audio")]
    assert any(t["default"] for t in es)
    assert not any(t["default"] for t in out["audio"] if t["language"] == "en-US")
    assert out["subs"] and not any(t["default"] for t in out["subs"])


def test_announce_falls_back_to_the_config_language():
    video = {"audioTracks": [
        {"type": "program", "language": "en-US"},
        {"type": "program", "language": "es-419"},
    ]}
    out = Playback._announce(video, "es")
    assert [t for t in out["audio"] if t["default"]][0]["language"] == "es-419"


def test_pick_edit_movie_takes_the_longest():
    inc = [{"type": "edit", "id": "e1", "attributes": {"duration": 1000}},
           {"type": "edit", "id": "e2", "attributes": {"duration": 5000}}]
    eid, _ = Playback._pick_edit(inc, {e["id"]: e for e in inc}, SHOW)
    assert eid == "e2"


def test_pick_edit_series_takes_the_first_episode():
    show = {"type": "show", "id": "s", "attributes": {"showType": "SERIES"}}
    inc = [
        {"type": "video", "id": "v1",
         "attributes": {"videoType": "TRAILER", "seasonNumber": 1, "episodeNumber": 1},
         "relationships": {"edit": {"data": {"id": "x"}}}},
        {"type": "video", "id": "v2",
         "attributes": {"videoType": "EPISODE", "seasonNumber": 2, "episodeNumber": 1},
         "relationships": {"edit": {"data": {"id": "e21"}}}},
        {"type": "video", "id": "v3",
         "attributes": {"videoType": "EPISODE", "seasonNumber": 1, "episodeNumber": 1},
         "relationships": {"edit": {"data": {"id": "e11"}}}},
    ]
    eid, _ = Playback._pick_edit(inc, {e["id"]: e for e in inc}, show)
    assert eid == "e11"


@pytest.mark.asyncio
async def test_resolve_needs_a_sane_ref():
    s = Session(Vault())
    s.state["logged_in"] = True
    pb = Playback(s)
    with pytest.raises(LookupError):
        await pb.resolve("basura")

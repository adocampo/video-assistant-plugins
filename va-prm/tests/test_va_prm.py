"""va-prm: the cold session answers honest empties, and the pure parts of
the catalogue and playback legs (card, shelf, track announcement, runtime)
are tested against the JSON shapes proven in RESEARCH-primevideo.md §3b.
The vault seal is tested first: no credential touches it blind."""
import re

import pytest

import va_prm
from va_prm.play import Playback, _runtime_seconds, fix_widevine_pssh
from va_prm.provider import (PRMMoviesProvider, PRMSeriesProvider, _card,
                             _cards)
from va_prm.session import PRMError, Session
from va_prm.vault import Vault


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


# ── the vault ──────────────────────────────────────────────────────────────

def test_seal_roundtrip(tmp_path):
    v = Vault(tmp_path)
    assert v.available()
    v.set("password", "secreta-ñ 123")
    assert v.get("password") == "secreta-ñ 123"
    v.delete("password")
    assert v.get("password") is None


def test_key_is_born_private(tmp_path):
    v = Vault(tmp_path)
    v.set("x", "y")
    assert v.key_file.stat().st_mode & 0o077 == 0
    assert v.vault_file.stat().st_mode & 0o077 == 0


def test_wrong_key_refuses(tmp_path):
    v = Vault(tmp_path)
    v.set("password", "x")
    (tmp_path / "va-prm.key").write_bytes(b"\x00" * 32)
    with pytest.raises(Exception):
        Vault(tmp_path).get("password")


# ── the cold session ───────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_cold_providers_answer_empty():
    s = Session(Vault())
    for p in (PRMMoviesProvider(s), PRMSeriesProvider(s)):
        assert await p.search("dune") == []
        assert await p.browse(None, 10) == []
        assert await p.sections() == []
        assert await p.section("0", 10) == []
        assert not callable(getattr(p, "detail", None))
        with pytest.raises(LookupError):
            await p.resolve("prm:X")
    await s.close()


@pytest.mark.asyncio
async def test_login_without_credentials_refuses():
    s = Session(Vault())
    with pytest.raises(PRMError, match="no hay credenciales"):
        await s.login("", "")
    await s.close()


def test_status_shape():
    s = Session(Vault())
    st = va_prm._status(s, Vault())
    assert st["logged"] is False
    assert st["awaiting_otp"] is False


def test_otp_without_a_waiting_login():
    s = Session(Vault())
    assert s.submit_otp("123456") is False


@pytest.mark.asyncio
async def test_sync_seals_the_password_and_wipes_the_kv(tmp_path):
    vault = Vault(tmp_path)
    api = FakeApi({"email": "x@y.z", "password": "hunter2"})
    s = Session(vault)
    s.state["logged_in"] = True          # the login itself is not the subject
    await va_prm._sync(api, s, vault, {}, Playback(s))
    assert vault.get("password") == "hunter2"
    assert api.config().get("password") == ""
    await s.close()


# ── the JSON shapes (fixtures straight from the 29-dic capture) ──────────

MOVIE_ENTITY = {
    "entityType": "Movie", "displayTitle": "La vida de Brian",
    "title": "La vida de Brian", "releaseYear": "1980",
    "runtime": "1 h 33 min", "synopsis": "Brian de Nazaret...",
    "gti": "amzn1.dv.gti.ee56", "titleID": "amzn1.dv.gti.ee56",
    "link": {"url": "/region/eu/detail/0T9KVPEH7YHWCREK8WNRRB2GQC?tr=es&jic=8"},
    "images": {"cover": {"url": "https://images-eu/cover.jpg"}},
    "entitlementCues": {"entitlementType": "Entitled"},
    "maturityRatingBadge": {"displayText": "18+"},
}
SERIES_ENTITY = {
    "entityType": "TV Show", "displayTitle": "Blade Runner 2099",
    "title": "Blade Runner 2099 - Temporada 1", "releaseYear": "2026",
    "link": {"url": "/region/eu/detail/0LB7N1ZYZ2AFOEXO5IJ1YUWQVF?tr=es"},
    "images": {"cover": {"url": "https://images-eu/br.jpg"}},
    "entitlementCues": {"entitlementType": "Entitled"},
}
RENTAL_ENTITY = {
    "entityType": "Movie", "displayTitle": "Misión imposible: Repercusión",
    "link": {"url": "/region/eu/detail/0PTHBTEHF250AFWMWHD7VBMRBO?tr=es"},
    "entitlementCues": {"entitlementType": "PurchaseRequired"},
}


def test_card_reads_the_entity():
    c = _card(MOVIE_ENTITY)
    assert c["ref"] == "prm:0T9KVPEH7YHWCREK8WNRRB2GQC"
    assert c["title"] == "La vida de Brian" and c["year"] == "1980"
    assert c["poster"] == "https://images-eu/cover.jpg"
    assert c["age"] == "18+"


def test_card_skips_rentals_and_junk():
    assert _card(RENTAL_ENTITY) is None          # no play button: no card
    assert _card({"displayTitle": "banner"}) is None


def test_cards_split_by_kind():
    shelves = [{"text": "Shelf", "entities": [MOVIE_ENTITY, SERIES_ENTITY]}]
    assert [c["title"] for c in _cards(shelves, "movie")] == ["La vida de Brian"]
    assert [c["title"] for c in _cards(shelves, "series")] == ["Blade Runner 2099"]


# the Main segment of the 29-dic Dune capture (abridged to the tracks)
MAIN_SEG = {
    "type": "Main", "startMs": 0, "endMs": 10016000,
    "urls": [{"url": "https://x.vod-dash.main.amazon.pv-cdn.net/x.mpd",
              "cdn": "cloudfront"}],
    "defaultAudioTrackId": "en-us_dialog_0",
    "audioTracks": [
        {"audioTrackId": "ca-es_dialog_0", "displayName": "Català",
         "languageCode": "ca-es", "audioSubtype": "dialog"},
        {"audioTrackId": "en-us_dialog_0", "displayName": "English",
         "languageCode": "en-us", "audioSubtype": "dialog"},
        {"audioTrackId": "es-419_described_0", "displayName": "Español",
         "languageCode": "es-419", "audioSubtype": "described"},
    ],
}


def test_announce_marks_the_platform_default():
    a = Playback._announce(MAIN_SEG, "")
    assert [t["language"] for t in a["audio"]] == ["ca-es", "en-us", "es-419"]
    assert next(t for t in a["audio"] if t["default"])["language"] == "en-us"


def test_announce_config_language_breaks_ties_without_default():
    seg = dict(MAIN_SEG)
    seg.pop("defaultAudioTrackId")
    a = Playback._announce(seg, "es")
    # the audio-description track must never win the default
    assert next(t for t in a["audio"] if t["default"])["language"] == "ca-es"


def test_runtime_parsing():
    assert _runtime_seconds("2 h 21 min") == 2 * 3600 + 21 * 60
    assert _runtime_seconds("45 min") == 2700
    assert _runtime_seconds("") == 0


def test_pssh_wrap_makes_a_box():
    """Amazon's raw Widevine protobuf becomes a spec PSSH box: header says
    'pssh', system id is Widevine, data survives the round trip."""
    import base64
    raw = bytes.fromhex("08120411") + b"amazon-payload"
    cp = ('<ContentProtection schemeIdUri="urn:uuid:EDEF8BA9-79D6-4ACE-A3C8-'
          f'27DCD51D21ED"><cenc:pssh>{base64.b64encode(raw).decode()}</cenc:pssh>'
          '</ContentProtection>')
    out = fix_widevine_pssh(f"<Period>{cp}</Period>")
    b64 = re.search(r"<cenc:pssh>([^<]+)</cenc:pssh>", out).group(1)
    box = base64.b64decode(b64)
    assert box[4:8] == b"pssh"
    assert box[12:28].hex() == "edef8ba979d64acea3c827dcd51d21ed"
    assert box.endswith(raw)


def test_pssh_already_boxed_untouched():
    import base64
    already = b"\x00\x00\x00\x10" + b"pssh" + b"\x00" * 8
    cp = ('<ContentProtection schemeIdUri="urn:uuid:EDEF8BA9-79D6-4ACE-A3C8-'
          f'27DCD51D21ED"><cenc:pssh>{base64.b64encode(already).decode()}'
          '</cenc:pssh></ContentProtection>')
    assert fix_widevine_pssh(cp) == cp


DETAIL = {"body": {"atf": {"state": {"detail": {"headerDetail": {
    "amzn1.dv.gti.b41": {
        "title": "Misión imposible: Repercusión",
        "synopsis": "Ethan Hunt debe impedir...",
        "releaseYear": 2018, "runtime": "2 h 21 min",
        "genres": [{"text": "Acción"}, {"text": "Suspense"}],
    }}}}}}}


def test_summary_from_header_detail():
    s = Playback._summary(DETAIL)
    assert s["title"] == "Misión imposible: Repercusión"
    assert s["year"] == "2018" and s["genres"] == ["Acción", "Suspense"]
    assert s["duration"] == 2 * 3600 + 21 * 60

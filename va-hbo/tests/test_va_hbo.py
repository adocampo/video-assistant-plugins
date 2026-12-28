"""va-hbo v0.0.1: the skeleton answers honest empties cold, and the login
door says recon is pending rather than pretending."""
import pytest

import va_hbo
from va_hbo.provider import HBOMoviesProvider, HBOSeriesProvider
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
            await p.resolve("hbo:x")


@pytest.mark.asyncio
async def test_login_says_recon_pending():
    s = Session(Vault())
    with pytest.raises(HBOError, match="recon pending"):
        await s.login("x@y.z", "hunter2")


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
    await va_hbo._sync(api, s, vault, {})
    assert vault.get("password") == "hunter2"
    assert api.config().get("password") == ""
    await s.close()

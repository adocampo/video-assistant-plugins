"""The Netflix web session: login, health, and the catalog's GraphQL calls.

Everything here is what a browser does, done quietly:

* **Login** is the site's own login page, driven by a browser: Netflix is
  CLCS now and submits the credentials through `POST /graphql` behind an
  invisible reCAPTCHA, so the HTML form in the page is decorative (live,
  26-dic: the plain `POST /login` gets 200 + the same page with the right
  password). Success is never judged by what the page returns: what decides
  is whether the session can open a member page (`GET /browse` answers 200
  for a member and 302 to /login for an anonymous one).
* **The catalog** rides the site's own persisted GraphQL queries (see
  `ops/`): the same documents the web app sends, replayed with the session's
  cookies. Live-verified: a search returns the gallery section with 48 cards.
* **The cookies** are the session, so they are sealed in the vault and reloaded
  on startup: VA restarts without asking for the password again, and Netflix's
  own rotation of `NetflixId` is followed because we keep whatever it sets.

What this does **not** do: no CDM, no key handling, no device emulation.
The license relay (`play.py` + `msl.py`) only wraps the browser's own
Widevine challenge in an MSL envelope and carries the answer back — the
decrypting happens in the browser's CDM, never here. Device playback stays
route A (netflix.com in the renderer's own browser), see RESEARCH-netflix.md.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path

import httpx

from .vault import Vault, VaultUnavailable

log = logging.getLogger("va-nfl")

BASE = "https://www.netflix.com"
# A current desktop Chrome. Netflix cross-checks the UA against the MSL query
# params (see client_info below), and a python UA gets nonmember treatment;
# an *old* browser version is answered DEVICE_EOL_FINAL, so this must stay
# roughly current — the Kodi add-on learned that the hard way too.
DEFAULT_UA = ("Mozilla/5.0 (X11; Linux x86_64; rv:162.0) Gecko/20100101 Firefox/162.0")
OPS_DIR = Path(__file__).parent / "ops"
COOKIE_ITEM = "cookies"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class NetflixError(RuntimeError):
    """Netflix said no, in a way the user can be told about."""


def _cookie_items(raw: str) -> dict:
    """Sealed cookies come back as a JSON jar; a bare `Cookie:` header works
    too, which is what a human has when the session is being rescued by hand."""
    try:
        return json.loads(raw)
    except ValueError:
        out = {}
        for pair in raw.split(";"):
            name, _, value = pair.strip().partition("=")
            if name:
                out[name] = value
        return out


class Session:
    """One member session for the whole plugin (the catalog's, not a device's)."""

    def __init__(self, vault: Vault | None = None, ua: str = DEFAULT_UA) -> None:
        self.vault = vault or Vault()
        self.ua = ua
        self._client: httpx.AsyncClient | None = None
        self._client_info: dict | None = None
        self.state: dict = {"logged_in": False, "checked_at": None,
                            "detail": "not started", "needs_human": False}

    # -- plumbing ----------------------------------------------------------

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=BASE, timeout=20.0, follow_redirects=False,
                headers={"User-Agent": self.ua,
                         "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
                         "Origin": BASE, "Referer": BASE + "/"})
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _save_cookies(self) -> None:
        jar = dict(self._http().cookies.items())
        try:
            self.vault.set(COOKIE_ITEM, json.dumps(jar))
        except VaultUnavailable as e:
            log.warning("va-nfl: cookies could not be sealed: %s", e)

    async def restore(self) -> bool:
        """Reload a sealed session and prove it still opens a member page."""
        raw = None
        try:
            raw = self.vault.get(COOKIE_ITEM)
        except VaultUnavailable as e:
            self.state.update(logged_in=False, checked_at=_now(),
                               detail=str(e), needs_human=False)
            return False
        if not raw:
            self.state.update(logged_in=False, checked_at=_now(),
                              detail="no credentials stored yet",
                              needs_human=False)
            return False
        for name, value in _cookie_items(raw).items():
            self._http().cookies.set(name, value, domain=".netflix.com", path="/")
        return await self.health()

    # -- the member test ---------------------------------------------------

    async def _is_member(self) -> bool:
        """200 on a member page; Netflix 302s anonymous sessions to /login."""
        r = await self._http().get("/browse")
        return r.status_code == 200

    async def health(self) -> bool:
        """Is the session still alive? Cheap, one request, no side effects."""
        try:
            ok = await self._is_member()
        except httpx.HTTPError as e:
            self.state.update(logged_in=False, checked_at=_now(),
                               detail=f"netflix unreachable: {e}",
                               needs_human=False)
            return False
        self.state.update(logged_in=ok, checked_at=_now(), needs_human=False,
                          detail="session alive" if ok
                          else "session expired: Netflix wants the password again")
        return ok

    # -- the identity the site hands this session ------------------------------

    async def client_info(self) -> dict:
        """The identity strings Netflix itself assigns to this session.

        Every MSL query must wear the same coat the cookies were minted in:
        an old `uiversion`/`browserversion` is answered DEVICE_EOL_FINAL
        (28-dic; the Kodi add-on scrapes these same reactContext fields for
        the same reason — its "Chrome 108 rejected with DEVICE_EOL_FINAL"
        fix was exactly this). The site even hands over the ESN prefix that
        belongs to our browser (`X-Netflix.esnPrefix`). Scraped live so the
        coat never rots; empty on failure, so the caller keeps its last one.
        """
        if self._client_info is not None:
            return self._client_info
        info: dict = {}
        try:
            r = await self._http().get("/browse",
                                       headers={"Accept": "text/html,*/*;q=0.8"})
            m = re.search(r"netflix\.reactContext\s*=\s*(.*?);\s*</script>",
                          r.text, re.S)
            if m:
                # the page carries backslash escapes json.loads chokes on
                # (\x20, \p…): escape every invalid one so the parse holds
                raw = re.sub(r'\\(?!["\\/bfnu])', r'\\\\', m.group(1))
                models = json.loads(raw).get("models", {})

                def dig(*path):
                    node = models
                    for seg in path:
                        node = node.get(seg) or {}
                    return node

                headers = dig("abContext", "data", "headers")
                ui = (headers.get("X-Netflix.uiVersion")
                      or dig("serverDefs", "data", "BUILD_IDENTIFIER"))
                bio = dig("playerModel", "data", "config", "core",
                          "initParams", "browserInfo")
                if ui:
                    info["uiversion"] = str(ui)
                ui2 = dig("playerModel", "data", "config", "ui",
                          "initParams", "uiVersion")
                if ui2:
                    info["ui_version"] = str(ui2)
                core = dig("playerModel", "data", "config", "core",
                           "assets", "core")
                mver = re.search(r'-([0-9.]+)\.js', str(core))
                if mver:
                    info["client_version"] = mver.group(1)
                if headers.get("X-Netflix.esnPrefix"):
                    info["esn_prefix"] = str(headers["X-Netflix.esnPrefix"])
                site_esn = dig("userInfo", "data", "esn")
                if site_esn:
                    info["esn"] = str(site_esn)
                if bio.get("version"):
                    info["browserversion"] = str(bio["version"]).lower()
                if bio.get("name"):
                    info["browsername"] = str(bio["name"]).lower()
                os_ = bio.get("os") or {}
                if os_.get("name"):
                    info["osname"] = str(os_["name"]).lower()
                if os_.get("version") is not None:
                    info["osversion"] = str(os_["version"])
        except (httpx.HTTPError, ValueError, AttributeError) as e:
            log.warning("va-nfl: client-info scrape failed: %s", e)
            return {}
        self._client_info = info
        if info:
            log.info("va-nfl: site identity: %s", info)
        return info

    # -- login -------------------------------------------------------------

    async def login(self, email: str, password: str) -> bool:
        """Sign in the way the site signs itself in.

        Live-verified (26-dic, real account): the login page is CLCS — the
        credentials are submitted through `POST /graphql`
        (`CLCSSendFeedback` with a `serverState` blob) behind an invisible
        enterprise reCAPTCHA. The plain `POST /login` form is still in the
        HTML, but Netflix ignores it: with the real account it answered 200
        and the same page. So the plugin drives the real page with a browser
        (Playwright, already part of this server) and takes the cookies the
        browser earned. Heavier than a POST, and it happens once every few
        weeks — the catalog itself never needs a browser.
        """
        if not (email and password):
            raise NetflixError("no credentials to log in with")
        if not self.vault.available():
            raise NetflixError(f"credentials cannot be stored: {self.vault.error}")
        try:
            jar = await asyncio.to_thread(self._browser_login, email, password)
        except NetflixError:
            raise
        except Exception as e:                       # no browser on this host
            log.warning("va-nfl: browser login unavailable (%s), trying the form", e)
            return await self._form_login(email, password)
        c = self._http()
        c.cookies.clear()
        for name, value in jar.items():
            c.cookies.set(name, value, domain=".netflix.com", path="/")
        if not await self._is_member():
            self.state.update(logged_in=False, checked_at=_now(),
                              detail="the browser logged in but the session is "
                                     "not a member one", needs_human=True)
            raise NetflixError("the browser signed in and Netflix still "
                               "treats the session as anonymous")
        self._save_cookies()
        self.state.update(logged_in=True, checked_at=_now(),
                          detail="logged in (browser)", needs_human=False)
        log.info("va-nfl: netflix session opened for %s", email)
        return True

    def _browser_login(self, email: str, password: str) -> dict:
        """The site's own login page, filled and submitted. Returns its cookies."""
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            ctx = browser.new_context(user_agent=self.ua, locale="es-ES",
                                      viewport={"width": 1280, "height": 900})
            page = ctx.new_page()
            try:
                page.goto(BASE + "/login", wait_until="domcontentloaded",
                          timeout=45_000)
                page.fill('input[name="userLoginId"]', email, timeout=15_000)
                page.fill('input[name="password"]', password, timeout=15_000)
                page.click('button[type="submit"]')
                for _ in range(30):                  # the CLCS flow is async
                    page.wait_for_timeout(1000)
                    if "login" not in page.url:
                        break
                if "login" in page.url:
                    raise NetflixError(self._page_refusal(page))
                jar = {c["name"]: c["value"] for c in ctx.cookies()
                       if "netflix.com" in c["domain"]}
            finally:
                browser.close()
        if not jar:
            raise NetflixError("the browser came back with no cookies")
        return jar

    @staticmethod
    def _page_refusal(page) -> str:
        """What the page says when it will not let you in, if it says anything."""
        for sel in ('[role="alert"]', '[data-uia*="error"]', '[data-uia*="alert"]'):
            try:
                found = page.locator(sel)
                if found.count():
                    text = (found.first.inner_text() or "").strip()
                    if text:
                        return f"netflix says: {text[:160]}"
            except Exception:
                continue
        return ("netflix kept the login page open without a reason it will "
                "show — it may want a code or a check only a human can pass")

    async def _form_login(self, email: str, password: str) -> bool:
        """The degraded path: the HTML form, for hosts with no browser."""
        c = self._http()
        c.cookies.clear()
        await c.get("/login")                      # device cookies (nfvdid…)
        r = await c.post("/login", data={"userLoginId": email,
                                         "password": password,
                                         "rememberMe": "true"},
                         headers={"Referer": BASE + "/login",
                                  "Content-Type": "application/x-www-form-urlencoded"})
        if await self._is_member():
            self._save_cookies()
            self.state.update(logged_in=True, checked_at=_now(),
                              detail="logged in", needs_human=False)
            log.info("va-nfl: netflix session opened for %s", email)
            return True
        why = self._classify(r)
        self.state.update(logged_in=False, checked_at=_now(), detail=why,
                          needs_human="one-time code" in why)
        raise NetflixError(why)

    @staticmethod
    def _classify(r: httpx.Response) -> str:
        """Best honest guess at why the login did not land.

        Netflix answers 200 with the login page for almost every refusal, and
        that page always carries the reCAPTCHA and OTP field definitions — so
        their presence proves nothing and must not be reported as a challenge.
        What is said is what is seen.
        """
        body = (r.text or "").lower()
        if r.status_code in (403, 429):
            return f"netflix is rate-limiting this host (HTTP {r.status_code})"
        if "otp" in body and "navigationmarker\":\"otp" in body:
            return ("netflix is asking for a one-time code: VA cannot read it, "
                    "sign in once in a browser and re-run the check")
        if "field-userloginid" in body:
            return ("netflix sent the login page back: it did not accept the "
                    "form as sent (the site drives its own login flow, and it "
                    "may want a captcha or a code) — the plugin's login path "
                    "needs to be verified against a real account")
        return f"netflix did not open a session (HTTP {r.status_code})"

    async def logout(self) -> None:
        self._http().cookies.clear()
        try:
            self.vault.delete(COOKIE_ITEM)
        except VaultUnavailable:
            pass
        self.state.update(logged_in=False, checked_at=_now(),
                          detail="signed out", needs_human=False)

    # -- the catalog -------------------------------------------------------

    async def graphql(self, op: str, **variables) -> dict:
        """Replay one of the site's persisted queries (see `ops/`)."""
        doc = json.loads((OPS_DIR / f"{op}.json").read_text())
        body = {"operationName": doc["operationName"],
                "variables": {**doc["variables"], **variables},
                "extensions": doc["extensions"]}
        r = await self._http().post("/graphql", json=body,
                                     headers={"Content-Type": "application/json",
                                              "Accept": "*/*"})
        if r.status_code == 302 or r.status_code >= 400:
            await self.health()
            raise NetflixError(f"{op}: netflix answered HTTP {r.status_code} "
                               "(the session is probably dead)")
        data = r.json()
        if data.get("errors"):
            raise NetflixError(f"{op}: {json.dumps(data['errors'])[:200]}")
        return data.get("data") or {}

"""va-movistar: Movistar Plus+ (Telefónica's premium platform) as a Video
Assistant provider. Requires a paid account: the catalog is public, playback
is Widevine DRM behind your login.

Exposes three providers:

  * ``movistar_live``   — the 86 channels of the platform with now/next EPG
    (guide window of 1 h, the portal's payload is heavy).
  * ``movistar_movies`` — VOD movies: the portal's own curated shelves as a
    real paginated showcase + search + full ficha.
  * ``movistar_series`` — VOD series: same showcase + search + ficha with
    season markers and per-season paging.

The VOD showcase (``browse`` without a query) walks the portal's curated
lists (the ``MA-GBLCICLO{n}`` shelves its home renders), filters by content
type, and serves the exact ``[offset, offset+limit)`` the core's contract
asks for (see RESEARCH-movistarplus.md §4 for the live evidence).

**DRM.** Everything playable is Widevine CENC (DASH). ``resolve`` runs the
portal's own playback chain (setUpStream + cdn-token) and returns the
license contract the core's Shaka relay consumes::

    {"url": <manifest>, "license_url": <this plugin's /license endpoint>,
     "keySystem": "com.widevine.alpha",
     "headers": {"x-tcdn-token": …}}

The ``license_url`` deliberately points at the plugin's **own** endpoint,
not at Telefónica's licensor, because the licensor is stingy with its
tokens (RESEARCH §9, live-verified): the delegated token behind a c-token
rots in ~2 min for the licensor (a stale one → 4027) and a c-token is
**single-use** for licenses (a second POST with the same one → 4006). The
core's relay forwards the headers frozen at resolve time, so a token the
resolve minted is too old or already spent by the time Shaka renews (live,
long VOD sessions). The fix lives entirely inside the plugin: every
request to ``POST /api/x-movistar/license?h=…`` re-mints the chain fresh
— initData → c-token (VOD) or sspToken (live) — and forwards the binary
body to the real licensor, passing its answer through untouched. The core
needs no new knowledge: its license relay just posts to the URL the
resolve declared. (A valid ``x-tcdn-token`` does NOT poison a license
request — §9 proved 200 with both headers; the 4006 the first replica saw
was its own cached c-token being reused.)

A second live-verified quirk: the license server grants a plain (unsigned)
license request **exactly once per device** — any second license on the same
device, even for different content, 400s with code 4027. The portal's own
second license rides a policy block signed by its Nagra SDK, which a naive
player cannot reproduce; the portal also rotates its device between sessions.
The plugin therefore reactivates the account device (``rotate_device``: the
server replaces the slot with a fresh id) at the top of every ``resolve``,
so each playback starts on a device that has never licensed anything.
Consequence: one playback at a time per plugin instance — a second resolve
rotates the device and the first stream's session goes with it. Live
manifests carry several ``default_KID``s (one per video ladder); the player
must stay on a single AdaptationSet — a second license request for the same
channel 4027s.

**The session carousel.** The account allows only **2 concurrent streams**,
so a leaked session blocks the user's own TV — and the server is slow to
GC one (live-verified 21-dic: an orphan still listed 70+ min after its last
heartbeat). The rules that keep the two slots clean (all of them live-
verified against the §6 semantics — a DELETE only honors the token of the
device that opened the session):

  * every slot carries the device that opened it **and that device's
    delegated token**, and its teardown always DELETEs with that token —
    in play (replaced slot), on stop (``POST /stop``), at shutdown;
  * **rotation never orphans**: before the server replaces the device, the
    old device's sessions are closed with its own token; if any close
    fails the rotation is refused with an honest error instead of leaking
    the slots (a leaked slot makes setUpStream *and initData* answer 403 —
    the 21-dic chronic "playback error");
  * **the heartbeat dies with its slot**: a session whose device is no
    longer the plugin's is never heartbeated (a zombie keepAlive feeds a
    session the plugin can no longer close);
  * a 403/40302 (or an initData 403, which means the same: slots full)
    raises an honest, actionable error — how many sessions the account
    has open, what the sweep just closed, and to wait for the server GC;
  * the startup sweep closes leftovers of the current device *and* of the
    devices the plugin rotated away from (their ids ride in config:
    ``device_history`` — initData still answers 200 for a retired device,
    live-verified, so its orphans are closable).

Manifests are never pre-fetched (they 403 without a fresh cdn-token).

**Login.** Email + password (no 2FA), token lives 24 h with **no refresh**:
credentials live in the plugin config (``email``/``password``) and the plugin
re-logs in on 401 — the va-tve pattern. The client id (``did``) and the
server-assigned ``device_id`` are generated once and kept in config so the
plugin can always recognise and close its own sessions. The OPPlus signature
the login demands lives in ``opplus.py``, isolated on its own.

Geo-blocked to the EU like the service itself: playback resolves fail
outside Spain/EU (documented, same as va-tve).

The module is deliberately self-contained: the same file can be copied as a
drop-in to ``<VASS_DATA_DIR>/plugins/va_movistar.py`` (with its
``va_movistar.manifest.json`` next to it) and hot-loads without restarting.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import unicodedata
import uuid
from datetime import datetime
from urllib.parse import quote as _qq
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, HTTPException, Request, Response

from . import opplus

__version__ = "0.1.4"

log = logging.getLogger("va.movistar")

_api = None  # the core's PluginApi (scoped to this plugin)

# ---- Movistar Plus+ endpoints (verified live, 21-dic-2026) ---------------------

BASE = "https://soter-pf.sve.video.telefonicaservices.com"      # auth, cdn/c-token
BASEPE = "https://soterpe-pf.sve.video.telefonicaservices.com"  # playback sessions
BASEOC = "https://soteroc-pf.cdn.sve.video.telefonicaservices.com"  # catalog
LICENSE_WV = ("https://wv-ottlic-f3.imagenio.telefonica.net"
              "/TFAESP/wvls/contentlicenseservice/v1/licenses")

DT = "webplayer"                       # the device class we impersonate
PROFILE = "SUSCRI2"                    # the portal's single subscription profile
CAT_Q = "mdrm=true&tlsstream=true&demarcation=0&v=11"
CLIENT_ID = "491aafabb70d4644954d8fb21e0b93b1"   # the web client's public id
HEARTBEAT_S = 907                      # the portal's own keepAlive cadence

UA = ("Mozilla/5.0 (X11; Linux x86_64; rv:131.0) Gecko/20100101 Firefox/131.0")
BASE_HEADERS = {"User-Agent": UA, "Origin": "https://ver.movistarplus.es",
                "Referer": "https://ver.movistarplus.es/"}

# The portal's curated shelves (``MA-GBLCICLO{n}``), split by what they hold:
# movies-heavy and series-heavy lists of the current home (walked live 21-dic).
# The portal's own collections, walked whole (owner, 28-dic: «96 series me
# parecen muy pocas» — the old four shelves were just the home's front). The
# cycles below are every MA-GBLCICLO of 1..600 whose sampled tiles carry this
# kind (probed live 28-dic); their union IS the catalogue: 340 series, 1434
# movies. The head of each tuple is the portal's home opener — the shelf
# that lends its name to «Tendencias» — so it stays first.
MOVIE_SHELVES = (24, 21, 23, 33, 34, 37, 41, 42, 43, 44, 50, 52, 53, 54, 57,
                 59, 60, 62, 63, 65, 66, 67, 69, 70, 71, 72, 100, 101, 104,
                 105, 108, 112, 113, 114, 115, 119, 120, 121, 122, 123, 124,
                 125, 126, 139, 143, 149, 151, 152, 153, 154, 157, 161, 162,
                 164, 169, 172, 181, 193, 195, 201, 203, 205, 207, 211, 212,
                 216, 219, 221, 222, 226, 228, 231, 232, 233, 237, 243, 244,
                 250, 252, 254, 263, 265, 266, 270, 286, 287, 291, 292, 296,
                 298, 300, 301, 302, 303, 304, 305, 310, 312, 315, 323, 324,
                 327, 328, 329, 331, 332, 333, 335, 336, 339, 340, 341, 343,
                 344, 345, 346, 347, 356, 361, 362, 365, 368, 370, 371, 373,
                 386, 388, 393, 395, 397, 403, 405, 406, 411, 414, 415, 417,
                 418, 420, 421, 422, 423, 424, 425, 426, 427, 429, 430, 431,
                 432, 433, 437, 446, 448, 449, 454, 459, 461, 462, 464, 466,
                 467, 469, 470, 472, 477, 478, 479, 480, 481, 485, 486, 487,
                 488, 489, 490, 491, 493, 494, 496, 497, 504, 506, 507, 511,
                 513, 514, 516, 523, 524, 528, 529, 532, 537, 538, 539, 541,
                 549, 552, 555, 558, 563)
SERIES_SHELVES = (45, 27, 28, 29, 31, 32, 38, 55, 102, 103, 106, 117, 150,
                  170, 180, 184, 186, 187, 191, 197, 199, 200, 208, 209, 213,
                  214, 217, 218, 229, 239, 241, 242, 245, 246, 247, 249, 253,
                  258, 288, 289, 293, 294, 299, 311, 313, 342, 350, 355, 359,
                  360, 363, 364, 374, 387, 389, 390, 392, 394, 412, 450, 456,
                  492, 509, 526, 543, 544, 545, 546, 551)
_SHELF_PAGE = 100
_CAT_SEM = asyncio.Semaphore(8)   # the catalogue walk: never 200 at once

TTL_CHANNELS = 600.0       # channel grid: 10 min
TTL_EPG = 600.0            # the guide window: 10 min (payload is ~4 MB/h)
TTL_SEARCH = 300.0         # search results: 5 min
TTL_DETAIL = 3600.0        # a VOD ficha: 1 h
TTL_EPS = 6 * 3600.0       # a season's episode list: it doesn't change
TTL_CATALOG = 6 * 3600.0   # the VOD showcase: the cache pins the offset
                           # windows; the portal's walks age slowly (and the
                           # full-catalogue walk is worth doing rarely)
TTL_CDN = 11 * 3600.0      # cdn-token lives ~12 h: refresh with margin
TTL_INITDATA = 20 * 3600.  # delegated token + sspToken: re-mint well before 24 h
# (the c-token is never cached: single-use for licenses — minted per request)

_MADRID = ZoneInfo("Europe/Madrid")


def _norm(s: str) -> str:
    """Lowercase, stripped and accent-free: search must answer «La 1» for
    «la 1» the same way a viewer types it."""
    s = unicodedata.normalize("NFD", (s or "").lower().strip())
    return "".join(c for c in s if not unicodedata.combining(c))


def _clean(s) -> str | None:
    if not s or not isinstance(s, str):
        return None
    return unicodedata.normalize("NFC", s).strip() or None


def _cfg() -> dict:
    return (_api.config() if _api else {}) or {}


# ---- HTTP -----------------------------------------------------------------------

_client: httpx.AsyncClient | None = None
_client_loop = None


def _http() -> httpx.AsyncClient:
    """Shared client, bound to the loop that created it: if the loop changes
    (tests, rescan in another context) it is rebuilt before blowing up."""
    global _client, _client_loop
    loop = asyncio.get_running_loop()
    if _client is None or _client.is_closed or _client_loop is not loop:
        _client = httpx.AsyncClient(headers=BASE_HEADERS,
                                    timeout=httpx.Timeout(20.0),
                                    follow_redirects=False)
        _client_loop = loop
    return _client


async def _close_http() -> None:
    global _client, _client_loop
    if _client is not None and not _client.is_closed:
        await _client.aclose()
    _client, _client_loop = None, None


# ---- TTL cache --------------------------------------------------------------------

_cache: dict[str, tuple[float, object]] = {}


async def _cached(key: str, ttl: float, fn):
    now = time.monotonic()
    hit = _cache.get(key)
    if hit and hit[0] > now:
        return hit[1]
    value = await fn()
    _cache[key] = (now + ttl, value)
    return value


def _cached_count(key: str) -> int | None:
    """Titles in a live cached list, None when it isn't cached: the count the
    hub apartados announce — what VA holds in hand, asked without triggering
    a fetch (a section that was never built announces no number, not zero)."""
    hit = _cache.get(key)
    if not hit or hit[0] <= time.monotonic():
        return None
    return len(hit[1]) if isinstance(hit[1], (list, tuple)) else None


# ---- auth: login + delegated playback tokens ----------------------------------------

class _Auth:
    """The Movistar Plus+ session.

    ``login()`` walks the portal's chain: signed token POST (the only signed
    call) → accountInfo → device activation → initData. The login token lives
    24 h with no refresh, so credentials stay in config and a 401 anywhere
    re-runs the chain (``call`` does it transparently, once). Nothing is
    written to disk: tokens live in memory only; the client id and the
    server-assigned device id do persist (config) so our own sessions stay
    recognisable and closable.
    """

    def __init__(self) -> None:
        self.token: str | None = None
        self.token_exp = 0.0
        self.dtok: str | None = None       # delegated playback token
        self.ssp: str | None = None        # sspToken: nv-authorizations for live
        self.account = ""
        self.who = ""
        self.error = ""
        self._lock = asyncio.Lock()

    # -- config-backed identity -------------------------------------------------

    def creds(self) -> tuple[str, str]:
        cfg = _cfg()
        user = (cfg.get("email") or os.getenv("VASS_MOVISTAR_USER")
                or os.getenv("VASS_MOVISTAR_EMAIL") or "").strip()
        pw = (cfg.get("password") or os.getenv("VASS_MOVISTAR_PASSWORD") or "")
        return user, pw

    def has_creds(self) -> bool:
        u, p = self.creds()
        return bool(u and p)

    def logged(self) -> bool:
        return bool(self.token) and time.time() < self.token_exp - 120

    def _did(self) -> str:
        """Our client uuid: minted once, kept in config (the login's Basic id)."""
        did = (_cfg().get("did") or "").strip()
        if not did:
            did = str(uuid.uuid4())
            if _api:
                try:
                    _api.set_config({"did": did})
                except Exception:  # noqa: BLE001 — a config write must never block login
                    log.warning("va-movistar: could not persist did")
        return did

    def _device_id(self) -> str:
        return (_cfg().get("device_id") or "").strip()

    def _set_device_id(self, dev: str) -> None:
        if _api:
            try:
                _api.set_config({"device_id": dev})
            except Exception:  # noqa: BLE001
                log.warning("va-movistar: could not persist device_id")

    def _device_history(self) -> list[str]:
        """Devices the plugin owned and a rotation retired. Their sessions
        may still need closing, and that needs a token minted for each
        (initData still answers for retired devices — live-verified 21-dic)."""
        return [d for d in (_cfg().get("device_history") or [])
                if isinstance(d, str) and d]

    def _set_device_history(self, devs: list[str]) -> None:
        if _api:
            try:
                _api.set_config({"device_history": devs})
            except Exception:  # noqa: BLE001
                log.warning("va-movistar: could not persist device_history")

    def _remember_device(self, dev: str) -> None:
        if not dev:
            return
        hist = [d for d in self._device_history() if d != dev]
        hist.append(dev)
        self._set_device_history(hist[-6:])

    async def init_data_error(self, where: str, st: int, raw: bytes = b"") -> str:
        """An honest initData failure. A 403 means the account's two stream
        slots are full (live-verified 21-dic: initData 403s while the slots
        are stuffed with leaked sessions) — so name the count and the way
        out instead of a bare status the player can only call "playback error"."""
        msg = f"{where}: {st}"
        detail = (raw or b"")[:100].decode(errors="replace").strip()
        if detail:
            msg += f" {detail}"
        if st == 403:
            n = await sessions.count_sessions()
            msg += (" — the account's stream slots are full"
                    + (f" ({n} open, limit 2)" if n is not None else " (limit 2)")
                    + ": stop playback on the account's other devices or wait a"
                    " few minutes for the server to garbage-collect stale"
                    " sessions, then play again.")
        return msg

    # -- raw signed call ----------------------------------------------------------

    async def _raw(self, method: str, url: str, token: str | None = None, *,
                   scheme: str = "Bearer", data=None, ctype: str | None = None,
                   extra_sig: list[str] | None = None):
        """One signed call; returns (status, bytes). No retry logic here."""
        headers = {}
        if token:
            headers["Authorization"] = opplus.opplus_header(
                method, url, token, scheme,
                extra_sig if extra_sig is not None else opplus.qp(url))
        body = None
        if data is not None:
            body = data.encode() if isinstance(data, str) else json.dumps(data).encode()
            headers["Content-Type"] = ctype or "application/json"
        r = await _http().request(method, url, headers=headers, content=body)
        return r.status_code, r.content

    async def call(self, method: str, url: str, *, delegated: bool = False,
                   data=None, ctype: str | None = None,
                   extra_sig: list[str] | None = None):
        """A call with the session token (or the delegated playback token),
        re-logging in once on 401 (the 24 h token has no refresh)."""
        tok = self.dtok if delegated else self.token
        st, raw = await self._raw(method, url, tok, data=data, ctype=ctype,
                                  extra_sig=extra_sig)
        if st == 401 and not delegated and self.has_creds():
            log.info("va-movistar: login token rejected, re-logging in")
            self.token = None
            if await self.login():
                st, raw = await self._raw(method, url, self.token, data=data,
                                          ctype=ctype, extra_sig=extra_sig)
        elif st == 401 and delegated:
            self.dtok = None
            if await self.login():
                st, raw = await self._raw(method, url, self.dtok, data=data,
                                          ctype=ctype, extra_sig=extra_sig)
        return st, raw

    # -- the chain ------------------------------------------------------------------

    async def login(self, force: bool = False) -> bool:
        async with self._lock:
            if self.logged() and self.dtok and not force:
                return True
            user, pw = self.creds()
            if not (user and pw):
                self.error = "no credentials (config email/password or VASS_MOVISTAR_USER/PASSWORD)"
                return False
            try:
                did = self._did()
                import base64 as _b64
                basic = _b64.b64encode(f"{did}:{DT}".encode()).decode()
                url = f"{BASE}/service/oidc/connect/token?deviceClass={DT}"
                body_map = {"grant_type": "password", "username": user,
                            "password": pw, "scope": "api",
                            "client_id": CLIENT_ID, "client_secret": "secret"}
                body = urlencode(body_map)   # the exact encoding the portal sends
                extras = [f"deviceClass={DT}"] + body.split("&")
                st, raw = await self._raw("POST", url, basic, scheme="Basic",
                                          data=body,
                                          ctype="application/x-www-form-urlencoded",
                                          extra_sig=extras)
                if st != 200:
                    self.error = f"login {st}: {raw[:120].decode(errors='replace')}"
                    self.token = self.dtok = self.ssp = None
                    return False
                d = json.loads(raw)
                self.token = d["access_token"]
                self.token_exp = time.time() + float(d.get("expires_in") or 86400)
                self.who = user

                st, raw = await self._raw("GET", f"{BASE}/service/login/{DT}/accountInfo?legacy=true",
                                          self.token)
                if st != 200:
                    self.error = f"accountInfo {st}"
                    return False
                self.account = json.loads(raw)["ofertas"][0]["accountNumber"]

                dev = self._device_id()
                if not dev:
                    st, raw = await self._raw(
                        "POST", f"{BASE}/service/login/devices?deviceType={DT}&accountId={self.account}",
                        self.token, data="")
                    if st == 201:
                        dev = json.loads(raw)
                        self._set_device_id(dev)
                if not dev:
                    dev = did

                st, raw = await self._init_data(dev)
                if st != 200:
                    # the saved device may have been deregistered: activate a
                    # fresh one (the old one rides in history: if it still
                    # holds sessions, the sweep must be able to close them)
                    self._remember_device(dev)
                    st2, raw2 = await self._raw(
                        "POST", f"{BASE}/service/login/devices?deviceType={DT}&accountId={self.account}",
                        self.token, data="")
                    if st2 == 201:
                        dev = json.loads(raw2)
                        self._set_device_id(dev)
                        st, raw = await self._init_data(dev)
                if st != 200:
                    self.error = await self.init_data_error("initData", st, raw)
                    return False
                init = json.loads(raw)
                self.dtok = init["accessToken"]
                self.ssp = init.get("sspToken")
                self.error = ""
                log.info("va-movistar: login ok (%s), device %s", user, dev[:8])
                return True
            except Exception as e:  # noqa: BLE001 — login failures surface via /status
                self.error = f"{type(e).__name__}: {e}"
                log.warning("va-movistar: login failed: %s", self.error)
                return False

    async def _init_data(self, dev: str):
        return await self._raw(
            "POST", f"{BASE}/service/login/initData?legacy=true", self.token,
            data={"accountNumber": self.account, "sessionUserProfile": 0,
                  "isKidProfile": False, "deviceId": dev,
                  "streamMiscellanea": "HTTPS", "deviceManufacturerProduct": "Firefox",
                  "streamDRM": "Widevine", "streamFormat": "DASH"})

    async def rotate_device(self) -> bool:
        """Re-register the account device (the portal's own reactivation call:
        the server replaces the slot and returns a fresh device id).

        Why this exists: the Nagra license server grants a plain (unsigned)
        license request exactly ONCE per device — live-verified 21-dic: a
        second license on the same device 400s with errorCode 4027 even for
        different content, a fresh session and a fresh c-token. Every
        playback therefore needs a device that has never licensed anything;
        rotation gives it one.

        **Never orphan**: the old device's open sessions are closed with its
        own token BEFORE the server replaces it. Afterwards the plugin holds
        no token for the retired device, a DELETE with a foreign token is
        refused (§6), and every leak eats one of the account's two stream
        slots until the server GCs it — with the slots stuffed, setUpStream
        and initData both answer 403 (the 21-dic chronic playback error).
        If a close fails the rotation is refused with an honest error."""
        async with self._lock:
            old = self._device_id()
            if not (self.token and old):
                return False
            closed_ok, n = await sessions.pre_rotate_close(old)
            if not closed_ok:
                self.error = ("device rotation aborted: the old device's open "
                              "sessions could not all be closed with its own token"
                              + (f" ({n} found)" if n >= 0 else "")
                              + " — rotating now would orphan them and jam the "
                              "account's stream slots. Play again in a minute; "
                              "if it persists, check GET /api/x-movistar/sessions.")
                log.warning("va-movistar: %s", self.error)
                return False
            st, raw = await self._raw(
                "POST",
                f"{BASE}/service/login/devices?deviceId={old}&deviceType={DT}"
                f"&accountId={self.account}", self.token)
            if st != 201:
                log.warning("va-movistar: device rotation refused (%s)", st)
                self.error = f"device rotation refused: {st}"
                return False
            new = json.loads(raw)
            self._set_device_id(new)
            self._remember_device(old)
            st, raw = await self._init_data(new)
            if st != 200:
                self.error = await self.init_data_error("initData after rotation",
                                                        st, raw)
                log.warning("va-movistar: %s", self.error)
                return False
            init = json.loads(raw)
            self.dtok = init["accessToken"]
            self.ssp = init.get("sspToken")
            for k in [k for k in _cache if k == "cdn_token" or k.startswith("ctok:")]:
                _cache.pop(k, None)      # every playback token is device-scoped
            log.info("va-movistar: device rotated %s → %s (%d old session(s) closed)",
                     old[:8], new[:8], n)
            return True

    async def ensure(self) -> None:
        """Login if there are credentials and no live session (raises on failure:
        playback callers need the session, /status reports the reason)."""
        if not self.logged() or not self.dtok:
            if not await self.login():
                raise RuntimeError(f"Movistar Plus+ login failed: {self.error}")

    # -- tokens for playback -----------------------------------------------------------

    async def cdn_token(self) -> str:
        """The CDN JWT (manifests/segments), ~12 h: cached with margin."""
        async def fetch():
            await self.ensure()
            st, raw = await self.call("POST",
                                      f"{BASE}/service/tcdnidserver/{self.account}"
                                      f"/devices/{DT}/cdn/token/refresh",
                                      delegated=True, data={})
            if st != 200:
                raise RuntimeError(f"cdn token: {st} {raw[:100].decode(errors='replace')}")
            return json.loads(raw)["access_token"]

        return await _cached("cdn_token", TTL_CDN, fetch)

    async def reinit(self) -> None:
        """Fresh initData: the licensor only honors a delegated token
        minted seconds ago (RESEARCH §9 — a c-token minted from a ~35 min
        dtok passes soter but the licensor answers 4027). The license path
        re-mints through here before every c-token/ssp; soter itself never
        complains, so everything else keeps the 20 h cache."""
        await self.ensure()
        dev = self._device_id() or self._did()
        st, raw = await self._init_data(dev)
        if st != 200:
            raise RuntimeError(await self.init_data_error("initData", st, raw))
        init = json.loads(raw)
        self.dtok = init["accessToken"]
        self.ssp = init.get("sspToken")

    async def c_token(self, content_id, cas_id) -> str:
        """The per-content VOD license token. **Never cached**: a c-token
        is single-use for licenses (second POST → 4006, RESEARCH §9) and
        rots with the delegated token that minted it. Mint one per license
        request (right after ``reinit``) and spend it immediately."""
        await self.ensure()
        st, raw = await self.call("POST", f"{BASE}/service/condacc/c-token",
                                  delegated=True,
                                  data={"casId": str(cas_id), "contentId": str(content_id),
                                        "streamType": "AST", "storable": False})
        if st != 200:
            raise RuntimeError(f"c-token: {st} {raw[:100].decode(errors='replace')}")
        return json.loads(raw)["access_token"]


auth = _Auth()


# ---- playback sessions: setUpStream / heartbeat / tearDown ------------------------------

class _Stream:
    """One open playback session (the account allows two at a time). It
    carries the device that opened it **and that device's delegated token**:
    the server only honors a DELETE with the owning device's token (§6), so
    a teardown after a rotation must never use the live one."""

    def __init__(self, kind: str, key: str, body: dict, idx: str,
                 max_life: float, device: str, dtok: str | None) -> None:
        self.kind = kind          # "live" | "vod"
        self.key = key            # the ref that opened it
        self.body = body          # the setUp body (keepAlive re-sends it)
        self.idx = idx            # our per-device session index (from setUp's scope)
        self.device = device      # rotation invalidates the session
        self.dtok = dtok          # the delegated token minted for that device
        self.opened = time.monotonic()
        self.max_life = max_life  # heartbeat stops (and tears down) after this
        self.dead = False
        self.closed = False       # a teardown was attempted
        self.closed_ok = False    # …and the server confirmed it
        self.hb: asyncio.Task | None = None


class _Sessions:
    """Registry of the plugin's open streams: one live + one VOD max (the
    account's 2-stream cap), heartbeated while they live, torn down when
    replaced, after their bounded lifetime, on stop, or at shutdown — every
    teardown with the token of the device that opened the session."""

    def __init__(self) -> None:
        self.slots: dict[str, _Stream] = {}   # kind -> _Stream
        self.by_playback: dict[str, "_Stream"] = {}   # V5/P: playback_id -> stream
        self._lock = asyncio.Lock()

    def _url(self) -> str:
        return f"{BASEPE}/service/session/webplayer/{auth.account}/session"

    def _sessions_url(self) -> str:
        return f"{BASEPE}/service/session/webplayer/{auth.account}/sessions"

    async def _tok_for(self, dev: str) -> str | None:
        """A delegated token for one device of the account: the live one
        while it is still the current device, else freshly minted — initData
        still answers 200 for a device a rotation retired (live-verified
        21-dic), which is what makes its orphans closable."""
        if not dev:
            return None
        if dev == auth._device_id() and auth.dtok:
            return auth.dtok
        try:
            st, raw = await auth._init_data(dev)
            return json.loads(raw)["accessToken"] if st == 200 else None
        except Exception:  # noqa: BLE001
            return None

    async def open(self, kind: str, key: str, body: dict, max_life: float) -> _Stream:
        async with self._lock:
            cur = self.slots.get(kind)
            if (cur and cur.key == key and not cur.dead
                    and cur.device == auth._device_id()):
                return cur                      # same content, same device: still live
            if cur:
                await self._teardown(cur)
            await auth.ensure()
            st, raw = await auth.call("POST", self._url(), delegated=True, data=body)
            if st == 403:
                freed = await self.sweep_own()
                if freed:
                    st, raw = await auth.call("POST", self._url(), delegated=True, data=body)
            if st == 403:
                code = ""
                try:
                    code = str(json.loads(raw).get("errorCode") or "")
                except Exception:  # noqa: BLE001
                    pass
                n = await self.count_sessions()
                raise RuntimeError(
                    "Movistar Plus+ refuses a new stream "
                    f"(403{'' if not code else '/' + code}): the account allows "
                    f"only 2 concurrent streams and has "
                    f"{n if n is not None else '?'} open right now"
                    + (f" — this plugin just closed {freed} of its own stale "
                       f"session(s)" if freed else "")
                    + ". Stop playback on the account's other devices (its TV, "
                    "the web portal) or wait a few minutes for the server to "
                    "garbage-collect stale sessions, then play again. This "
                    "plugin's own sessions: GET /api/x-movistar/sessions, then "
                    "DELETE /api/x-movistar/sessions/<idx>.")
            if st != 201:
                raise RuntimeError(f"setUpStream: {st} {raw[:100].decode(errors='replace')}")
            idx = "0"
            try:
                idx = str(json.loads(raw).get("scope") or "0")
            except Exception:  # noqa: BLE001 — scope is the index; default 0
                pass
            s = _Stream(kind, key, body, idx, max_life,
                        auth._device_id(), auth.dtok)
            s.hb = asyncio.create_task(self._heartbeat(s))
            self.slots[kind] = s
            log.info("va-movistar: %s session open for %s (idx %s, device %s)",
                     kind, key, idx, s.device[:8])
            return s

    async def _heartbeat(self, s: _Stream) -> None:
        try:
            while not s.dead:
                await asyncio.sleep(HEARTBEAT_S)
                if s.dead or time.monotonic() - s.opened > s.max_life:
                    break
                if s.device != auth._device_id():
                    # the plugin rotated to another device: this session is
                    # not ours to keep alive. Feeding it (the 21-dic zombie)
                    # would hold open a session we can no longer close.
                    log.info("va-movistar: keepAlive %s stopped: its device "
                             "is no longer ours", s.key)
                    break
                st, _ = await auth.call("PUT", self._url(), delegated=True, data=s.body)
                if st not in (200, 204):
                    log.warning("va-movistar: keepAlive %s → %s, dropping session",
                                s.key, st)
                    break
        except asyncio.CancelledError:
            return
        finally:
            s.dead = True
            if not s.closed:
                await self._teardown(s)

    async def _teardown(self, s: _Stream) -> bool:
        """Close one session with the token of the device that opened it
        (§6: a foreign token gets 400 "value is not valid"). Idempotent:
        the heartbeat's finally and a replacement may both reach for it."""
        if s.hb and not s.hb.done() and s.hb is not asyncio.current_task():
            try:
                s.hb.cancel()
            except RuntimeError:  # task bound to another loop (TestClient seam)
                pass
        s.dead = True
        if self.slots.get(s.kind) is s:
            self.slots.pop(s.kind, None)
        if s.closed:
            return s.closed_ok
        s.closed = True
        url = f"{self._url()}/{s.idx}"
        toks = [s.dtok]
        fresh = await self._tok_for(s.device)
        if fresh and fresh != s.dtok:
            toks.append(fresh)
        for tok in toks:
            if not tok:
                continue
            try:
                st, raw = await auth._raw("DELETE", url, tok)
            except Exception as e:  # noqa: BLE001
                log.warning("va-movistar: tearDown of %s failed: %s", s.key, e)
                continue
            if st in (200, 204, 404):   # 404: already gone (heartbeat race or server GC)
                s.closed_ok = True
                log.info("va-movistar: session torn down (%s, idx %s)", s.key, s.idx)
                return True
            log.warning("va-movistar: tearDown %s → %s %s", s.key, st,
                        raw[:80].decode(errors="replace"))
        log.warning("va-movistar: session %s (device %s) NOT closed — the "
                    "server will GC it", s.key, s.device[:8])
        return False

    # --- V5/P: individually releasable playbacks ---------------------------

    async def open_playback(self, kind: str, ref: str, resolve_fn,
                            playback_id: str) -> dict:
        """Open through the provider's resolve bound to a VA playback_id,
        with the P contract's guard (P3.1): a live stream of this kind that
        another playback owns — a web order or a legacy browser playback —
        answers busy instead of being replaced. The same playback_id on the
        same content reuses the live stream (open() itself), so a repeated
        open is one reservation, never two."""
        cur = self.slots.get(kind)
        if cur and not cur.dead and getattr(cur, "owner_pid", "") != playback_id:
            raise RuntimeError(
                "busy: another playback holds this slot; stop it first "
                "(the plugin never replaces a live emission through the "
                "release door)")
        desc = await resolve_fn()
        s = self.slots.get(kind)
        if s is not None and not s.dead:
            s.owner_pid = playback_id
            if len(self.by_playback) > 64:      # bounded retention (P3.5):
                for k in [k for k, v in self.by_playback.items()  # drop the
                          if v.closed_ok or v.dead]:              # finished
                    self.by_playback.pop(k, None)
            self.by_playback[playback_id] = s
        return desc

    async def release_playback(self, playback_id: str) -> str:
        """Tear down exactly the stream opened under this playback_id. The
        verdict is the provider's, never a guess: `released` only with the
        server's confirmation, `pending` when the DELETE couldn't prove it,
        `already_released` when it closed or was replaced before (the entry
        stays so a repeat answers with the prior verdict, never touching a
        newer stream), `unknown` for an id this plugin never opened (P2: an
        unknown reference is not a confirmed close)."""
        s = self.by_playback.get(playback_id)
        if s is None:
            return "unknown"
        if s.closed_ok:
            return "already_released"
        return "released" if await self._teardown(s) else "pending"

    async def pre_rotate_close(self, dev: str) -> tuple[bool, int]:
        """Close every session of `dev` — the device about to be rotated out —
        with its OWN token, and tear down the registry slots riding it (their
        heartbeats die first). The DELETE index is the device's own numeric id
        (live-verified 21-dic: a second setUp on the same device reuses scope
        0, and DELETE /session/{n} closes the n-th session of the CALLING
        device, never a foreign one). Returns (all_closed, sessions_found);
        a False means the rotation must not proceed (orphaning leaks a slot
        until the server GCs it — 70+ min live-verified)."""
        for s in [x for x in list(self.slots.values()) if x.device == dev]:
            await self._teardown(s)         # cancels the heartbeat; best effort
        tok = await self._tok_for(dev)
        if not tok:
            return False, -1
        try:
            st, raw = await auth._raw("GET", self._sessions_url(), tok)
            if st != 200:
                return False, -1
            n = sum(1 for s in json.loads(raw)
                    if (s.get("device") or {}).get("id") == dev)
            ok = True
            for j in range(n):
                st2, _ = await auth._raw("DELETE", f"{self._url()}/{j}", tok)
                if st2 not in (200, 204, 404):
                    ok = False
            return ok, n
        except Exception:  # noqa: BLE001
            return False, -1

    async def count_sessions(self) -> int | None:
        """How many streams the account has open right now (best effort:
        None when the list can't be read)."""
        if not (auth.dtok and auth.account):
            return None
        try:
            st, raw = await auth._raw("GET", self._sessions_url(), auth.dtok)
            return len(json.loads(raw)) if st == 200 else None
        except Exception:  # noqa: BLE001
            return None

    async def sweep_own(self) -> int:
        """Close every session our devices own that the registry lost (crashes,
        restarts, a death mid-rotation). The current device is closed with the
        live token; devices a rotation retired are retried with a token minted
        for each (initData still answers for them — live-verified 21-dic).
        Anything under another device (the user's TV, the web portal) is
        never touched."""
        closed = 0
        try:
            await auth.ensure()
            cur = auth._device_id()
            st, raw = await auth._raw("GET", self._sessions_url(), auth.dtok)
            if st != 200:
                return 0
            sess = json.loads(raw)
            # the DELETE index is the device's OWN numeric id (§8), not the
            # position in this list: sweep our k sessions as /session/0..k-1,
            # skipping the indices the registry still holds alive
            k = sum(1 for s in sess if (s.get("device") or {}).get("id") == cur)
            ours = {s.idx for s in self.slots.values()}
            for j in range(k):
                if str(j) in ours:
                    continue
                st2, _ = await auth._raw("DELETE", f"{self._url()}/{j}", auth.dtok)
                if st2 in (200, 204):
                    closed += 1
            # retired devices from history: close what they still hold
            live_devs = {(s.get("device") or {}).get("id") for s in sess}
            for dev in auth._device_history():
                if dev and dev != cur and dev in live_devs:
                    closed += await self._close_device(dev)
            if closed:
                log.info("va-movistar: swept %d stale session(s) of our device(s)",
                         closed)
                # forget history devices confirmed empty (a retired device
                # can never open more, so once gone they are gone for good)
                st, raw = await auth._raw("GET", self._sessions_url(), auth.dtok)
                if st == 200:
                    still = {(s.get("device") or {}).get("id")
                             for s in json.loads(raw)}
                    keep = [d for d in auth._device_history() if d in still]
                    if len(keep) != len(auth._device_history()):
                        auth._set_device_history(keep)
            return closed
        except Exception as e:  # noqa: BLE001
            log.warning("va-movistar: startup sweep failed: %s", e)
            return closed

    async def _close_device(self, dev: str) -> int:
        """Close every session owned by one device of this account. The DELETE
        index is scoped to the caller's delegated token, so we mint that
        device's own token via initData (works for any device of the account).
        Used by the sweep for devices a rotation retired."""
        closed = 0
        try:
            st, raw = await auth._init_data(dev)
            if st != 200:
                log.warning("va-movistar: no token for retired device %s (%s) "
                            "— the server will GC its sessions", dev[:8], st)
                return 0
            odtok = json.loads(raw)["accessToken"]
            st, raw = await auth._raw("GET", self._sessions_url(), odtok)
            if st != 200:
                return 0
            k = sum(1 for sess in json.loads(raw)
                    if (sess.get("device") or {}).get("id") == dev)
            for j in range(k):     # the device's own numeric ids: 0..k-1
                st2, _ = await auth._raw("DELETE", f"{self._url()}/{j}", odtok)
                if st2 in (200, 204):
                    closed += 1
            if closed:
                log.info("va-movistar: closed %d session(s) of retired device %s",
                         closed, dev[:8])
            return closed
        except Exception as e:  # noqa: BLE001
            log.warning("va-movistar: device sweep failed: %s", e)
            return closed

    async def list_sessions(self) -> list[dict]:
        await auth.ensure()
        st, raw = await auth.call("GET", self._sessions_url(), delegated=True)
        if st != 200:
            raise RuntimeError(f"sessions: {st}")
        return json.loads(raw)

    async def close_index(self, idx: str) -> bool:
        """Close the session at a position of GET /sessions. The DELETE is
        per-device (§8: the caller's OWN numeric id), so the position is
        first mapped to (device, per-device index); only sessions of this
        plugin's devices (current or in history) can be closed."""
        await auth.ensure()
        st, raw = await auth._raw("GET", self._sessions_url(), auth.dtok)
        if st != 200:
            return False
        sess = json.loads(raw)
        try:
            pos = int(idx)
        except (TypeError, ValueError):
            return False
        if not (0 <= pos < len(sess)):
            return False
        dev = (sess[pos].get("device") or {}).get("id")
        per = sum(1 for s in sess[:pos]
                  if (s.get("device") or {}).get("id") == dev)
        if dev == auth._device_id():
            for s in list(self.slots.values()):
                if s.device == dev and s.idx == str(per):
                    return await self._teardown(s)     # keeps the heartbeat honest
            st2, _ = await auth._raw("DELETE", f"{self._url()}/{per}", auth.dtok)
            return st2 in (200, 204)
        if dev in auth._device_history():
            tok = await self._tok_for(dev)
            if not tok:
                return False
            st2, _ = await auth._raw("DELETE", f"{self._url()}/{per}", tok)
            return st2 in (200, 204)
        return False        # another device owns it: the server would refuse

    async def close_all(self) -> int:
        """Tear down every slot the registry holds, each with its own device's
        token. Returns how many the server confirmed closed."""
        n = 0
        for s in list(self.slots.values()):
            if await self._teardown(s):
                n += 1
        return n


sessions = _Sessions()

async def _fresh_license(ref: str) -> None:
    """Call at the top of every resolve(): rotate the device so the player's
    license request is a first-time one.

    The Nagra server grants a plain (unsigned) license request exactly ONCE
    per device — any second license on the same device, even for different
    content, 400s with errorCode 4027 (live-verified 21-dic: VOD movie 200
    then live 4027 on the same device; two live KIDs, second 4027). The
    portal's own second license carries a policy block signed by the Nagra
    SDK (captured 21-dic) that a naive player cannot reproduce, so the only
    way to keep every playback licensable is a device that has never
    licensed anything: rotation replaces the account's device slot with a
    fresh id (the portal itself rotates this way between sessions), closing
    the old device's sessions on the way (rotate_device: never orphan).

    A failed rotation is a failed play: the honest, actionable error surfaces
    here — at play time — instead of limping into a 4027 at license time."""
    await auth.ensure()
    if not await auth.rotate_device():
        raise RuntimeError("Movistar Plus+ cannot start this playback: "
                           + (auth.error or "device rotation refused"))
    log.debug("va-movistar: %s resolved on freshly rotated device", ref)


# ---- license handoff --------------------------------------------------------------------
#
# Why the resolve points license_url at ourselves instead of at Telefónica's
# licensor (RESEARCH §9 + the rotation above, all live-verified 21-dic): the
# licensor demands a delegated token minted seconds before the license (a
# stale one → 4027) and burns each c-token on first use (second POST with
# the same one → 4006). The core's license relay forwards the headers
# frozen at resolve time, so whatever token the resolve minted is too old
# or already spent by the time Shaka renews (live, long VOD sessions). The
# fix lives entirely inside the plugin: every license request re-mints
# initData → c-token (VOD) / sspToken (live) on the CURRENT device and
# forwards the binary body to the real licensor, passing its answer
# through untouched. The handle in the query tells the endpoint which
# content the license is for; the licensor still demands an open session
# for that content on the account, so a handle grants nothing by itself.

class _LicHandoff:
    """Handles issued at resolve time: opaque ids the license endpoint
    reads back to know what to mint a token for. The core's relay carries
    the URL (handle included) verbatim; nothing secret rides in it."""

    TTL = 24 * 3600.0        # outlives any session the resolve opened
    MAX = 64

    def __init__(self) -> None:
        self._h: dict[str, tuple[float, dict]] = {}

    def issue(self, ctx: dict) -> str:
        now = time.monotonic()
        self._h = {k: v for k, v in self._h.items() if v[0] > now}
        while len(self._h) >= self.MAX:
            self._h.pop(next(iter(self._h)))
        h = uuid.uuid4().hex
        self._h[h] = (now + self.TTL, ctx)
        return h

    def get(self, h: str) -> dict | None:
        hit = self._h.get(h or "")
        if not hit or hit[0] < time.monotonic():
            return None
        return hit[1]


licenses = _LicHandoff()
_lic_lock = asyncio.Lock()


def _license_url(ctx: dict) -> str:
    """Absolute license URL for one resolve. The core POSTs to it
    server-side, and the plugin rides inside the core process: loopback to
    the very port the core bound (PORT env, 8098 default) is always
    reachable, whatever origin the browsers see."""
    base = f"http://127.0.0.1:{os.environ.get('PORT', '8098')}"
    return f"{base}{router.prefix}/license?h={licenses.issue(ctx)}"


async def _licensor_post(body: bytes, headers: dict) -> tuple[int, bytes, str]:
    """One POST to the real Widevine licensor. A seam so the offline tests
    can watch exactly what the endpoint forwards."""
    r = await _http().post(LICENSE_WV, content=body, headers=headers)
    return (r.status_code, r.content,
            r.headers.get("content-type") or "application/octet-stream")


async def license_token_for(ctx: dict) -> str:
    """The nv-authorizations for one license request, always fresh:
    initData (the licensor wants a delegated token seconds old) → c-token
    for the content (single-use) or the live sspToken. The lock keeps
    concurrent renewals from stampeding initData."""
    async with _lic_lock:
        await auth.reinit()
        if ctx.get("kind") == "live":
            if not auth.ssp:
                raise RuntimeError("initData answered no sspToken")
            return auth.ssp
        return await auth.c_token(ctx["content"], ctx["cas"])


# ---- catalog: channels + EPG -------------------------------------------------------------

def _movi_str(ms) -> str | None:
    """epoch ms (the EPG ships strings) in the wire format the VA TV view
    reads for now/next (va-tve's shape: «21-12-2026 21:57:00», Madrid time)."""
    try:
        return datetime.fromtimestamp(float(ms) / 1000.0, _MADRID).strftime("%d-%m-%Y %H:%M:%S")
    except (TypeError, ValueError):
        return None


def _pase_listing(p: dict | None) -> dict | None:
    """One EPG pase as the block the core's TV view expects (va-tve's wire
    keys: titulo/inicio/fin/sinopsis)."""
    if not p:
        return None
    out = {"titulo": _clean(p.get("Titulo")) or "",
           "inicio": _movi_str(p.get("FechaHoraInicio")),
           "fin": _movi_str(p.get("FechaHoraFin"))}
    if _clean(p.get("Descripcion")):
        out["sinopsis"] = _clean(p["Descripcion"])
    if _clean(p.get("TituloEpisodio")):
        out["subtitulo"] = _clean(p["TituloEpisodio"])
    if p.get("Imagen"):
        out["imagen"] = p["Imagen"]
    return out


def _now_next(pases: list[dict], now: float | None = None) -> tuple[dict | None, dict | None]:
    """(now, next) of a channel's window: the pase covering `now` and its
    follower. The portal ships the pase times as epoch **milliseconds**."""
    now_ms = (now if now is not None else time.time()) * 1000.0
    ordered = sorted(pases, key=lambda p: float(p.get("FechaHoraInicio") or 0))
    for i, p in enumerate(ordered):
        try:
            start, end = float(p["FechaHoraInicio"]), float(p["FechaHoraFin"])
        except (KeyError, TypeError, ValueError):
            continue
        if start <= now_ms < end:
            return p, (ordered[i + 1] if i + 1 < len(ordered) else None)
    return None, None


def _channel_item(c: dict) -> dict | None:
    uid = c.get("Uid")
    name = _clean(c.get("Nombre"))
    mpd = c.get("PuntoReproduccion")
    if not uid or not name or not mpd:
        return None
    logos = {l.get("id"): l.get("uri") for l in (c.get("Logos") or [])
             if isinstance(l, dict) and not l.get("state")}
    return {"ref": f"live:{uid}",
            "title": name,
            "poster": logos.get("bg_dark") or c.get("Logo"),
            "logo": c.get("Logo"),
            "channel": name,
            "dial": c.get("Dial"),
            "channel_code": c.get("CodCadenaTv"),
            "channel_id": c.get("ServiceUid"),
            "uid": uid,
            "mpd": mpd,
            "hdr": bool(c.get("HDR")),
            "live": True,
            "epg": {"now": None, "next": None}}


async def live_channels() -> list[dict]:
    """The 86 channels with the now/next EPG filled from a 1 h guide window
    (the portal's EPG payload is ~4 MB per hour, so the window stays short).
    Cached 10 min."""
    async def fetch():
        st, raw = await auth._raw("GET", f"{BASEOC}/service/contents/webplayer/"
                                         f"{PROFILE}/contents/channels?{CAT_Q}&startover=U7D")
        if st != 200:
            raise RuntimeError(f"channels: {st}")
        out = []
        by_code: dict[str, dict] = {}
        for c in json.loads(raw):
            item = _channel_item(c)
            if item:
                out.append(item)
                by_code[str(c.get("CodCadenaTv"))] = item
        if not out:
            raise RuntimeError("movistar returned no TV channels")
        try:
            st, raw = await auth._raw("GET", f"{BASEOC}/service/contents/webplayer/"
                                             f"{PROFILE}/contents/epg?preOffset=0&postOffset=3600"
                                             f"&{CAT_Q}&startover=U7D")
            if st == 200:
                for e in json.loads(raw):
                    item = by_code.get(str(e.get("CodCadenaTv")))
                    if not item:
                        continue
                    now_p, next_p = _now_next(e.get("Pases") or [])
                    item["epg"] = {"now": _pase_listing(now_p), "next": _pase_listing(next_p)}
        except Exception as e:  # noqa: BLE001 — a dead guide is not a dead grid
            log.warning("va-movistar: EPG window failed: %s", e)
        for c in out:                       # the TV view likes the now-title inline
            now = (c["epg"].get("now") or {})
            if now.get("titulo") and _norm(now["titulo"]) != _norm(c["channel"]):
                c["title"] = f"{c['channel']} · {now['titulo']}"
        return out

    return await _cached("live_channels", TTL_CHANNELS, fetch)


# ---- catalog: VOD items ---------------------------------------------------------------------

def _year(v) -> str | None:
    y = str(v or "")
    return y if re.fullmatch(r"\d{4}", y) else None


def _age(ficha: dict) -> str | None:
    nm = ficha.get("NivelMoral")
    if isinstance(nm, dict):
        return _clean(nm.get("Id"))
    return None


def _genres(v) -> list | None:
    """Genero arrives as {"ComAntena": "Thriller"} on fichas and as a bare
    string (GeneroComAntena) on tiles."""
    if isinstance(v, dict):
        v = v.get("ComAntena")
    g = _clean(v)
    return [g] if g else None


def _cast(v) -> list | None:
    """Actores rides as a comma string on fichas; the SPA contract wants a list."""
    if isinstance(v, list):
        out = [_clean(x) for x in v if _clean(x)]
        return out or None
    s = _clean(v)
    if not s:
        return None
    return [p.strip() for p in s.split(",") if p.strip()] or None


def _img_by_id(imgs, want: str) -> str | None:
    for i in (imgs or []):
        if isinstance(i, dict) and i.get("id") == want and i.get("uri"):
            return i["uri"]
    return None


def _genre_hit(row_genres: list | None, want: str) -> bool:
    """Token-subset matching, the core's rule at the source: «Acción» answers
    «Acción y aventuras», never «Comedia dramática» (drama ≠ dramática once
    folded). A row without genre data never passes — honest absence."""
    if not row_genres:
        return False
    wt = set(_norm(want).split())
    for g in row_genres:
        gt = set(_norm(g).split())
        if wt <= gt or gt <= wt:
            return True
    return False


def _tile_item(c: dict) -> dict | None:
    """One browse/search tile (``Contenidos[]``) → a VA item (movie or show)."""
    de = c.get("DatosEditoriales") or {}
    ident, title = de.get("Id"), _clean(de.get("Titulo"))
    if not ident or not title:
        return None
    is_show = de.get("TipoContenido") == "Serie"
    item = {"ref": f"{'show' if is_show else 'movie'}:{ident}",
            "title": title,
            "poster": de.get("Imagen") or _img_by_id(de.get("Imagenes"), "vertical"),
            "backdrop": _img_by_id(de.get("Imagenes"), "horizontal"),
            "synopsis": _clean(de.get("Sinopsis")) or _clean(de.get("Descripcion")),
            "genres": _genres(de.get("GeneroComAntena")),
            "age": _age(de)}
    if not is_show and de.get("Duracion"):
        item["duration_ms"] = int(de["Duracion"]) * 60000
    if is_show:
        item["program_type"] = "serie"
    return item


_EP_RE = re.compile(r"\(T(\d+)\)(?:\s*[:—-]\s*Ep\.?\s*(\d+))?\s*(.*)", re.S)


def _episode_item(show_id, season, ep: dict) -> dict | None:
    """One episode of a season ficha. The portal folds the markers into the
    title («Matar a un oso (T1): Ep.1 Neus y el oso») and the Temporada field
    carries «(T1)» — the VA contract wants clean season/episode markers."""
    de = ep.get("DatosEditoriales") or {}
    ident = de.get("Id")
    if not ident:
        return None
    raw_title = _clean(de.get("Titulo")) or "(episodio)"
    sn, en, name = season, None, raw_title
    m = _EP_RE.search(raw_title)
    if m:
        sn = int(m.group(1))
        en = int(m.group(2)) if m.group(2) else None
        # many series don't name their episodes («Show (T1): Ep.1 »): the
        # series title is then the honest display name, not the raw marker
        name = _clean(m.group(3)) or _clean(de.get("TituloSerie")) or raw_title
    else:
        tm = re.search(r"T(\d+)", str(de.get("Temporada") or ""))
        if tm:
            sn = int(tm.group(1))
    title = f"T{sn} · E{en} — {name}" if sn and en else (f"T{sn} — {name}" if sn else name)
    vod = (ep.get("VodItems") or [{}])[0]
    return {"ref": f"ep:{show_id}:{sn or ''}:{ident}",
            "title": title,
            "poster": de.get("Imagen") or _img_by_id(de.get("Imagenes"), "vertical"),
            "synopsis": _clean(de.get("Sinopsis")) or _clean(de.get("Descripcion")),
            "duration_ms": int(de["Duracion"]) * 60000 if de.get("Duracion") else None,
            "season": sn, "episode": en,
            "program": _clean(de.get("TituloSerie")),
            "_cas_id": vod.get("CasId"),
            "_dash": (vod.get("UrlsVideo") or {}).get("dash")}


def _ficha_item(f: dict, ref: str) -> dict:
    """A movie/series ficha → the clean metadata the core enriches against TMDB
    (title + year), with cast as a list and poster/backdrop from Imagenes[]."""
    out = {"ref": ref,
           "title": _clean(f.get("TituloSerie") or f.get("Titulo")) or "(untitled)",
           "year": _year(f.get("Anno")),
           "synopsis": _clean(f.get("Sinopsis")) or _clean(f.get("Descripcion")),
           "genres": _genres(f.get("Genero")),
           "cast": _cast(f.get("Actores")),
           "director": (_cast(f.get("Directores")) or [None])[0],
           "age": _age(f),
           "poster": _img_by_id(f.get("Imagenes"), "vertical") or f.get("Imagen"),
           "backdrop": _img_by_id(f.get("Imagenes"), "horizontal") or f.get("Imagen")}
    if f.get("Duracion"):
        out["duration_ms"] = int(f["Duracion"]) * 60000
    if f.get("Nacionalidad"):
        out["country"] = _clean(f["Nacionalidad"])
    val = (f.get("Valoracion") or {}).get("Valoracion")
    if val:
        out["rating"] = val
    return out


# ---- catalog: fichas ---------------------------------------------------------------------------

async def _ficha(content_id: str, media: str) -> dict:
    """One ficha: FOTOH movies, FOTOV series/seasons. Anonymous (the catalog
    is public; only playback needs the session)."""
    async def fetch():
        st, raw = await auth._raw(
            "GET", f"{BASEOC}/service/contents/webplayer/contents/{content_id}/details"
                   f"?profile={PROFILE}&mediaType={media}&v=11&mode=VODRU7D&{CAT_Q}")
        if st != 200:
            raise LookupError(f"ficha {content_id}: {st}")
        return json.loads(raw)

    return await _cached(f"ficha:{content_id}", TTL_DETAIL, fetch)


async def _season_episodes(show_id: str, season_id: str) -> list[dict]:
    async def fetch():
        f = await _ficha(season_id, "FOTOV")
        return [e for e in (_episode_item(show_id, None, ep)
                            for ep in (f.get("Episodios") or [])) if e]

    return await _cached(f"eps:{season_id}", TTL_EPS, fetch)


# ---- the VOD showcase (browse without a query) ---------------------------------

async def _shelf(n: int) -> list[dict]:
    """One curated shelf, whole (paginated by start/end, the portal's own
    walk). The catalogue walk opens ~200 of these at once: the semaphore is
    what keeps that polite with the portal."""
    out, start = [], 1
    while True:
        async with _CAT_SEM:
            st, raw = await auth._raw(
                "GET", f"{BASEOC}/service/contents/webplayer/contents/browse"
                       f"?profile={PROFILE}&sort=MA&start={start}&end={start + _SHELF_PAGE - 1}"
                       f"&filter=MA-GBLCICLO{n}&{CAT_Q}")
        if st != 200:
            raise RuntimeError(f"shelf {n}: {st}")
        d = json.loads(raw)
        got = d.get("Contenidos") or []
        out += got
        total = int(d.get("totalCount") or 0)
        start += len(got)
        if not got or start > total:
            return out


async def vod_catalog(kind: str) -> list[dict]:
    """The real on-demand catalog: the portal's curated shelves for this kind,
    in shelf order, deduped by id. This is what browse() without a query
    slices — the same lists the portal renders, not a search slice."""
    shelves = MOVIE_SHELVES if kind == "movie" else SERIES_SHELVES
    groups = await asyncio.gather(*(_shelf(n) for n in shelves), return_exceptions=True)
    want = "Individual" if kind == "movie" else "Serie"
    out, seen = [], set()
    for g in groups:
        if isinstance(g, BaseException):
            continue
        for c in g:
            de = c.get("DatosEditoriales") or {}
            if de.get("TipoContenido") != want or de.get("Id") in seen:
                continue
            item = _tile_item(c)
            if item:
                seen.add(de["Id"])
                out.append(item)
    if not out:
        raise RuntimeError("movistar returned no VOD catalog")
    log.info("va-movistar: %s showcase built: %d titles (%d shelves)",
             kind, len(out), len(shelves))
    return out


async def _tendencias(kind: str) -> list[dict]:
    """The shelf that opens the portal's home for this kind — its «Tendencias»:
    the first curated shelf of each walk (21-dic), in shelf order, deduped by
    id. The same tiles the catalog starts with, but only the featured row:
    this is what the hub lends to the core's showcase."""
    n = MOVIE_SHELVES[0] if kind == "movie" else SERIES_SHELVES[0]
    want = "Individual" if kind == "movie" else "Serie"
    out, seen = [], set()
    for c in await _shelf(n):
        de = c.get("DatosEditoriales") or {}
        if de.get("TipoContenido") != want or de.get("Id") in seen:
            continue
        item = _tile_item(c)
        if item:
            seen.add(de["Id"])
            out.append(item)
    if not out:
        raise RuntimeError("movistar returned no tendencias shelf")
    return out


# ---- providers -------------------------------------------------------------------------------

class MovistarLiveProvider:
    id = "movistar_live"
    title = "Movistar Plus+ · Live TV"
    media = "tv"

    @property
    def continue_watching(self) -> bool:
        """The owner's switch for the core's «Continue watching» row: unset
        means ON (everything left half-watched here belongs on the home);
        'off' keeps this plugin's rows out of the row while the provider
        stays alive for everything else. The core reads it on every row
        build, so a config change takes effect on the next minute."""
        v = ("on" if _cfg().get("continue_watching") in (None, "")
           else str(_cfg().get("continue_watching")).strip().lower())
        return v not in ("off", "0", "false", "no", "n")

    async def search(self, query: str, limit: int) -> list[dict]:
        chans = await live_channels()
        q = _norm(query)
        if not q:
            return chans[:limit]
        words = q.split()
        out = []
        for c in chans:
            hay = _norm(" ".join([c["channel"], str(c.get("dial") or ""),
                                  (c["epg"]["now"] or {}).get("titulo", ""),
                                  (c["epg"]["next"] or {}).get("titulo", "")]))
            if all(w in hay for w in words):
                out.append(c)
        return out[:limit]

    async def browse(self, query: str | None, limit: int,
                     offset: int = 0) -> list[dict]:
        items = await self.search(query or "", limit + offset)
        return items[offset:]

    async def detail(self, ref: str) -> dict:
        uid = ref.split(":", 1)[1]
        chans = await live_channels()
        me = next((c for c in chans if c["ref"] == f"live:{uid}"), None)
        if not me:
            raise LookupError(f"unknown channel: {uid}")
        return {"ref": me["ref"], "title": me["channel"],
                "poster": me.get("logo") or me.get("poster"),
                "backdrop": (me["epg"].get("now") or {}).get("imagen"),
                "live": True, "dial": me.get("dial"),
                "epg": me["epg"]}

    async def resolve(self, ref: str) -> dict:
        uid = ref.split(":", 1)[1]
        chans = await live_channels()
        me = next((c for c in chans if c["ref"] == f"live:{uid}"), None)
        if not me:
            raise LookupError(f"unknown channel: {uid}")
        await auth.ensure()
        await _fresh_license(ref)
        body = {"channelCode": me["channel_code"],
                "channelId": int(me["channel_id"]),
                "streamType": "CHN", "heartbeatInterval": HEARTBEAT_S,
                "isPremium": False}
        await sessions.open("live", ref, body, max_life=8 * 3600.0)
        cdn = await auth.cdn_token()
        out = {"url": me["mpd"],
               "license_url": _license_url({"kind": "live"}),
               "keySystem": "com.widevine.alpha",
               "headers": {"x-tcdn-token": cdn},
               "title": me["title"], "thumbnail": me.get("poster"),
               "file": {"live": True, "container": "dash"}}
        now = me["epg"].get("now") or {}
        if now.get("sinopsis"):
            out["description"] = now["sinopsis"]
        return out

    async def playback_requirements(self, ref: str) -> dict | None:
        """Side-effect-free DRM declaration (P contract, V3 §4). Every
        Movistar+ stream is Widevine (MDRM): the portal's own player runs
        multidrm.js with com.widevine.alpha, and this provider's resolve
        returns that key system for every channel. Unknown refs answer
        None — the legacy road stays for them."""
        if not ref.startswith("live:"):
            return None
        return {"key_system": "com.widevine.alpha"}

    async def open_playback(self, ref: str, *, playback_id: str) -> dict:
        """V5/P: resolve bound to a VA playback_id so this exact emission can
        be released later (see _Sessions.open_playback)."""
        return await sessions.open_playback(
            "live", ref, lambda: self.resolve(ref), playback_id)

    async def release_playback(self, playback_id: str) -> str:
        return await sessions.release_playback(playback_id)


class _MovistarVodProvider:
    """Base of the two VOD providers. Subclasses set ``id``/``title``/``kind``
    (``movie``/``show``: the ``TipoContenido`` the portal answers with)."""

    tmdb_providers = (149, 339, 2241)  # TMDB's Movistar (ES): 149 is «Movistar
    #                                    Plus+ Ficción Total», the id most
    #                                    movies are tagged with (MI: Fallout);
    #                                    2241 «Movistar Plus+», 339 «MovistarTV»
    kind = "movie"

    @property
    def continue_watching(self) -> bool:
        """The owner's switch for the core's «Continue watching» row: unset
        means ON (everything left half-watched here belongs on the home);
        'off' keeps this plugin's rows out of the row while the provider
        stays alive for everything else. The core reads it on every row
        build, so a config change takes effect on the next minute."""
        v = ("on" if _cfg().get("continue_watching") in (None, "")
           else str(_cfg().get("continue_watching")).strip().lower())
        return v not in ("off", "0", "false", "no", "n")

    async def sections(self) -> list[dict]:
        """The hub apartados this provider fills. The full catalogue leads
        (what Browse opens when the row is a Movistar one, and whose count
        is the number of titles the portal serves of this kind), and the
        portal's home opens with its «Tendencias» shelf — that is what this
        hub shows — and lends to the core's showcase row: `popular: true`
        is the common name the core presents it under («Popular en tus
        servicios»), whatever the shelf is called at origin. Each apartado
        announces its count once the shelf exists; a cold one says nothing."""
        secs = [{"id": "catalogo", "title": "Catálogo"},
                {"id": "tendencias", "title": "Tendencias",
                 "main": True, "popular": True}]
        for s, key in ((secs[0], f"vod:{self.kind}:catalog"),
                       (secs[1], f"vod:{self.kind}:tendencias")):
            n = _cached_count(key)
            if n:
                s["count"] = n
        return secs

    async def section(self, section_id: str, limit: int,
                      offset: int = 0) -> list[dict]:
        if section_id == "catalogo":
            try:
                items = await self._catalog()
            except Exception as e:  # noqa: BLE001 — an empty apartado beats a 500
                log.warning("va-movistar: %s catalogue failed: %s", self.kind, e)
                return []
            return items[offset:offset + limit]
        if section_id != "tendencias":
            raise LookupError(f"unknown section: {section_id}")
        try:
            items = await _cached(f"vod:{self.kind}:tendencias", TTL_CATALOG,
                                  lambda: _tendencias(self.kind))
        except Exception as e:  # noqa: BLE001 — an empty apartado beats a 500
            log.warning("va-movistar: %s tendencias failed: %s", self.kind, e)
            return []
        return items[offset:offset + limit]

    async def search(self, query: str, limit: int) -> list[dict]:
        if not (query or "").strip():
            return []

        async def fetch():
            st, raw = await auth._raw(
                "GET", f"{BASEOC}/service/contents/webplayer/users/contents/search"
                       f"?term={_qq(query)}&mode=VODRU7D&profile=anonimo&{CAT_Q}")
            if st != 200:
                return []
            out, seen = [], set()
            for c in (json.loads(raw).get("Contenidos") or []):
                de = c.get("DatosEditoriales") or {}
                want = "Serie" if self.kind == "show" else "Individual"
                if de.get("TipoContenido") != want or de.get("Id") in seen:
                    continue
                v = _tile_item(c)
                if v:
                    seen.add(de["Id"])
                    out.append(v)
            return out

        key = f"search:{self.kind}:{_norm(query)}"
        try:
            items = await _cached(key, TTL_SEARCH, fetch)
        except Exception as e:  # noqa: BLE001 — empty search beats an explosion
            log.warning("va-movistar: search %s failed: %s", self.kind, e)
            return []
        return items[:limit]

    async def browse(self, query: str | None, limit: int, offset: int = 0,
                     genre: str | None = None) -> list[dict]:
        # With a query, the same as the search. Without one, the real catalog:
        # the portal's curated shelves, sliced at the exact [offset, offset+limit)
        # the core's paging contract asks for (the cache pins the order between
        # calls). The genre filter runs at the source, BEFORE the slice: tiles
        # carry their own GeneroComAntena and a row without genre data stays
        # out (honest).
        if (query or "").strip():
            items = await self.search(query, max(limit + offset, 50))
        else:
            try:
                items = await self._catalog()
            except Exception as e:  # noqa: BLE001 — empty showcase beats a 500
                log.warning("va-movistar: %s showcase failed: %s", self.kind, e)
                return []
        if genre and genre.strip():
            items = [i for i in items if _genre_hit(i.get("genres"), genre.strip())]
        return items[offset:offset + limit]

    async def _catalog(self) -> list[dict]:
        return await _cached(f"vod:{self.kind}:catalog", TTL_CATALOG,
                             lambda: vod_catalog(self.kind))

    async def detail(self, ref: str, page: int = 0) -> dict:
        kind, _, rest = ref.partition(":")
        if kind == "movie":
            f = await _ficha(rest, "FOTOH")
            item = _ficha_item(f, ref)
            item["program_type"] = "pelicula"
            return item
        if kind == "show":
            f = await _ficha(rest, "FOTOV")
            item = _ficha_item(f, ref)
            item["program_type"] = "serie"
            temps = f.get("Temporadas") or []
            item["seasons"] = f.get("NumTemporadas") or len(temps) or 1
            if page >= len(temps):
                item["episodes"] = []
                item["episodes_more"] = False
                return item
            t = temps[page]
            sm = re.search(r"(\d+)", str(t.get("Titulo") or ""))
            sn = int(sm.group(1)) if sm else page + 1
            eps = await _season_episodes(rest, str(t.get("Id")))
            for e in eps:
                e["season"] = e.get("season") or sn
            item["episodes"] = eps
            item["episodes_more"] = page + 1 < len(temps)
            item["season"] = sn
            return item
        if kind == "ep":
            parts = ref.split(":")
            if len(parts) < 4:
                raise LookupError(f"bad episode ref: {ref}")
            show_id, ep_id = parts[1], parts[3]
            f = await _ficha(show_id, "FOTOV")
            for t in (f.get("Temporadas") or []):
                for e in await _season_episodes(show_id, str(t.get("Id"))):
                    if e["ref"].split(":")[-1] == ep_id:
                        return e
            raise LookupError(f"unknown episode: {ep_id}")
        raise LookupError(f"unknown ref: {ref}")

    async def resolve(self, ref: str) -> dict:
        kind, _, ident = ref.partition(":")
        if kind == "show":
            detail = await self.detail(ref, 0)
            eps = detail.get("episodes") or []
            if not eps:
                raise LookupError(f"series {ident} has no playable episodes")
            return await self.resolve(eps[0]["ref"])
        if kind == "movie":
            f = await _ficha(ident, "FOTOH")
            vod = (f.get("VodItems") or [{}])[0]
            cas_id, dash = vod.get("CasId"), (vod.get("UrlsVideo") or {}).get("dash")
            title = _clean(f.get("Titulo"))
            thumb = f.get("Imagen")
            dur = int(f.get("Duracion") or 0) * 60
            if not (cas_id and dash):
                raise LookupError(f"movie {ident} has no playable asset")
            await _fresh_license(ref)
            body = {"contentID": int(ident), "streamType": "AST",
                    "heartbeatInterval": HEARTBEAT_S}
            await sessions.open("vod", ref, body,
                                max_life=(dur + 1800) if dur else 4 * 3600.0)
            cdn = await auth.cdn_token()
            return {"url": dash,
                    "license_url": _license_url({"kind": "vod", "content": ident,
                                                 "cas": cas_id}),
                    "keySystem": "com.widevine.alpha",
                    "headers": {"x-tcdn-token": cdn},
                    "title": title, "thumbnail": thumb,
                    "description": _clean(f.get("Sinopsis")),
                    "file": {"container": "dash", "duration": dur or None}}
        if kind == "ep":
            parts = ref.split(":")
            if len(parts) < 4:
                raise LookupError(f"bad episode ref: {ref}")
            show_id, ep_id = parts[1], parts[3]
            f = await _ficha(show_id, "FOTOV")
            for t in (f.get("Temporadas") or []):
                for e in await _season_episodes(show_id, str(t.get("Id"))):
                    if e["ref"].split(":")[-1] == ep_id:
                        cas_id, dash = e.get("_cas_id"), e.get("_dash")
                        if not (cas_id and dash):
                            raise LookupError(f"episode {ep_id} has no playable asset")
                        dur = (e.get("duration_ms") or 0) // 1000
                        await _fresh_license(ref)
                        body = {"contentID": int(ep_id), "streamType": "AST",
                                "heartbeatInterval": HEARTBEAT_S}
                        await sessions.open("vod", ref, body,
                                            max_life=(dur + 1800) if dur else 2 * 3600.0)
                        cdn = await auth.cdn_token()
                        return {"url": dash,
                                "license_url": _license_url({"kind": "vod", "content": ep_id,
                                                             "cas": cas_id}),
                                "keySystem": "com.widevine.alpha",
                                "headers": {"x-tcdn-token": cdn},
                                "title": e.get("title"), "thumbnail": e.get("poster"),
                                "description": e.get("synopsis"),
                                "file": {"container": "dash", "duration": dur or None}}
            raise LookupError(f"unknown episode: {ep_id}")
        raise LookupError(f"unknown ref: {ref}")

    async def playback_requirements(self, ref: str) -> dict | None:
        """Side-effect-free DRM declaration (P contract, V3 §4). Every
        playable Movistar+ asset is Widevine (MDRM): the portal's own
        player runs multidrm.js with com.widevine.alpha, and the resolve
        above returns that key system for movies, series and episodes.
        Unknown refs answer None — the legacy road stays for them."""
        kind = ref.split(":", 1)[0]
        if kind not in ("movie", "show", "ep"):
            return None
        return {"key_system": "com.widevine.alpha"}

    async def open_playback(self, ref: str, *, playback_id: str) -> dict:
        """V5/P: resolve bound to a VA playback_id so this exact emission can
        be released later (see _Sessions.open_playback)."""
        return await sessions.open_playback(
            "vod", ref, lambda: self.resolve(ref), playback_id)

    async def release_playback(self, playback_id: str) -> str:
        return await sessions.release_playback(playback_id)


class MovistarMoviesProvider(_MovistarVodProvider):
    id = "movistar_movies"
    title = "Movistar Plus+ · Movies"
    kind = "movie"
    media = "movie"


class MovistarSeriesProvider(_MovistarVodProvider):
    id = "movistar_series"
    title = "Movistar Plus+ · Series"
    kind = "show"
    media = "show"


# ---- own router ----------------------------------------------------------------------------

router = APIRouter(prefix="/api/x-movistar", tags=["va-movistar"])


@router.get("/channels")
async def channels():
    """Live TV channels with now/next EPG."""
    return {"channels": await live_channels()}


@router.get("/status")
async def status():
    cfg = _cfg()
    out = {"version": __version__,
           "login": True,                       # the contract's login section: yes, real session
           "logged": auth.logged(),
           "user": auth.who or None,
           "login_error": auth.error or None,
           "has_credentials": auth.has_creds(),
           "device_id": auth._device_id() or None,
           "device_history": auth._device_history(),
           "streams": [{"kind": s.kind, "ref": s.key, "idx": s.idx,
                        "device": s.device[:8]}
                       for s in sessions.slots.values()],
           "config_keys": sorted(k for k in cfg if k != "password")}
    return out


@router.post("/login")
async def login(force: bool = True):
    ok = await auth.login(force=force)
    if not ok:
        raise HTTPException(401, f"Movistar Plus+ login failed: {auth.error}")
    return {"ok": True, "user": auth.who}


@router.get("/sessions")
async def list_sessions():
    """The account's open streams (all devices): the user's TV included."""
    try:
        return {"sessions": await sessions.list_sessions()}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"could not list sessions: {e}")


@router.delete("/sessions/{idx}")
async def close_session(idx: str):
    """Close one stream by its index in GET /sessions (only streams this
    plugin's device owns can be closed — the API enforces it)."""
    try:
        ok = await sessions.close_index(idx)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"could not close session {idx}: {e}")
    if not ok:
        raise HTTPException(400, f"session {idx} could not be closed "
                                 "(another device owns it, or it is gone)")
    return {"ok": True, "closed": idx}


@router.post("/stop")
async def stop_playback():
    """Tear down every playback session the plugin holds, each with the token
    of the device that opened it, so the account's two stream slots are free
    the moment playback ends. The core has no play/stop hook for plugins yet
    (INBOX note of 21-dic): until its stop calls this endpoint, the carousel
    still self-heals — every resolve closes the previous device's sessions
    before rotating, heartbeats die with their slot, and the startup sweep
    closes whatever survived a crash."""
    closed = await sessions.close_all()
    return {"ok": True, "closed": closed}


@router.get("/resolve")
async def resolve(ref: str):
    """Shortcut: resolves one of the plugin's refs."""
    try:
        if ref.startswith("live:"):
            return await MovistarLiveProvider().resolve(ref)
        if ref.startswith(("movie:", "show:", "ep:")):
            return await MovistarMoviesProvider().resolve(ref)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(404, f"could not resolve {ref}: {e}")
    raise HTTPException(400, "unknown ref (expected live:…, movie:…, show:… or ep:…)")


@router.get("/detail")
async def detail(ref: str, page: int = 0):
    """Details of a movie, a series (episodes per season page) or an episode."""
    try:
        if ref.startswith("live:"):
            return await MovistarLiveProvider().detail(ref)
        if ref.startswith(("movie:", "show:", "ep:")):
            return await MovistarMoviesProvider().detail(ref, page)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"could not fetch the details of {ref}: {e}")
    raise HTTPException(400, "unknown ref (expected live:…, movie:…, show:… or ep:…)")


@router.post("/license")
async def license_proxy(h: str, request: Request):
    """The license leg of the DRM contract, served by the plugin itself:
    the core's relay posts the CDM's binary request here (with the headers
    frozen at resolve time — ignored on purpose), and we answer by minting
    a fresh initData → c-token/ssp and forwarding the body to Telefónica's
    licensor, passing its status and bytes through untouched. That is how
    Shaka renewals survive the single-use c-token without teaching the core
    anything new."""
    ctx = licenses.get(h)
    if ctx is None:
        raise HTTPException(404, "license handle unknown or expired: play again")
    body = await request.body()
    if not body:
        raise HTTPException(400, "empty license request")
    if len(body) > 1 << 20:      # a license request is a few KB; junk is junk
        raise HTTPException(413, "license request too large")
    try:
        tok = await license_token_for(ctx)
    except Exception as e:  # noqa: BLE001 — the player must see a clean refusal
        log.warning("va-movistar: license mint failed: %s", e)
        raise HTTPException(502, f"could not mint a license token: {e}")
    try:
        st, raw, ctype = await _licensor_post(body, {
            "nv-authorizations": tok,
            "x-tcdn-token": await auth.cdn_token(),
            "Content-Type": "application/octet-stream"})
    except httpx.HTTPError as e:
        raise HTTPException(502, f"the license server didn't respond: {e}")
    if st != 200:
        log.info("va-movistar: licensor answered %s: %s",
                 st, raw[:120].decode(errors="replace"))
    return Response(content=raw, status_code=st, media_type=ctype)


# ---- registration ----------------------------------------------------------------------------

def register(api) -> None:
    global _api
    _api = api
    api.add_provider(MovistarLiveProvider())
    api.add_provider(MovistarMoviesProvider())
    api.add_provider(MovistarSeriesProvider())
    api.add_router(router)
    api.on_startup(_arranque)
    api.on_shutdown(_paro)


async def _arranque() -> None:
    # Login only with credentials (the catalog is anonymous; playback is not).
    # A login failure never degrades the plugin: /status carries the reason.
    if auth.has_creds():
        try:
            await auth.login()
        except Exception:  # noqa: BLE001
            log.exception("va-movistar: startup login")
        try:
            # free any slot a previous crash left hanging on our devices
            # (current and retired-but-remembered) even if the login limped
            await sessions.sweep_own()
        except Exception:  # noqa: BLE001
            log.exception("va-movistar: startup sweep")
    try:
        chans = await live_channels()
        log.info("va-movistar up: %d live TV channels", len(chans))
    except Exception as e:  # noqa: BLE001 — without network the plugin is still registrable
        log.warning("va-movistar: could not load the channel list: %s", e)
    # warm the VOD showcases off the startup path: the apartados then wear
    # their count from the first glance (the full walk is ~2 s per kind)
    t = asyncio.create_task(_warm_vod())
    _warm_tasks.add(t)
    t.add_done_callback(_warm_tasks.discard)


_warm_tasks: set = set()


async def _warm_vod() -> None:
    await asyncio.sleep(3)          # let the server breathe first
    for kind in ("show", "movie"):  # series first: the owner reads them
        for key, build in ((f"vod:{kind}:catalog", lambda k=kind: vod_catalog(k)),
                           (f"vod:{kind}:tendencias", lambda k=kind: _tendencias(k))):
            try:
                await _cached(key, TTL_CATALOG, build)
            except Exception as e:  # noqa: BLE001 — a cold apartado beats a dead warm
                log.warning("va-movistar: warm %s failed: %s", key, e)


async def _paro() -> None:
    # Free the account's stream slots for the user's own TV.
    try:
        await sessions.close_all()
    except Exception:  # noqa: BLE001
        log.exception("va-movistar: session teardown at shutdown")
    await _close_http()

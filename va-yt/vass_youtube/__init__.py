"""va-yt: YouTube for Video Assistant — no Google API key, yt-dlp only.

Exposes two providers:

  * ``youtube``       — video search (``ytsearch``) and playback of any
    ``yt:<video_id>`` ref. The ref is the stable interface with the rest of
    the house: the core's v2 "watch trailer on the detail card" resolves
    ``yt:<tmdb trailer key>`` through this same provider.
  * ``youtube_live``  — the *currently live* streams of the channels the user
    adds in the plugin config (24/7 radios, event channels). No EPG: the
    "now" is the live's own title.

Everything goes through ``yt-dlp`` (pip dependency): search with the
``ytsearchN:`` key, stream extraction with the YouTube extractor (signature
and cipher resolved by yt-dlp). No Data API v3, no accounts, no downloads.

How the pieces work (researched on youtube.com with yt-dlp 2026.12,
December 2026):

  * Search: ``ytsearchN:query`` with ``extract_flat`` gives id/title/duration/
    channel/thumbnails and ``live_status`` without touching the player API.
    yt-dlp's default search ``sp`` param *forces* safe search off
    (``EgIQAfABAQ==``); to turn it ON the plugin requests the results page
    itself (``sp=EgIQAQ==``, videos-only, no censoring override) with the
    ``PREF=f2=8000000`` cookie — YouTube's restricted mode. The search
    language rides as ``hl=<lang>`` in the same PREF cookie.
  * VOD playback: the **HLS master** the extractor hands out (the web
    client's, with its audio renditions) — what a browser tab actually
    plays. Many short segments on Google's chunk hosts is the traffic shape
    Google never throttles; the giant progressive file pulled by Range is
    what gets cut at ~3-4 MB (~20-30 s of picture, verified December 2026,
    web included). The relay filters VOD masters to h264 (avc1) variants —
    what the Show's remux and the Panel digest for sure — and the core's
    existing machinery covers the three destinations (hls.js on the web,
    native HLS on the portal, copy-remuxed fMP4 on the Show). Fallback when
    a video has no HLS: the best **progressive** (muxed) mp4 through the
    stitched VOD relay (itag 18, usually 360p; the ``android_vr`` client
    still hands it out when the default clients stopped). That relay exists
    because googlevideo answers **403** to a request with no Range or an
    open-ended ``bytes=0-`` — exactly what ffmpeg and ExoPlayer send (only
    bounded ranges go through, and a Range bigger than a few MB is a 403
    too). The relay normalizes every request to a bounded range (probing
    the file size once), stitches the answer from 2 MB upstream fetches
    paced to ~2x the stream's bitrate, and carries the headers itself.
  * Live playback: YouTube live has no muxed format — its HLS master
    (``hls_variant`` manifest, audio renditions included) is served through
    the same plugin mini-relay (``/api/x-yt/hls/...``) because the core's
    relay only follows the resolved host and Google's segments live on other
    ``*.googlevideo.com`` hosts. Needs ``VASS_PUBLIC_URL`` (the core's own
    public URL) to build that URL.
  * Live listing: the channel's ``/streams`` tab as a flat playlist, keeping
    the entries with ``live_status == "is_live"``. (The ``/live`` tab is a
    single-video redirect: yt-dlp's flat mode returns no playlist there.)
  * Resolve metadata: the answer carries ``title``/``thumb``/``duration`` so
    the core can show WHAT is playing on dumb devices even when the caller
    didn't carry a title, and VOD announces honest top-level ``audio``/
    ``subs`` (the contract in the core's docs/plugins.md): one muxed audio
    (a progressive file has exactly one) and the subtitle list — manual
    tracks plus the automatic ones worth showing — served as sidecar WebVTT
    through the relay (the timedtext origin needs the same UA/Referer as the
    media; the web player mounts them as ``<track>``, dumb players can't).
    A seek is just another Range: the relay stitches from any offset, so the
    device's own player jumps inside the file natively.

Optional Google login (0.5.0): the OAuth **device flow** — the plugin asks
YouTube's TV endpoints for a code, the core shows ``{url, code}`` and the user
types it at youtube.com/activate from any other screen. The token is traded
for the account's web cookies (Netscape cookiefile for yt-dlp) and that
session powers the personal sections: ``youtube_subs`` (the subscribed
channels), ``youtube_sugeridos`` (the account's own home feed),
``youtube_wlater`` (watch-later), ``youtube_history`` (history),
``youtube_liked`` (liked videos) and ``youtube_continue`` (half-watched
videos — «Continuar viendo», YouTube's own resume marks). Without a
session every section answers with one
honest row pointing at the login button. Endpoints:
``POST /api/x-yt/login/start``, ``GET /api/x-yt/login/status``,
``POST /api/x-yt/login/finish``, ``POST /api/x-yt/logout`` — plus the core's
generic ``POST <router>/login`` / ``GET <router>/status`` convention.

Row actions and watched-sync (0.12.0, wires fixed in 0.13.0 and 0.14.1,
grown in 0.14.0): the hub's sections declare per-row mutations — quitar de
Ver más tarde, quitar «me gusta», quitar del historial (the tile's own
feedbackEndpoint → /feedback), quitar de «Continuar viendo» (the TV
watchtime bookkeeping finishing the video: the section is the 0<pct<100
tiles) and the two ADDs — Me gusta and Añadir a Ver más tarde (also
announced by the video card as ``actions``, section ``detalle``) — that
ride ONE route, ``POST /api/x-yt/section/mutate``, with the unsubscribe's
discipline — the browser's own innertube action, verification by re-reading
the SECTION'S OWN LIST (VLLL/Ver más tarde/history) through no cache, with
retries before admitting a miss, and a ``dry_run`` that never sends a
byte. Every wire is live-proven end-to-end (19-dic round-trips on the
owner's account, state restored): the ADD field is ``addedVideoId`` (with
``videoId`` YouTube says SUCCEEDED and adds nothing). And anything played
through VA marks itself watched on YouTube (setting ``sync_watched``,
default on)
through the TV app's own playback bookkeeping — a downgraded-TV-client
``/player`` mints the account session, then the playback + watchtime pings
with ``final=1`` record it; fire-and-forget, a sync failure never touches
the play.

The ladder's ceiling is the source's (0.14.0, owner's 19-dic lot): the
relay used to cut every master at 720p, so no device could ever watch
1080. Now every h264 rung stays (1080p included) and the VP9/AV1 rungs
above the tallest h264 ride along (YouTube's 1440p/4K are VP9-only —
verified live against a real master); the resolution selector announces
the full ladder, and a device that cannot decode a rung simply never
picks it. The oven's entry point stays low: the ``?q=`` floor still
decides the first variant, and one YouTube stream at a time (the
serialization guard) is what the old 720 cap really needed.

Language and tracks (0.8.0): every extraction asks YouTube in the house
language (the ``lang`` extractor arg — yt-dlp forces hl=en otherwise, which
is why Spanish videos came back titled in English), and the TV innertube
path sends the same ``hl``. A channel card (``ch:``) announces
``channel_meta`` (avatar, @handle, subscribers, videos, description — the
core's «ficha de canal») and its Videos tab rides innertube directly
(``detail(ref, page=0)`` + ``episodes_more`` drive the core's «cargar
más»): every row carries its ``view_count`` and its ``upload_date`` —
the date YouTube's own words say for that row: the RSS feed's exact
time for the latest 15 uploads, the tab's words («hace 13 horas»,
«hace 1 mes») as the bucket date they are, runs of rows sharing a
bucket re-spaced across the bucket's window so the grid is strictly
decreasing at the channel's rhythm (see _spread_rows). Absence only
where a row literally carries no date words.
A multi-language video's master marks the uploader's own audio DEFAULT in
every group (YouTube marks none and lists the original last — the owner's
Arabic surprise); the core's track popup switches by forcing DEFAULT on its
pick, which verifiably serves different segments.

Config (``PUT /api/plugins/vass-youtube/config``): ``search_language``,
``safe_search`` and ``channels`` — see manifest.json.

The module is self-contained: the same file can be copied as a drop-in to
``<VASS_DATA_DIR>/plugins/vass_youtube.py`` (with ``vass_youtube.manifest.json``
next to it) and hot-loads without restarting.
"""
from __future__ import annotations

import asyncio
import base64
import calendar
import logging
import os
import re
import secrets
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from urllib.parse import parse_qs, quote, unquote, urljoin, urlparse

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response, StreamingResponse

__version__ = "0.14.2"

log = logging.getLogger("va.yt")

_api = None  # the core's PluginApi (scoped to this plugin)

# Chrome UA: what yt-dlp's own web client uses; Google treats it politely.
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36")
# What a player needs to swallow googlevideo URLs (verified December 2026).
STREAM_HEADERS = {"User-Agent": UA, "Referer": "https://www.youtube.com/"}

# search sp param: videos only, WITHOUT yt-dlp's "uncensored" override —
# then the PREF cookie decides the restricted mode (see module docstring).
SP_SAFE = "EgIQAQ%3D%3D"

TTL_SEARCH = 60.0        # search results: 1 min
TTL_RESOLVE = 3600.0     # resolved URLs: 1 h (Google's URLs expire in ~6 h)
TTL_LIVE = 300.0         # live-channel listing: 5 min
TTL_HLS = 6 * 3600.0     # a live relay session lives as long as its URLs

# One YouTube at a time (owner's durable rule, 2026-12-16): Google's bucket
# is per-IP and two simultaneous streams cannibalize each other, dying at
# ~4 min (field data). While a session shows segment traffic, a new play is
# rejected with an honest message — never two Google streams at once.
ACTIVE_WINDOW = 15.0     # no traffic for this long → the stream is over
STALE_RELAUNCH = 5.0     # same video quiet this long → autoheal relaunch, let it in

# The android_vr client still hands out progressive (muxed) mp4 when the
# default clients stopped doing so (yt-dlp 2026.12.12, December 2026).
VR_OPTS = {"extractor_args": {"youtube": {"player_client": ["android_vr"]}}}

# hosts the live relay will fetch: Google's video hosts, nothing else.
_SEG_HOSTS = ("googlevideo.com",)


# ---- plugin config -------------------------------------------------------------

def _cfg() -> dict:
    try:
        return (_api.config() if _api else {}) or {}
    except Exception:  # noqa: BLE001 — config must never take a search down
        return {}


def _lang() -> str:
    return str(_cfg().get("search_language") or "").strip()[:8]


# The language codes yt-dlp's YouTube extractor accepts as its `lang`
# argument (the innertube `hl` it then forces). Anything else makes yt-dlp
# raise on every extraction, so an unsupported hint rides the headers only.
_YT_LANGS = frozenset((
    "af az id ms bs ca cs da de et en-IN en-GB en es es-419 es-US eu fil fr "
    "fr-CA gl hr zu is it sw lv lt hu nl no uz pt-PT pt ro sq sk sl sr-Latn "
    "fi pl sv vi tr be bg ky kk mk mn ru sr uk el hy iw ur ar fa ne mr hi as "
    "bn pa gu or ta te kn ml si th lo my ka am km zh-CN zh-TW zh-HK ja ko"
).split())


def _yt_lang() -> str:
    """The `hl` YouTube must be asked with. yt-dlp forces hl=en unless the
    lang extractor arg says otherwise — and it overwrites any PREF hl we
    send — which is why the owner watched Spanish videos titled in English
    (verified 2026-12-16: ytsearch answers «The PROBLEM with SPAIN'S
    ELECTIONS» bare, «El PROBLEMA con las ELECCIONES de ESPAÑA» with
    lang=es). Default es: this house is Spanish."""
    lang = _lang() or "es"
    if lang in _YT_LANGS:
        return lang
    base = lang.split("-")[0]
    return base if base in _YT_LANGS else ""


def _safe_on() -> bool:
    return str(_cfg().get("safe_search") or "").strip().lower() in (
        "1", "on", "true", "yes", "sí", "si")


def _pref() -> str:
    """The PREF cookie value the search requests carry (empty = none)."""
    bits = []
    if lang := _lang():
        bits.append(f"hl={lang}")
    if _safe_on():
        bits.append("f2=8000000")   # YouTube restricted mode
    return "&".join(bits)


def _channels_cfg() -> list[str]:
    """The configured channels as /streams tab URLs. Accepts full URLs,
    @handles, bare handles and channel ids (UC…)."""
    raw = str(_cfg().get("channels") or "")
    out: list[str] = []
    for part in re.split(r"[,\n;]+", raw):
        p = part.strip().rstrip("/")
        if not p:
            continue
        if p.startswith(("http://", "https://")):
            u = urlparse(p)
            base = f"{u.scheme}://{u.netloc}{u.path}".rstrip("/")
            if re.search(r"/(live|streams|videos|home|playlists|about|community|search|featured)$", base):
                base = base.rsplit("/", 1)[0]
            url = base + "/streams"
        elif p.startswith("@"):
            url = f"https://www.youtube.com/{p}/streams"
        elif re.fullmatch(r"UC[\w-]{22}", p):
            url = f"https://www.youtube.com/channel/{p}/streams"
        else:
            url = f"https://www.youtube.com/@{p}/streams"
        if url not in out:
            out.append(url)
    return out


# ---- Google login: OAuth device flow → cookiefile -----------------------------------
#
# Login is the TV flow — the one a television runs, and the one the core's UI
# drives: ask YouTube for a code, show {url, code}, the user types it at
# youtube.com/activate on any other screen, and the token that comes back is
# traded for the account's web cookies (a Netscape cookiefile for yt-dlp).
#
# Why cookies and not the token: Google's 2025 restrictions killed OAuth
# tokens for the player (yt-dlp removed its OAuth login over it), but this
# plugin never needed the token to play — it plays anonymously fine. What the
# account opens is the personal feeds (subscriptions, own uploads,
# watch-later, recommended), and with the real web cookies those behave
# exactly like a signed-in browser tab. If the cookie exchange ever dies the
# token is kept anyway and the feeds ride the Authorization header instead.
#
# The client id/secret are the public YouTube-TV app credentials (the same
# pair yt-dlp shipped until the removal): public by design, nothing to
# register, no user secrets. Verified live 2026-12-16: device/code answers and
# the token endpoint says authorization_pending while nobody types the code.

_TV_CLIENT_ID = ("861556708454-d6dlm3lh05idd8npek18k6be8ba3oc68"
                 ".apps.googleusercontent.com")
_TV_CLIENT_SECRET = "SboVhoG9s0rNafixCSGGKXAT"
_TV_SCOPES = ("http://gdata.youtube.com "
              "https://www.googleapis.com/auth/youtube")
_DEVICE_CODE_URL = "https://www.youtube.com/o/oauth2/device/code"
_TOKEN_URL = "https://www.youtube.com/o/oauth2/token"
_COOKIE_EXCHANGE_URL = "https://www.youtube.com/oauth"   # ?action=get_cookies
COOKIE_TTL = 6 * 86400.0     # re-mint the web cookies from the refresh token
LOGIN_HINT = ("inicia sesión en YouTube: Fuentes de vídeo → YouTube → "
              "«Iniciar sesión»")

_login_flow: dict | None = None    # device flow in flight (memory only)
_login_error: str = ""             # why the last attempt failed (status line)


# ---- accounts (multi-account session state) -------------------------------------------
# One entry per Google account, the active one authenticates every read. The
# pre-0.7 single-session keys (yt_tokens/yt_cookies/…) migrate on first read —
# a live session rides the migration untouched (the owner's does right now).


def _accounts() -> list[dict]:
    cfg = _cfg()
    if isinstance(cfg.get("yt_accounts"), list):
        return [a for a in cfg["yt_accounts"] if isinstance(a, dict) and a.get("id")]
    # the single session of va-yt ≤ 0.6: it becomes account one, active
    if cfg.get("yt_tokens") or str(cfg.get("yt_cookies") or "").strip():
        acct = {"id": "acct-legacy",
                "name": str(cfg.get("yt_user") or "YouTube"),
                "user": str(cfg.get("yt_user") or ""),
                "tokens": dict(cfg.get("yt_tokens") or {}),
                "cookies": str(cfg.get("yt_cookies") or ""),
                "cookies_ts": float(cfg.get("yt_cookies_ts") or 0),
                "channel": str(cfg.get("yt_channel") or "")}
        if _api:
            _api.set_config({"yt_accounts": [acct], "yt_active": acct["id"],
                             "yt_tokens": {}, "yt_cookies": "",
                             "yt_cookies_ts": 0, "yt_channel": "",
                             "yt_user": ""})
        return [acct]
    return []


def _active_account() -> dict | None:
    accts = _accounts()
    if not accts:
        return None
    want = str(_cfg().get("yt_active") or "")
    return next((a for a in accts if a.get("id") == want), accts[0])


def _save_accounts(accts: list[dict], active: str | None = None) -> None:
    if _api:
        patch: dict = {"yt_accounts": accts}
        if active is not None:
            patch["yt_active"] = active
        _api.set_config(patch)


def _update_account(acct: dict) -> None:
    """Persist one account in place (token refresh, cookie re-mint, name)."""
    accts = _accounts()
    for i, a in enumerate(accts):
        if a.get("id") == acct.get("id"):
            accts[i] = acct
            break
    else:
        accts.append(acct)
    _save_accounts(accts)


def _acct_has_session(a: dict) -> bool:
    return bool((a.get("tokens") or {}).get("access_token")
                or str(a.get("cookies") or "").strip())


def _logged_in() -> bool:
    a = _active_account()
    return bool(a and _acct_has_session(a))


def _session_user() -> str:
    a = _active_account() or {}
    return str(a.get("user") or a.get("name") or "").strip() or "YouTube"


def _cookie_text() -> str | None:
    """The Netscape cookiefile for one extraction: the session's web cookies
    (when logged in) plus the PREF line the search language / safe search
    asks for. A PREF inside the session is dropped — ours wins so hl/f2
    always ride."""
    lines = ["# Netscape HTTP Cookie File"]
    a = _active_account() or {}
    for ln in str(a.get("cookies") or "").splitlines():
        if not ln.strip() or ln.startswith("#"):
            continue
        cols = ln.split("\t")
        if len(cols) == 7 and cols[5] == "PREF":
            continue
        lines.append(ln)
    if pref := _pref():
        lines.append(f".youtube.com\tTRUE\t/\tFALSE\t0\tPREF\t{pref}")
    return "\n".join(lines) + "\n" if len(lines) > 1 else None


def _cookie_header(netscape: str | None = None) -> str:
    """The session cookies (or the given Netscape text) as a plain Cookie
    header — for the httpx calls that don't go through yt-dlp."""
    if netscape is None:
        netscape = str((_active_account() or {}).get("cookies") or "")
    pairs = []
    for ln in netscape.splitlines():
        cols = ln.split("\t")
        if len(cols) == 7:
            pairs.append(f"{cols[5]}={cols[6]}")
    return "; ".join(pairs)


def _netscape(set_cookie_headers: list[str]) -> str:
    """Set-Cookie headers → Netscape cookiefile lines (what cookiefile wants).
    Cookies without a Domain ride .youtube.com: that is all the exchange
    hands out."""
    from email.utils import parsedate_to_datetime
    out = []
    for h in set_cookie_headers:
        parts = [p.strip() for p in h.split(";")]
        name, _, value = parts[0].partition("=")
        if not name or not value:
            continue
        attrs, flags = {}, set()
        for p in parts[1:]:
            k, sep, v = p.partition("=")
            if sep:
                attrs[k.lower()] = v.strip()
            else:
                flags.add(p.lower())
        domain = attrs.get("domain", ".youtube.com")
        if not domain.startswith("."):
            domain = "." + domain
        exp = 0
        if raw := attrs.get("expires"):
            try:
                exp = int(parsedate_to_datetime(raw).timestamp())
            except (TypeError, ValueError):
                exp = 0
        elif attrs.get("max-age", "").lstrip("-").isdigit():
            exp = int(time.time()) + int(attrs["max-age"])
        out.append(f"{domain}\tTRUE\t{attrs.get('path', '/')}\t"
                   f"{'TRUE' if 'secure' in flags else 'FALSE'}\t{exp}\t"
                   f"{name}\t{value}")
    return "\n".join(out)


async def _web_cookies(access_token: str) -> str:
    """Trade an OAuth access token for the account's web cookies — the step
    a TV app runs on first sign-in. '' when the endpoint doesn't answer
    (Google has moved it around before; the caller keeps the token mode)."""
    try:
        r = await _http().get(_COOKIE_EXCHANGE_URL,
                              params={"action": "get_cookies",
                                      "access_token": access_token},
                              headers={"User-Agent": UA})
        if r.status_code != 200:
            return ""
        cookies = _netscape(r.headers.get_list("set-cookie"))
        # visitor crumbs (SOCS, VISITOR_*, YSC) are not a session: only SID
        # means the exchange actually happened. Since late 2025 the endpoint
        # answers the TV token with a consent redirect and visitor cookies
        # only — that's no session, and storing the crumbs as if it were one
        # would make every feed extract logged-out behind a logged-in badge.
        names = {line.split("\t")[5] for line in cookies.splitlines()
                 if line.count("\t") >= 6}
        return cookies if {"SID", "__Secure-1PSID"} & names else ""
    except Exception:  # noqa: BLE001 — the fallback is the token itself
        return ""


async def _whoami(headers: dict) -> tuple[str, str]:
    """(channel id, display name) of the session: the account page is the
    cheapest thing only a signed-in browser can answer. Empty strings when
    YouTube doesn't confirm us — an honest unknown beats a guessed name."""
    try:
        r = await _http().get("https://www.youtube.com/account",
                              headers={**STREAM_HEADERS, **headers})
        m = (re.search(r'"channelId":"(UC[\w-]{22})"', r.text)
             or re.search(r"channel/(UC[\w-]{22})", r.text))
        if not m:
            return "", ""
        t = re.search(r'"title":"([^"]{1,60})"', r.text)
        return m.group(1), (t.group(1) if t else "")
    except Exception:  # noqa: BLE001
        return "", ""


async def _complete_login(tokens: dict) -> None:
    """Token in hand: mint the web cookies, learn who we are, and ADD the
    account — an approved code always means a new account (or a re-login of
    one already removed): the accounts already stored never ride on it.
    The token is kept even when the cookie exchange fails: the feeds ride
    the token through innertube (the TV path) until the exchange returns."""
    global _login_error
    acct: dict = {"id": "acct-" + uuid.uuid4().hex[:8], "name": "", "user": "",
                  "tokens": {"access_token": tokens.get("access_token") or "",
                             "refresh_token": tokens.get("refresh_token") or "",
                             "expires": time.time()
                                       + float(tokens.get("expires_in") or 3600)},
                  "cookies": "", "cookies_ts": 0.0, "channel": ""}
    at = tokens.get("access_token") or ""
    cookies = await _web_cookies(at)
    if cookies:
        acct["cookies"] = cookies
        acct["cookies_ts"] = time.time()
        chan, user = await _whoami({"Cookie": _cookie_header(cookies)})
        acct["channel"] = chan
        acct["user"] = user
    else:
        log.warning("va-yt: the cookie exchange did not answer — keeping the "
                    "OAuth token; the account feeds ride innertube (the TV "
                    "path) until the exchange comes back")
    accts = _accounts()
    acct["name"] = acct["user"] or f"Cuenta {len(accts) + 1}"
    accts.append(acct)
    _save_accounts(accts, acct["id"])
    _login_error = ""
    _cache.clear()       # the account changes what the feeds and sections see
    _tv_walks.clear()


async def _access_token() -> str:
    """A live access token from the active account, refreshed when it has
    aged out (the refresh token from the device flow is long-lived)."""
    acct = _active_account() or {}
    tok = dict(acct.get("tokens") or {})
    if not tok.get("access_token"):
        return ""
    if time.time() < float(tok.get("expires") or 0) - 120:
        return str(tok["access_token"])
    if not tok.get("refresh_token"):
        return ""
    try:
        r = await _http().post(_TOKEN_URL, json={
            "client_id": _TV_CLIENT_ID, "client_secret": _TV_CLIENT_SECRET,
            "refresh_token": tok["refresh_token"],
            "grant_type": "refresh_token"}, headers={"User-Agent": UA})
        d = r.json()
    except Exception:  # noqa: BLE001
        return str(tok["access_token"])
    if not d.get("access_token"):
        return ""
    acct["tokens"] = {"access_token": d["access_token"],
                      "refresh_token": d.get("refresh_token") or tok["refresh_token"],
                      "expires": time.time() + float(d.get("expires_in") or 3600)}
    _update_account(acct)
    return str(acct["tokens"]["access_token"])


async def _ensure_cookies() -> None:
    """Web cookies rot (YouTube rotates them); when they've aged past
    COOKIE_TTL and a refresh token exists, re-mint them. Best effort: the
    old cookies keep working until YouTube itself says otherwise."""
    acct = _active_account() or {}
    if not (acct.get("tokens") or {}).get("refresh_token"):
        return
    if not str(acct.get("cookies") or "").strip():
        return
    if time.time() - float(acct.get("cookies_ts") or 0) < COOKIE_TTL:
        return
    at = await _access_token()
    if at:
        cookies = await _web_cookies(at)
        if cookies:
            acct["cookies"] = cookies
            acct["cookies_ts"] = time.time()
            _update_account(acct)


def _login_public() -> dict:
    f = _login_flow or {}
    return {"state": "pending", "logged": False, "url": f.get("url", ""),
            "code": f.get("code", ""), "interval": f.get("interval", 5),
            "expires_in": max(0, int(f.get("until", 0) - time.time()))}


async def _oauth_start(fresh: bool = False) -> dict:
    """Start (or reuse) the device flow: YouTube answers with the code the
    user must type at the verification URL. The code lives ~30 min.
    Being logged in never blocks a start: a flow always ADDS an account
    (the owner's multi-account rule: adding one must never lose another).
    fresh=True is an explicit human click: the old code may already be typed
    (approved and burned on Google's side) or abandoned, so re-offering it
    only meets «code used» — start a new flow instead."""
    global _login_flow, _login_error
    if fresh:
        _login_flow = None
    if _login_flow and time.time() < _login_flow["until"]:
        return _login_public()
    try:
        r = await _http().post(_DEVICE_CODE_URL, json={
            "client_id": _TV_CLIENT_ID, "scope": _TV_SCOPES,
            "device_id": uuid.uuid4().hex, "device_model": "ytlr::"},
            headers={"User-Agent": UA})
        d = r.json()
    except Exception as e:  # noqa: BLE001
        _login_error = f"Google no respondió: {e}"
        raise HTTPException(502, _login_error)
    if "device_code" not in d:
        _login_error = f"Google no dio código: {d.get('error', r.status_code)}"
        raise HTTPException(502, _login_error)
    _login_error = ""
    _login_flow = {
        "device_code": d["device_code"],
        "interval": max(3, int(d.get("interval") or 5)),
        "until": time.time() + float(d.get("expires_in") or 1800),
        "next": 0.0,
        "url": d.get("verification_url") or "https://www.youtube.com/activate",
        "code": d.get("user_code") or "",
    }
    log.info("va-yt: login flow started (code %s at %s)",
             _login_flow["code"], _login_flow["url"])
    return _login_public()


async def _oauth_poll(force: bool = False) -> dict:
    """One step of the flow: has the code been typed yet? The flow's own
    interval is respected (Google slows down hammering); force=True asks
    now — that's what /login/finish is for."""
    global _login_flow, _login_error
    if not _login_flow:
        return {"state": "none", "logged": _logged_in(), "error": _login_error}
    now = time.time()
    if now > _login_flow["until"]:
        _login_flow = None
        _login_error = "el código caducó sin que nadie lo teclease"
        return {"state": "expired", "logged": False, "error": _login_error}
    if not force and now < _login_flow["next"]:
        return _login_public()
    _login_flow["next"] = now + _login_flow["interval"]
    try:
        r = await _http().post(_TOKEN_URL, json={
            "client_id": _TV_CLIENT_ID, "client_secret": _TV_CLIENT_SECRET,
            "code": _login_flow["device_code"],
            "grant_type": "http://oauth.net/grant_type/device/1.0"},
            headers={"User-Agent": UA})
        d = r.json()
    except Exception as e:  # noqa: BLE001 — a lost poll is just a pending poll
        log.debug("va-yt: login poll failed (retrying): %s", e)
        return _login_public()
    err = d.get("error")
    if err == "authorization_pending":
        return _login_public()
    if err == "slow_down":
        _login_flow["interval"] += 5
        return _login_public()
    _login_flow = None
    if err == "expired_token":
        _login_error = "el código caducó antes de teclearse"
        return {"state": "expired", "logged": False, "error": _login_error}
    if err == "access_denied":
        _login_error = "el usuario no concedió el acceso"
        return {"state": "denied", "logged": False, "error": _login_error}
    if err:
        _login_error = f"Google rechazó el token: {err}"
        return {"state": "error", "logged": False, "error": _login_error}
    await _complete_login(d)
    log.info("va-yt: logged in as %s", _session_user())
    return {"state": "authorized", "logged": True, "user": _session_user()}


# ---- yt-dlp seam -----------------------------------------------------------------
# One seam, sync, run in a worker thread: the provider contract is 100 %
# async and yt-dlp is 100 % blocking. Tests patch _extract and never load
# yt_dlp at all.

def _extract(url: str, extra: dict | None = None) -> dict:
    """Run one yt-dlp extraction (blocking). ``extra`` merges into the opts.

    The session always asks YouTube in the house language: yt-dlp forces
    hl=en in every innertube context (and rewrites our PREF hl to match)
    unless the `lang` extractor arg says otherwise — so without it the
    owner meets English titles on videos that were made in Spanish. The
    arg is the only honest lever; Accept-Language alone changes nothing."""
    import yt_dlp  # lazy: import of the plugin must not require the network

    opts = {
        "quiet": True, "no_warnings": True, "skip_download": True,
        "noplaylist": True, "socket_timeout": 15,
        "http_headers": {"User-Agent": UA},
        "extractor_args": {"youtube": {
            # approximate dates on flat entries: where YouTube only says
            # «hace 3 días», yt-dlp still hands us a timestamp to date by
            "approximate_date": ["true"],
        }},
    }
    if lang := _yt_lang():
        opts["extractor_args"]["youtube"]["lang"] = [lang]
        opts["accept_language"] = f"{lang},en;q=0.8"
        opts["http_headers"]["Accept-Language"] = f"{lang},en;q=0.8"
    tmp = None
    if text := _cookie_text():     # session cookies (login) + the PREF line
        tmp = tempfile.NamedTemporaryFile(
            "w", suffix=".cookies.txt", delete=False)
        with tmp:
            tmp.write(text)
        opts["cookiefile"] = tmp.name
    extra = dict(extra or {})
    # extractor_args must merge per-client, not whole: the android_vr retry
    # brings its player_client and must not silently drop the lang above
    extra_yt = (extra.pop("extractor_args", None) or {}).get("youtube") or {}
    opts["extractor_args"]["youtube"].update(extra_yt)
    opts.update(extra)
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=False)
    finally:
        if tmp:
            try:
                os.unlink(tmp.name)
            except OSError:
                pass


async def _extract_async(url: str, extra: dict | None = None) -> dict:
    return await asyncio.to_thread(_extract, url, extra)


# ---- TTL cache ---------------------------------------------------------------------

_cache: dict[str, tuple[float, object]] = {}


async def _cached(key: str, ttl: float, fn):
    now = time.monotonic()
    hit = _cache.get(key)
    if hit and hit[0] > now:
        return hit[1]
    value = await fn()
    _cache[key] = (now + ttl, value)
    return value


# ---- items ---------------------------------------------------------------------------

def _best_thumb(entry: dict) -> str | None:
    thumbs = [t for t in (entry.get("thumbnails") or []) if t.get("url")]
    if not thumbs:
        return entry.get("thumbnail") or None
    return max(thumbs, key=lambda t: t.get("width") or 0)["url"]


def _is_live(entry: dict) -> bool:
    ls = entry.get("live_status")
    if ls is not None:
        return ls == "is_live"
    return not entry.get("duration")   # flat entries without duration: live


def _channel_announce(info: dict) -> dict:
    """The uploader as the core's channel entity: ``channel_ref`` (``ch:UC…``,
    the same ref the Suscripciones grid mints) and ``channel_name``. The core
    paints the name clickable in the ficha and opens that card (owner's
    18-dic lot); what the extractor doesn't know is not announced — a name
    without a ref simply stays plain text."""
    out: dict = {}
    uc = str(info.get("channel_id") or "")
    if re.fullmatch(r"UC[\w-]{22}", uc):
        out["channel_ref"] = f"ch:{uc}"
    if name := (info.get("channel") or info.get("uploader")):
        out["channel_name"] = str(name)
    return out


def _video_item(e: dict) -> dict:
    vid = e["id"]
    dur = e.get("duration")
    try:
        dur_ms = int(float(dur) * 1000) if dur else None
    except (TypeError, ValueError):
        dur_ms = None
    item = {
        "ref": f"yt:{vid}",
        "title": e.get("title") or "(untitled)",
        "poster": _best_thumb(e) or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
        "duration_ms": dur_ms,
        "channel": e.get("channel") or e.get("uploader"),
        "live": _is_live(e),
        "html_url": f"https://www.youtube.com/watch?v={vid}",
    }
    # flat rows that already know their UC travel with the ref too: the core
    # can decorate the channel line without paying a resolve per row
    uc = str(e.get("channel_id") or "")
    if re.fullmatch(r"UC[\w-]{22}", uc):
        item["channel_ref"] = f"ch:{uc}"
    # when the row was born with a date or a view count, it travels: the
    # core paints «hace X» without paying an extraction per row. Flat tabs
    # rarely carry either — the channel card reads its tab through innertube,
    # whose rows know their own dates (see _channel_tab_page), and merges
    # the header tiles when the flat fallback answers; the TV tiles parse
    # their own text.
    up = e.get("upload_date")
    if not up and e.get("timestamp"):
        try:
            up = time.strftime("%Y%m%d", time.gmtime(float(e["timestamp"])))
        except (TypeError, ValueError):
            up = None
    if up:
        item["upload_date"] = up
    if e.get("view_count") is not None:
        item["view_count"] = e["view_count"]
    return item


# ---- search ---------------------------------------------------------------------------

def _search_url(query: str, limit: int, safe: bool) -> str:
    if safe:
        # the results page, videos-only, no uncensoring override: the PREF
        # cookie (f2=8000000) decides restricted mode.
        return (f"https://www.youtube.com/results?search_query={quote(query)}"
                f"&sp={SP_SAFE}")
    return f"ytsearch{max(limit, 5)}:{query}"


async def search_videos(query: str, limit: int) -> list[dict]:
    query = (query or "").strip()
    if not query:
        return []
    safe = _safe_on()
    want = max(limit, 5)

    async def fetch():
        extra = {"extract_flat": "in_playlist"}
        if safe:
            extra["playlistend"] = want   # the results page would keep paging
        info = await _extract_async(_search_url(query, want, safe), extra)
        entries = info.get("entries")
        if entries is None:
            entries = [info] if info.get("id") else []
        return [_video_item(e) for e in entries if e.get("id")]

    # The fetch size is part of the key: a shallow page cached under the bare
    # query would silently cap the deeper browse page that follows it (the
    # «only a handful of results» ghost in another form). yt-dlp's ytsearchN
    # paginates the real searcher — ytsearch30 answers 30 in ~1.5 s (verified
    # 2026-12-16 against a niche query), so depth is a request away; the
    # caller's limit is what decides how deep we go.
    key = f"search:{_lang()}:{int(safe)}:{query.lower()}:{want}"
    try:
        items = await _cached(key, TTL_SEARCH, fetch)
    except Exception as e:  # noqa: BLE001 — an empty search beats an explosion
        log.warning("va-yt: search %r failed: %s", query, e)
        return []
    return items[:limit]


# ---- resolve ---------------------------------------------------------------------------

def _video_id(ref: str) -> str:
    """The opaque ref is ours: ``yt:<video_id>`` (and ``ch:<channel_id>``
    for the channel cards, which are opened, never played)."""
    kind, _, vid = (ref or "").partition(":")
    if kind == "yt" and vid == "login":
        # the row a logged-out section grid leaves behind: clicking it says
        # where the login button lives instead of pretending to play
        raise LookupError(f"sin sesión de YouTube: {LOGIN_HINT}")
    if kind == "ch":
        raise LookupError("un canal no se reproduce: ábrelo y elige un vídeo")
    if kind == "pl":
        raise LookupError("una lista no se reproduce: ábrela y elige un vídeo")
    if kind != "yt" or not re.fullmatch(r"[\w-]{6,20}", vid):
        raise LookupError(f"unknown ref: {ref!r} (expected yt:<video_id>)")
    return vid


TTL_DET = 1800.0


async def _video_detail(ref: str) -> dict:
    """Card of a plain video — what the core's ficha paints (title, poster,
    synopsis). The watch extraction is the same resolve does, its own cache;
    no stream guard here: reading a card is not starting a stream."""
    vid = _video_id(ref)

    async def fetch():
        info = await _extract_async(f"https://www.youtube.com/watch?v={vid}")
        dur = int(info.get("duration") or 0)
        return {"ref": f"yt:{vid}",
                "title": info.get("title") or "(untitled)",
                "poster": _best_thumb(info)
                          or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                "description": (info.get("description") or "")[:4000] or None,
                "duration_ms": dur * 1000 or None,
                "channel": info.get("channel") or info.get("uploader"),
                # the clickable channel of the ficha (owner's 18-dic lot):
                # the core grafts the resolve's announcement, but a detail
                # that already knows the UC says it itself
                **_channel_announce(info),
                # the card's own actions (owner's 19-dic lot: the ADDs live
                # above all in the ficha). Same declaration shape as the
                # sections' mutations; they ride the same route as section
                # "detalle" (contract proposed to the core's INBOX 19-dic —
                # until the core renders them the key is simply ignored).
                "actions": [dict(m) for m in _ADD_MUTATIONS],
                "live": _is_live(info),
                "html_url": f"https://www.youtube.com/watch?v={vid}"}

    try:
        return await _cached(f"det:{vid}", TTL_DET, fetch)
    except LookupError:
        raise
    except Exception as e:  # noqa: BLE001
        raise LookupError(f"no se pudo leer el vídeo {vid}: {type(e).__name__}")


def _live_master(info: dict) -> str | None:
    """The HLS master (with its audio renditions) of a live extraction."""
    for f in (info.get("requested_formats") or []):
        mu = f.get("manifest_url") or ""
        if mu.startswith("https://"):
            return mu
    mu = info.get("manifest_url") or ""
    return mu if mu.startswith("https://") else None


def _own_master_url(vid: str, master: str, vod: bool = False,
                    subs: list | None = None, orig: str = "") -> dict:
    """A stream is served through the plugin's own HLS relay: the core's
    relay only follows the host of the resolved URL and Google's segments
    live on other *.googlevideo.com hosts. Needs VASS_PUBLIC_URL.
    ``vod`` masters get filtered to h264 variants (see _filter_master_avc1);
    ``subs`` ride the session so the relay can sidecar them as WebVTT;
    ``orig`` is the uploader's audio language, so the relay can mark that
    rendition DEFAULT (see _master_prefer_original)."""
    base = os.environ.get("VASS_PUBLIC_URL", "").rstrip("/")
    if not base:
        raise LookupError("YouTube HLS needs VASS_PUBLIC_URL to serve its relay")
    tok = secrets.token_urlsafe(12)
    subs = subs or []
    _hls_sessions[tok] = {"vid": vid, "master": master,
                          "ts": time.monotonic(), "vod": vod,
                          "orig": orig,
                          "subs": [s["url"] for s in subs]}
    for stale in [k for k, v in _hls_sessions.items()
                  if time.monotonic() - v["ts"] > TTL_HLS]:
        _hls_sessions.pop(stale, None)
    return {"url": f"{base}/api/x-yt/hls/{vid}/{tok}/master.m3u8",
            "subs": [{"index": i, "name": s["name"], "lang": s["code"],
                      "default": False,
                      "vtt": f"{base}/api/x-yt/hls/{vid}/{tok}/subs/{i}.vtt"}
                     for i, s in enumerate(subs)]}


def _vod_master(info: dict) -> str | None:
    """The HLS master of a VOD extraction (the web client's, with its audio
    renditions). This is what a browser tab actually plays — many short
    segments on Google's chunk hosts — and it's the traffic shape Google
    never throttles: the giant progressive file pulled by Range is what
    gets cut at ~3-4 MB (verified December 2026: it dies at ~20-30 s on
    web and dumb devices alike)."""
    for f in (info.get("formats") or []):
        if (f.get("protocol") or "").startswith("m3u8") and f.get("manifest_url"):
            return f["manifest_url"]
    return None


# Codec families, normalized for humans: the core's «Detalles del archivo»
# paints these labels, not the four-dot ids. Cheap: they come free with the
# formats the extraction already fetched (no probe, no extra request).
_CODEC_LABELS = {
    "avc1": "H.264", "hvc1": "H.265", "hev1": "H.265", "mp4v": "MPEG-4",
    "vp9": "VP9", "vp09": "VP9", "av01": "AV1",
    "mp4a": "AAC", "opus": "Opus", "vorbis": "Vorbis",
    "ac-3": "AC-3", "ec-3": "E-AC-3",
}
_AUDIO_CODECS = frozenset(("mp4a", "opus", "vorbis", "ac-3", "ec-3"))


def _codec_label(raw) -> str | None:
    """``'avc1.4d401f'`` → ``'H.264'``; unknown families pass through as
    their own prefix, uppercased. ``none``/empty (a video-only format's
    audio slot) is no codec at all: None."""
    raw = str(raw or "").strip().lower()
    if not raw or raw == "none":
        return None
    base = raw.split(".")[0]
    return _CODEC_LABELS.get(base, base.upper())


def _file_info(info: dict, *, master_facts: dict | None = None,
               fmt: dict | None = None) -> dict:
    """What the core's «Detalles del archivo» paints (owner's 18-dic lot):
    the file's real shape — duration, the resolutions actually offered,
    the codec families, container and size when known. Every key is
    optional and nothing is invented: an empty answer means the key is not
    announced and the core hides the section."""
    out: dict = {}
    if dur := int(info.get("duration") or 0):
        out["duration"] = dur
    if master_facts:
        if heights := master_facts.get("resolutions"):
            out["resolutions"] = sorted(heights, reverse=True)
        if vids := master_facts.get("video_codecs"):
            out["video_codec"] = " / ".join(vids)
        if auds := master_facts.get("audio_codecs"):
            out["audio_codec"] = " / ".join(auds)
        out["container"] = "hls"
    elif fmt:
        if fmt.get("height"):
            out["resolutions"] = [int(fmt["height"])]
        if vc := _codec_label(fmt.get("vcodec")):
            out["video_codec"] = vc
        if ac := _codec_label(fmt.get("acodec")):
            out["audio_codec"] = ac
        if ext := str(fmt.get("ext") or "").lower():
            out["container"] = ext
        size = fmt.get("filesize") or fmt.get("filesize_approx")
        if size:
            out["size_mb"] = round(int(size) / 1e6, 1)
    return out


def _variant_height(line: str) -> int:
    """The variant's height from its RESOLUTION= attribute; 0 when it has
    none (an unknown rung never clears a floor and never tops a ladder)."""
    m = re.search(r"RESOLUTION=(\d+)x(\d+)", line)
    return int(m.group(2)) if m else 0


def _avc1_top(lines: list[str]) -> int:
    """The tallest h264 rung of a master's STREAM-INF lines (0: no h264)."""
    return max((_variant_height(l) for l in lines if "avc1" in l), default=0)


def _variant_served(line: str, top: int) -> bool:
    """The relay's ladder rule (owner's 19-dic: the ceiling must reach the
    source, not stop at 720): EVERY h264 rung stays — 1080p included — plus
    the higher VP9/AV1 rungs above the tallest h264 (on YouTube, 1440p and
    4K exist only as VP9/AV1: verified live 19-dic against a real master —
    avc1 tops out at 1080p, vp09 carries 1440p/2160p). A device that
    cannot decode the tall rungs simply never picks them (ABR players drop
    unsupported codecs; the oven maps the FIRST variant and the floor
    keeps that one h264), but the rungs must EXIST for the ones that can.
    Only meaningful when the master has h264 at all: without a single avc1
    rung the master goes through whole (see _filter_master_avc1)."""
    if "avc1" in line:
        return True
    return _variant_height(line) > top


async def _master_facts(master: str) -> dict:
    """What the relay's master actually offers: the full ladder of heights
    (the rule of _variant_served — the core hangs its resolution selector
    on this and rides the choice back as ?q=) plus the codec families the
    served variants' CODECS= attributes name (the same variants the relay
    keeps, so the labels match what the device receives). Honest absence
    when the master won't answer: {} — no selector beats a lying one."""
    try:
        r = await _http().get(master, headers=STREAM_HEADERS)
        r.raise_for_status()
    except Exception:  # noqa: BLE001
        return {}
    inf = [s.strip() for s in r.text.splitlines()
           if s.strip().startswith("#EXT-X-STREAM-INF:")]
    if any("avc1" in s for s in inf):
        top = _avc1_top(inf)
        inf = [s for s in inf if _variant_served(s, top)]
    heights: set[int] = set()
    vids: set[str] = set()
    auds: set[str] = set()
    for s in inf:
        if h := _variant_height(s):
            heights.add(h)
        for group in re.findall(r'CODECS="([^"]+)"', s):
            for one in group.split(","):
                base = one.strip().lower().split(".")[0]
                if not base:
                    continue
                (auds if base in _AUDIO_CODECS else vids).add(
                    _CODEC_LABELS.get(base, base.upper()))
    return {"qualities": [{"q": h, "label": f"{h}p"} for h in sorted(heights)],
            "resolutions": sorted(heights),
            "video_codecs": sorted(vids), "audio_codecs": sorted(auds)}


def _filter_master_avc1(text: str, floor: int = 0) -> str:
    """VOD masters carry every codec YouTube knows (AV1, VP9, h264…). The
    dumb devices and the core's remux want h264 (avc1) for sure: keep every
    h264 rung at any height plus the taller VP9/AV1 rungs above the tallest
    h264 (see _variant_served), lowest bandwidth first (see the sort
    below), and every other line as it comes. A
    master without a single avc1 variant goes through whole — better a
    codec gamble than nothing."""
    head, pairs, cur = [], [], None
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("#EXT-X-STREAM-INF:"):
            cur = [ln]
        elif cur is not None and s and not s.startswith("#"):
            cur.append(ln)
            pairs.append(cur)
            cur = None
        else:
            head.append(ln)
    avc1 = [p for p in pairs if "avc1" in p[0]]
    if not avc1:
        return text

    def bw(p):
        m = re.search(r"BANDWIDTH=(\d+)", p[0])
        return int(m.group(1)) if m else 0

    def height(p):
        return _variant_height(p[0])
    # The old 720p ceiling is gone (owner's 19-dic lot: the ladder stopped
    # at 720 and the owner could never watch 1080). What justified it — two
    # 1080p60 variants cannibalizing the per-IP bucket (owner's field data,
    # 2026-12-15) — is answered by the serialization guard (0.4.3): one
    # YouTube stream at a time, so the ladder's tall rungs are for the one
    # player that asked for them.
    top = _avc1_top([p[0] for p in pairs])
    keep = [p for p in pairs if _variant_served(p[0], top)]
    # Lowest bitrate first. The core's oven (the mp4 remux that feeds dumb
    # devices like the Echo Show) maps the master's FIRST variant, and the
    # Show decodes to raw frames on a weak CPU: 720p30 rawvideo is beyond
    # it, 240p plays (capture-verified 2026-12-16). A smart player (hls.js,
    # the Panel's portal) ABRs on its own and does not care about the
    # order; the dumb ones take what they see first, so what they see
    # first must be something they can actually decode.
    # ``floor`` (the master URL's ?q=) lifts the entry point: the first
    # variant becomes the lowest one that clears the floor — for devices
    # with decoding headroom (Show 8, anything going through the oven that
    # is not the Show 5). The rest keeps ascending order so an ABR player
    # still sees the whole ladder; a floor nothing clears changes nothing.
    keep.sort(key=lambda p: (0 if height(p) >= floor else 1, bw(p)))
    return "\n".join(head + [ln for p in keep for ln in p]) + "\n"


def _original_lang(info: dict) -> str:
    """The uploader's own audio language. YouTube marks it in the formats
    (note «original (default)», language_preference 10; the AI dubs sit at
    -1) and repeats it top-level (``language``). '' when the video doesn't
    say — then the master is served as it comes."""
    best: tuple[int, str] | None = None
    for f in info.get("formats") or []:
        lang = str(f.get("language") or "")
        if not lang:
            continue
        if "original" in str(f.get("format_note") or "").lower():
            return lang
        lp = f.get("language_preference")
        if isinstance(lp, (int, float)) and lp > 0 and (best is None or lp > best[0]):
            best = (int(lp), lang)
    if best:
        return best[1]
    return str(info.get("language") or "").strip()


def _master_prefer_original(text: str, orig: str) -> str:
    """Mark the original-language audio rendition DEFAULT=YES and move it to
    the head of its group. A multi-language video's master marks NONE of
    its renditions default and lists the original last (verified
    2026-12-16 with c3p-DSKf3yo: 42 renditions across two groups, all
    DEFAULT=NO, Arabic first) — so a player that takes what it sees first
    (the oven's ffmpeg, dumb devices) plays the Arabic AI dub: the owner's
    «se oyó en árabe». With a real DEFAULT in every group the oven, hls.js
    and the portal all start on the uploader's voice, and the core's track
    popup still switches by forcing DEFAULT on its own pick (that machinery
    was verified to change the stream — different segment bytes per
    language — once a DEFAULT exists). No original found, or no renditions:
    the master rides untouched."""
    if not orig:
        return text
    lines = text.splitlines()
    want = orig.lower()
    want_base = want.split("-")[0]

    def is_audio(ln: str) -> bool:
        return ln.startswith("#EXT-X-MEDIA:") and "TYPE=AUDIO" in ln

    def group_of(ln: str) -> str:
        m = re.search(r'GROUP-ID="([^"]*)"', ln)
        return m.group(1) if m else ""

    def is_orig(ln: str) -> bool:
        m = re.search(r'LANGUAGE="([^"]*)"', ln)
        lang = (m.group(1) if m else "").lower()
        if lang and (lang == want or lang.split("-")[0] == want_base):
            return True
        n = re.search(r'NAME="([^"]*)"', ln)
        return bool(n and "original" in n.group(1).lower())

    def promote(run: list[str]) -> list[str]:
        """One group's renditions with the original first and DEFAULT."""
        idx = next((k for k, m in enumerate(run) if is_orig(m)), None)
        if idx is None:
            return run              # this group keeps what Google said
        line = run.pop(idx)
        line = (re.sub(r"\bDEFAULT=(YES|NO)", "DEFAULT=YES", line)
                if "DEFAULT=" in line else line + ",DEFAULT=YES")
        run.insert(0, line)
        return [re.sub(r"\bDEFAULT=YES", "DEFAULT=NO", m) if m is not line
                else m for m in run]

    # groups are contiguous runs of EXT-X-MEDIA lines (Google's own shape);
    # each run is rebuilt whole at the spot where it started
    out: list[str] = []
    promoted = False
    i = 0
    while i < len(lines):
        if not is_audio(lines[i]):
            out.append(lines[i])
            i += 1
            continue
        g = group_of(lines[i])
        run = []
        while i < len(lines) and is_audio(lines[i]) and group_of(lines[i]) == g:
            run.append(lines[i])
            i += 1
        new = promote(run)
        promoted = promoted or new is not run
        out.extend(new)
    return ("\n".join(out) + "\n") if promoted else text


def _pick_muxed(info: dict) -> dict | None:
    """The best single-file format (video *and* audio in one URL — what a
    dumb player swallows through the relay): prefer mp4 (h264+aac is what
    ExoPlayer and the Echo Show's ffmpeg digest for sure), then tbr."""
    muxed = [f for f in (info.get("formats") or [])
             if f.get("url") and f.get("vcodec", "none") != "none"
             and f.get("acodec", "none") != "none"]
    if not muxed:
        return None
    pool = [f for f in muxed if f.get("ext") == "mp4"] or muxed
    return max(pool, key=lambda f: f.get("tbr") or 0)


# Popup names for the subtitle languages a Spanish-speaking house actually
# meets: the automatic list is ~150 strong and the popup can't eat that.
_LANG_NAME = {"es": "Español", "ca": "Català", "gl": "Galego",
              "en": "English", "pt": "Português", "fr": "Français",
              "de": "Deutsch", "it": "Italiano"}


def _subs_of(info: dict) -> list[dict]:
    """The honest subtitle list: manual tracks first, then the automatic
    ones worth showing (the video's own language, the search language,
    English). Only tracks with a vtt format: that's what a <track> element
    digests, and the relay can sidecar. ``[]`` when the video truly has no
    subtitles — announcing nothing is the honest answer then."""
    out: list[dict] = []
    seen: set[str] = set()

    def add(code: str, fmts: list, auto: bool):
        if code in seen:
            return
        vtt = next((f for f in fmts or []
                    if f.get("ext") == "vtt" and f.get("url")), None)
        if not vtt:
            return
        seen.add(code)
        base = _LANG_NAME.get(code.split("-")[0], vtt.get("name") or code)
        out.append({"code": code, "name": f"Auto · {base}" if auto else base,
                    "url": vtt["url"]})

    for code, fmts in (info.get("subtitles") or {}).items():
        add(code, fmts, auto=False)
    want = {str(info.get("language") or "").split("-")[0],
            _lang().split("-")[0], "en"}
    want.discard("")
    for code, fmts in (info.get("automatic_captions") or {}).items():
        if code.split("-")[0] in want:
            add(code, fmts, auto=True)
    return out[:6]


# ---- VOD relay -----------------------------------------------------------------
# googlevideo demands a *bounded* Range: a plain GET or an open-ended
# ``bytes=0-`` gets a 403 (verified December 2026). ffmpeg (Echo Show) and
# ExoPlayer (Panel) ask for exactly that, and the core's relay forwards the
# device's Range verbatim — so VOD is resolved to our own endpoint, which
# normalizes the range and carries the UA/Referer the device can't.

_vod_sessions: dict[str, dict] = {}   # tok → {vid, url, size, ts}


def _own_vod_url(vid: str, f: dict, subs: list | None = None,
                 duration: int = 0) -> dict:
    base = os.environ.get("VASS_PUBLIC_URL", "").rstrip("/")
    if not base:
        # no public URL to build the relay on: hand the origin URL with its
        # headers (the core's relay pipes them; only players that send
        # bounded ranges will be happy — the browser does). Without a URL of
        # our own there's no subs sidecar either: announce no subs.
        return {"url": f["url"], "headers": dict(STREAM_HEADERS)}
    ext = re.sub(r"[^a-z0-9]", "", str(f.get("ext") or "mp4").lower()) or "mp4"
    # no f.get("filesize") here: yt-dlp's figure can be a few KB off the real
    # URL (verified: 89478459 vs 89473532) and an end past the truth is a
    # fresh 403. The endpoint probes the real size once (bytes=0-0).
    tok = secrets.token_urlsafe(12)
    subs = subs or []
    _vod_sessions[tok] = {"vid": vid, "url": f["url"], "size": None,
                          "ts": time.monotonic(), "duration": duration,
                          "subs": [s["url"] for s in subs]}
    for stale in [k for k, v in _vod_sessions.items()
                  if time.monotonic() - v["ts"] > TTL_HLS]:
        _vod_sessions.pop(stale, None)
    return {"url": f"{base}/api/x-yt/vod/{vid}/{tok}/media.{ext}",
            "headers": {},
            "subs": [{"index": i, "name": s["name"], "lang": s["code"],
                      "default": False,
                      "vtt": f"{base}/api/x-yt/vod/{vid}/{tok}/subs/{i}.vtt"}
                     for i, s in enumerate(subs)]}


# A whole-file request has to be stitched from chunked upstream fetches:
# googlevideo 403s a Range whose span passes ~3-4 MB (verified December
# 2026: 3MB answers, 5MB doesn't — it even broke yt-dlp's own 10 MB default
# chunk), and it 403s open-ended ranges outright. 2 MB keeps a safe margin.
# The stitching paces itself to the stream (see _pace_sleep): the relay's
# footprint must look like a browser tab watching the video, not like a
# download.
VOD_CHUNK = 2 * 1024 * 1024


def _pace_sleep(ent: dict) -> float:
    """Seconds between upstream chunks: ~2x the stream's own bitrate. A
    greedy ffmpeg pulls the relay at full speed and Google's per-IP bucket
    punishes that burst (verified December 2026: ~4 MB at 2 MB/s and the
    origin 403s for minutes); at 2x the bitrate the device's buffer still
    fills faster than it drains while the traffic stays browser-shaped.
    Unknown size/duration: a patient 1 s."""
    dur, size = ent.get("duration") or 0, ent.get("size") or 0
    if dur <= 0 or size <= 0:
        return 1.0
    return max(1.0, min(30.0, VOD_CHUNK / (size / dur * 2)))

_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)$")


def _bounded_range(header: str | None, size: int) -> tuple[int, int]:
    """(start, end) inclusive for the origin, from the device's Range (or
    the whole file when it sent none / an open-ended / a suffix one)."""
    m = _RANGE_RE.fullmatch((header or "").strip())
    start_s, end_s = m.groups() if m else ("", "")
    if start_s and end_s:
        s, e = int(start_s), int(end_s)
    elif start_s:                       # bytes=start-
        s, e = int(start_s), size - 1
    elif end_s:                         # bytes=-N (last N bytes)
        s, e = max(0, size - int(end_s)), size - 1
    else:                               # no Range: the whole file
        s, e = 0, size - 1
    return min(s, max(size - 1, 0)), min(e, size - 1)


def _range_is_bounded(header: str | None) -> bool:
    m = _RANGE_RE.fullmatch((header or "").strip()) if header else None
    return bool(m and m.group(1) and m.group(2))


async def _probe_size(url: str) -> int | None:
    """Total size of a googlevideo file: one byte is enough (Content-Range)."""
    try:
        r = await _http().get(url, headers={**STREAM_HEADERS,
                                            "Range": "bytes=0-0"})
        m = re.search(r"/(\d+)\s*$", r.headers.get("content-range") or "")
        if m:
            return int(m.group(1))
        cl = r.headers.get("content-length") or ""
        return int(cl) if r.status_code == 200 and cl.isdigit() else None
    except Exception:  # noqa: BLE001
        return None


def _busy_vid() -> str | None:
    """The vid of the session currently streaming to somebody (segment
    traffic inside ACTIVE_WINDOW), or None when nobody is playing."""
    now = time.monotonic()
    for ent in list(_hls_sessions.values()) + list(_vod_sessions.values()):
        if now - ent.get("last", ent["ts"]) < ACTIVE_WINDOW:
            return ent["vid"]
    return None


def _guard_one_stream(vid: str) -> None:
    """Owner's rule (2026-12-16): never serve a second YouTube while one is
    playing — the bucket is per-IP and two streams kill each other (the
    frozen Echo and the dead Panel of the gauntlet). Relaunching the SAME
    video is let through once its traffic has been quiet for STALE_RELAUNCH
    seconds: that's the core's autoheal or a hot swap, the old stream is
    already dying."""
    if _busy_vid() is None:
        return
    now = time.monotonic()
    same = [now - ent.get("last", ent["ts"])
            for ent in list(_hls_sessions.values()) + list(_vod_sessions.values())
            if ent["vid"] == vid]
    if same and min(same) >= STALE_RELAUNCH:
        return
    raise LookupError("ya hay otro vídeo de YouTube sonando en otra pantalla: "
                      "esta casa solo puede ver un YouTube a la vez "
                      "(Google limita el vídeo directo por IP)")


# ---- mark as watched (the owner's 18-dic lot: what VA plays, YouTube knows) ---------
# The setting rides the plugin config (manifest: sync_watched, default on).
# The wire is the TV app's own playback bookkeeping, proven live 2026-12-18
# (a 10 % history tile moved to 100 %): /player with the DOWNGRADED TV client
# (TVHTML5 5.x + old Cobalt UA — the only TV client that answers with
# playbackTracking without a living-room BotGuard poToken; the 7.x one goes
# UNPLAYABLE and keeps it home) mints the account-bound session (ei/vm/of),
# then a playback ping (a lone watchtime ping is silently ignored) and a
# watchtime ping with final=1 record the view. The stats server answers 204
# whether the ping was credited or dropped, so the history itself is the
# only honest proof. It is idempotent (re-marking a watched video is a
# no-op) and it is fire-and-forget: a sync failure must never break a play,
# so every path here is silent by design — the play answer never waits for
# it and never carries its failure.

_WATCHED_TTL = 6 * 3600.0    # one mark per video per window (replays repeat)
_recent_watched: dict[str, float] = {}
_watched_tasks: set = set()   # keep task refs alive (GC drops pending tasks)

# TVHTML5 5.x "downgraded" (shape from SmartTubeIOS's watch-history client):
# needs no poToken and its /player answer carries playbackTracking.
_TV_DOWNGRADED = {"clientName": "TVHTML5", "clientVersion": "5.20260901"}
_TV_DOWNGRADED_UA = ("Mozilla/5.0 (DirectFB; Linux x86_64) Cobalt/4.13031-qa"
                     " (unlike Gecko) Starboard/1")
_TV_COBALT_UA = ("Mozilla/5.0 (ChromiumStylePlatform) Cobalt/25.lts.30.1034943"
                 "-gold (unlike Gecko), Unknown_TV_Unknown_0/Unknown "
                 "(Unknown, Unknown)")
_CPN_ALPHABET = ("abcdefghijklmnopqrstuvwxyz"
                 "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_")


def _sync_watched_on() -> bool:
    """Default ON: the owner asked for the sync; 'off' (or no/false) keeps
    plays private from the account."""
    v = ("on" if _cfg().get("sync_watched") in (None, "")
           else str(_cfg().get("sync_watched")).strip().lower())
    return v not in ("0", "off", "false", "no", "nada")


async def _mark_watched(vid: str) -> None:
    at = await _access_token()
    if not at:
        return
    nonce = "".join(secrets.choice(_CPN_ALPHABET) for _ in range(16))
    client = dict(_TV_DOWNGRADED, clientScreen="WATCH",
                  userAgent=_TV_DOWNGRADED_UA)
    if hl := _yt_lang():
        client["hl"] = hl
    body = {"context": {"client": client}, "videoId": vid,
            "racyCheckOk": True, "contentCheckOk": True, "cpn": nonce,
            "playbackContext": {"contentPlaybackContext": {
                "html5Preference": "HTML5_PREF_WANTS",
                "signatureTimestamp": int(time.strftime("%Y%m%d"))}}}
    hdr = {"Authorization": f"Bearer {at}",
           "X-Youtube-Client-Name": "7",
           "X-Youtube-Client-Version": _TV_DOWNGRADED["clientVersion"],
           "Content-Type": "application/json",
           "User-Agent": _TV_DOWNGRADED_UA,
           "Referer": "https://www.youtube.com/tv"}
    r = await _http().post(_INNERTUBE_PLAYER, json=body, headers=hdr)
    data = r.json() if r.status_code == 200 else {}
    pt = data.get("playbackTracking") or {}
    vd = (data.get("responseContext") or {}).get("visitorData") or ""
    if not pt and vd:
        # the visitor session the first answer handed out is what binds the
        # tracking to the account: ask once more carrying it
        client["visitorData"] = vd
        hdr["X-Goog-Visitor-Id"] = vd
        r = await _http().post(_INNERTUBE_PLAYER, json=body, headers=hdr)
        data = r.json() if r.status_code == 200 else {}
        pt = data.get("playbackTracking") or {}
    q = parse_qs(urlparse(((pt.get("videostatsWatchtimeUrl") or {})
                           .get("baseUrl") or "")).query)
    trio = {k: (q.get(k) or [""])[0] for k in ("ei", "vm", "of")}
    if not all(trio.values()):
        # no session in the answer: the stats server would swallow the ping
        log.debug("va-yt: mark-watched yt:%s → player answer carries no "
                  "session, mark skipped", vid)
        return
    raw = (data.get("videoDetails") or {}).get("lengthSeconds") or ""
    dur = float(raw) if str(raw).isdigit() else 1.5   # yt-dlp's honest dummy
    end = f"{max(dur - 1.0, 0.0):.3f}"
    ping = {"ns": "yt", "ver": "2", "docid": vid, "cpn": nonce,
            "len": f"{dur:.3f}", **trio}
    phdr = {"Authorization": f"Bearer {at}", "User-Agent": _TV_COBALT_UA,
            "Referer": "https://www.youtube.com/tv",
            "X-Goog-Visitor-Id": vd}
    # playback first: a lone watchtime ping is silently ignored
    await _http().get("https://www.youtube.com/api/stats/playback",
                      params={**ping, "cmt": end, "final": "1"},
                      headers=phdr)
    r = await _http().get("https://www.youtube.com/api/stats/watchtime",
                          params={**ping, "st": end, "et": end,
                                  "cmt": end, "final": "1"},
                          headers=phdr)
    log.debug("va-yt: mark-watched yt:%s → stats %d", vid, r.status_code)


def _watched_done(task) -> None:
    _watched_tasks.discard(task)
    if (exc := task.exception()) is not None:
        # silent by contract: the play already happened; the mark rides
        # the next replay if this one's network died
        log.debug("va-yt: mark-watched sync failed (harmless): %s", exc)


def _sync_mark_watched(vid: str) -> None:
    """Fire-and-forget the mark. Never raises, never blocks the play."""
    if not _sync_watched_on():
        return
    now = time.time()
    if now - _recent_watched.get(vid, 0.0) < _WATCHED_TTL:
        return
    _recent_watched[vid] = now
    if len(_recent_watched) > 1000:   # a house never watches 1000 in 6 h
        for k in sorted(_recent_watched, key=_recent_watched.get)[:500]:
            _recent_watched.pop(k, None)
    try:
        task = asyncio.create_task(_mark_watched(vid))
    except RuntimeError:              # no loop: nobody to ask
        return
    _watched_tasks.add(task)
    task.add_done_callback(_watched_done)


async def resolve_ref(ref: str) -> dict:
    """``yt:<video_id>`` → {"url", "headers"} plus what the core shows on the
    device (``title``, ``thumb``, ``duration``) and, for VOD, the honest
    ``tracks``. Best progressive mp4 for VOD, the HLS master (via the plugin
    relay) for live."""
    vid = _video_id(ref)

    async def fetch():
        _guard_one_stream(vid)   # one YouTube at a time (owner's rule)
        watch = f"https://www.youtube.com/watch?v={vid}"
        info = await _extract_async(watch)
        meta = {"title": info.get("title") or "",
                "thumb": _best_thumb(info)
                         or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                "duration": int(info.get("duration") or 0),
                # the core paints it in the ficha (owner's lot-2 ask): the
                # watch page's own description, capped so a mega-essay
                # doesn't bloat the play answer.
                "description": (info.get("description") or "")[:4000] or None,
                # the uploader as a clickable channel (owner's 18-dic lot):
                # the UC is in the extraction, so every video — search,
                # section, suggested, trailer — can open its channel card
                **_channel_announce(info)}
        if _is_live(info) or info.get("is_live"):
            master = _live_master(info)
            if master:
                # the live's own title and poster: the TV row and the device
                # show what is actually on air, not a bare "yt:…"
                res = _own_master_url(vid, master)
                # a live has no duration and its ladder stays unread (the
                # master is not fetched here): the honest file card says
                # what it is — a live HLS stream — and nothing more
                return {"url": res["url"], "headers": {}, **meta,
                        "file": {"live": True, "container": "hls"}}
        if os.environ.get("VASS_PUBLIC_URL"):
            # VOD goes HLS-first when the extractor hands out a master:
            # short segments at browser pace, which is the shape Google
            # doesn't throttle. The stitched progressive mp4 below stays as
            # the fallback for videos without HLS.
            master = _vod_master(info)
            if master:
                res = _own_master_url(vid, master, vod=True,
                                      subs=_subs_of(info),
                                      orig=_original_lang(info))
                facts = await _master_facts(master)
                quals = facts.get("qualities") or []
                file_info = _file_info(info, master_facts=facts)
                return {"url": res["url"], "headers": {},
                        "subs": res["subs"], **meta,
                        **({"qualities": quals} if quals else {}),
                        **({"file": file_info} if file_info else {})}
        f = _pick_muxed(info)
        if f is None:
            # the default clients stopped giving progressive formats for
            # some videos (yt-dlp 2026.12.12): android_vr still does. The
            # retry is for the format URL only: metadata and subs stay with
            # the first (web client) answer, which carries them.
            vr = await _extract_async(watch, dict(VR_OPTS))
            f = _pick_muxed(vr)
        if f and f.get("url"):
            res = _own_vod_url(vid, f, _subs_of(info), meta["duration"])
            # the contract's announcement (docs/plugins.md): top-level
            # audio/subs lists. Honest: a progressive file carries exactly
            # one muxed audio (the popup shows it, no options to invent);
            # the subs ride as sidecar VTT through the relay — the web
            # mounts them, dumb players can't display sidecar subs.
            res["audio"] = [{"index": 0, "name": "Original", "lang": "",
                             "default": True}]
            res["subs"] = res.get("subs") or []
            file_info = _file_info(info, fmt=f)
            return {**res, **meta,
                    **({"file": file_info} if file_info else {})}
        raise LookupError(f"yt:{vid} has no playable single stream")

    try:
        res = await _cached(f"res:{vid}", TTL_RESOLVE, fetch)
    except LookupError:
        raise
    except Exception as e:  # noqa: BLE001 — surface as a clean failure
        log.warning("va-yt: resolve %s failed: %s", ref, e)
        raise LookupError(f"could not resolve {ref}: {e}") from e
    # the play happened: quietly tell YouTube it was watched (setting,
    # default on). Fire-and-forget: its failure never touches this answer.
    _sync_mark_watched(vid)
    return res


# ---- live channels -----------------------------------------------------------------------

async def _live_of_channel(url: str) -> list[dict]:
    """The current live streams of one channel (flat /streams tab)."""
    info = await _extract_async(url, {"extract_flat": "in_playlist",
                                       "playlistend": 10})
    chan = info.get("channel") or info.get("title") or url
    avatar = _best_thumb(info)
    out = []
    for e in (info.get("entries") or []):
        if not e.get("id") or not _is_live(e):
            continue
        label = e.get("channel") or chan
        title = e.get("title") or "(live)"
        out.append({
            "ref": f"yt:{e['id']}",
            "title": f"{label} · {title}" if title != label else label,
            "poster": _best_thumb(e) or avatar \
                or f"https://i.ytimg.com/vi/{e['id']}/hqdefault.jpg",
            "channel": label,
            "live": True,
            # no EPG: the "now" is the live's own title (contract)
            "epg": {"now": {"titulo": title}, "next": None},
        })
        if len(out) >= 4:      # a channel rarely airs more; the grid says enough
            break
    return out


async def live_items() -> list[dict]:
    urls = _channels_cfg()
    if not urls:
        return []

    async def fetch():
        groups = await asyncio.gather(
            *(_live_of_channel(u) for u in urls), return_exceptions=True)
        out, seen = [], set()
        for g in groups:
            if isinstance(g, Exception):
                log.debug("va-yt: live channel unavailable: %s", g)
                continue
            for it in g:
                if it["ref"] not in seen:
                    seen.add(it["ref"])
                    out.append(it)
        return out

    try:
        return await _cached("live:all", TTL_LIVE, fetch)
    except Exception as e:  # noqa: BLE001
        log.warning("va-yt: live listing failed: %s", e)
        return []


# ---- account sections (need the login) ------------------------------------------------

TTL_FEED = 300.0   # a personal feed: 5 min — fresh enough, kind to the account


def _login_item(section: str) -> dict:
    """The one honest answer a section has without a session: the browse
    contract is items-only, so the hint travels as a row that points at the
    login button (and resolving it says the same thing)."""
    return {"ref": "yt:login",
            "title": f"{section} — {LOGIN_HINT}",
            "live": False}


def _filter_words(items: list[dict], query: str | None) -> list[dict]:
    q = (query or "").strip().lower()
    if not q:
        return items
    words = q.split()
    return [it for it in items
            if all(w in f"{it.get('channel') or ''} {it['title']}".lower()
                   for w in words)]


async def _feed_items(url: str) -> list[dict]:
    """One account feed as flat items (5-min cache). The feeds are yt-dlp's
    own tab pages — subscriptions, watch-later, history, recommended —
    extracted with the session's cookiefile, so they show what a signed-in
    tab shows."""
    async def fetch():
        await _ensure_cookies()
        info = await _extract_async(url, {"extract_flat": "in_playlist",
                                           "playlistend": 100})
        return [_video_item(e) for e in (info.get("entries") or [])
                if e and e.get("id")]

    try:
        return await _cached(f"feed:{url}", TTL_FEED, fetch)
    except Exception as e:  # noqa: BLE001 — a dead feed contributes nothing
        log.warning("va-yt: feed %s failed: %s", url, e)
        return []


# ---- innertube: the TV path (the token authenticates where cookies used to) ----------
# Google killed the get_cookies exchange: the owner's first real login (code
# HBF-KXR-PWC) proved the endpoint now answers the TV token with a consent
# redirect and visitor crumbs, never a session. The TV app itself, though,
# still reads its personal feeds through innertube browse with the very same
# device-flow token as the TVHTML5 client — so that's what the account feeds
# ride now. The yt-dlp tab-page path stays as the fallback for whoever brings
# their own browser cookies.

_INNERTUBE_BROWSE = "https://www.youtube.com/youtubei/v1/browse"
# The watch-page endpoint: reads the like button (and the unlike
# verification). The mark-watched it pretends to take (isVideoWatched)
# is a read in practice with the TV bearer — the real wire is below
# _mark_watched: /player + the stats pings.
_INNERTUBE_NEXT = "https://www.youtube.com/youtubei/v1/next"
_INNERTUBE_PLAYER = "https://www.youtube.com/youtubei/v1/player"
# The unlike action the TV client itself uses (probed 18-dic: 200 JSON with
# a {target:{videoId}} body; a fake id is an idempotent no-op).
_INNERTUBE_REMOVELIKE = "https://www.youtube.com/youtubei/v1/like/removelike"
# The like side of the same pair (probed 19-dic with the TV bearer: a fake
# id is a 400 INVALID_ARGUMENT — the endpoint is live and validates).
_INNERTUBE_LIKE = "https://www.youtube.com/youtubei/v1/like/like"
# The feedback sink: the TV history tiles carry their own remove-from-
# history command as a feedbackEndpoint token (15/15 tiles of a live
# FEhistory page, probed 19-dic — the tile's own toast reads «Se ha
# eliminado este elemento de tu historial»). POSTing the token here is
# exactly what the web's «Quitar del historial» button does; a garbage
# token answers 200 with isProcessed:false (honest no-op).
_INNERTUBE_FEEDBACK = "https://www.youtube.com/youtubei/v1/feedback"
# The playlist editor (probed 18-dic: the route answers JSON on this API —
# a fake setVideoId is a 400 on its merits, not a 404 dead path). Removing
# from watch-later is ACTION_REMOVE_VIDEO with the row's own setVideoId
# (live round-trip 19-dic: STATUS_SUCCEEDED and the row gone from VLWL);
# adding is ACTION_ADD_VIDEO with **addedVideoId** — the exact payload the
# TV history tiles' own menu carries (19-dic: with ``videoId`` the endpoint
# answers STATUS_SUCCEEDED and adds nothing — a silent no-op; with
# ``addedVideoId`` the video enters WL, live-proven round-trip).
_INNERTUBE_EDIT_PLAYLIST = ("https://www.youtube.com/youtubei/v1/"
                            "browse/edit_playlist")
_TV_CLIENT = {"clientName": "TVHTML5", "clientVersion": "7.20250110.00.00"}


def _tile_item(t: dict) -> dict | None:
    """One TVHTML5 tile as an item in the usual shape; None when it isn't a
    plain playable video."""
    oc = t.get("onSelectCommand") or {}
    # shorts ride a reelWatchEndpoint instead of a watchEndpoint: same
    # videoId, same plain yt: ref (they play like any other video)
    vid = ((oc.get("watchEndpoint") or {}).get("videoId")
           or (oc.get("reelWatchEndpoint") or {}).get("videoId"))
    meta = ((t.get("metadata") or {}).get("tileMetadataRenderer") or {})
    title = ((meta.get("title") or {}).get("simpleText") or "").strip()
    if not vid or not title:
        return None
    item: dict = {"ref": f"yt:{vid}", "title": title, "live": False,
                  "poster": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                  "html_url": f"https://www.youtube.com/watch?v={vid}"}
    header = ((t.get("header") or {}).get("tileHeaderRenderer") or {})
    for th in header.get("thumbnails") or []:
        if th.get("url"):
            item["poster"] = th["url"]
            break
    for ov in header.get("thumbnailOverlays") or []:
        if ot := ov.get("thumbnailOverlayTimeStatusRenderer"):
            txt = ((ot.get("text") or {}).get("simpleText") or "").strip()
            if txt.upper() == "LIVE":
                item["live"] = True
            elif ":" in txt:
                parts = txt.split(":")
                try:
                    secs = int(parts[-1]) + int(parts[-2]) * 60
                    if len(parts) == 3:
                        secs += int(parts[0]) * 3600
                    item["duration_ms"] = secs * 1000
                except ValueError:
                    pass
    lines = meta.get("lines") or []
    texts: list[str] = []
    for ln in lines:
        items = ((ln.get("lineRenderer") or {}).get("items") or [])
        for it in items:
            t = ((it.get("lineItemRenderer") or {}).get("text") or {})
            texts.append("".join(r.get("text", "") for r in t.get("runs") or [])
                         or t.get("simpleText") or "")
    if texts:
        chan = texts[0]
        if chan:
            item["channel"] = chan
    # the metadata words («152 K visualizaciones · • · hace 5 días») carry
    # the tile's own views and date — the same reader the channel grid
    # uses, so every feed row says what the tile says and nothing more
    views, up, _win = _row_views_date(texts)
    if views is not None:
        item["view_count"] = views
    if up:
        item["upload_date"] = up
    return item


def _innertube_tiles(payload) -> list[dict]:
    """Every playable tile in a browse payload, in the order they appear
    (the TV payloads nest shelves and sections in ways that shift between
    versions: walk for the shape, don't chase the path). Ad slots are not
    suggestions: the home feed carries adSlotRenderers and their tiles
    never ride the row."""
    out: list[dict] = []
    seen: set[str] = set()

    def walk(o):
        if isinstance(o, dict):
            if "adSlotRenderer" in o:
                return
            if t := o.get("tileRenderer"):
                it = _tile_item(t)
                if it and it["ref"] not in seen:
                    seen.add(it["ref"])
                    out.append(it)
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(payload)
    return out


def _tile_progress(payload) -> dict:
    """ref → percentDurationWatched for every tile carrying the TV client's
    resume overlay (probed live 18-dic: FEhistory tiles say e.g. 10 — the
    video is half-watched). This is the «Continuar viendo» signal: YouTube
    itself marks which rows it would resume — and how far in they are."""
    out: dict = {}

    def walk(o):
        if isinstance(o, dict):
            if t := o.get("tileRenderer"):
                oc = t.get("onSelectCommand") or {}
                vid = ((oc.get("watchEndpoint") or {}).get("videoId")
                       or (oc.get("reelWatchEndpoint") or {}).get("videoId"))
                if vid:
                    header = ((t.get("header") or {})
                              .get("tileHeaderRenderer") or {})
                    for ov in header.get("thumbnailOverlays") or []:
                        if r := ov.get("thumbnailOverlayResumePlaybackRenderer"):
                            pct = r.get("percentDurationWatched")
                            if isinstance(pct, int):
                                out[f"yt:{vid}"] = pct
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(payload)
    return out


def _announce_progress(items: list[dict], prog: dict) -> None:
    """Put YouTube's own resume mark on the rows that carry it (in place).
    ``progress_pct`` is the tile's percentDurationWatched verbatim — the
    number YouTube itself would paint on its resume bar, never our math.
    ``resume_seconds`` rides along only when the tile also states the
    duration: pct × duration is exactly where YouTube resumes, so it is a
    restatement, not an invention. A row without the mark gets nothing:
    no progress known, no mark — the core paints no bar and plays from 0."""
    for it in items:
        pct = prog.get(it["ref"])
        if pct is None:
            continue
        it["progress_pct"] = pct
        dur_ms = it.get("duration_ms")
        if dur_ms:
            it["resume_seconds"] = round(pct / 100.0 * dur_ms / 1000.0)


def _tile_set_video_ids(payload) -> dict:
    """videoId → playlist setVideoId for every row that carries one. The
    watch-later page hides it (as always with innertube) inside the tile's
    own long-press menu — a playlistEditEndpoint whose actions remove THIS
    video (probed live 18-dic on VLWL) — so the walk is per tile: the
    tile's videoId owns the setVideoIds found inside it. It is the id
    browse/edit_playlist actually removes by."""
    out: dict = {}

    def walk(o):
        if isinstance(o, dict):
            if t := o.get("tileRenderer"):
                oc = t.get("onSelectCommand") or {}
                vid = ((oc.get("watchEndpoint") or {}).get("videoId")
                       or (oc.get("reelWatchEndpoint") or {}).get("videoId"))
                if vid and vid not in out:
                    svs: list = []
                    _walk_key(t, "playlistSetVideoId", svs)
                    _walk_key(t, "setVideoId", svs)
                    for sv in svs:
                        if isinstance(sv, str) and sv:
                            out[vid] = sv
                            break
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(payload)
    return out


def _tile_feedback_tokens(payload) -> dict:
    """videoId → feedbackToken for every tile that carries one. The TV
    history tiles hide their own «Quitar del historial» command as a
    feedbackEndpoint inside the tile's menu (15/15 tiles of a live
    FEhistory page, probed 19-dic; the tile's toast: «Se ha eliminado
    este elemento de tu historial») — POSTing the token to /feedback is
    the removal itself. Walk per tile so each token is owned by the video
    whose tile carries it."""
    out: dict = {}
    tiles: list = []
    _walk_key(payload, "tileRenderer", tiles)
    for t in tiles:
        vids: list = []
        _walk_key(t, "videoId", vids)
        toks: list = []
        _walk_key(t, "feedbackEndpoint", toks)
        tok = next((x.get("feedbackToken") for x in toks
                    if isinstance(x, dict) and x.get("feedbackToken")), None)
        vid = next((str(v) for v in vids if isinstance(v, str)), "")
        if vid and tok:
            out.setdefault(vid, str(tok))
    return out


async def _innertube_payload(browse_id: str) -> dict | None:
    """One TV-client browse, raw (5-min cache), authenticated with the
    device-flow token. None when there's no session or Google says no —
    a dead feed contributes nothing, never an exception."""
    at = await _access_token()
    if not at:
        return None

    async def fetch():
        client = dict(_TV_CLIENT)
        if hl := _yt_lang():       # the TV browse answers in the house
            client["hl"] = hl      # language too (Sugeridos in English was hl=en)
        r = await _http().post(
            _INNERTUBE_BROWSE,
            json={"context": {"client": client}, "browseId": browse_id},
            headers={"Authorization": f"Bearer {at}",
                     "X-Youtube-Client-Name": "7",
                     "X-Youtube-Client-Version": _TV_CLIENT["clientVersion"],
                     "User-Agent": UA})
        if r.status_code != 200:
            log.warning("va-yt: innertube %s → HTTP %d", browse_id, r.status_code)
            return None
        return r.json()

    try:
        return await _cached(f"itube:{browse_id}", TTL_FEED, fetch)
    except Exception as e:  # noqa: BLE001
        log.warning("va-yt: innertube %s failed: %s", browse_id, e)
        return None


async def _innertube_browse(browse_id: str) -> list[dict]:
    """One TV-client browse as flat video items (the tiles)."""
    payload = await _innertube_payload(browse_id)
    return _innertube_tiles(payload) if payload else []


def _tv_promo_text(payload: dict) -> str | None:
    """The promo an empty TV surface shows, in YouTube's own words (the
    podcast library with nothing saved is the case that says it)."""
    promos: list = []
    _walk_key(payload, "genericPromoRenderer", promos)
    for p in promos:
        runs = ((p.get("bodyText") or {}).get("runs") or [])
        if txt := "".join(str(r.get("text") or "") for r in runs).strip():
            return txt
    return None


async def _tv_feed_page(bid: str, page: int) -> dict:
    """One page of a personal TV feed: {"items": tiles, "token": next,
    "promo": promo text when the surface is empty}. Page 0 browses the
    feed with the account's bearer; page N replays the token page N-1
    left behind — YouTube's own pagination, so «cargar más» costs one
    request per page and brings the feed's real next videos. Raises when
    the feed won't answer: the caller decides what silence looks like."""
    async def fetch():
        if page == 0:
            body: dict = {"browseId": bid}
        else:
            prev = await _tv_feed_page(bid, page - 1)
            if not prev.get("token"):
                raise LookupError(f"{bid} has no deeper page")
            body = {"continuation": prev["token"]}
        at = await _access_token()
        if not at:
            raise LookupError("sin sesión de YouTube")
        client = dict(_TV_CLIENT)
        if hl := _yt_lang():
            client["hl"] = hl
        try:
            r = await _http().post(
                _INNERTUBE_BROWSE,
                json={"context": {"client": client}, **body},
                headers={"Authorization": f"Bearer {at}",
                         "X-Youtube-Client-Name": "7",
                         "X-Youtube-Client-Version": _TV_CLIENT["clientVersion"],
                         "Content-Type": "application/json", "User-Agent": UA})
        except Exception as e:  # noqa: BLE001 — a dead network is an answer:
            raise LookupError(f"tv feed {bid}: {type(e).__name__}") from e
        if r.status_code != 200:
            raise LookupError(f"tv feed {bid} page {page} → HTTP {r.status_code}")
        payload = r.json()
        conts: list = []
        _walk_key(payload, "nextContinuationData", conts)
        token = next((str(c["continuation"]) for c in conts
                      if isinstance(c, dict) and c.get("continuation")), None)
        items = _innertube_tiles(payload)
        prog = _tile_progress(payload)
        _announce_progress(items, prog)
        return {"items": items, "token": token,
                "progress": prog,
                "setvids": _tile_set_video_ids(payload),
                "feedbacks": _tile_feedback_tokens(payload),
                "promo": _tv_promo_text(payload) if page == 0 else None}

    return await _cached(f"tvfeed:{bid}:{page}", TTL_FEED, fetch)


async def _tv_feed_pages(bid: str, pages: int) -> list[dict]:
    """The first `pages` pages of a TV feed, in order, deduplicated; a
    page that won't answer (or none left) simply ends the walk."""
    out: list[dict] = []
    seen: set[str] = set()
    for p in range(max(1, pages)):
        try:
            pg = await _tv_feed_page(bid, p)
        except LookupError as e:
            log.debug("va-yt: tv feed %s page %d: %s", bid, p, e)
            break
        for it in pg["items"]:
            if it["ref"] not in seen:
                seen.add(it["ref"])
                out.append(it)
        if not pg.get("token"):
            break
    return out


# ---- the deep walk (the history's real bottom) --------------------------------
# A capped walk was the Historial bug (18-dic): the owner has thousands of
# watched videos and the 8-page ceiling stopped the section dead at ~181.
# The feed has a real bottom — when the history runs out, the last page
# answers WITHOUT a continuation token — so the honest walk is page by page
# until the feed itself says stop, or until the caller's window is filled.
#
# The walk is cumulative and cached (per account, short TTL): «cargar más»
# continues from the stored cursor — one request per new page, the tokens
# riding the per-page cache like the channel tab's — and never re-walks
# from zero while the scroll is alive. When the cache ages out the next
# call rebuilds from page 0: that is also the honest moment for freshly
# watched videos to ride at the head of the list.
#
# Dedup is GLOBAL over the walk and keeps the FIRST occurrence: the feed
# is newest-first, so a video's first appearance is its most recent watch.
# YouTube's history repeats a video per viewing session; the owner asked
# for «mi historial», a useful list — the repeats collapse into that one
# most-recent row (per-page dedup would show the same video again deeper
# down, which is what the owner does NOT want).

TV_WALK_TTL = 300.0        # the scroll session: fresh while the owner scrolls
_TV_WALK_CEILING = 2000    # pages per walk: a runaway tripwire, not a real
                           # limit — the owner's history alone is past 5400
                           # rows (measured 18-dic), and no one scrolls that
                           # far; if a feed ever fans out forever, stop honest

_tv_walks: dict[str, dict] = {}      # bid:account → walk state
_tv_walk_locks: dict[str, asyncio.Lock] = {}


async def _tv_feed_walk(bid: str, need: int) -> list[dict]:
    """The feed's videos, deduplicated, walked page by page through the
    continuation chain until `need` unique ones are in hand or the feed
    says stop. Cumulative across calls (see the block above): a page that
    won't answer ends the walk as honestly as a missing token does."""
    key = f"{bid}:{(_active_account() or {}).get('id') or '-'}"
    lock = _tv_walk_locks.setdefault(key, asyncio.Lock())
    async with lock:
        st = _tv_walks.get(key)
        if not st or st["ts"] + TV_WALK_TTL < time.monotonic():
            st = {"items": [], "seen": set(), "page": 0, "done": False}
            _tv_walks[key] = st
        st["ts"] = time.monotonic()   # scrolling keeps the walk alive
        while not st["done"] and len(st["items"]) < max(1, need):
            if st["page"] >= _TV_WALK_CEILING:
                log.warning("va-yt: %s hit the %d-page walk ceiling — the "
                            "feed still had more; stopping honest", bid,
                            _TV_WALK_CEILING)
                st["done"] = True
                break
            try:
                pg = await _tv_feed_page(bid, st["page"])
            except LookupError as e:
                log.debug("va-yt: tv walk %s page %d: %s", bid, st["page"], e)
                st["done"] = True     # no deeper page: the feed said stop
                break
            for it in pg["items"]:
                if it["ref"] not in st["seen"]:
                    st["seen"].add(it["ref"])
                    st["items"].append(it)
            st["page"] += 1
            if not pg.get("token"):
                st["done"] = True     # the last page answers without token
        return list(st["items"])


# «Continuar viendo» is the history filtered by YouTube's own resume marks:
# the TV history tiles carry percentDurationWatched on the half-watched
# rows (probed live 18-dic), so the section is the honest continue-watching
# list — no browseId for one exists on the TV client (every candidate
# answered 400 the same day). The walk shares the history's per-page cache:
# reading the marks costs nothing extra when Historial is open. The ceiling
# is a scan window, not a feed limit: the resume marks live near the top of
# the history anyway.

_RESUME_PAGES = 20    # history pages scanned for resume marks (~500 rows)


async def _tv_resume_walk(bid: str, need: int) -> list[dict]:
    """The half-watched rows of a TV feed: tiles whose resume overlay says
    0 < percent < 100, newest first, deduplicated."""
    out: list[dict] = []
    seen: set[str] = set()
    for p in range(_RESUME_PAGES):
        try:
            pg = await _tv_feed_page(bid, p)
        except LookupError:
            break
        prog = pg.get("progress") or {}
        for it in pg["items"]:
            pct = prog.get(it["ref"])
            if pct is not None and 0 < pct < 100 and it["ref"] not in seen:
                seen.add(it["ref"])
                out.append(it)
        if len(out) >= max(1, need) or not pg.get("token"):
            break
    return out


def _uc_from_params(params: str) -> str:
    """The channel id hides (as always with innertube) inside a URL-encoded
    base64 protobuf: fish the UC out of the decoded bytes."""
    try:
        raw = base64.b64decode(unquote(params) + "==")
    except Exception:  # noqa: BLE001
        return ""
    m = re.search(rb"UC[\w-]{22}", raw)
    return m.group(0).decode() if m else ""


def _innertube_channels(payload: dict) -> list[dict]:
    """The subscribed channels as entities, from the TV subscriptions nav:
    every channel tab carries its name, its avatar and the params that hide
    the channel id — the real «Canales», not a video smoothie."""
    out: list[dict] = []
    seen: set[str] = set()

    def walk(o):
        if isinstance(o, dict):
            t = o.get("tabRenderer") or {}
            ep = ((t.get("endpoint") or {}).get("browseEndpoint") or {})
            thumbs = ((t.get("thumbnail") or {}).get("thumbnails") or [])
            title = str(t.get("title") or "").strip()
            params = str(ep.get("params") or "")
            if title and params and thumbs:
                uc = _uc_from_params(params)
                if uc and uc not in seen:
                    seen.add(uc)
                    poster = str(thumbs[0].get("url") or "")
                    if poster.startswith("//"):
                        poster = "https:" + poster
                    out.append({"ref": f"ch:{uc}", "title": title,
                                "poster": poster, "channel": title,
                                "live": False})
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(payload)
    return out


async def _channel_list() -> list[dict]:
    """The subscribed channels as entities (name + avatar + id). Two roads:
    the token rides the innertube TV nav; a real cookiefile rides yt-dlp's
    subscription extractor (the /feed/channels tab). Neither: empty — the
    caller's honest login row covers it. A road that fails says WHY: the
    owner asked for the reason, never filler videos."""
    if await _access_token():
        payload = await _innertube_payload("FEsubscriptions")
        if payload is None:
            raise LookupError("YouTube no responde al listado de canales "
                              "(la sesión está viva; probad más tarde)")
        chans = _innertube_channels(payload)
        if not chans:
            raise LookupError("YouTube no ha devuelto ningún canal suscrito "
                              "para esta cuenta")
        return chans
    if str((_active_account() or {}).get("cookies") or "").strip():
        async def fetch():
            await _ensure_cookies()
            info = await _extract_async("https://www.youtube.com/feed/channels",
                                        {"extract_flat": "in_playlist",
                                         "playlistend": 200})
            out = []
            for e in (info.get("entries") or []):
                if not e or not e.get("id"):
                    continue
                out.append({"ref": f"ch:{e['id']}",
                            "title": e.get("title") or e["id"],
                            "poster": _best_thumb(e) or "",
                            "channel": e.get("title") or "", "live": False})
            return out
        try:
            return await _cached("feed:channels", TTL_FEED, fetch)
        except Exception as e:  # noqa: BLE001
            raise LookupError(f"no se pudo leer la lista de canales: {e}")
    return []


# ---- unsubscribe (the owner's 18-dic lot: leaving a channel for real) -----------------
# The same innertube the feeds ride, on the mutation side: the browser's own
# endpoint, with the legacy params YouTube has always asked for. This MUTATES
# the account — the endpoint is deliberately narrow: one channel, the active
# session, and a verification that reads the subscription list fresh.

# The browser's own unsubscribe action. Probed live 2026-12-18 with the TV
# bearer: ``/subscription/unsubscribe_endpoint`` answers 404 (HTML — the
# path is not routed for this API), ``/subscription/unsubscribe`` answers
# JSON: a no-op probe (a UC the account does not follow) came back 400
# «Error unsubscribing» — auth accepted, mutation refused on its merits.
# That is the wire the feeds already ride: TVHTML5 context + bearer.
_INNERTUBE_UNSUBSCRIBE = ("https://www.youtube.com/youtubei/v1/"
                          "subscription/unsubscribe")
_UNSUB_PARAMS = "CgIIAhgA"    # the legacy unsubscribe params (web wire)


def _channel_id_of(ref: str) -> str:
    """``ch:UC…`` (or a bare ``UC…``) → the channel id. Anything else is a
    bad request, not a silent miss: the caller must know what it pointed at."""
    s = (ref or "").strip()
    if s.startswith("ch:"):
        s = s[3:]
    if not re.fullmatch(r"UC[\w-]{22}", s):
        raise ValueError("channel debe ser un ref de canal (ch:UC… o UC…)")
    return s


async def _innertube_unsubscribe(uc: str) -> tuple[bool, str]:
    """One real unsubscribe through the TV client + bearer (the same auth
    the feeds ride). Returns (ok, detail): YouTube answers 200 with a
    ``status`` on success and hides refusals in an ``error`` object with
    HTTP 200, so both faces are checked."""
    at = await _access_token()
    if not at:
        raise LookupError("sin sesión de YouTube: " + LOGIN_HINT)
    client = dict(_TV_CLIENT)
    if hl := _yt_lang():
        client["hl"] = hl
    r = await _http().post(
        _INNERTUBE_UNSUBSCRIBE,
        json={"context": {"client": client}, "channelIds": [uc],
              "params": _UNSUB_PARAMS},
        headers={"Authorization": f"Bearer {at}",
                 "X-Youtube-Client-Name": "7",
                 "X-Youtube-Client-Version": _TV_CLIENT["clientVersion"],
                 "Content-Type": "application/json", "User-Agent": UA})
    try:
        data = r.json() or {}
    except Exception:  # noqa: BLE001 — a non-JSON answer is still an answer
        data = {}
    if err := data.get("error"):
        return False, str((err or {}).get("message")
                          or f"HTTP {r.status_code}")
    if r.status_code != 200:
        return False, f"HTTP {r.status_code}: {(r.text or '')[:160]}"
    status = str(data.get("status") or "")
    if status and status != "STATUS_SUCCEEDED":
        return False, f"YouTube respondió {status}"
    return True, status or "STATUS_SUCCEEDED"


async def _unsubscribe_channel(uc: str, dry_run: bool = False) -> dict:
    """Unsubscribe from one channel, with verification. The pre-check reads
    the subscription list (so an unknown channel is a clean 404, never a
    POST into the void); after a real unsubscribe the cached lists are
    purged and the list is re-read from YouTube — the channel must be gone
    for the answer to say so. ``verified`` is None when YouTube wouldn't
    answer the re-check: honest uncertainty, never a fake success."""
    chans = await _channel_list()
    ent = next((c for c in chans if c.get("ref") == f"ch:{uc}"), None)
    if ent is None:
        raise LookupError(f"el canal {uc} no está entre tus suscripciones")
    out = {"channel": f"ch:{uc}", "name": ent.get("title") or ""}
    if dry_run:
        return {"ok": True, "dry_run": True, "sent": False,
                "endpoint": _INNERTUBE_UNSUBSCRIBE,
                "note": "dry-run: no se ha enviado nada a YouTube", **out}
    ok, detail = await _innertube_unsubscribe(uc)
    # the verification must read YouTube, not our own cache
    _cache.pop("itube:FEsubscriptions", None)
    _cache.pop("feed:channels", None)
    verified: bool | None = None
    if ok:
        try:
            verified = all(c.get("ref") != f"ch:{uc}"
                           for c in await _channel_list())
        except LookupError:
            verified = None
    return {"ok": ok, "dry_run": False, "sent": True, "detail": detail,
            "verified": verified, **out}


# ---- section mutations (the owner's 18-dic lot: row actions) -----------------------
# The core's contract (docs/plugins.md): each section declares its per-row
# mutations in sections() and the plugin mounts ONE route that honors them,
# with the unsubscribe's discipline — the browser's own innertube action
# with the TV bearer, verification by re-reading YouTube, and a dry_run
# that never sends a byte. Probed live 2026-12-18 with the TV bearer:
#   like/removelike {target:{videoId}} → 200 JSON (a fake id is an
#     idempotent no-op — the unlike is safe to retry);
#   browse/edit_playlist → JSON route (a fake setVideoId is a 400 on its
#     merits); the real setVideoId rides the watch-later page itself;
#   /next exposes the like button (likeButtonRenderer.likeStatus), which is
#     what the unlike verification re-reads.
# The 19-dic lot adds like (/like/like), add-to-watch-later (edit_playlist
# ACTION_ADD_VIDEO — the history tiles' own menu action, probed live),
# remove-from-history (the tile's feedbackEndpoint token → /feedback, probed
# live) and remove-from-«Continuar viendo» (the 0.13.0 watchtime bookkeeping
# finishing the video: the section is the 0<pct<100 tiles, so 100% is out).
# And the unlike bug of the 19-dic (first unlike verified, second answered
# "sent but the list still shows it") fixed the rule every mutation obeys
# here: verification NEVER reads our own cache (_purge_tv_cache before every
# re-read) and gets one invalidate-and-retry before admitting defeat.

_WL_SCAN_PAGES = 40   # watch-later pages scanned for a row (≈1000 videos)
_HIST_SCAN_PAGES = 40  # history pages scanned for a row (same budget)
VERIFY_RETRY_PAUSE = 2.5  # Google's own lag between a write and its reads
                          # (live 19-dic: VLLL/VLWL/FEhistory flip 2-5 s
                          # after a landed write — 1.5 s was too short)
VERIFY_RETRIES = 2        # the owner's 19-dic: «con reintentos», plural


def _video_id_of(ref: str) -> str:
    """``yt:<id>`` (or a bare id) → the video id. Anything else is a bad
    request, not a silent miss: the caller must know what it pointed at."""
    s = (ref or "").strip()
    if s.startswith("yt:"):
        s = s[3:]
    if not re.fullmatch(r"[\w-]{6,20}", s):
        raise ValueError("ref debe ser un vídeo (yt:<video_id>)")
    return s


def _purge_tv_cache(bid: str) -> None:
    """Throw away every cached page of a TV feed AND every deep walk riding
    it: a mutation's verification must read YouTube, never our own cache.
    The unlike bug (19-dic): the second unlike re-read the section's cached
    pages, still saw the row, and honestly reported "sent but still there"
    for a change that had landed. Purging is also what makes the next grid
    read honest for the user."""
    for k in [k for k in _cache if str(k).startswith(f"tvfeed:{bid}:")]:
        _cache.pop(k, None)
    for k in [k for k in _tv_walks if str(k).startswith(f"{bid}:")]:
        _tv_walks.pop(k, None)


async def _verify_fresh(check) -> bool | None:
    """Run a mutation's verification; when it says the change did NOT land,
    wait a beat and run it again — VERIFY_RETRIES times — before admitting
    defeat (owner's 19-dic: "re-lectura tras un sleep corto, con
    reintentos"). ``check`` must always read YouTube fresh itself (purge
    first); this adds the retries for Google's own write/read lag. None
    (couldn't read) is honest uncertainty and never retries into a fake
    answer."""
    v = await check()
    for _ in range(VERIFY_RETRIES):
        if v is not False:
            break
        await asyncio.sleep(VERIFY_RETRY_PAUSE)
        v = await check()
    return v


async def _innertube_mutation(url: str, body: dict) -> tuple[int, dict]:
    """One innertube mutation with the TV bearer (the auth every feed here
    already rides). Returns (status, json-or-{}); raises LookupError with
    no session. YouTube hides refusals in an ``error`` object, sometimes
    with HTTP 200 — the caller checks both faces."""
    at = await _access_token()
    if not at:
        raise LookupError("sin sesión de YouTube: " + LOGIN_HINT)
    client = dict(_TV_CLIENT)
    if hl := _yt_lang():
        client["hl"] = hl
    r = await _http().post(
        url, json={"context": {"client": client}, **body},
        headers={"Authorization": f"Bearer {at}",
                 "X-Youtube-Client-Name": "7",
                 "X-Youtube-Client-Version": _TV_CLIENT["clientVersion"],
                 "Content-Type": "application/json", "User-Agent": UA})
    try:
        data = r.json() or {}
    except Exception:  # noqa: BLE001 — a non-JSON answer is still an answer
        data = {}
    if isinstance(data, dict) and (err := data.get("error")):
        return r.status_code, {"error": str((err or {}).get("message")
                                            or f"HTTP {r.status_code}")}
    if r.status_code != 200:
        return r.status_code, {"error": f"HTTP {r.status_code}: "
                                        f"{(r.text or '')[:160]}"}
    return r.status_code, data


async def _like_status(vid: str) -> bool | None:
    """Whether the account currently likes a video — read from the watch
    page's own like button (probed: likeStatus LIKE/INDIFFERENT rides the
    TV /next answer). None when YouTube won't say: honest uncertainty."""
    try:
        status, data = await _innertube_mutation(_INNERTUBE_NEXT,
                                                 {"videoId": vid})
    except Exception:  # noqa: BLE001 — a verification read never explodes
        return None
    if status != 200 or "error" in data:
        return None
    states: list = []
    _walk_key(data, "likeStatus", states)
    for s in states:
        if s == "LIKE":
            return True
        if s in ("INDIFFERENT", "DISLIKE"):
            return False
    return None


async def _liked_has(vid: str) -> bool | None:
    """Fresh re-read of Vídeos que me gustan (VLLL — the section's own
    source): is the video in the list? None when not even page 0 answered:
    honest uncertainty. The owner's 19-dic evidence killed the /next-only
    verification: the button flipping is not the list — the reload showed
    the unliked video back because the section's cached pages were never
    purged. The list itself is what gets verified."""
    ref = f"yt:{vid}"
    answered = False
    for p in range(_WL_SCAN_PAGES):
        try:
            pg = await _tv_feed_page("VLLL", p)
        except LookupError:
            break
        answered = True
        if any(it["ref"] == ref for it in pg["items"]):
            return True
        if not pg.get("token"):
            return False
    return False if answered else None


async def _unlike_video(vid: str) -> dict:
    """Take the «me gusta» off one video. Verification (the owner's 19-dic
    rule): VLLL purged and re-scanned — the video GONE from the list is
    what makes verified true, with the standard retries. The /next button
    alone is a read, not the section: the unlike bug was an honest button
    over a stale cached list."""
    status, data = await _innertube_mutation(_INNERTUBE_REMOVELIKE,
                                             {"target": {"videoId": vid}})
    if err := data.get("error"):
        return {"ok": False, "detail": str(err)}

    async def check() -> bool | None:
        _purge_tv_cache("VLLL")     # the verification reads YouTube, never us
        liked = await _liked_has(vid)
        return None if liked is None else not liked

    return {"ok": True, "sent": True, "detail": "like/removelike 200",
            "verified": await _verify_fresh(check)}


async def _like_video(vid: str) -> dict:
    """Give the «me gusta» to one video (the owner's 19-dic lot: an ADD
    action, live-proven 19-dic: like/like lands — VLLL gained the video
    within seconds). Already liked is an honest no-op — verified true,
    nothing sent (the action is idempotent from the UI's point of view).
    After a real like the verification is the section's own source: VLLL
    purged and re-scanned, the video THERE is what makes verified true."""
    if await _like_status(vid):
        return {"ok": True, "sent": False, "verified": True,
                "detail": "ya tenía «me gusta»"}
    status, data = await _innertube_mutation(_INNERTUBE_LIKE,
                                             {"target": {"videoId": vid}})
    if err := data.get("error"):
        return {"ok": False, "detail": str(err)}

    async def check() -> bool | None:
        _purge_tv_cache("VLLL")
        return await _liked_has(vid)

    return {"ok": True, "sent": True, "detail": "like/like 200",
            "verified": await _verify_fresh(check)}


async def _watch_later_scan(vid: str) -> tuple[bool, str]:
    """(in the list, setVideoId) for one video in Ver más tarde: walks the
    TV watch-later pages (the same cache the section rides) until the row's
    setVideoId shows up or the feed says stop."""
    ref = f"yt:{vid}"
    seen_row = False
    for p in range(_WL_SCAN_PAGES):
        try:
            pg = await _tv_feed_page("VLWL", p)
        except LookupError:
            break
        if (sv := (pg.get("setvids") or {}).get(vid)):
            return True, sv
        if any(it["ref"] == ref for it in pg["items"]):
            seen_row = True
        if not pg.get("token"):
            break
    return seen_row, ""


async def _watch_later_has(vid: str) -> bool | None:
    """Fresh re-read of Ver más tarde: is the video still there? None when
    the list won't answer at all (page 0 dead): honest uncertainty."""
    ref = f"yt:{vid}"
    answered = False
    for p in range(_WL_SCAN_PAGES):
        try:
            pg = await _tv_feed_page("VLWL", p)
        except LookupError:
            break
        answered = True
        if any(it["ref"] == ref for it in pg["items"]):
            return True
        if not pg.get("token"):
            return False
    return False if answered else None


async def _watch_later_remove(vid: str) -> dict:
    """Remove one video from Ver más tarde, with verification. The row must
    be in the list (404 otherwise) and must carry its setVideoId — the id
    edit_playlist actually removes by; without it the plugin says so
    instead of POSTing guesses. After the POST the cached pages are purged
    and the list re-read: the video must be gone for verified to be true."""
    found, set_vid = await _watch_later_scan(vid)
    if not found:
        raise LookupError("ese vídeo no está en tu Ver más tarde")
    if not set_vid:
        return {"ok": False,
                "detail": "YouTube no expone el identificador de lista de "
                          "ese vídeo desde este cliente: no se ha enviado "
                          "nada"}
    status, data = await _innertube_mutation(
        _INNERTUBE_EDIT_PLAYLIST,
        {"playlistId": "WL",
         "actions": [{"action": "ACTION_REMOVE_VIDEO",
                      "setVideoId": set_vid}]})
    if err := data.get("error"):
        return {"ok": False, "detail": str(err)}

    async def check() -> bool | None:
        _purge_tv_cache("VLWL")     # the verification reads YouTube, never us
        return await _watch_later_has(vid)

    still = await _verify_fresh(check)
    verified = None if still is None else not still
    return {"ok": True, "sent": True,
            "detail": "edit_playlist ACTION_REMOVE_VIDEO 200",
            "verified": verified}


async def _watch_later_add(vid: str) -> dict:
    """Add one video to Ver más tarde (the owner's 19-dic lot: an ADD
    action). The wire is the TV's own menu action with its own field:
    playlistEditEndpoint {WL, [{addedVideoId, ACTION_ADD_VIDEO}]} — the
    history tiles carry exactly that (probed live 19-dic). The field name
    is the whole story: with ``videoId`` YouTube answers STATUS_SUCCEEDED
    and adds NOTHING (the silent no-op the owner caught in the street);
    with ``addedVideoId`` the video enters the list (live-proven 19-dic:
    round-trip add→verify→remove→verify). And the TV's VLWL is NOT sorted
    by add date — a fresh row can sit pages deep — so the verification
    scans the whole list, purged first: the video THERE is what makes
    verified true. Already there is an honest no-op."""
    if await _watch_later_has(vid):
        return {"ok": True, "sent": False, "verified": True,
                "detail": "ya estaba en Ver más tarde"}
    status, data = await _innertube_mutation(
        _INNERTUBE_EDIT_PLAYLIST,
        {"playlistId": "WL",
         "actions": [{"addedVideoId": vid, "action": "ACTION_ADD_VIDEO"}]})
    if err := data.get("error"):
        return {"ok": False, "detail": str(err)}

    async def check() -> bool | None:
        _purge_tv_cache("VLWL")
        return await _watch_later_has(vid)

    there = await _verify_fresh(check)
    return {"ok": True, "sent": True,
            "detail": "edit_playlist ACTION_ADD_VIDEO 200",
            "verified": there}


async def _history_scan(vid: str) -> tuple[bool, str, int]:
    """(row seen, feedbackToken, page) for one video in the watch history:
    walks the TV history pages (the same cache the section rides) until the
    row's own removal token shows up or the feed says stop. The page comes
    back so the verification knows how deep the row lived — re-reading to
    that depth is enough to see it gone."""
    ref = f"yt:{vid}"
    seen_row = False
    for p in range(_HIST_SCAN_PAGES):
        try:
            pg = await _tv_feed_page("FEhistory", p)
        except LookupError:
            break
        if (tok := (pg.get("feedbacks") or {}).get(vid)):
            return True, tok, p
        if any(it["ref"] == ref for it in pg["items"]):
            seen_row = True
        if not pg.get("token"):
            break
    return seen_row, "", 0


async def _history_has(vid: str, pages: int) -> bool | None:
    """Re-read the first ``pages`` pages of the history (the caller purged
    first): does the video still show up? None when not even page 0
    answered: honest uncertainty."""
    ref = f"yt:{vid}"
    answered = False
    for p in range(max(1, pages)):
        try:
            pg = await _tv_feed_page("FEhistory", p)
        except LookupError:
            break
        answered = True
        if any(it["ref"] == ref for it in pg["items"]):
            return True
        if not pg.get("token"):
            break
    return False if answered else None


async def _innertube_feedback(token: str) -> tuple[bool, str]:
    """One feedback token through /feedback (the TV history tiles' own
    removal command). YouTube answers 200 with feedbackResponses;
    isProcessed is the yes, and a stale or garbage token says false —
    never a fake success."""
    status, data = await _innertube_mutation(_INNERTUBE_FEEDBACK,
                                             {"feedbackTokens": [token]})
    if err := data.get("error"):
        return False, str(err)
    res = data.get("feedbackResponses") or [{}]
    if res[0].get("isProcessed"):
        return True, "feedback isProcessed"
    return False, "YouTube no procesó el token del historial"


async def _history_remove(vid: str) -> dict:
    """Take one video out of the watch history (the owner's 19-dic lot).
    The wire is the tile's own command: every FEhistory tile carries a
    feedbackEndpoint token (its toast: «Se ha eliminado este elemento de
    tu historial») and /feedback honors it — the same call the web's
    «Quitar del historial» makes (probed live 19-dic: 15/15 tiles carry
    the token; a garbage token answers isProcessed:false). The row must be
    in the history (404 otherwise); after the POST the cached pages and
    walks are purged and the feed re-read to the depth the row lived at:
    the video must be gone for verified to be true."""
    found, token, page = await _history_scan(vid)
    if not found:
        raise LookupError("ese vídeo no está en tu historial")
    if not token:
        return {"ok": False,
                "detail": "YouTube no expone el identificador de historial "
                          "de ese vídeo desde este cliente: no se ha "
                          "enviado nada"}
    ok, detail = await _innertube_feedback(token)
    if not ok:
        # an already-consumed token says isProcessed:false: one fresh read
        # of the pages (new token) and one retry before admitting it
        _purge_tv_cache("FEhistory")
        _, token2, page2 = await _history_scan(vid)
        if token2 and token2 != token:
            page = max(page, page2)
            ok, detail = await _innertube_feedback(token2)
    if not ok:
        return {"ok": False, "detail": detail}

    async def check() -> bool | None:
        _purge_tv_cache("FEhistory")
        return await _history_has(vid, page + 1)

    still = await _verify_fresh(check)
    verified = None if still is None else not still
    return {"ok": True, "sent": True, "detail": "feedback 200",
            "verified": verified}


async def _continue_scan(vid: str) -> tuple[bool, int | None, int]:
    """(in the history, resume pct or None, page) for one video: the same
    pages «Continuar viendo» rides, stopped at the row."""
    ref = f"yt:{vid}"
    for p in range(_RESUME_PAGES):
        try:
            pg = await _tv_feed_page("FEhistory", p)
        except LookupError:
            break
        if any(it["ref"] == ref for it in pg["items"]):
            return True, (pg.get("progress") or {}).get(ref), p
        if not pg.get("token"):
            break
    return False, None, 0


async def _continue_remove(vid: str) -> dict:
    """Take one video out of «Continuar viendo» (the owner's 19-dic lot).
    The mechanism is the one YouTube itself uses — the TV client has no
    continue-watching surface of its own (every browseId answered 400,
    probed 18-dic): the section is the history tiles whose own resume mark
    says 0<pct<100, and what takes a row out is the video being FINISHED.
    The 0.13.0 watchtime bookkeeping (downgraded /player + playback/watchtime
    pings) moved real tiles from 10% to 100% and 93% to 100% (live-verified
    18-dic) — that is exactly out of the filter: the row stays in the
    history, it simply stops being half-watched. Verification re-reads the
    history fresh: the tile's mark must no longer sit between 0 and 100."""
    in_hist, pct, _page = await _continue_scan(vid)
    if not in_hist:
        raise LookupError("ese vídeo no está en tu historial")
    if pct is None or not (0 < pct < 100):
        return {"ok": True, "sent": False, "verified": True,
                "detail": "ya no estaba a medias en el historial"}
    await _mark_watched(vid)   # the TV's own bookkeeping: finish the video

    async def check() -> bool | None:
        _purge_tv_cache("FEhistory")
        in_h, p2, _ = await _continue_scan(vid)
        if not in_h:
            return None        # the feed won't say: honest uncertainty
        return p2 is None or not (0 < p2 < 100)

    return {"ok": True, "sent": True,
            "detail": "marcado como visto (contabilidad del cliente TV)",
            "verified": await _verify_fresh(check)}


# ---- channel card: metadata, dates, real pages ---------------------------------------
# The lot-3 contract with the core (docs/plugins.md, «La ficha de canal»):
# a channel card announces channel_meta {avatar, handle, subscribers,
# videos, description} beside its episodes, and pages are real: the core
# detects detail(ref, page=0) by signature and «cargar más» accumulates
# pages while episodes_more holds. The numbers live in
# the channel's innertube header («624 K suscriptores», «3,5 K vídeos» —
# localized, so parsed, not trusted to a language); the rows of the Videos
# tab say their own dates and view counts («hace 13 horas», «82 K
# visualizaciones»), so the grid reads the tab through innertube directly:
# every row of every page is dated, and each page costs one request.

_WEB_CLIENT = {"clientName": "WEB", "clientVersion": "2.20251201.00.00"}

_CHANNEL_PAGE = 60   # videos per channel page (the tab's own page size)


def _walk_key(o, key: str, out: list) -> None:
    """Every value stored under `key` anywhere in a payload, in order."""
    if isinstance(o, dict):
        if key in o:
            out.append(o[key])
        for v in o.values():
            _walk_key(v, key, out)
    elif isinstance(o, list):
        for v in o:
            _walk_key(v, key, out)


def _parse_count(text: str) -> int | None:
    """'624 K suscriptores' / '3,5 K vídeos' / '1.2M subscribers' → int.
    YouTube localizes the separator, the spacing and the suffix; anything
    that doesn't look like a count answers None (honest absence)."""
    t = str(text or "").replace("\xa0", " ").strip().lower()
    m = re.search(r"(\d[\d.,]*)\s*(k|m|b)?", t)
    if not m or not m.group(1).strip(".,"):
        return None
    num, suf = m.group(1), m.group(2)
    # a short tail after a separator is a decimal («3,5 K», «1.2M»); the
    # rest of the separators are thousands marks («1.234», «1,234,567»)
    tail = re.search(r"([.,])(\d{1,2})$", num)
    if tail:
        num = (num[:tail.start()].replace(",", "").replace(".", "")
               + "." + tail.group(2))
    else:
        num = num.replace(",", "").replace(".", "")
    try:
        v = float(num)
    except ValueError:
        return None
    if suf:
        v *= {"k": 1e3, "m": 1e6, "b": 1e9}[suf]
    return int(v)


# YouTube's per-row date words are BUCKETS, not dates. «hace 3 días» pins the
# day (±1), «hace 2 semanas» pins the week — but «hace 1 mes» covers a whole
# 30-day window and «hace 1 año» a whole YEAR. The owner's rule (17-dic,
# twice): every row carries the date YouTube's own words say — «hace 7
# meses» → the approximate day 7 months ago, approximation accepted on
# purpose (the core paints recent rows relative and old ones absolute, and
# the owner reads it the same way YouTube is read). Absence is reserved for
# a tile that literally carries no date words at all, which shouldn't happen.
# The one thing that must never happen again is the owner's first capture:
# 40 consecutive rows of «17 de diciembre de 2025» — a whole year of the
# weekly show all saying «hace 1 año», all mapped to the same point. So a
# row's date is the bucket's newest day, and _spread_rows re-spaces runs of
# rows sharing a bucket across that bucket's own window: strictly decreasing
# at the channel's rhythm (a 30-day window holding 5 weekly rows spaces
# them ~5 days apart — live-calibrated: Charisteas' five «hace 1 mes» rows
# really sit at 34/41/44/48/54 days ago).
_REL_TIME_RE = re.compile(
    r"hace\s+(\d+)\s*(minutos?|horas?|d[ií]as?|semanas?|mes(?:es)?|a[nñ]os?"
    r"|h|d|sem\.?|m|a)"                                  # es, + the TV abbrevs
    r"|(\d+)\s*(minutes?|hours?|days?|weeks?|months?|years?)\s*ago", re.I)
_REL_UNIT = {"minuto": 60, "hora": 3600, "dia": 86400, "semana": 604800,
             "mes": 2592000, "meses": 2592000,   # «meses» minus an s is «mese»:
             "ano": 31536000,                    # this one needs its own key
             "minute": 60, "hour": 3600,
             "day": 86400, "week": 604800, "month": 2592000, "year": 31536000,
             "min": 60, "h": 3600, "d": 86400, "sem": 604800,
             "m": 2592000, "a": 31536000}                # TV abbrevs («1 m», «1 a»)

# absolute dates as innertube spells them when it ever does: «13 de nov. de
# 2025» (es), «Nov 13, 2025» (en-US), «13 Nov 2025» (en-GB)
_ABS_DATE_RES = (
    re.compile(r"(\d{1,2})\s+de\s+([a-zñ]+)\.?\s+de\s+(\d{4})", re.I),
    re.compile(r"\b([a-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})\b", re.I),
    re.compile(r"\b(\d{1,2})\s+([a-z]{3,9})\.?\s+(\d{4})\b", re.I),
)
_MONTHS = {"ene": 1, "enero": 1, "jan": 1, "january": 1,
           "feb": 2, "febrero": 2, "february": 2,
           "mar": 3, "marzo": 3, "march": 3,
           "abr": 4, "abril": 4, "apr": 4, "april": 4,
           "may": 5, "mayo": 5,
           "jun": 6, "junio": 6, "june": 6,
           "jul": 7, "julio": 7, "july": 7,
           "ago": 8, "agosto": 8, "aug": 8, "august": 8,
           "sep": 9, "set": 9, "sept": 9, "sep": 9, "septiembre": 9,
           "setiembre": 9, "september": 9,
           "oct": 10, "octubre": 10, "october": 10,
           "nov": 11, "noviembre": 11, "november": 11,
           "dic": 12, "diciembre": 12, "dec": 12, "december": 12}


def _abs_time_date(text: str) -> str | None:
    """'13 de nov. de 2025' / 'Nov 13, 2025' / '13 Nov 2025' → '20251113'.
    None when the text holds no absolute date (or the month isn't one)."""
    t = str(text or "")
    for i, rx in enumerate(_ABS_DATE_RES):
        m = rx.search(t)
        if not m:
            continue
        if i == 1:                       # «Nov 13, 2025»: month first
            mon, day, year = m.group(1), int(m.group(2)), int(m.group(3))
        else:                            # «13 de nov. de 2025» / «13 Nov 2025»
            day, mon, year = int(m.group(1)), m.group(2), int(m.group(3))
        mon = mon.lower().rstrip(".")
        month = _MONTHS.get(mon) or _MONTHS.get(mon[:3])
        if month and 1 <= day <= 31 and 2000 <= year <= 2100:
            return f"{year:04d}{month:02d}{day:02d}"
    return None


def _rel_time_window(text: str) -> tuple[str, tuple[int, int] | None] | None:
    """The row's own words → (date, bucket identity). The date is the
    bucket's newest day: 'hace 3 días' pins the day (±1), 'hace 1 mes' is
    the newest day of its 30-day window, 'hace 1 año' of its 365-day one —
    YouTube's own approximation, which the owner accepts («la fecha que
    YouTube pone»). The bucket identity (n, unit_secs) is what lets
    _spread_rows re-space a run of rows sharing it; None for an exact
    absolute date ('13 de nov. de 2025'), which needs no spacing. None
    when the words say nothing at all."""
    t = str(text or "")
    m = _REL_TIME_RE.search(t)
    if m:
        n = int(m.group(1) or m.group(3))
        unit = ((m.group(2) or m.group(4) or "").lower()
                .replace("í", "i").replace("ñ", "n").rstrip("."))
        # one trailing s, never rstrip("s"): «meses».rstrip("s") is «me» and
        # silently dated nothing «hace 1 mes» (the 17-dic bug); «mes» itself
        # ends in s and IS the unit
        secs = _REL_UNIT.get(unit) or _REL_UNIT.get(
            unit[:-1] if unit.endswith("s") else unit)
        if not secs:
            return None
        point = time.strftime("%Y%m%d", time.gmtime(time.time() - n * secs))
        return point, (n, secs)
    if d := _abs_time_date(t):
        return d, None
    return None


def _rel_time_date(text: str) -> str | None:
    """The row's words → its date (see _rel_time_window), point only — the
    view for surfaces that show one tile at a time (feeds, header tiles)."""
    w = _rel_time_window(text)
    return w[0] if w else None


def _d2ts(d: str) -> float:
    """YYYYMMDD → a UTC midnight timestamp (the frame every date here is
    cut in — gmtime on one side, calendar.timegm on the other)."""
    return calendar.timegm(time.strptime(d, "%Y%m%d"))


def _spread_rows(rows: list[dict], prev_last: str | None = None) -> None:
    """Re-space a grid page so the dates are strictly decreasing (the
    owner's closure criterion: ~7 days between consecutive weekly rows,
    never 40 rows sharing one date). Consecutive rows whose words share a
    bucket («hace 1 mes» ×5 of a weekly show) get the bucket's window to
    themselves: newest day first, then one step down per row, step =
    window/(k+1) capped at a week — a 30-day window with 5 rows spaces
    them 5 days, a 365-day window with 37 rows 7. Rows with an exact date
    (RSS, absolute words) pass through and anchor what follows. Consumes
    the private _win key; mutates in place."""
    now = time.time()
    prev = prev_last
    i = 0
    while i < len(rows):
        win = rows[i].pop("_win", None)
        if not win or not rows[i].get("upload_date"):
            if rows[i].get("upload_date"):
                prev = rows[i]["upload_date"]
            i += 1
            continue
        j = i + 1
        while j < len(rows) and rows[j].get("_win") == win:
            j += 1
        k = j - i
        n, secs = win
        u_days = max(1, secs // 86400)
        step = max(1, min(7, u_days // (k + 1)))
        hi = now - n * secs
        if prev and hi >= _d2ts(prev):
            hi = _d2ts(prev) - 86400          # strictly under the row above
        for x in range(i, j):
            rows[x].pop("_win", None)
            rows[x]["upload_date"] = time.strftime(
                "%Y%m%d", time.gmtime(hi - (x - i) * step * 86400))
        prev = rows[j - 1]["upload_date"]
        i = j


async def _channel_browse(uc: str) -> dict:
    """One public WEB browse of a channel (no session needed), cached. {}
    when YouTube doesn't answer — the card then carries what it has."""
    async def fetch():
        client = dict(_WEB_CLIENT)
        if hl := _yt_lang():
            client["hl"] = hl
        r = await _http().post(
            _INNERTUBE_BROWSE,
            json={"context": {"client": client}, "browseId": uc},
            headers={"Content-Type": "application/json", "User-Agent": UA})
        if r.status_code != 200:
            log.debug("va-yt: channel browse %s → HTTP %d", uc, r.status_code)
            return {}
        return r.json()

    try:
        return await _cached(f"chanbrowse:{uc}", TTL_DET, fetch)
    except Exception as e:  # noqa: BLE001 — the card degrades, never dies
        log.debug("va-yt: channel browse %s failed: %s", uc, e)
        return {}


def _channel_meta_of(payload: dict) -> dict:
    """The channel header as card fields: title, avatar, handle,
    subscriber_count, video_count, description. Only what the header
    actually says is announced."""
    out: dict = {}
    hdrs: list = []
    _walk_key(payload, "pageHeaderViewModel", hdrs)
    if not hdrs:
        return out
    h = hdrs[0]
    title = (((h.get("title") or {}).get("dynamicTextViewModel") or {})
             .get("text") or {}).get("content")
    if title:
        out["title"] = str(title).strip()
    desc = ((h.get("description") or {}).get("descriptionPreviewViewModel")
            or {}).get("description") or {}
    if desc.get("content"):
        out["description"] = str(desc["content"]).strip()[:4000] or None
    urls: list = []
    _walk_key(h.get("image") or {}, "url", urls)
    if urls:
        out["avatar"] = str(urls[0])
    rows = (((h.get("metadata") or {}).get("contentMetadataViewModel")
             or {}).get("metadataRows") or [])
    for row in rows:
        for part in row.get("metadataParts") or []:
            txt = str(((part.get("text") or {}).get("content")) or "").strip()
            low = txt.lower()
            if txt.startswith("@") and len(txt) <= 34:
                out.setdefault("handle", txt)
            elif "suscri" in low or "subscri" in low:
                n = _parse_count(txt)
                if n is not None:
                    out.setdefault("subscriber_count", n)
            elif "víde" in low or "vide" in low:
                n = _parse_count(txt)
                if n is not None:
                    out.setdefault("video_count", n)
    return {k: v for k, v in out.items() if v}


def _channel_tile_dates(payload: dict) -> dict[str, dict]:
    """video id → {upload_date, view_count} from the header browse's tiles
    — only what the first screen shows: this is the flat fallback's merge,
    the tab route knows every row's date (see _channel_tab_page)."""
    out: dict[str, dict] = {}
    locks: list = []
    _walk_key(payload, "lockupViewModel", locks)
    for l in locks:
        vid = str(l.get("contentId") or "")
        if not vid:
            continue
        rows = (((((l.get("metadata") or {}).get("lockupMetadataViewModel")
                   or {}).get("metadata") or {})
                 .get("contentMetadataViewModel") or {}).get("metadataRows")
                or [])
        parts = [str(((mp.get("text") or {}).get("content")) or "")
                 for row in rows for mp in row.get("metadataParts") or []]
        entry = {"upload_date": _rel_time_date(" · ".join(parts))}
        for p in parts:
            low = p.lower()
            if "visualiza" in low or "view" in low or "vista" in low:
                entry["view_count"] = _parse_count(p)
                break
        out[vid] = {k: v for k, v in entry.items() if v is not None}
    return out


_RSS_NS = {"a": "http://www.w3.org/2005/Atom",
           "yt": "http://www.youtube.com/xml/schemas/2015"}


async def _channel_rss_dates(uc: str) -> dict[str, str]:
    """video id → exact YYYYMMDD from the channel's public RSS feed — the
    one surface that states the real publish time (the tab only knows its
    bucket words). It only knows the latest 15 uploads; that is exactly the
    honest bonus: the first rows of page 1 get their true day, the rest get
    nothing but truth. {} when YouTube doesn't answer."""
    async def fetch():
        r = await _http().get(
            f"https://www.youtube.com/feeds/videos.xml?channel_id={uc}")
        if r.status_code != 200:
            return {}
        try:
            root = ET.fromstring(r.text)
        except ET.ParseError:
            return {}
        out: dict[str, str] = {}
        for e in root.findall("a:entry", _RSS_NS):
            vid = str(e.findtext("yt:videoId", default="", namespaces=_RSS_NS))
            pub = str(e.findtext("a:published", default="",
                                 namespaces=_RSS_NS))
            if vid and re.fullmatch(r"\d{4}-\d{2}-\d{2}", pub[:10]):
                out[vid] = pub[:10].replace("-", "")
        return out

    try:
        return await _cached(f"chanrss:{uc}", TTL_DET, fetch)
    except Exception as e:  # noqa: BLE001 — the exact dates are a bonus
        log.debug("va-yt: channel rss %s failed: %s", uc, e)
        return {}


_VIDEOS_TAB_PARAMS = "EgZ2aWRlb3PyBgQKAjoA"   # the WEB /videos tab of a channel


def _videos_tab_params(payload: dict) -> str:
    """The params that open a channel's Videos tab, as the channel's own
    tab endpoint carries them. The tab title is localized («Vídeos»,
    «Videos», «Shorts» is not) so the endpoint URL is the honest key; the
    known static answers when the header browse came back dry."""
    tabs: list = []
    _walk_key(payload, "tabRenderer", tabs)
    for t in tabs:
        ep = t.get("endpoint") or {}
        url = (((ep.get("commandMetadata") or {}).get("webCommandMetadata")
                or {}).get("url") or "")
        if url.endswith("/videos"):
            if p := str((ep.get("browseEndpoint") or {}).get("params") or ""):
                return p
    return _VIDEOS_TAB_PARAMS


def _dur_badge(text: str) -> int | None:
    """'20:31' / '1:02:03' → seconds; 'EN DIRECTO' and friends → None."""
    t = str(text or "").strip()
    if not re.fullmatch(r"\d{1,3}(:\d{2}){1,2}", t):
        return None
    secs = 0
    for part in t.split(":"):
        secs = secs * 60 + int(part)
    return secs


def _row_views_date(parts: list[str]):
    """The metadata words of a row → (view_count, upload_date, bucket). The
    words are localized («82 K visualizaciones», «hace 13 horas»): the count
    is only read where the words say views (a bare number would otherwise
    turn «hace 13 horas» into 13 views), the date rides the relative-time
    parser whatever the language, and the bucket identity travels with it
    for _spread_rows."""
    views = None
    for p in parts:
        low = p.lower()
        if any(w in low for w in ("visualiza", "reproducci", "view",
                                  "watch", "vista", "vien")):
            views = _parse_count(p)
            break
    w = _rel_time_window(" · ".join(parts))
    return views, (w[0] if w else None), (w[1] if w else None)


def _tab_row_item(it: dict) -> dict | None:
    """One row of the Videos tab grid → a card item, its date and view
    count included when the row says them. Two shapes ride the same tab:
    the new WEB lockupViewModel (metadata words, duration as a thumbnail
    badge) and the classic videoRenderer/playlistVideoRenderer
    (publishedTimeText/viewCountText/lengthText)."""
    c = (it.get("richItemRenderer") or {}).get("content") or {}
    if l := c.get("lockupViewModel"):
        vid = str(l.get("contentId") or "")
        md = ((l.get("metadata") or {}).get("lockupMetadataViewModel") or {})
        title = str(((md.get("title") or {}).get("content")) or "")
        srcs = (((((l.get("contentImage") or {}).get("thumbnailViewModel")
                   or {}).get("image") or {}).get("sources")) or [])
        poster = (max(srcs, key=lambda s: s.get("width") or 0).get("url")
                  if srcs else None)
        badges: list = []
        _walk_key(l.get("contentImage") or {}, "thumbnailBadgeViewModel",
                  badges)
        dur = next((d for b in badges
                    if (d := _dur_badge(b.get("text"))) is not None), None)
        rows = (((md.get("metadata") or {}).get("contentMetadataViewModel")
                 or {}).get("metadataRows") or [])
        parts = [str(((mp.get("text") or {}).get("content")) or "")
                 for row in rows for mp in row.get("metadataParts") or []]
    elif vr := (c.get("videoRenderer") or c.get("playlistVideoRenderer")):
        vid = str(vr.get("videoId") or "")
        title = "".join(str(r.get("text") or "")
                        for r in ((vr.get("title") or {}).get("runs") or []))
        poster = _best_thumb({"thumbnails": vr.get("thumbnails") or []})
        dur = _dur_badge(((vr.get("lengthText") or {}).get("simpleText")) or "")
        parts = []
        for key in ("publishedTimeText", "viewCountText"):
            t = vr.get(key) or {}
            txt = str(t.get("simpleText") or "".join(
                str(r.get("text") or "") for r in t.get("runs") or []))
            if txt:
                parts.append(txt)
    else:
        return None
    if not vid:
        return None
    views, up, win = _row_views_date(parts)
    entry: dict = {"id": vid, "title": title, "duration": dur}
    if poster:
        entry["thumbnail"] = poster
    if views is not None:
        entry["view_count"] = views
    if up:
        entry["upload_date"] = up
    item = _video_item(entry)
    if win:
        item["_win"] = win        # private: consumed by _spread_rows
    return item


def _grid_rows(payload: dict) -> tuple[list[dict], str | None]:
    """The rows of a tab page — the richGrid's own contents on the first
    page, the continuation's appended items on deeper ones — and the token
    of the next page, when YouTube offers one."""
    items: list = []
    grids: list = []
    _walk_key(payload, "richGridRenderer", grids)
    for g in grids:
        items.extend(g.get("contents") or [])
    for act in payload.get("onResponseReceivedActions") or []:
        if ac := act.get("appendContinuationItemsAction"):
            items.extend(ac.get("continuationItems") or [])
    conts: list = []
    _walk_key(items, "continuationItemRenderer", conts)
    token = None
    for c in reversed(conts):
        if tok := (((c.get("continuationEndpoint") or {})
                    .get("continuationCommand") or {}).get("token")):
            token = str(tok)
            break
    return items, token


async def _channel_tab_page(uc: str, index: int) -> dict:
    """One page of the channel's Videos tab: {"rows": items, "more": bool,
    "token": next}. The tab is a continuation chain: page 0 is a browse of
    the tab itself, page N the token page N-1 left behind — so «cargar más»
    costs one request per page once the first is cached, and every row
    arrives with the date and views the tab itself says. Raises when the
    tab doesn't answer: the flat yt-dlp route still knows the videos."""
    async def fetch():
        prev_rows: list = []
        if index == 0:
            payload = await _channel_browse(uc)   # cached: the header too
            body = {"browseId": uc, "params": _videos_tab_params(payload)}
        else:
            prev = await _channel_tab_page(uc, index - 1)
            if not prev.get("token"):
                raise LookupError("the channel tab has no deeper page")
            prev_rows = prev["rows"]
            body = {"continuation": prev["token"]}
        client = dict(_WEB_CLIENT)
        if hl := _yt_lang():
            client["hl"] = hl
        r = await _http().post(
            _INNERTUBE_BROWSE,
            json={"context": {"client": client}, **body},
            headers={"Content-Type": "application/json", "User-Agent": UA})
        if r.status_code != 200:
            raise LookupError(f"videos tab → HTTP {r.status_code}")
        items, token = _grid_rows(r.json())
        rows = [row for it in items if (row := _tab_row_item(it))]
        # a bucket run can straddle the page border: the spacing continues
        # from where the previous page's last dated row ended, so the
        # accumulated grid never repeats a date (the core appends pages)
        prev_last = next((r_["upload_date"] for r_ in reversed(prev_rows)
                          if r_.get("upload_date")), None)
        _spread_rows(rows, prev_last)
        return {"rows": rows, "more": bool(token), "token": token}

    return await _cached(f"chantab:{uc}:{index}", TTL_FEED, fetch)


async def _channel_detail(ref: str, page: int = 0) -> dict:
    """Card of a channel: its metadata (channel_meta: avatar, @handle,
    subscribers, videos, description — the core's «ficha de canal»
    contract) and one real page of its videos — newest first, riding the
    Videos tab's own continuation chain through innertube, so every row
    carries the date and views the tab says it knows. page is the core's
    0-based «cargar más» counter (detail(ref, page=0), detected by
    signature); a legacy ?page=N baked into the ref still pins the base.
    When innertube doesn't answer, yt-dlp's flat tab is the fallback (no
    dates beyond what the header tiles know). An inaccessible channel
    answers with the reason — never a padded grid."""
    uc, _, q = (ref or "").partition(":")[2].partition("?")
    if not re.fullmatch(r"UC[\w-]{22}", uc):
        raise LookupError(f"unknown channel ref: {ref!r}")
    legacy = 0
    for part in q.split("&"):
        k, _, v = part.partition("=")
        if k == "page" and v.isdigit():
            legacy = max(1, int(v))
    page = (legacy or 1) + max(0, int(page))
    base_ref = f"ch:{uc}"

    name = poster = ""
    try:    # the name is decoration: the videos below are public anyway
        for c in (await _channel_list() if _logged_in() else []):
            if c["ref"] == base_ref:
                name, poster = c["title"], c.get("poster") or ""
                break
    except LookupError:
        pass
    meta = _channel_meta_of(await _channel_browse(uc))
    name = name or meta.get("title") or uc
    poster = poster or meta.get("avatar") or ""

    async def fetch():
        info = await _extract_async(
            f"https://www.youtube.com/channel/{uc}/videos",
            {"extract_flat": "in_playlist",
             "playliststart": (page - 1) * _CHANNEL_PAGE + 1,
             "playlistend": page * _CHANNEL_PAGE})
        return [_video_item(e) for e in (info.get("entries") or [])
                if e and e.get("id")]

    vids: list = []
    more = False
    try:
        tab = await _channel_tab_page(uc, page - 1)
        vids, more = tab["rows"], tab["more"]
    except Exception as e:  # noqa: BLE001 — the flat tab may still know them
        log.debug("va-yt: channel tab %s p%d failed: %s", uc, page, e)
    if not vids:
        # innertube didn't answer: yt-dlp's flat tab still lists the videos
        # (without dates — the header's own tiles date the first page there)
        try:
            vids = await _cached(f"chan:{uc}:{page}", TTL_FEED, fetch)
        except Exception as e:  # noqa: BLE001
            raise LookupError(f"no se pudo leer el canal "
                              f"{name or uc}: {type(e).__name__}")
        more = len(vids) >= _CHANNEL_PAGE
        if page == 1:
            # the header browse already carried these tiles: their relative
            # dates and view counts merge in (yt-dlp's flat tab doesn't
            # offer them, and one request must pay for the whole card)
            dates = _channel_tile_dates(await _channel_browse(uc))
            for v in vids:
                for k, x in dates.get(v["ref"][3:], {}).items():
                    v.setdefault(k, x)
    if not vids:
        raise LookupError(f"el canal {name or uc} no tiene vídeos accesibles")
    if page == 1:
        # the RSS feed knows the exact publish time of the latest 15 uploads:
        # wherever it recognizes the row, the real day wins over the tab's
        # bucket words (and over the header tiles in the flat fallback)
        rss = await _channel_rss_dates(uc)
        for v in vids:
            if (d := rss.get(v["ref"][3:])):
                v["upload_date"] = d
    # strict-decrease guarantee for the whole page after the merge: an exact
    # day (RSS, absolute words) never shares or outdates its predecessor —
    # a bucket approximation that lands on or after the row above steps one
    # day down (the owner's criterion: strictly decreasing, never a repeat)
    prev = None
    for v in vids:
        if (d := v.get("upload_date")):
            if prev and d >= prev:
                d = time.strftime("%Y%m%d", time.gmtime(_d2ts(prev) - 86400))
                v["upload_date"] = d
            prev = d
    # tripwire (the owner's 17-dic capture: 40 rows of «17 de diciembre de
    # 2025»): spaced buckets never repeat a date across a whole page. A long
    # run of identical dates means something is fabricating again — scream.
    run = 1
    for a, b in zip(vids, vids[1:]):
        run = run + 1 if a.get("upload_date") and \
            a["upload_date"] == b.get("upload_date") else 1
        if run >= 12:
            log.warning("va-yt: %s p%d: %d filas seguidas con la misma fecha "
                        "%s — el parseo está inventando otra vez",
                        uc, page, run, a["upload_date"])
            break
    for v in vids:
        if not v.get("channel"):
            v["channel"] = name or None
    card: dict = {"ref": base_ref, "title": name, "poster": poster or None,
                  "channel": name or None, "episodes": vids,
                  "episodes_more": more}
    # the core's channel contract (docs/plugins.md, «La ficha de canal»):
    # channel_meta decorates the hero; every field optional, absent = unpainted
    cm: dict = {}
    for src, dst in (("avatar", "avatar"), ("handle", "handle"),
                     ("subscriber_count", "subscribers"),
                     ("video_count", "videos"),
                     ("description", "description")):
        if meta.get(src):
            cm[dst] = meta[src]
    if cm:
        card["channel_meta"] = cm
    return card


class _AccountFeedProvider:
    """One personal YouTube section. Without a session the grid answers with
    a single honest row pointing at the login button and search stays quiet
    (a logged-out house shouldn't meet the same row on every query).

    With a session the feed rides innertube (the token path) when the TV
    client knows the browseId, and yt-dlp's tab page (the cookie path)
    otherwise or when innertube comes back dry."""

    # every ref here is a plain yt: and resolve() plays it: the declaration
    # is what lets the core hand external yt: refs (a TMDB trailer) to this
    # plugin by declaration alone (docs/plugins.md, ref_prefixes).
    ref_prefixes = ["yt:"]
    browse_id = ""    # innertube TV browseId, when the TV client has one
    feed_url = ""     # yt-dlp tab page (needs the cookiefile)

    @property
    def continue_watching(self) -> bool:
        """The owner's switch for the core's «Continue watching» row — the
        same checkbox as the hub's discover flag (`discover_continue`, ON by
        default): one switch per plugin; off keeps every YouTube row out of
        the home row while the provider stays alive for everything else."""
        return _discover_on()

    async def search(self, query: str, limit: int) -> list[dict]:
        if not _logged_in():
            return []
        return _filter_words(await self._items(), query)[:limit]

    async def browse(self, query: str | None, limit: int,
                     offset: int = 0) -> list[dict]:
        if not _logged_in():
            return [_login_item(self.title)]
        return _filter_words(await self._items(), query)[offset:offset + limit]

    async def _items(self):
        if self.browse_id and (items := await _innertube_browse(self.browse_id)):
            return items
        return await _feed_items(self.feed_url) if self.feed_url else []

    async def resolve(self, ref: str) -> dict:
        # the rows carry plain yt: refs: the same resolver plays them
        return await resolve_ref(ref)


class YoutubeSubsProvider(_AccountFeedProvider):
    """The channels the account follows, as entities (name + avatar + id) —
    the owner's rule: the apartado is YouTube's own «Suscripciones», and it
    means channels, not a video smoothie. Each ref opens the channel's
    card, and the card carries its latest videos."""
    id = "youtube_subs"
    title = "YouTube · Suscripciones"

    async def _items(self):
        return await _channel_list()

    async def detail(self, ref: str, page: int = 0) -> dict:
        if (ref or "").startswith("ch:"):
            return await _channel_detail(ref, page)
        return await _video_detail(ref)


class _TvPagedProvider(_AccountFeedProvider):
    """A personal feed that pages through YouTube's own continuation
    tokens (the TV client's chain): the hub's «cargar más» walks the
    feed's real next pages instead of stopping at the first fifteen. The
    cookie path stays as the fallback when innertube comes back dry."""
    browse_id = ""
    max_pages = 8     # a hard ceiling: deep paging must never fan out wildly
    deep = False      # True: no ceiling — walk to the feed's real bottom

    async def _pages(self, need: int) -> list[dict]:
        if self.deep:
            # the feed has more rows than any ceiling (the owner's history
            # is in the thousands): walk until the window is filled or the
            # feed itself says stop (see _tv_feed_walk)
            return await _tv_feed_walk(self.browse_id, need)
        # TV feed pages carry 15 tiles: enough pages to cover `need` items
        return await _tv_feed_pages(self.browse_id,
                                    min(self.max_pages, (need + 14) // 15))

    async def browse(self, query: str | None, limit: int,
                     offset: int = 0) -> list[dict]:
        if not _logged_in():
            return [_login_item(self.title)]
        items = await self._pages(offset + limit)
        if not items and self.feed_url:
            items = await _feed_items(self.feed_url)
        return _filter_words(items, query)[offset:offset + limit]

    async def _items(self):
        items = await self._pages(60)
        if not items and self.feed_url:
            items = await _feed_items(self.feed_url)
        return items


async def _playlist_list() -> list[dict]:
    """The account's playlists as entities — the real «Listas de
    reproducción»: the TV aggregation's tiles are the playlists themselves
    (name + poster), each ref opening its own paginated videos. Saved
    shorts (VLYS) stay out: their tiles are shorts the TV client won't
    hand over, so the card would open empty."""
    payload = await _innertube_payload("FEplaylist_aggregation")
    if not payload:
        return []
    tiles: list = []
    _walk_key(payload, "tileRenderer", tiles)
    out, seen = [], set()
    for t in tiles:
        ep = ((t.get("onSelectCommand") or {}).get("browseEndpoint") or {})
        bid = str(ep.get("browseId") or "")
        if not bid.startswith("VL") or bid in seen or bid == "VLYS":
            continue
        title = (((t.get("metadata") or {}).get("tileMetadataRenderer") or {})
                 .get("title") or {}).get("simpleText") or ""
        title = title.strip()
        if not title:
            continue
        seen.add(bid)
        item: dict = {"ref": f"pl:{bid}", "title": title, "live": False}
        for th in ((t.get("header") or {}).get("tileHeaderRenderer") or {}).get(
                "thumbnails") or []:
            if th.get("url"):
                item["poster"] = th["url"]
                break
        out.append(item)
    return out


async def _playlist_detail(bid: str, page: int = 0) -> dict:
    """Card of a playlist (ref pl:VL...): one real page of its videos per
    «cargar más», riding the TV feed's own continuation chain — so every
    row carries the date and views the tile says it knows. The title rides
    the aggregation list (cached); an unknown ref still opens."""
    pg = await _tv_feed_page(bid, page)
    title = next((p["title"] for p in await _playlist_list()
                  if p["ref"] == f"pl:{bid}"), "Lista de reproducción")
    return {"ref": f"pl:{bid}", "title": title,
            "episodes": pg["items"], "episodes_more": bool(pg.get("token"))}


class YoutubeWatchLaterProvider(_TvPagedProvider):
    """Ver más tarde — the playlist, all of it: the TV feed pages through
    YouTube's own tokens, so «cargar más» keeps bringing videos instead of
    stopping at fifteen."""
    id = "youtube_wlater"
    title = "YouTube · Ver más tarde"
    browse_id = "VLWL"
    feed_url = "https://www.youtube.com/feed/watch_later"


class YoutubeHistoryProvider(_TvPagedProvider):
    """What the account has been watching — YouTube's own «Historial»,
    everything, dated nothing because the TV feed dates nothing (it says
    so honestly). The half-watched rows ride their own apartado,
    «Continuar viendo», filtered by YouTube's own resume marks (see
    YoutubeContinueProvider).

    Deep: the owner's history is in the thousands and the 8-page ceiling
    stopped the section at ~181 (18-dic bug). This feed walks to its real
    bottom — the last page answers without a token — deduplicating the
    per-session repeats globally and keeping each video's most recent
    row, so «cargar más» keeps going as long as YouTube remembers
    watching."""
    id = "youtube_history"
    title = "YouTube · Historial"
    browse_id = "FEhistory"
    feed_url = "https://www.youtube.com/feed/history"
    deep = True


class YoutubePlaylistsProvider(_AccountFeedProvider):
    """The account's playlists as entities: each row is a playlist, and
    opening it paginates its videos like any other card."""
    id = "youtube_playlists"
    title = "YouTube · Listas de reproducción"

    async def _items(self):
        return await _playlist_list()

    async def detail(self, ref: str, page: int = 0) -> dict:
        if (ref or "").startswith("pl:"):
            return await _playlist_detail(ref[3:], page)
        return await _video_detail(ref)


class YoutubeLikedProvider(_TvPagedProvider):
    """«Vídeos que me gustan» — the liked feed (VLLL), paged."""
    id = "youtube_liked"
    title = "YouTube · Vídeos que me gustan"
    browse_id = "VLLL"
    feed_url = "https://www.youtube.com/playlist?list=LL"


class YoutubeSuggestedProvider(_TvPagedProvider):
    """Sugeridos — the account's own YouTube home (FEwhat_to_watch): the
    recommended mix YouTube shows on this TV, ads skipped. The old cookie
    path (/feed/recommended) answered empty for the device-flow session —
    the 18-dic bug — while the TV home browse is live (probed the same day:
    200, real tiles) and rides the same bearer as every other feed here."""
    id = "youtube_sugeridos"
    title = "YouTube · Sugeridos"
    browse_id = "FEwhat_to_watch"
    feed_url = "https://www.youtube.com/feed/recommended"


class YoutubeContinueProvider(_TvPagedProvider):
    """Continuar viendo — what the account left half-watched. YouTube's TV
    client marks the resumable rows of the history with a progress overlay
    (percentDurationWatched), and this section is exactly those rows: the
    honest «continuar viendo» under YouTube's own name (no continue-watching
    browseId exists on the TV client — every candidate answered 400, probed
    18-dic). Every row announces its progress (progress_pct, and
    resume_seconds when the tile states the duration)."""
    id = "youtube_continue"
    title = "YouTube · Continuar viendo"
    browse_id = "FEhistory"

    async def _pages(self, need: int) -> list[dict]:
        return await _tv_resume_walk(self.browse_id, need)


# One instance each: register() hands them to the core as sources, and the
# hub card below fills its apartados from the very same feeds (one cache,
# one session, one honest login row between the grid and the hub).
# Listas de reproducción stays a source (its card opens playlists) without
# an apartado of its own: the owner's tab list doesn't include it.
_FEED_PROVIDERS = {p.id: p for p in (
    YoutubeSubsProvider(), YoutubeWatchLaterProvider(),
    YoutubeHistoryProvider(), YoutubeSuggestedProvider(),
    YoutubePlaylistsProvider(), YoutubeLikedProvider(),
    YoutubeContinueProvider())}

# The hub apartados (the core's Plugins tab, contract sections()/section()):
# the owner's 18-dic order, and every name is YouTube's own word for the
# surface it mirrors. Sugeridos is the landing page (main: true — the core's
# tab contract: order is list position, nobody reorders) and the TV home
# feed; the half-watched rows ride their own apartado under YouTube's own
# name, «Continuar viendo» — with YouTube's own signal (the resume marks on
# the history tiles) instead of our invention. Podcasts and Tus vídeos are
# gone without a trace (owner's 18-dic lot).
_HUB_SECTIONS = [
    ("sugeridos", "Sugeridos", "youtube_sugeridos"),
    ("suscripciones", "Suscripciones", "youtube_subs"),
    ("ver-mas-tarde", "Ver más tarde", "youtube_wlater"),
    ("historial", "Historial", "youtube_history"),
    ("me-gustan", "Vídeos que me gustan", "youtube_liked"),
    ("continuar-viendo", "Continuar viendo", "youtube_continue"),
]

# The hub's landing tab (the core opens the section that declares main).
_MAIN_SECTION = "sugeridos"

# Per-row actions (the core's 18-dic contract): each mutation declares the
# opaque action the core sends back to POST /section/mutate, the button
# label, and an optional mdi glyph. Only sections whose rows the route can
# actually act on declare anything — a declaration without a working action
# is a dead button, and the core retires those. The ``kind`` (the core's
# 19-dic contract) pins the semantics so the house paints its own icons
# (quitar → minus, like → thumb-up, watch-later → clock-plus) without
# guessing from words: verified-true on a remove empties the row from the
# grid; on an add it confirms and the row stays.
# The 19-dic lot adds the four new actions (remove from Historial, remove
# from Continuar viendo, and the two ADDs — watch-later and like — where
# discovery happens: the rows you meet without having asked). The ADDs also
# ride the pseudo-section "detalle": the video card's own actions (the
# contract proposed to the core's INBOX 19-dic — the core doesn't know it
# yet; sections() never publishes it, the route already honors it).
_ADD_MUTATIONS = [
    {"action": "watch-later", "kind": "add", "label": "Añadir a Ver más tarde",
     "icon": "mdi-bookmark-plus-outline"},
    {"action": "like", "kind": "add", "label": "Me gusta",
     "icon": "mdi-thumb-up-outline"},
]
_SECTION_MUTATIONS = {
    "sugeridos": [dict(m) for m in _ADD_MUTATIONS],
    "ver-mas-tarde": [{"action": "remove", "kind": "remove",
                       "label": "Quitar de Ver más tarde",
                       "icon": "mdi-bookmark-remove-outline"}],
    "historial": [{"action": "remove", "kind": "remove",
                   "label": "Quitar del historial",
                   "icon": "mdi-delete-outline"}]
    + [dict(m) for m in _ADD_MUTATIONS],
    "me-gustan": [{"action": "unlike", "kind": "remove",
                   "label": "Quitar «me gusta»",
                   "icon": "mdi-thumb-down-outline"}],
    "continuar-viendo": [{"action": "remove", "kind": "remove",
                          "label": "Quitar de Continuar viendo",
                          "icon": "mdi-eye-off-outline"}]
    + [dict(m) for m in _ADD_MUTATIONS],
    # the video card (ficha): the route accepts it today; the core picks it
    # up when the detail-actions contract lands (INBOX 19-dic proposal).
    "detalle": [dict(m) for m in _ADD_MUTATIONS],
}

# The Discover opt-in (owner's 18-dic refinement): the plugin's Continuar
# viendo rows can ride the core's Discover on-the-go row, but only if the
# owner asks — the checkbox is ON by default (every plugin lends its
# half-watched rows to the home row unless the owner says off). When ON
# (and a session is actually logged in, so the rows exist), the section
# declares `discover: true` in sections() and the core mounts them there
# (contract sent to the core's INBOX 18-dic).


def _discover_on() -> bool:
    """Default ON (the owner's 24-dic word: one continue-watching row with
    everything half-watched, every plugin lending unless it says off).
    'off' keeps the list in the plugin's own tabs."""
    v = ("on" if _cfg().get("discover_continue") in (None, "")
           else str(_cfg().get("discover_continue")).strip().lower())
    return v not in ("off", "0", "false", "no", "n")


def _showcase_on() -> bool:
    """Default OFF (the owner, 27-dic: «en Plugin highlights salen mil
    porquerías de youtube»): YouTube's main tab is a feed, not a showcase,
    and lends nothing to the home's streaming row until its owner says on."""
    v = ("off" if _cfg().get("showcase") in (None, "")
            else str(_cfg().get("showcase")).strip().lower())
    return v in ("on", "1", "true", "yes", "y")


# ---- providers ---------------------------------------------------------------------------

class YoutubeProvider:
    id = "youtube"
    title = "YouTube"
    # every ref this plugin publishes (and every ref TMDB publishes) is a
    # plain yt:<id>: the declaration is what makes the core's TMDB card offer
    # its Trailer button and route it here (docs/plugins.md, ref_prefixes).
    ref_prefixes = ["yt:"]

    @property
    def continue_watching(self) -> bool:
        """The owner's switch for the core's «Continue watching» row — the
        same checkbox as the hub's discover flag (`discover_continue`, ON by
        default): one switch per plugin; off keeps every YouTube row out of
        the home row while the provider stays alive for everything else."""
        return _discover_on()

    async def search(self, query: str, limit: int) -> list[dict]:
        return await search_videos(query, limit)

    async def browse(self, query: str | None, limit: int,
                     offset: int = 0) -> list[dict]:
        # YouTube has no meaningful showcase without a query (the trending
        # page is gone): the grid is a search box. With one, the grid pages
        # the real searcher deep — capped at ~100 because that is where
        # YouTube's own search runs out and further continuations would only
        # eat the provider timeout.
        if not (query or "").strip():
            return []
        items = await search_videos(query, min(limit + offset, 100))
        return items[offset:]

    async def sections(self) -> list[dict]:
        """The hub apartados this provider fills (contract: sections() ->
        [{id, title, main?, mutations?, discover?}]). The core shows the
        card only because section() is here too — a listed apartado nobody
        can fill is no apartado. The list position is the tab order (the
        core never reorders) and `main` marks the landing tab; `mutations`
        declares the per-row actions this plugin's /section/mutate route
        honors. `discover: true` on Continuar viendo (checkbox
        `discover_continue` ON and a live session) asks the core to mount
        those rows in its Discover continue-watching row — without the
        checkbox, or without a session, the flag simply doesn't exist."""
        out = []
        for sid, title, _ in _HUB_SECTIONS:
            d: dict = {"id": sid, "title": title}
            if sid == _MAIN_SECTION:
                d["main"] = True
                if not _showcase_on():
                    # the home's streaming row lends every hub's main shelf
                    # unless the section says it isn't showcase material
                    d["showcase"] = False
            if ms := _SECTION_MUTATIONS.get(sid):
                d["mutations"] = [dict(m) for m in ms]
            if (sid == "continuar-viendo" and _discover_on()
                    and _logged_in()):
                d["discover"] = True
            out.append(d)
        return out

    async def section(self, section_id: str, limit: int,
                      offset: int = 0) -> list[dict]:
        """One apartado, filled by its account feed with the usual item
        shape (opaque refs) — and paged: browse() owns the walk through the
        feed's real pages, the honest login row without a session, and the
        quiet unknown-apartado answer: nothing, never an error."""
        for sid, _title, feed_id in _HUB_SECTIONS:
            if sid == section_id:
                return await _FEED_PROVIDERS[feed_id].browse(None, limit, offset)
        return []

    async def detail(self, ref: str, page: int = 0) -> dict:
        # the hub hands every item to its own provider: ch: rows are channel
        # cards, pl: rows playlist cards, yt: rows (search, trailers,
        # sections) get the video card — the ficha paints the description
        # the core re-forwards from here.
        if (ref or "").startswith("ch:"):
            return await _channel_detail(ref, page)
        if (ref or "").startswith("pl:"):
            return await _playlist_detail(ref[3:], page)
        return await _video_detail(ref)

    async def resolve(self, ref: str) -> dict:
        return await resolve_ref(ref)


class YoutubeLiveProvider:
    id = "youtube_live"
    title = "YouTube · Live"
    media = "tv"
    ref_prefixes = ["yt:"]   # the live rows are plain yt: refs too

    @property
    def continue_watching(self) -> bool:
        """The owner's switch for the core's «Continue watching» row — the
        same checkbox as the hub's discover flag (`discover_continue`, ON by
        default): one switch per plugin; off keeps every YouTube row out of
        the home row while the provider stays alive for everything else."""
        return _discover_on()

    async def search(self, query: str, limit: int) -> list[dict]:
        items = await live_items()
        q = (query or "").strip().lower()
        if not q:
            return items[:limit]
        words = q.split()
        out = [it for it in items
               if all(w in f"{it['channel']} {it['title']}".lower()
                      for w in words)]
        return out[:limit]

    async def browse(self, query: str | None, limit: int,
                     offset: int = 0) -> list[dict]:
        items = await self.search(query or "", limit + offset)
        return items[offset:]

    async def resolve(self, ref: str) -> dict:
        # the live items carry plain yt: refs: the same resolver plays them
        # (and the core's v2 trailers use that ref as its stable interface).
        return await resolve_ref(ref)


# ---- own router: live HLS relay + status ---------------------------------------------------

router = APIRouter(prefix="/api/x-yt", tags=["va-yt"])

_hls_sessions: dict[str, dict] = {}   # tok → {vid, master, ts, vod, subs}

_client = None
_client_loop = None


def _http():
    """Shared client, bound to the loop that created it (tests, rescans…)."""
    global _client, _client_loop
    loop = asyncio.get_running_loop()
    if _client is None or _client.is_closed or _client_loop is not loop:
        import httpx
        _client = httpx.AsyncClient(timeout=httpx.Timeout(20.0, read=None),
                                    follow_redirects=True)
        _client_loop = loop
    return _client


def _b64u(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


def _unb64u(s: str) -> str:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)).decode()


def _seg_ok_host(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in _SEG_HOSTS)


def _seg_url(vid: str, tok: str, abs_url: str) -> str:
    # The seg path carries the origin's extension (…/seg.ts?u=…): the core's
    # mp4 remux runs an ffmpeg whose HLS demuxer refuses segments whose
    # path has no extension («not in allowed_segment_extensions», verified
    # 2026-12-15 with the Echo Show). YouTube's CMAF fragments end in .php,
    # which that list doesn't know either — they are fMP4, so they ride as
    # .m4s and ffmpeg sniffs the truth from the bytes.
    ext = urlparse(abs_url).path.lower().rsplit(".", 1)[-1]
    ext = {"php": "m4s"}.get(ext, ext)
    if not re.fullmatch(r"[a-z0-9]{1,5}", ext):
        ext = "bin"
    return f"/api/x-yt/hls/{vid}/{tok}/seg.{ext}?u={_b64u(abs_url)}"


def _rewrite_hls(text: str, vid: str, tok: str, base: str) -> str:
    """Every URI/URL inside a playlist (master or media) goes through the
    plugin's seg endpoint: the player never talks to googlevideo directly."""
    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            out.append(line)
        elif s.startswith("#"):
            out.append(re.sub(
                r'URI="([^"]+)"',
                lambda m: f'URI="{_seg_url(vid, tok, urljoin(base, m.group(1)))}"',
                line))
        elif s.startswith(("http://", "https://")):
            out.append(_seg_url(vid, tok, s))
        else:
            out.append(line)
    return "\n".join(out) + "\n"


def _session(vid: str, tok: str) -> dict:
    ent = _hls_sessions.get(tok)
    if not ent or ent["vid"] != vid or time.monotonic() - ent["ts"] > TTL_HLS:
        raise HTTPException(404, "live session expired: play again")
    return ent


@router.get("/hls/{vid}/{tok}/master.m3u8")
async def hls_master(vid: str, tok: str, q: int = 360):
    """``?q=<height>`` lifts the entry point of the ladder for devices with
    decoding headroom: the core's oven maps the master's FIRST variant, so
    with q the first variant is the lowest one at or above that height (see
    _filter_master_avc1). The default is 360 — the owner's Show-5 floor
    trial (December 2026): 240 was the safe guess, 360 is what the little
    Show digests without blinking (verified with captures; if a video ever
    freezes, ?q=240 is the honest retreat). ABR players (web, Panel) ride
    the ladder themselves and ignore the entry point; the core can pin any
    height per destination with ?q= (and the ficha's selector rides it)."""
    ent = _session(vid, tok)
    ent["last"] = time.monotonic()
    try:
        r = await _http().get(ent["master"], headers=STREAM_HEADERS)
        r.raise_for_status()
    except Exception:  # noqa: BLE001
        raise HTTPException(502, "the live master did not answer")
    text = (_filter_master_avc1(r.text, floor=max(0, q))
            if ent.get("vod") else r.text)
    # the uploader's language gets the DEFAULT slot (and the head of its
    # group): without it a dubbed video starts on whatever rendition Google
    # listed first — the owner heard an Arabic AI dub on an English video
    text = _master_prefer_original(text, str(ent.get("orig") or ""))
    return Response(_rewrite_hls(text, vid, tok, str(r.url)),
                    media_type="application/vnd.apple.mpegurl",
                    headers={"Cache-Control": "no-cache"})


@router.get("/hls/{vid}/{tok}/subs/{idx}.vtt")
async def hls_subs(vid: str, tok: str, idx: str):
    """Subtitle sidecar for an HLS session (the VOD path): same story as
    vod_subs — timedtext needs the headers a <track> can't carry."""
    ent = _session(vid, tok)
    return await _serve_sub(ent, idx)


# ---- sidecar VTT normalization ------------------------------------------------
# YouTube's automatic captions arrive from timedtext in a shape a plain
# ``<track>`` paints wrong (owner's 18-dic capture, fullscreen web: text
# glued to the left, two lines like a teleprompter). The live file (a
# Sonoff video with auto-es, 18-dic) shows all three causes in the bytes:
#
#   * every cue carries its own positioning (``align:start position:0%``,
#     and sometimes ``line:``/``vertical:``/``region:``) — the TV player's
#     coordinates, which pin the text to the left edge instead of letting
#     the player center it like every other subtitle;
#   * the ASR's roll-up protocol: each preview cue repeats the previous
#     phrase as its FIRST line and adds the new one below — the TV player
#     animates that, a ``<track>`` just paints both lines, which is the
#     «frase anterior arriba + actual abajo» of the capture;
#   * cues that overlap in time (the old line stays open into the next —
#     the file measured 18-dic was contiguous, but other timedtext shapes
#     do overlap, and then the browser paints two cues at once).
#
# The fix rides where the sidecar is born (_serve_sub): strip every
# per-cue setting, drop the roll-up echo (the phrase already had its own
# cue — the cue count and every phrase survive, only the repeat dies),
# and close each cue where the next one opens. The WEBVTT header is kept
# whole. Anything that isn't VTT passes through untouched.

_VTT_CUE = re.compile(
    r"^((?:\d{1,2}:)?\d{1,2}:\d{2}[.,]\d{1,3})\s*-->\s*"
    r"((?:\d{1,2}:)?\d{1,2}:\d{2}[.,]\d{1,3})(.*)$")


def _vtt_ts_secs(ts: str) -> float:
    ts = ts.strip().replace(",", ".")
    parts = ts.split(":")
    secs = float(parts[-1]) + float(parts[-2]) * 60
    if len(parts) == 3:
        secs += float(parts[0]) * 3600
    return secs


def _secs_to_vtt(secs: float) -> str:
    ms = int(round(max(0.0, secs) * 1000))
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def _normalize_vtt(text: str) -> str:
    """Rewrite a WebVTT with no per-cue positioning, no roll-up echoes and
    no overlapping cues (see the block above). Not VTT → passes through."""
    text = text.lstrip("\ufeff")
    if not text.lstrip().startswith("WEBVTT"):
        return text
    # blocks split on TRULY empty lines only: timedtext pads its cues with
    # single-space lines, and a browser paints those as cue content — so
    # must we (whitespace-only lines are dropped from the text below)
    blocks: list[list[str]] = [[]]
    for ln in text.splitlines():
        if ln == "":
            if blocks[-1]:
                blocks.append([])
        else:
            blocks[-1].append(ln)
    # entries: ("raw", lines) for the header and NOTE/REGION blocks,
    #          ("cue", id_lines, start, end, text_lines) for cues
    entries: list = []
    for i, b in enumerate(blocks):
        if not b:
            continue
        ti = next((k for k, ln in enumerate(b) if _VTT_CUE.match(ln)), None)
        if i == 0 or ti is None:
            entries.append(("raw", b))
        else:
            m = _VTT_CUE.match(b[ti])
            entries.append(("cue", b[:ti], _vtt_ts_secs(m.group(1)),
                            _vtt_ts_secs(m.group(2)),
                            [ln for ln in b[ti + 1:] if ln.strip()]))
    cues = [i for i, e in enumerate(entries) if e[0] == "cue"]
    prev_text: str | None = None
    for k, i in enumerate(cues):
        _, ids, start, end, txt = entries[i]
        # the roll-up echo: this cue opens with the previous cue's whole
        # phrase — the preview/final pair of timedtext. The phrase keeps
        # its cue and its screen time; the repeat goes.
        if (prev_text is not None and len(txt) > 1
                and txt[0].strip() == prev_text):
            txt = txt[1:]
        prev_text = "\n".join(t.strip() for t in txt).strip()
        # never two cues active: cue N closes where cue N+1 opens
        if k + 1 < len(cues):
            nxt = entries[cues[k + 1]][2]
            if end > nxt:
                end = max(start, nxt)
        entries[i] = ("cue", ids, start, end, txt)
    out: list[str] = []
    for e in entries:
        if e[0] == "raw" and not e[1]:
            continue
        if out:
            out.append("")
        if e[0] == "raw":
            out.extend(e[1])
        else:
            _, ids, start, end, txt = e
            out.extend(ids)
            out.append(f"{_secs_to_vtt(start)} --> {_secs_to_vtt(end)}")
            out.extend(txt)
    return "\n".join(out).rstrip() + "\n"


async def _serve_sub(ent: dict, idx: str) -> Response:
    subs = ent.get("subs") or []
    if not idx.isdigit() or int(idx) >= len(subs):
        raise HTTPException(404, "no such subtitle track")
    try:
        r = await _http().get(subs[int(idx)], headers=STREAM_HEADERS)
        r.raise_for_status()
    except Exception:  # noqa: BLE001
        raise HTTPException(502, "the subtitle origin did not answer")
    # the sidecar is born normalized: the auto-caption VTT YouTube hands
    # out overlaps its cues and pins them left (the teleprompter of the
    # owner's 18-dic capture); a <track> paints exactly what it gets
    try:
        body = _normalize_vtt(r.content.decode("utf-8", "replace")).encode("utf-8")
    except Exception:  # noqa: BLE001 — a failed rewrite must not eat the track
        body = r.content
    return Response(body, media_type="text/vtt; charset=utf-8",
                    headers={"Cache-Control": "no-store"})


@router.get("/hls/{vid}/{tok}/seg")
@router.get("/hls/{vid}/{tok}/seg.{ext}")
async def hls_seg(vid: str, tok: str, u: str, request: Request,
                  ext: str = ""):
    """One resource of the stream: a playlist (rewritten again) or a
    segment (piped). Only Google's video hosts: this is not an open proxy.
    A Range from the player (BYTERANGE segments, or a byte seek inside a
    chunk) rides through to the origin — the relay is a pipe, not a cache."""
    ent = _session(vid, tok)
    ent["last"] = time.monotonic()
    try:
        url = _unb64u(u)
    except Exception:  # noqa: BLE001
        raise HTTPException(400, "bad seg token")
    if not url.startswith(("http://", "https://")) or not _seg_ok_host(url):
        raise HTTPException(403, "host not allowed")
    headers = dict(STREAM_HEADERS)
    if rng := request.headers.get("range"):
        headers["Range"] = rng
    # A 403 mid-stream is the bucket running dry, not the video ending: hold
    # the device's request open and retry (~30 s) so the player rides through
    # on its buffer — a clean cut with resurrection, never an ExoPlayer
    # (1,-1) in the user's face. Only after that does the relay admit defeat.
    r = None
    for attempt in range(4):
        try:
            r = await _http().get(url, headers=headers)
            if r.status_code != 403:
                break
        except Exception:  # noqa: BLE001
            r = None
        await asyncio.sleep(2.0 * (2 ** attempt))
    if r is None:
        raise HTTPException(502, "the live origin did not answer")
    try:
        r.raise_for_status()
    except Exception:  # noqa: BLE001
        raise HTTPException(502, "the live origin did not answer")
    ctype = r.headers.get("content-type", "")
    if "mpegurl" in ctype or urlparse(url).path.endswith(".m3u8"):
        return Response(_rewrite_hls(r.text, vid, tok, str(r.url)),
                        media_type="application/vnd.apple.mpegurl",
                        headers={"Cache-Control": "no-cache"})
    hdrs = {}
    if cr := r.headers.get("content-range"):
        hdrs["Content-Range"] = cr
    return Response(r.content, status_code=r.status_code,
                    media_type=ctype or "application/octet-stream",
                    headers=hdrs)


async def _vod_cut(vid: str, tok: str, ext: str, start: int):
    """The cut a dumb device can't do on its own: the bar relaunches the
    same media URL with ``?start=N`` and ffmpeg seeks the mp4 by index
    (``-ss`` before ``-i``: one Range request at the keyframe's byte, which
    this very relay stitches) and copies it into TS — the container the
    Show and the Panel digest raw, no re-encode, same bytes. The answer is
    a one-way stream (no Range inside it): to jump again the bar relaunches
    with a new start, exactly what it does for every other dumb device."""
    base = os.environ.get("VASS_PUBLIC_URL", "").rstrip("/")
    if not base:
        raise HTTPException(502, "the cut needs VASS_PUBLIC_URL")
    # ffmpeg runs on this same machine and the box often can't hairpin to
    # its own LAN IP (verified December 2026: the public-URL input just
    # times out): dial the relay through loopback, same port.
    u = urlparse(base)
    if u.scheme == "http" and u.hostname:
        netloc = "127.0.0.1" + (f":{u.port}" if u.port else "")
        base = f"{u.scheme}://{netloc}"
    src = f"{base}/api/x-yt/vod/{vid}/{tok}/media.{ext}"
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "warning",
           "-ss", str(int(start)), "-i", src, "-c", "copy",
           "-f", "mpegts", "pipe:1"]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
    except (FileNotFoundError, OSError) as e:  # noqa: BLE001
        raise HTTPException(502, f"the cut needs ffmpeg ({e})")

    async def body():
        try:
            while True:
                chunk = await proc.stdout.read(64 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            # the device hung up (next seek, stop): don't leave ffmpeg
            # piping into nowhere
            if proc.returncode is None:
                proc.kill()
            await proc.wait()

    return StreamingResponse(body(), media_type="video/mp2t",
                             headers={"Cache-Control": "no-store"})


@router.api_route("/vod/{vid}/{tok}/media.{ext}", methods=["GET", "HEAD"])
async def vod_media(vid: str, tok: str, ext: str, request: Request,
                    start: int = 0):
    """One progressive VOD file, re-proxied from googlevideo with the range
    normalized: the origin 403s on no-Range / ``bytes=0-`` requests, which is
    exactly what ffmpeg (Echo Show) and ExoPlayer (Panel) send. The device
    never learns about googlevideo: UA/Referer die here, with the origin.
    ``?start=N`` cuts the answer at N seconds (the dumb-device seek)."""
    ent = _vod_sessions.get(tok)
    if not ent or ent["vid"] != vid or time.monotonic() - ent["ts"] > TTL_HLS:
        raise HTTPException(404, "vod session expired: play again")
    ent["last"] = time.monotonic()
    if not _seg_ok_host(ent["url"]):
        raise HTTPException(403, "host not allowed")
    ctype = {"mp4": "video/mp4", "webm": "video/webm", "mkv": "video/x-matroska"} \
        .get(ext, "application/octet-stream")
    if request.method == "HEAD":
        return Response(status_code=200, media_type=ctype,
                        headers={"Accept-Ranges": "bytes"})
    if start > 0:
        return await _vod_cut(vid, tok, ext, start)
    rng = request.headers.get("range")
    if _range_is_bounded(rng):
        s, e = _bounded_range(rng, 1 << 62)  # already bounded: honour it
        full = False
    else:
        # open-ended / suffix / none: the truth about the size comes from a
        # one-byte probe (yt-dlp's filesize can lie, and an end past the EOF
        # is a fresh 403)
        size = ent.get("size") or await _probe_size(ent["url"])
        if not size:
            raise HTTPException(502, "the origin won't tell the file size")
        ent["size"] = size
        s, e = _bounded_range(rng, size)
        full = rng is None
        if s >= size:
            raise HTTPException(416, "range past the end of the file")
    client = _http()

    def _ask(start: int, stop: int):
        h = dict(STREAM_HEADERS)
        h["Range"] = f"bytes={start}-{stop}"
        return client.send(client.build_request("GET", ent["url"], headers=h),
                           stream=True)

    async def _ask_patient(start: int, stop: int, first: bool = False):
        """One chunk, with Google's throttle in mind: a 403 is the bucket
        emptying and it refills on Google's clock. Mid-stream, back off over
        the best part of a minute before admitting defeat — the device waits
        on its buffer meanwhile (ffmpeg stalls reading, ExoPlayer retries):
        a short block is a hiccup on the picture, not a death. The FIRST
        chunk is different (owner's rule, 2026-12-15): if the picture can't
        start in ~6 s, say so — a device frozen at 00:00 eating backoffs in
        silence is worse than an honest error. Returns None when it won't
        come."""
        tries, wait = (2, 2.5) if first else (5, 4.0)
        for attempt in range(tries):
            cand = None
            try:
                cand = await _ask(start, stop)
            except Exception:  # noqa: BLE001
                pass
            if cand is not None:
                if cand.status_code in (200, 206):
                    return cand
                await cand.aclose()
                if cand.status_code != 403:
                    return None
            if attempt < tries - 1:
                await asyncio.sleep(wait * (attempt + 1))
        return None

    up = await _ask_patient(s, min(s + VOD_CHUNK - 1, e), first=True)
    if up is None:
        raise HTTPException(502, "Google no está respondiendo ahora mismo "
                                 "(IP saturada): inténtalo en un momento")
    m = re.search(r"/(\d+)\s*$", up.headers.get("content-range") or "")
    total = m.group(1) if m else "*"

    resp_h = {"Accept-Ranges": "bytes", "Cache-Control": "no-store"}
    if full:
        # googlevideo only knows 206; a device that asked for the whole file
        # expects a plain 200 with the full length — give it that face.
        status = 200
    else:
        status = 206
        resp_h["Content-Range"] = f"bytes {s}-{e}/{total}"
    resp_h["Content-Length"] = str(e - s + 1)

    async def body():
        # stitch the span from chunk-sized fetches (one per VOD_CHUNK). A
        # chunk that won't come after the patient retries just ends the body:
        # the device sees the length short and re-asks (ffmpeg reconnects,
        # ExoPlayer retries). Between chunks the relay paces to the stream's
        # own bitrate (_pace_sleep): that's what keeps the whole stitching
        # under Google's radar, and the device's buffer still fills faster
        # than it drains.
        part, cur, stop = up, s, min(s + VOD_CHUNK - 1, e)
        while True:
            try:
                async for chunk in part.aiter_bytes(64 * 1024):
                    yield chunk
            finally:
                await part.aclose()
            if stop >= e:
                return
            await asyncio.sleep(_pace_sleep(ent))
            cur, stop = stop + 1, min(stop + VOD_CHUNK, e)
            part = await _ask_patient(cur, stop)
            if part is None:
                return

    return StreamingResponse(body(), status_code=status, headers=resp_h,
                             media_type=ctype)


@router.get("/vod/{vid}/{tok}/subs/{idx}.vtt")
async def vod_subs(vid: str, tok: str, idx: str):
    """One subtitle track as WebVTT, re-proxied: the timedtext origin wants
    the same UA/Referer as the media and a browser can't put either on a
    ``<track>``. The web player mounts the answer as a sidecar; dumb
    players never see this URL (they can't display sidecar subs)."""
    ent = _vod_sessions.get(tok)
    if not ent or ent["vid"] != vid or time.monotonic() - ent["ts"] > TTL_HLS:
        raise HTTPException(404, "vod session expired: play again")
    ent["last"] = time.monotonic()
    return await _serve_sub(ent, idx)


@router.get("/channels")
async def channels():
    """The live channels the plugin sees right now (what the TV grid gets)."""
    return {"channels": await live_items()}


# ---- login endpoints (device flow) ---------------------------------------------------

@router.post("/login/start")
async def login_start():
    """Start the device flow: {url, code} is what the core shows on screen —
    the user types the code at that URL on any other device. Re-call while
    a flow is alive and you get the same code back."""
    return await _oauth_start()


@router.get("/login/status")
async def login_status():
    """Poll the flow (the core calls it while the code is on screen).
    state: pending | authorized | expired | denied | error | none."""
    return await _oauth_poll()


@router.post("/login/finish")
async def login_finish():
    """Poll right now (the core calls it when it believes the code has been
    typed): same answer as /login/status, without respecting the interval."""
    return await _oauth_poll(force=True)


@router.post("/login")
async def login_generic():
    """The core's generic <router>/login convention. YouTube's login is not
    one click: start a FRESH flow and answer 425 with the code in the
    message, so even the generic UI shows what the user must type. Fresh,
    always: whoever clicks «Iniciar sesión» again after a dead attempt faces
    a code Google has already burned (typed and approved, or abandoned) —
    re-offering it is the «código usado» dead end the owner walked into.
    And when a session already exists, this is how you ADD another account:
    the flow completes into a new entry, the stored ones ride untouched."""
    pub = await _oauth_start(fresh=True)
    raise HTTPException(425, f"Teclea el código {pub['code']} en {pub['url']} "
                             "para completar el inicio de sesión")


@router.get("/accounts")
async def accounts_list():
    """The Google accounts on this plugin (multi-account): each carries a
    name, whether it has real cookies, and which one is active — the active
    one is what every feed, section and play rides."""
    act = str(_cfg().get("yt_active") or "")
    accts = _accounts()
    act = next((a["id"] for a in accts if a["id"] == act),
               accts[0]["id"] if accts else "")
    return {"active": act, "accounts": [
        {"id": a["id"], "name": a.get("name") or "YouTube",
         "user": a.get("user") or "", "active": a["id"] == act,
         "cookies": bool(str(a.get("cookies") or "").strip())}
        for a in accts]}


async def _account_target(request: Request) -> str:
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 — no body at all: nothing to act on
        body = {}
    aid = str((body or {}).get("id") or "")
    if not any(a.get("id") == aid for a in _accounts()):
        raise HTTPException(404, "no such account")
    return aid


@router.post("/accounts/active")
async def accounts_active(request: Request):
    """Switch the active account (feeds, sections and plays move to it)."""
    aid = await _account_target(request)
    if _api:
        _api.set_config({"yt_active": aid})
    _cache.clear()       # every personal feed changes with the account
    _tv_walks.clear()
    return await accounts_list()


@router.post("/accounts/remove")
async def accounts_remove(request: Request):
    """Forget one account (its tokens and cookies die with it). Removing the
    active one hands the house to the next survivor; removing the last one
    is a plain sign-out."""
    aid = await _account_target(request)
    accts = [a for a in _accounts() if a.get("id") != aid]
    active = str(_cfg().get("yt_active") or "")
    if active == aid:
        active = accts[0]["id"] if accts else ""
    _save_accounts(accts, active)
    _cache.clear()
    _tv_walks.clear()
    return await accounts_list()


@router.post("/logout")
async def logout():
    """Sign out of everything: every account's tokens, cookies and cached
    identity are gone, the settings honestly fall back to «Iniciar sesión».
    (The state is config, read live — there is no cache to lie about.)"""
    global _login_flow
    _login_flow = None
    if _api:
        _api.set_config({"yt_accounts": [], "yt_active": "", "yt_cookies": "",
                         "yt_user": "", "yt_tokens": {}, "yt_cookies_ts": 0,
                         "yt_channel": ""})
    _cache.clear()
    _tv_walks.clear()
    return {"logged": False}


@router.post("/unsubscribe")
async def unsubscribe(request: Request):
    """Unsubscribe the active account from one channel (body:
    ``{"channel": "ch:UC…", "dry_run": bool?}``). This MUTATES the owner's
    YouTube account, so the contract is deliberately strict: the channel
    must be in the subscription list (404 otherwise), the answer carries
    ``verified`` — the list re-read from YouTube after the call, the
    channel gone — and ``dry_run`` proves the wiring without sending a
    byte. Errors: 400 no session or bad ref, 404 not subscribed (or the
    list unreadable), 502 YouTube refused the mutation."""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 — no body: nothing to act on
        body = {}
    ref = str((body or {}).get("channel") or "")
    dry = bool((body or {}).get("dry_run"))
    if not _logged_in():
        raise HTTPException(400, LOGIN_HINT)
    try:
        uc = _channel_id_of(ref)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    try:
        res = await _unsubscribe_channel(uc, dry)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    if not res["ok"] and not res["dry_run"]:
        raise HTTPException(502, f"YouTube no ha completado la baja: "
                                 f"{res.get('detail')}")
    return res


@router.post("/section/mutate")
async def section_mutate(request: Request):
    """One row action on a hub section (body: ``{"section", "ref", "action",
    "dry_run"?}``). The core's 18-dic contract: sections declare their
    mutations and this single route honors them, with the unsubscribe's
    discipline — the browser's own innertube action, ``verified`` from a
    fresh re-read of YouTube (true is the only answer that removes the row
    from the grid), and ``dry_run`` proving the wiring without sending a
    byte. The 19-dic lot: ver-mas-tarde/me-gustan keep their actions;
    historial and continuar-viendo answer ``remove`` (the tile's own
    /feedback token and the watchtime bookkeeping that finishes the
    video); ``like`` and ``watch-later`` are the ADDs (idempotent: already
    there answers verified true without sending anything) and ride
    sugeridos/historial/continuar-viendo plus the pseudo-section
    ``detalle`` (the video card — proposal in the core's INBOX). Every
    verification re-reads YouTube through no cache at all, with one
    invalidate-and-retry before it says false. Errors: 400 no session /
    unknown section-action / bad ref, 404 the row isn't in the section,
    502 YouTube refused the mutation."""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 — no body: nothing to act on
        body = {}
    section = str((body or {}).get("section") or "")
    action = str((body or {}).get("action") or "")
    ref = str((body or {}).get("ref") or "")
    dry = bool((body or {}).get("dry_run"))
    if not _logged_in():
        raise HTTPException(400, LOGIN_HINT)
    allowed = {m["action"] for m in _SECTION_MUTATIONS.get(section, [])}
    if not allowed or action not in allowed:
        raise HTTPException(400, f"la sección {section or '(vacía)'} no "
                                 f"declara la acción {action or '(vacía)'}")
    try:
        vid = _video_id_of(ref)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    out = {"section": section, "action": action, "ref": f"yt:{vid}"}
    if dry:
        return {"ok": True, "dry_run": True, "sent": False, "verified": None,
                "note": "dry-run: no se ha enviado nada a YouTube", **out}
    try:
        if action == "unlike":
            res = await _unlike_video(vid)
        elif action == "like":
            res = await _like_video(vid)
        elif action == "watch-later":
            res = await _watch_later_add(vid)
        elif section == "historial":
            res = await _history_remove(vid)
        elif section == "continuar-viendo":
            res = await _continue_remove(vid)
        else:   # ver-mas-tarde (the only other section declaring "remove")
            res = await _watch_later_remove(vid)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    if not res["ok"]:
        raise HTTPException(502, f"YouTube no ha completado la acción: "
                                 f"{res.get('detail')}")
    return {"ok": True, "dry_run": False, "sent": res.get("sent", True),
            **out, "detail": res.get("detail"), "verified": res.get("verified")}


@router.get("/status")
async def status():
    # The generic convention (POST /login once + GET /status polling) is all
    # some screens ever call — so this poll is what must drive the device flow
    # to completion. Without it an approved code sits unexchanged until it
    # expires: Google said «continue on the television», nobody ever asked
    # Google for the token, and the settings stayed «Iniciar sesión» forever
    # (the owner's first real login, 2026-12-16). The flow's own interval is
    # respected inside _oauth_poll, so polling status hard stays polite.
    if _login_flow:
        await _oauth_poll()
    try:
        import yt_dlp
        ytdlp = yt_dlp.version.__version__
    except Exception:  # noqa: BLE001
        ytdlp = "not installed"
    return {
        "version": __version__,
        "yt_dlp": ytdlp,
        "safe_search": _safe_on(),
        "search_language": _lang() or None,
        "channels_configured": len(_channels_cfg()),
        "lives_now": len(await live_items()),
        # the core's login convention (SourcesHubView): logged/user/login_error
        "logged": _logged_in(),
        "user": _session_user() if _logged_in() else "",
        "login_error": _login_error,
        "login": ({"url": _login_flow["url"], "code": _login_flow["code"]}
                  if _login_flow else None),
        # multi-account view (the core's settings can list, switch and delete
        # without knowing anything about YouTube): same live state as logged,
        # read from the stored accounts on every call.
        **(await accounts_list()),
    }


# ---- registration -------------------------------------------------------------------------

def _stale_module(manifest_path: str, mem_version: str) -> str | None:
    """The warning text when the manifest on disk disagrees with the code
    being registered — None when they agree. The core's update flow
    (drop + rescan) reuses the module already sitting in sys.modules: pip
    writes the new code, the manifest is read fresh from disk, but the
    functions in memory stay the old ones and the log cheerfully announces
    a version that never went live. Proven 17-dic, silently: the owner
    updated to 0.8.1, «v0.8.1 loaded» filled the log, and the 0.8.0 flat
    tab kept serving undated channel rows for hours. A diagnostic only —
    a missing or unreadable manifest never takes the plugin down."""
    try:
        import json
        with open(manifest_path, encoding="utf-8") as f:
            disk = str(json.load(f).get("version") or "")
    except Exception:  # noqa: BLE001 — diagnostics never bite
        return None
    if disk and disk != mem_version:
        return (f"va-yt: STALE MODULE — the code in memory is v{mem_version} "
                f"but the manifest on disk says v{disk}: the update did not "
                f"re-import (sys.modules). Only a server restart actually "
                f"loads v{disk}.")
    return None


def register(api) -> None:
    global _api
    _api = api
    if msg := _stale_module(os.path.join(os.path.dirname(__file__),
                                         "manifest.json"), __version__):
        log.warning(msg)
    # yt-dlp is not instant: 20 s per provider call instead of the default 15.
    api.add_provider(YoutubeProvider(), timeout=20)
    api.add_provider(YoutubeLiveProvider(), timeout=20)
    # the personal sections (they answer with a login hint when there's no
    # session, so they're always registered — the core lists them as sources)
    for prov in _FEED_PROVIDERS.values():
        api.add_provider(prov, timeout=20)
    api.add_router(router)
    api.on_startup(_startup)
    api.on_shutdown(_paro)


async def _startup() -> None:
    n = len(_channels_cfg())
    log.info("va-yt up and running (%d live channels configured)", n)
    if n:
        try:
            items = await live_items()
            log.info("va-yt: %d live streams right now", len(items))
        except Exception as e:  # noqa: BLE001 — no network is not a failure
            log.warning("va-yt: could not list the live channels: %s", e)


async def _paro() -> None:
    global _client, _client_loop
    if _client is not None and not _client.is_closed:
        await _client.aclose()
    _client, _client_loop = None, None

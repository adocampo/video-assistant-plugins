"""va-tve: Spanish public television (RTVE / myRTVE) as a Video Assistant provider.

Exposes five providers:

  * ``tve_live``   — live channels (La 1, La 2, 24 h, Clan, Teledeporte,
    RTVE Play thematic channels…) with now/next EPG.
  * ``tve_movies`` — movies from the RTVE Play catalog.
  * ``tve_series`` — series and fiction from the RTVE Play catalog.
  * ``tve_docs``   — documentaries from the portal (includes the ARTE channel).
  * ``tve_kids``   — kids VOD (Clan).

Plus its own router (``/api/x-tve``) with channel listing, EPG, status and
forced login.

How the RTVE API works (researched on play.rtve.es / www.rtve.es,
December 2026):

  * Channels + EPG: ``api.rtve.es/api/lives/agr-directos/{id}/directos.json``
    (collections 1 = linear channels, 10187 = thematic channels) and
    ``www.rtve.es/api/lives/directos/{permalink}.json`` (before/now/next).
  * Playable live stream: each channel carries ``idGolumi`` (e.g.
    ``rtvesec/la1/la1_main_``); the variant **without** the ``_drm`` suffix of
    its HLS (``rtvelivestream.rtve.es/{idGolumi}dvr.m3u8``) is served DRM-free
    and without a token. The ``_drm`` variant is FairPlay: never used from here.
  * VOD: the real search is ``api.rtve.es/api/search/programs?search=`` (the
    ``q`` of the classic API is ignored). Classification into movies/series
    uses ``programType`` ("Contenedor Películas", "Series Diarias"…), the
    ``mainTopic`` (``…/Cine/…``) and the ``GEN_CINE*`` genres. From each
    program its videos are fetched with ``programas/{id}/videos.json`` (at
    RTVE a movie is also a program whose id is the asset's id). The play URL
    is obtained from the redirect of ``ztnr.rtve.es/ztnr/{id}.m3u8``; when the
    target points to ``..._drm.m3u8`` the twin path without ``_drm`` is tried,
    which RTVE serves unencrypted (verified on assets marked hasDRM).
  * myRTVE login: Gigya (``accounts.eu1.gigya.com/accounts.login`` with the
    site's public apiKey) and the session cookies the portal itself sets on
    ``.rtve.es`` (``UID``, ``Username``, ``jwt_rtve``). Being logged in is not
    needed for live or public VOD; login is offered in case RTVE tightens
    ``requireLogged``.

Credentials: in the plugin config (``username`` / ``password``, via
``PUT /api/plugins/va_tve/config``) or, for testing, in the environment
variables ``VASS_TVE_USER`` / ``VASS_TVE_PASSWORD``. Nothing is hardcoded.

The module is deliberately self-contained: the same file can be copied as a
drop-in to ``<VASS_DATA_DIR>/plugins/va_tve.py`` (with its ``va_tve.manifest.json``
next to it) and hot-loads without restarting.
"""
from __future__ import annotations

import asyncio
import base64
import html as _html
import logging
import os
import re
import time
import unicodedata
from datetime import datetime, timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, HTTPException

__version__ = "0.6.11"

log = logging.getLogger("va.tve")

_api = None  # the core's PluginApi (scoped to this plugin)


def _cfg() -> dict:
    try:
        return (_api.config() if _api else {}) or {}
    except Exception:  # noqa: BLE001 — config must never take a lookup down
        return {}

# ---- RTVE endpoints ---------------------------------------------------------

GIGYA_API_KEY = "3_MVrnwOzwUbykkDXOuSGkJfyMFEpG8k4MI3A66RsIKg91icSRNMZ4XnfzYXsU6cmm"
GIGYA_LOGIN = "https://accounts.eu1.gigya.com/accounts.login"
API_RTVE = "https://api.rtve.es/api"
WWW_RTVE = "https://www.rtve.es/api"
LIVE_HOST = "https://rtvelivestream.rtve.es"
ZTNR = "https://ztnr.rtve.es/ztnr"

# live collections (api.rtve.es/api/lives/agr-directos/{id}/directos.json)
LIVE_COLLECTIONS = {
    "1": "Linear channels",
    "10187": "Thematic channels",
}

# "showcase" catalogs for browse without a query: Somos cine is the movies
# container (its program id is also the asset's id), and aggregator 42170 is
# the portal's "Series" collection (389 programs).
SOMOS_CINE = "61150"
AGR_SERIES = "42170"
AGR_DOCS = "42171"      # the portal's "Documentaries" (includes the ARTE channel)
AGR_KIDS = "42431"      # "Kids" (Clan's VOD)
AGR_CINE = "42173"      # "Cine" (containers: Somos cine, Cine Club Play…)
AGR_NEWS = "39814"      # "News"
AGR_SPORTS = "42191"    # "Sports" (Teledeporte's VOD offering)

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
BASE_HEADERS = {"User-Agent": UA, "Accept-Language": "es-ES,es;q=0.9"}

MOVIE_RE = re.compile(r"pel[ií]cul|estreno", re.I)
# RTVE also labels presentations, colloquiums and trailers that live in the
# movie containers as "Completo"; the title's wording gives them away.
MOVIE_EXTRA_RE = re.compile(
    r"\b(presentaci[oó]n|coloquio|entrevista|tr[aá]iler|making of|gala)\b", re.I)
SERIES_RE = re.compile(r"serie|ficci[oó]n", re.I)
KIDS_RE = re.compile(r"infantil|animaci|dibujos|clan", re.I)

TTL_CHANNELS = 600.0    # channel list: 10 min
TTL_CHANNEL = 120.0     # one channel's info/EPG: 2 min
TTL_SEARCH = 300.0      # search results: 5 min
TTL_RESOLVE = 60.0      # resolved URLs: 1 min (tokens expire)
TTL_SUMMARY = 6 * 3600.0   # a program's synopsis: half a day (it doesn't
                           # change episode to episode)


def _norm(s: str) -> str:
    return (s or "").lower().strip()


# ---- HTTP --------------------------------------------------------------------

_client: httpx.AsyncClient | None = None
_client_loop = None


def _http() -> httpx.AsyncClient:
    """Shared client, bound to the loop that created it: if the loop changes
    (tests, rescan in another context) it is rebuilt before blowing up."""
    global _client, _client_loop
    loop = asyncio.get_running_loop()
    if _client is None or _client.is_closed or _client_loop is not loop:
        _client = httpx.AsyncClient(
            headers=BASE_HEADERS, timeout=httpx.Timeout(12.0),
            follow_redirects=False)
        _client_loop = loop
    return _client


async def _close_http() -> None:
    global _client, _client_loop
    if _client is not None and not _client.is_closed:
        await _client.aclose()
    _client, _client_loop = None, None


async def _get_json(url: str, params: dict | None = None) -> dict:
    r = await _http().get(url, params=params)
    r.raise_for_status()
    return r.json()


# ---- TTL cache -----------------------------------------------------------------

_cache: dict[str, tuple[float, object]] = {}


async def _cached(key: str, ttl: float, fn):
    now = time.monotonic()
    hit = _cache.get(key)
    if hit and hit[0] > now:
        return hit[1]
    value = await fn()
    _cache[key] = (now + ttl, value)
    return value


# ---- myRTVE login (Gigya) -------------------------------------------------------

class _Auth:
    """myRTVE session: Gigya login → rtve.es cookies. Best effort."""

    def __init__(self) -> None:
        self.cookies: dict[str, str] | None = None
        self.who: str = ""
        self.error: str = ""
        self._lock = asyncio.Lock()

    def creds(self) -> tuple[str, str]:
        cfg = _api.config() if _api else {}
        user = (cfg.get("username") or os.getenv("VASS_TVE_USER")
                or os.getenv("VASS_TVE_EMAIL") or "").strip()
        pw = (cfg.get("password") or os.getenv("VASS_TVE_PASSWORD") or "")
        return user, pw

    def has_creds(self) -> bool:
        u, p = self.creds()
        return bool(u and p)

    async def login(self, force: bool = False) -> bool:
        async with self._lock:
            if self.cookies and not force:
                return True
            user, pw = self.creds()
            if not (user and pw):
                self.error = "no credentials (config or VASS_TVE_USER/VASS_TVE_PASSWORD)"
                return False
            try:
                r = await _http().post(GIGYA_LOGIN, data={
                    "loginID": user, "password": pw,
                    "apiKey": GIGYA_API_KEY, "format": "json",
                    "sessionInfo": "1"})
                data = r.json()
                if data.get("errorCode"):
                    self.error = (f"gigya {data['errorCode']}: "
                                  f"{data.get('errorMessage', '')}")
                    self.cookies = None
                    return False
                uid = str(data.get("uid") or data.get("UID") or "")
                token = (data.get("idToken")
                         or (data.get("sessionInfo") or {}).get("id_token")
                         or "")
                nick = ((data.get("profile") or {}).get("nickname")
                        or user.split("@")[0])
                b64 = lambda s: base64.b64encode(s.encode()).decode()
                # the cookies the portal sets on itself (cookiesRtveGigya.js)
                self.cookies = {
                    "UID": b64(uid),
                    "Username": b64(f"{nick}@-@-@ADULT"),
                    "jwt_rtve": token,
                }
                self.who, self.error = user, ""
                log.info("va-tve: myRTVE login ok (%s)", user)
                return True
            except Exception as e:  # noqa: BLE001 — login is optional
                self.error = f"{type(e).__name__}: {e}"
                self.cookies = None
                log.warning("va-tve: myRTVE login failed: %s", self.error)
                return False

    async def get(self, url: str, **kw):
        """GET with the session if there is one (for what requires requireLogged)."""
        if not self.cookies and self.has_creds():
            await self.login()
        cookies = self.cookies or {}
        return await _http().get(url, cookies=cookies, **kw)


auth = _Auth()


# ---- live catalog -----------------------------------------------------------------

def _live_item(c: dict) -> dict | None:
    perma = c.get("permalink")
    golumi = c.get("idGolumi")
    if not perma or not golumi:
        return None          # event with no associated stream: skip
    # one-off events («estudio-estadio-13-diciembre») carry no canal: their
    # own title names them. Spanish literals: data, not prose.
    canal = c.get("canal") or c.get("titulo") or perma
    canal = {"la-2-cat": "La 2 Catalunya"}.get(perma, canal)
    now = c.get("now") or {}
    nxt = c.get("next") or {}
    if not now and not nxt and c.get("titulo") and c.get("inicio"):
        # the event item IS the program: «Estudio Estadio», «España -
        # Noruega»… live now or scheduled, with its own start and duration
        prog = {"titulo": c["titulo"], "inicio": c["inicio"],
                "fin": _rtve_plus(c["inicio"], int(c.get("duracion") or 0))}
        if c.get("descripcion"):
            prog["sinopsis"] = c["descripcion"]
        if c.get("live"):
            now = prog
        else:
            nxt = prog
    title = (f"{canal} · {now['titulo']}"
             if now.get("titulo") and now["titulo"] != canal else canal)
    return {
        "ref": f"live:{perma}",
        "title": title,
        "poster": c.get("imagen") or c.get("thumb") or c.get("logo_desktop"),
        "channel": canal,
        "permalink": perma,
        "live": True,
        "epg": {"now": now or None, "next": nxt or None},
    }


def _fold(s: str) -> str:
    """lowercase without accents or extra spaces: for comparing titles."""
    s = unicodedata.normalize("NFD", (s or "").lower())
    return " ".join("".join(c for c in s if not unicodedata.combining(c)).split())


_STOP = {"el", "la", "los", "las", "un", "una", "de", "del", "y", "o", "en",
         "the", "of", "and"}

# RTVE airs movies inside branded blocks; the block name rides in the EPG
# title and poisons every lookup. Somos Cine labels its movies by genre
# («Comedia - Campeones»). Spanish literals: data, not prose.
_BLOCK_PREFIX = re.compile(
    r"^(?:(?:la\s+pel[ií]cula\s+de\s+la\s+semana|cine\s+de\s+barrio|pelicul[óo]n"
    r"|cine\s+de\s+la\s+2|cine\s+clan|gran\s+pel[ií]cula)[\s:·—-]+"
    r"|cine\s+"
    r"|(?:comedia|drama|thriller|terror|acci[oó]n|aventura|western"
    r"|animaci[oó]n|ciencia\s+ficci[oó]n|comedia\s+rom[aá]ntica)\s*[-–—:]\s*)",
    re.I)


_FAST_SHOW = re.compile(r"^rtve(?: play)? (.+)$", re.I)
# channels that are a brand, not a program: their label is never a title
_NOT_A_SHOW = {"somos cine", "conciertos radio 3"}


def _show_from_channel(label: str) -> str:
    """The program a fast channel is dedicated to: «RTVE Play La Promesa» is
    «La Promesa». '' when the label isn't a show (brands, «RTVE 70 Años»)."""
    m = _FAST_SHOW.match((label or "").strip())
    if not m:
        return ""
    show = m.group(1).strip()
    if not show or show[0].isdigit() or _fold(show) in _NOT_A_SHOW:
        return ""
    return show


def _title_sim(a: str, b: str) -> float:
    """Word overlap between two folded titles, asked in both directions so a
    fragment doesn't pass: «Telediario» isn't «Telediario 2 fin de semana»
    no matter how much it is contained in it. Exception: the live EPG cuts
    long titles («Indiana Jones y» is «Indiana Jones y el reino de la
    calavera de cristal»), so a query that is a word-prefix of the name
    counts as a full match."""
    ta = [w for w in a.split() if w not in _STOP]
    tb = [w for w in b.split() if w not in _STOP]
    if not ta or not tb:
        return 0.0
    if len(ta) >= 2 and tb[:len(ta)] == ta:
        return 1.0
    wa, wb = set(ta), set(tb)
    inter = len(wa & wb)
    return min(inter / len(wa), inter / len(wb))


async def program_summary(title: str) -> dict:
    """{sinopsis, nombre} of a program as RTVE Play publishes it in its
    program catalog, matched by title; empty dict when nothing convincing
    shows up (one-off galas…). The live API itself only ships
    titulo/inicio/fin, so this is the plugin's own contribution to the guide
    card — and «nombre» carries the catalog's full title, which the live
    EPG often truncates («LA PELICULA DE LA SEMANA INDIANA JONES Y…» is
    how RTVE cuts the movie's name)."""
    title = (title or "").strip()
    if not title:
        return {}
    q = _BLOCK_PREFIX.sub("", title).strip() or title
    nq = _fold(q)

    async def fetch():
        d = await _get_json(f"{API_RTVE}/search/programs",
                            {"search": q, "size": 5})
        cands = []
        for p in d.get("page", {}).get("items", []):
            name = _fold(p.get("title") or p.get("name") or "")
            desc = _strip_html(p.get("description") or p.get("shortDescription"))
            if not name or not desc:
                continue
            exact = name == nq
            sim = 1.0 if exact else _title_sim(nq, name)
            if sim >= 0.6:
                cands.append({"sim": sim, "exact": exact, "sinopsis": desc,
                              "nombre": (p.get("title") or p.get("name") or "")})
        if not cands:
            return {}
        best = max(cands, key=lambda c: (c["sim"], c["exact"]))
        if not best["exact"]:
            rivals = [c for c in cands if c is not best]
            # a truncated title («Indiana Jones y») can prefix-match several
            # entries of the same franchise: guessing between them means
            # lying, so stay silent when the prefix doesn't single one out
            if best["sim"] == 1.0 and any(c["sim"] == 1.0 for c in rivals):
                return {}
        return {"sinopsis": best["sinopsis"], "nombre": best["nombre"]}

    return await _cached(f"summary:{nq}", TTL_SUMMARY, fetch)


# ---- the web guide: full titles, synopses, the rest of the evening ------------
#
# The live API truncates long titles («LA PELICULA DE LA SEMANA INDIANA JONES
# Y» is «…El reino de la calavera de cristal») and ships no synopsis. RTVE's
# own guide pages (www.rtve.es/play/guia-tve) are server-rendered and carry
# the whole box: channel, slot, original title, full title and synopsis.
# Scraping them is the plugin's honest way to complete its own EPG without
# depending on anything outside RTVE. Spanish literals below: data, not prose.

GUIDE_PAGES = ("https://www.rtve.es/play/guia-tve/",
               "https://www.rtve.es/play/guia-tve/canales-digitales/")
TTL_GUIDE = 20 * 60.0        # the guide window slides; half an hour is honest

_BOX_RE = re.compile(
    r'cademi[^>]*>([^<]+)</span><span class="datemi">([^<]*)</span>'
    r'<span class="horemi">(\d{1,2}:\d{2})-(\d{1,2}:\d{2})</span></span>'
    r'<strong><span class="pretitle">([^<]*)</span>'
    r'<span class="maintitle">([^<]*)</span></strong>(?:<p>(.*?)</p>)?',
    re.S)

_MADRID = ZoneInfo("Europe/Madrid")


async def guide_entries() -> list[dict]:
    """The programs RTVE publishes in its web guide as {channel, start, end
    (epoch s), title, original, synopsis}. The pages only answer for the
    window around now — exactly what the guide card needs. Best effort: a
    page that doesn't answer, or whose markup moved, contributes nothing."""
    async def fetch():
        out = []
        for url in GUIDE_PAGES:
            try:
                r = await _http().get(url, headers={"User-Agent": UA,
                                                    "Accept-Language": "es-ES,es;q=0.9"})
                r.raise_for_status()
                page = r.text
            except Exception as e:  # noqa: BLE001 — the guide is garnish
                log.warning("va-tve: guide page %s unreadable: %s", url, e)
                continue
            today = datetime.now(_MADRID).date()
            for chan, day, t0, t1, pre, main, syn in _BOX_RE.findall(page):
                if _fold(day) != "hoy":     # anything else is a surprise: skip
                    continue
                try:
                    start = datetime.strptime(f"{today} {t0}", "%Y-%m-%d %H:%M")
                    end = datetime.strptime(f"{today} {t1}", "%Y-%m-%d %H:%M")
                except ValueError:
                    continue
                start = start.replace(tzinfo=_MADRID)
                end = end.replace(tzinfo=_MADRID)
                if end <= start:            # crossing midnight («23:40-00:40»)
                    end += timedelta(days=1)
                out.append({"channel": chan.strip(),
                            "start": start.timestamp(), "end": end.timestamp(),
                            "title": _strip_html(main) or "",
                            "original": _strip_html(pre) or "",
                            "synopsis": _strip_html(syn) or ""})
        return out

    return await _cached("guide_entries", TTL_GUIDE, fetch)


def _guide_for(label: str, by_chan: dict) -> list[dict]:
    """The guide's entries for one live channel: the labels are close but not
    identical («24 Horas»/«24 horas», «RTVE Play Cocina»/«Cocina»), so after
    the exact fold try containment of one inside the other."""
    f = _fold(label)
    if not f:
        return []
    if f in by_chan:
        return by_chan[f]
    for label2, entries in by_chan.items():
        if len(label2) >= 4 and (label2 in f or f in label2):
            return entries
    return []


def _rtve_str(ts: float) -> str:
    """epoch seconds in the wire format the live EPG uses for inicio/fin."""
    return datetime.fromtimestamp(ts, _MADRID).strftime("%d-%m-%Y %H:%M:%S")


def _rtve_plus(s: str, minutes: int) -> str:
    """«13-12-2026 21:57:00» plus a duration in minutes, same format."""
    dt = _rtve_dt(s)
    if not dt:
        return s
    return (dt + timedelta(minutes=minutes)).strftime("%d-%m-%Y %H:%M:%S")


def _rtve_dt(s: str | None):
    """«13-12-2026 22:00:00» as a Madrid datetime, or None."""
    try:
        return datetime.strptime(s, "%d-%m-%Y %H:%M:%S").replace(tzinfo=_MADRID)
    except (TypeError, ValueError):
        return None


async def _enrich_summaries(items: list[dict]) -> None:
    """Complete each live channel's current program with RTVE's own words:
    the web guide's box wins (full «titulo_completo» when the live EPG
    truncated its own, the «sinopsis», and the rest of the evening as
    epg.upcoming); the program catalog backs up where the guide has no box
    for the channel. Wire keys, like titulo/inicio/fin. Best effort: a
    program nothing recognizes gets nothing, and the card falls back to
    whatever else the core has."""
    guide = await guide_entries()
    by_chan: dict[str, list] = {}
    for e in guide:
        by_chan.setdefault(_fold(e["channel"]), []).append(e)

    async def one(item):
        now = item["epg"]["now"]
        if not now or not now.get("titulo"):
            return
        entries = _guide_for(item.get("channel") or "", by_chan)
        start = _rtve_dt(now.get("inicio"))
        box = next((e for e in entries
                    if start and e["start"] - 900 <= start.timestamp() < e["end"]),
                   None)
        if box:
            if _fold(box["title"]) != _fold(now["titulo"]):
                now["titulo_completo"] = box["title"]
            if box["synopsis"]:
                now["sinopsis"] = box["synopsis"]
        if not now.get("sinopsis"):
            s = await program_summary(now["titulo"])
            if s.get("sinopsis"):
                now["sinopsis"] = s["sinopsis"]
            nombre = s.get("nombre") or ""
            if nombre and _fold(nombre) != _fold(_BLOCK_PREFIX.sub("", now["titulo"])):
                now["titulo_completo"] = nombre
        # the block/genre label is the section, not the program: when nothing
        # better turned up, the stripped title is still the honest display
        if not now.get("titulo_completo"):
            bare = _BLOCK_PREFIX.sub("", now["titulo"]).strip(" -–—:·")
            if bare and _fold(bare) != _fold(now["titulo"]):
                now["titulo_completo"] = bare
        # fast channels: the live title is often an episode number or a guest
        # («Episodio 139», «Zahara y Juan Sanguino»); the channel itself is
        # the show's identity, so ask for it under the channel's name
        show = _show_from_channel(item.get("channel") or "")
        if show and _fold(show) not in _fold(now["titulo"]):
            if not now.get("sinopsis"):
                s = await program_summary(show)
                if s.get("sinopsis"):
                    now["sinopsis"] = s["sinopsis"]
            now.setdefault("titulo_completo", show)
        ups = [e for e in entries if e["start"] > time.time()][:6]
        if ups:
            item["epg"]["upcoming"] = [
                {"titulo": e["title"], "subtitulo": e["original"],
                 "inicio": _rtve_str(e["start"]), "fin": _rtve_str(e["end"])}
                for e in ups]

    try:
        await asyncio.gather(*(one(i) for i in items))
    except Exception as e:  # noqa: BLE001 — summaries are garnish, not the meal
        log.warning("va-tve: program summaries skipped: %s", e)


async def live_channels() -> list[dict]:
    async def fetch():
        out, seen = [], set()
        for cid in LIVE_COLLECTIONS:
            try:
                d = await _get_json(f"{API_RTVE}/lives/agr-directos/{cid}/directos.json",
                                     {"size": 60})
            except Exception as e:  # noqa: BLE001 — a down collection doesn't take everything down
                log.warning("va-tve: collection %s did not respond: %s", cid, e)
                continue
            for c in d.get("page", {}).get("items", []):
                item = _live_item(c)
                if item and item["permalink"] not in seen:
                    seen.add(item["permalink"])
                    out.append(item)
        if not out:
            raise RuntimeError("RTVE returned no TV channels")
        await _enrich_summaries(out)
        return out

    return await _cached("live_channels", TTL_CHANNELS, fetch)


async def channel_info(permalink: str) -> dict:
    async def fetch():
        d = await _get_json(f"{WWW_RTVE}/lives/directos/{quote(permalink)}.json")
        items = d.get("page", {}).get("items", [])
        if not items:
            raise LookupError(f"unknown live channel: {permalink}")
        return items[0]

    return await _cached(f"channel:{permalink}", TTL_CHANNEL, fetch)


# ---- playback resolution -------------------------------------------------------------

async def ztnr_plain(asset_id: str) -> str:
    """Plain HLS URL of an asset: follows the ztnr redirect and, if it
    points to the ``_drm`` variant, uses the twin path without ``_drm`` that
    RTVE serves unencrypted."""
    async def fetch():
        r = await _http().head(f"{ZTNR}/{asset_id}.m3u8")
        loc = r.headers.get("location", "")
        if r.status_code not in (301, 302, 303, 307, 308) or not loc:
            raise RuntimeError(f"ztnr did not redirect ({r.status_code})")
        if "_drm" in loc:
            loc = loc.replace("_drm.m3u8", ".m3u8")
        return loc

    return await _cached(f"ztnr:{asset_id}", TTL_RESOLVE, fetch)


async def _alive(url: str) -> bool:
    """Is that playlist alive? (the idGolumi of event channels and of some
    thematic ones are stale and return 404 until the event starts)."""
    async def probe():
        try:
            return (await _http().head(url)).status_code == 200
        except Exception:  # noqa: BLE001 — if it can't be probed, it isn't alive
            return False

    return await _cached(f"alive:{url}", TTL_RESOLVE, probe)


def _golumi_url(golumi: str) -> str:
    # linear channels bring idGolumi with a trailing underscore ("rtvesec/la1/la1_main_")
    # and events without it ("eventual/oca/irtve24_main"): we normalize the glue
    base = golumi if golumi.endswith("_") else golumi + "_"
    return f"{LIVE_HOST}/{base}dvr.m3u8"


_ATTR_RE = re.compile(r'([A-Z-]+)=("([^"]*)"|[^,]*)')


async def tracks_for(url: str) -> tuple[list[dict], list[dict]]:
    """Audio and subtitle tracks declared in the HLS master (EXT-X-MEDIA).
    RTVE publishes V.O. ("Idioma Original", qaa) and subtitles in several languages."""
    async def fetch():
        try:
            r = await _http().get(url)
            r.raise_for_status()
        except Exception as e:  # noqa: BLE001 — no tracks is better than blowing up
            log.debug("va-tve: tracks for %s not readable: %s", url, e)
            return [], []
        auds, subs = [], []
        for line in r.text.splitlines():
            if not line.startswith("#EXT-X-MEDIA:"):
                continue
            a = {k: (v3 or v2 or "")
                 for k, v2, v3 in _ATTR_RE.findall(line)}
            if a.get("TYPE") not in ("AUDIO", "SUBTITLES"):
                continue
            entry = {"language": a.get("LANGUAGE", ""),
                     "name": a.get("NAME", ""),
                     "default": a.get("DEFAULT") == "YES"}
            (auds if a["TYPE"] == "AUDIO" else subs).append(entry)
        return auds, subs

    return await _cached(f"tracks:{url}", TTL_RESOLVE, fetch)


def _vod_headers() -> dict:
    return {"User-Agent": UA, "Referer": "https://www.rtve.es/"}


# ---- providers -------------------------------------------------------------------------

class TveLiveProvider:
    id = "tve_live"
    title = "RTVE Play · Live TV"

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
            hay = _norm(" ".join([c["channel"], c["permalink"],
                                  (c["epg"]["now"] or {}).get("titulo", ""),
                                  (c["epg"]["next"] or {}).get("titulo", "")]))
            if all(w in hay for w in words):
                out.append(c)
        return out[:limit]

    async def browse(self, query: str | None, limit: int,
                     offset: int = 0) -> list[dict]:
        # Without a query, the whole grid; with a query, the same as the
        # search (channels whose name or grid matches).
        items = await self.search(query or "", limit + offset)
        return items[offset:]

    async def resolve(self, ref: str) -> dict:
        perma = ref.split(":", 1)[1]
        info = await channel_info(perma)
        url = None
        if info.get("idGolumi"):
            cand = _golumi_url(info["idGolumi"])
            # there are channels (Radio 3 Webcam) whose idGolumi is stale or
            # that come with requireLogged: if the live stream doesn't answer,
            # ztnr gives the right path via its idAsset
            if await _alive(cand):
                url = cand
        if url is None and info.get("idAsset"):
            url = await ztnr_plain(str(info["idAsset"]))
        if url is None:
            raise LookupError(f"live channel {perma} has no stream")
        return {"url": url, "headers": _vod_headers()}


def _strip_html(s: str | None) -> str | None:
    if not s:
        return None
    return _html.unescape(re.sub(r"<[^>]+>", " ", s)).strip() or None


def _year(d: str | None) -> str | None:
    # dateOfEmission arrives as "01-12-2026 02:55:00" (dd-mm-yyyy)
    m = re.search(r"-(\d{4})\b", d or "")
    return m.group(1) if m else None


def _vod_item(v: dict, prog: dict | None = None) -> dict:
    pi = v.get("programInfo") or (prog or {})
    prev = v.get("previews") or {}
    poster = (prev.get("vertical") or v.get("thumbnail")
              or (prog or {}).get("imgPoster") or (prog or {}).get("thumbnail"))
    genres = [g.get("generoInf") for g in (v.get("generos") or [])
              if g.get("generoInf")] or None
    return {
        "ref": f"vod:{v['id']}",
        "title": v.get("title") or "(untitled)",
        "poster": poster,
        "backdrop": prev.get("horizontal2") or prev.get("horizontal"),
        "program": pi.get("title") or (prog or {}).get("title"),
        "program_type": pi.get("programType") or (prog or {}).get("programType"),
        "age": pi.get("ageRange") or v.get("ageRange"),
        "duration_ms": _dur_ms(v.get("duration")) or None,
        "geographic_restriction": bool(v.get("geolocalizado")),
        "html_url": v.get("htmlUrl"),
        # detail metadata (whatever the list brings; detail() fills the rest)
        "synopsis": (v.get("shortDescription") or _strip_html(v.get("description"))
                     or _strip_html((prog or {}).get("description"))),
        "year": _year(v.get("dateOfEmission")),
        "cast": v.get("casting") or (prog or {}).get("casting"),
        "director": v.get("director") or (prog or {}).get("director"),
        "genres": genres,
        "imdb": v.get("idImdb") or (prog or {}).get("idImdb"),
    }


def _dur_ms(v) -> int:
    """Duration in ms: the API returns it as int in videos.json and string in
    search/programs; mixing them gave a silent TypeError."""
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _is_feature(duration_ms: int | str | None, title: str | None) -> bool:
    """A real movie (not an extra): long runtime and no extra label.
    The API also marks 4-min presentations and half-hour colloquiums as
    "Completo"; duration (in ms) and title are what tell them apart."""
    dur = _dur_ms(duration_ms)
    if dur and dur < 45 * 60 * 1000:
        return False
    return not MOVIE_EXTRA_RE.search(title or "")


def _is_full(v: dict) -> bool:
    """Full video (not a fragment/teaser/summary). The portal only lists the
    "Completo"; the "Fragmento" ones are loose clips that inflated the lists
    (Informe Semanal: 41 out of every 60)."""
    t = (v.get("type") or {}).get("name") or ""
    return (not t) or t.lower().startswith("complet")


def _audio_item(a: dict) -> dict:
    """RNE/podcast program: audio only (the portal plays it the same way)."""
    return {
        "ref": f"aud:{a['id']}",
        "title": a.get("title") or "(untitled)",
        "poster": a.get("thumbnail"),
        "duration_ms": _dur_ms(a.get("duration")) or None,
        "synopsis": _strip_html(a.get("description")),
        "year": _year(a.get("dateOfEmission")),
        "html_url": a.get("htmlUrl"),
        "audio_only": True,
    }


def _prog_item(p: dict) -> dict:
    """Item at PROGRAM level (a series, not an episode): the series/docs/kids
    grid must look like the usual libraries, and detail() brings the episode
    list later."""
    genres = [g.get("generoInf") for g in (p.get("generos") or [])
              if g.get("generoInf")] or None
    return {
        "ref": f"prog:{p['id']}",
        "title": p.get("title") or "(untitled)",
        "poster": (p.get("imgPoster") or p.get("imgCol")
                   or p.get("imgPortada") or p.get("thumbnail")),
        "backdrop": p.get("imgBackground"),
        "program": p.get("title"),
        "program_type": p.get("programType"),
        "age": p.get("ageRange"),
        "year": _year(p.get("productionDate")) or _year(p.get("publicationDate")),
        "synopsis": (_strip_html(p.get("description"))
                     or _strip_html(p.get("longDescription"))
                     or _strip_html(p.get("shortDescription"))),
        "cast": p.get("casting"),
        "director": p.get("director"),
        "genres": genres,
        "seasons": p.get("numSeasons"),
        "html_url": p.get("htmlUrl"),
    }


def _is_movie(p: dict) -> bool:
    ptype = p.get("programType") or ""
    if "documental" in ptype.lower():
        return False
    if MOVIE_RE.search(ptype):
        return True
    if "/Cine/" in (p.get("mainTopic") or ""):
        return True
    return any((g.get("generoInfUid") or "").startswith("GEN_CINE")
               for g in (p.get("generos") or []))


def _is_series(p: dict) -> bool:
    ptype = p.get("programType") or ""
    low = ptype.lower()
    if "documental" in low:
        return False
    return bool(SERIES_RE.search(ptype))


def _is_docs(p: dict) -> bool:
    ptype = p.get("programType") or ""
    low = ptype.lower()
    if "documental" in low or "arte" in low:
        return True
    return "/Documentales/" in (p.get("mainTopic") or "")


def _is_kids(p: dict) -> bool:
    ptype = p.get("programType") or ""
    if KIDS_RE.search(ptype):
        return True
    return "Infantil" in (p.get("mainTopic") or "")


def _modkey(p: dict) -> str:
    # "28-10-2026 11:24:14" → "20261028 112414" to sort desc without dates
    m = (p.get("modificationDate") or p.get("publicationDate") or "").strip()
    try:
        d, t = m.split(" ")
        dd, mm, yy = d.split("-")
        return f"{yy}{mm}{dd} {t.replace(':', '')}"
    except ValueError:
        return ""


class _TveVodProvider:
    """Base of the catalog providers (movies, series, documentaries,
    kids).

    The real search is `api.rtve.es/api/search/programs?search=` (the `q` of
    the classic API is ignored). Programs must match the kind; from each one
    we fetch its videos (episodes or the full movie, which at RTVE is a
    program whose id is also the asset's) and expose them as directly
    playable items. The showcase (browse without a query) comes from the
    corresponding portal aggregator, sorted by recent activity — the
    aggregator's native order is alphabetical and buries the premieres under
    the archive. Subclasses set `id` as a class attribute."""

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

    def __init__(self, kind: str, title: str, agr: str | None = None) -> None:
        self.kind = kind
        self.title = title
        self.agr = agr

    @property
    def prog_level(self) -> bool:
        # series, docs, kids… are browsed at program level (one card per
        # series); movies are assets themselves and go at video level
        return self.kind != "movies"

    def _matches(self, p: dict) -> bool:
        if self.kind == "movies":
            return _is_movie(p)
        if self.kind == "series":
            return _is_series(p)
        if self.kind == "docs":
            return _is_docs(p)
        if self.kind == "news":
            # in search (which is global) the aggregator doesn't filter: the
            # kind must match, otherwise "Happy Valley" shows up in News too
            return ("informativ" in (p.get("programType") or "").lower()
                    or "/Informativos/" in (p.get("mainTopic") or ""))
        if self.kind == "sports":
            return ("/Deportes/" in (p.get("mainTopic") or "")
                    or "deporte" in (p.get("programType") or "").lower())
        return _is_kids(p)

    async def _videos_of(self, prog: dict, size: int = 8) -> list[dict]:
        try:
            d = await _get_json(f"{API_RTVE}/programas/{prog['id']}/videos.json",
                                {"size": size})
        except Exception as e:  # noqa: BLE001 — one odd program must not take down the search
            log.debug("va-tve: videos of %s unavailable: %s", prog.get("id"), e)
            d = {}
        vids = d.get("page", {}).get("items", [])
        if vids:
            return [_vod_item(v, prog) for v in vids]
        # movie-program without sub-videos: the program itself is the asset
        if prog.get("qualities") or prog.get("duration"):
            return [_vod_item({"id": prog["id"], "title": prog.get("title"),
                               "thumbnail": prog.get("thumbnail"),
                               "previews": prog.get("previews"),
                               "duration": prog.get("duration"),
                               "htmlUrl": prog.get("htmlUrl")}, prog)]
        return []

    async def search(self, query: str, limit: int) -> list[dict]:
        async def fetch():
            d = await _get_json(f"{API_RTVE}/search/programs",
                                {"search": query, "size": 20})
            progs = [p for p in d.get("page", {}).get("items", [])
                     if p.get("id") and self._matches(p)]
            if self.prog_level:
                return [_prog_item(p) for p in progs[:limit]]
            progs = progs[:4]
            groups = await asyncio.gather(*(self._videos_of(p) for p in progs))
            out, seen = [], set()
            for g in groups:
                for it in g:
                    if not _is_feature(it.get("duration_ms"), it.get("title")):
                        continue
                    if it["ref"] not in seen:
                        seen.add(it["ref"])
                        out.append(it)
            return out

        key = f"vod:{self.kind}:{_norm(query)}"
        try:
            items = await _cached(key, TTL_SEARCH, fetch)
        except Exception as e:  # noqa: BLE001 — empty search better than an explosion
            log.warning("va-tve: search %s failed: %s", self.kind, e)
            return []
        return items[:limit]

    async def browse(self, query: str | None, limit: int,
                     offset: int = 0) -> list[dict]:
        if query and query.strip():
            items = await self.search(query, limit + offset)
            return items[offset:]
        try:
            items = await self._catalog()
        except Exception as e:  # noqa: BLE001 — empty showcase better than a 500
            log.warning("va-tve: catalog %s failed: %s", self.kind, e)
            return []
        return items[offset:offset + limit]

    async def _catalog(self) -> list[dict]:
        """Showcase without a query (what the Browse grid shows on entry)."""
        if self.kind == "movies":
            return await _cached("vod:movies:catalog", TTL_SEARCH,
                                 self._movie_catalog)

        async def fetch():
            progs = await self._agrupador_programs()
            progs.sort(key=_modkey, reverse=True)
            return [_prog_item(p) for p in progs]

        return await _cached(f"vod:{self.kind}:catalog", TTL_SEARCH, fetch)

    async def _movie_catalog(self) -> list[dict]:
        """The portal's "Cine" section: the containers of type "Contenedor
        Películas" (Versión española, Cine de La 2, Cine internacional, Somos
        cine…) with their feature films. The rest of the aggregator is
        magazines, awards and galas that are not movies."""
        progs = await self._agrupador_programs()
        conts = [p for p in progs
                 if (p.get("programType") or "") == "Contenedor Películas"]
        conts.sort(key=_modkey, reverse=True)
        groups = await asyncio.gather(
            *(self._container_videos(str(p["id"])) for p in conts),
            return_exceptions=True)
        out, seen = [], set()
        for g in groups:
            if isinstance(g, Exception):
                continue
            for it in g:
                if it["ref"] not in seen:
                    seen.add(it["ref"])
                    out.append(it)
        return out

    async def _container_videos(self, prog_id: str) -> list[dict]:
        vids = await self._paged(
            f"{API_RTVE}/programas/{prog_id}/videos.json", cap_pages=4)
        return [_vod_item(v) for v in vids
                if _is_feature(v.get("duration"), v.get("title"))]

    async def _paged(self, url: str, cap_pages: int = 70) -> list[dict]:
        """All pages of an API list (max cap_pages × 60)."""
        d = await _get_json(url, {"size": 60, "page": 1})
        p = d.get("page", {})
        items = list(p.get("items", []))
        pages = min(int(p.get("totalPages") or 1), cap_pages)
        if pages > 1:
            rest = await asyncio.gather(
                *(_get_json(url, {"size": 60, "page": n})
                  for n in range(2, pages + 1)),
                return_exceptions=True)
            for r in rest:
                if isinstance(r, dict):
                    items += r.get("page", {}).get("items", [])
        return [i for i in items if i.get("id")]

    async def _agrupador_programs(self) -> list[dict]:
        """All programs of the portal aggregator (paginated)."""
        out, page = [], 1
        while True:
            d = await _get_json(f"{API_RTVE}/agrupadores/{self.agr}/programas.json",
                                {"size": 60, "page": page})
            p = d.get("page", {})
            out += [i for i in p.get("items", []) if i.get("id")]
            if page >= int(p.get("totalPages") or 1) or page >= 10:
                return out
            page += 1

    async def resolve(self, ref: str) -> dict:
        kind, _, ident = ref.partition(":")
        if kind == "aud":
            # RNE/podcast audio: direct mp3
            return {"url": f"https://ztnr.rtve.es/ztnr/{ident}.mp3",
                    "headers": _vod_headers()}
        if kind == "prog":
            # series/program ref: its most recent full episode is played
            # (fragments don't count)
            d = await _get_json(f"{API_RTVE}/programas/{ident}/videos.json",
                                {"size": 12})
            fulls = [v for v in d.get("page", {}).get("items", [])
                     if _is_full(v)]
            if fulls:
                ident = str(fulls[0]["id"])
            else:
                auds = await self._paged(
                    f"{API_RTVE}/programas/{ident}/audios.json", cap_pages=1)
                if not auds:
                    raise LookupError(f"program {ident} has no media")
                return {"url": f"https://ztnr.rtve.es/ztnr/{auds[0]['id']}.mp3",
                        "headers": _vod_headers()}
        url = await ztnr_plain(ident)
        return {"url": url, "headers": _vod_headers()}

    async def detail(self, ref: str) -> dict:
        """Full details: metadata + real tracks from the HLS master and, if
        the ref is a program ref (series/docs/kids…), the episode list in
        `episodes` so the core renders it like any other series'."""
        kind, _, ident = ref.partition(":")

        if kind == "prog":
            async def fetch_prog():
                d = await _get_json(f"{API_RTVE}/programas/{ident}.json")
                items = d.get("page", {}).get("items", [])
                if not items:
                    raise LookupError(f"unknown program: {ident}")
                prog = items[0]
                item = _prog_item(prog)
                try:
                    item["episodes"] = await self._episodes(ident)
                except Exception:  # noqa: BLE001 — details without episodes, not no details
                    item["episodes"] = []
                return item

            return await _cached(f"detail:prog:{ident}", TTL_SEARCH, fetch_prog)

        async def fetch():
            d = await _get_json(f"{API_RTVE}/videos/{ident}.json")
            items = d.get("page", {}).get("items", [])
            if not items:
                raise LookupError(f"unknown video: {ident}")
            v = items[0]
            item = _vod_item(v)
            item["synopsis"] = (_strip_html(v.get("description"))
                                or item.get("synopsis"))
            try:
                url = await ztnr_plain(ident)
                audio, subtitles = await tracks_for(url)
            except Exception:  # noqa: BLE001 — details without tracks, not no details
                audio, subtitles = [], []
            item["audio"] = audio
            item["subtitles"] = subtitles
            return item

        return await _cached(f"detail:{ident}", TTL_SEARCH, fetch)

    async def _episodes(self, prog_id: str) -> list[dict]:
        """All episodes of the program (paginated), newest to oldest. If it
        has no video (RNE and podcasts), its audios are listed."""
        vids = await self._paged(f"{API_RTVE}/programas/{prog_id}/videos.json")
        if vids:
            return [_vod_item(v) for v in vids if _is_full(v)]
        auds = await self._paged(f"{API_RTVE}/programas/{prog_id}/audios.json")
        return [_audio_item(a) for a in auds]


class TveMoviesProvider(_TveVodProvider):
    id = "tve_movies"
    tmdb_providers = (541,)      # TMDB's «rtve» (ES): where-to-watch lands here

    def __init__(self) -> None:
        super().__init__("movies", "RTVE Play · Movies", AGR_CINE)


class TveSeriesProvider(_TveVodProvider):
    id = "tve_series"
    tmdb_providers = (541,)      # TMDB's «rtve» (ES): where-to-watch lands here

    def __init__(self) -> None:
        super().__init__("series", "RTVE Play · Series", AGR_SERIES)


class TveDocsProvider(_TveVodProvider):
    id = "tve_docs"

    def __init__(self) -> None:
        super().__init__("docs", "RTVE Play · Documentaries (ARTE)", AGR_DOCS)


class TveKidsProvider(_TveVodProvider):
    id = "tve_kids"

    def __init__(self) -> None:
        super().__init__("kids", "RTVE Play · Kids (Clan)", AGR_KIDS)


class TveNewsProvider(_TveVodProvider):
    id = "tve_news"

    def __init__(self) -> None:
        super().__init__("news", "RTVE Play · News", AGR_NEWS)


class TveSportsProvider(_TveVodProvider):
    id = "tve_sports"

    def __init__(self) -> None:
        super().__init__("sports", "RTVE Play · Sports (TDP)", AGR_SPORTS)


# ---- own router --------------------------------------------------------------------------

router = APIRouter(prefix="/api/x-tve", tags=["va-tve"])


@router.get("/channels")
async def channels():
    """Live TV channels with now/next EPG."""
    return {"channels": await live_channels()}


@router.get("/channels/{permalink}/epg")
async def channel_epg(permalink: str):
    info = await channel_info(permalink)
    return {k: info.get(k) for k in ("permalink", "canal", "before", "now", "next")}


@router.get("/status")
async def status():
    cfg = _api.config() if _api else {}
    return {
        "version": __version__,
        "logged": bool(auth.cookies),
        "user": auth.who or None,
        "login_error": auth.error or None,
        "has_credentials": auth.has_creds(),
        "config_keys": sorted(k for k in cfg if k != "password"),
    }


@router.post("/login")
async def login(force: bool = True):
    ok = await auth.login(force=force)
    if not ok:
        raise HTTPException(401, f"myRTVE login failed: {auth.error}")
    return {"ok": True, "user": auth.who}


@router.get("/resolve")
async def resolve(ref: str):
    """Shortcut: resolves a plugin ref (``live:la-1``, ``vod:12345``,
    ``prog:169690`` → its most recent episode)."""
    try:
        if ref.startswith("live:"):
            return await TveLiveProvider().resolve(ref)
        if ref.startswith(("vod:", "prog:", "aud:")):
            return await TveSeriesProvider().resolve(ref)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(404, f"could not resolve {ref}: {e}")
    raise HTTPException(400, "unknown ref (expected live:…, vod:…, prog:… or aud:…)")


@router.get("/detail")
async def detail(ref: str):
    """Details of a VOD or of a program (metadata + tracks + episodes)."""
    if ref.startswith("vod:"):
        prov = TveMoviesProvider()
    elif ref.startswith("prog:"):
        prov = TveSeriesProvider()
    else:
        raise HTTPException(400, "unknown ref (expected vod:… or prog:…)")
    try:
        return await prov.detail(ref)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"could not fetch the details of {ref}: {e}")


# ---- registration -------------------------------------------------------------------------

def register(api) -> None:
    global _api
    _api = api
    api.add_provider(TveLiveProvider())
    api.add_provider(TveMoviesProvider())
    api.add_provider(TveSeriesProvider())
    api.add_provider(TveDocsProvider())
    api.add_provider(TveKidsProvider())
    api.add_provider(TveNewsProvider())
    api.add_provider(TveSportsProvider())
    api.add_router(router)
    api.on_startup(_arranque)
    api.on_shutdown(_paro)


async def _arranque() -> None:
    # If there are credentials, we try login once; if not, we don't even try:
    # live and public VOD work without a session. A login failure does not
    # degrade the plugin (we leave it ok and warn).
    if auth.has_creds():
        try:
            await auth.login()
        except Exception:  # noqa: BLE001
            log.exception("va-tve: startup login")
    try:
        chans = await live_channels()
        log.info("va-tve up and running: %d live TV channels", len(chans))
    except Exception as e:  # noqa: BLE001 — without network the plugin is still registrable
        log.warning("va-tve: could not load the channel list: %s", e)


async def _paro() -> None:
    await _close_http()

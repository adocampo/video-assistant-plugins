"""va-tve: Televisión Española (RTVE / myRTVE) como proveedor de Video Assistant.

Expone cinco proveedores:

  * ``tve_live``   — canales en directo (La 1, La 2, 24 h, Clan, Teledeporte,
    canales temáticos de RTVE Play…) con EPG «ahora / después».
  * ``tve_movies`` — películas del catálogo de RTVE Play.
  * ``tve_series`` — series y ficción del catálogo de RTVE Play.
  * ``tve_docs``   — documentales del portal (incluye el Canal ARTE).
  * ``tve_kids``   — VOD infantil (Clan).

Y un router propio (``/api/x-tve``) con listado de canales, EPG, estado y
forzado de login.

Cómo funciona la API de RTVE (investigada sobre play.rtve.es / www.rtve.es,
diciembre 2026):

  * Canales + EPG: ``api.rtve.es/api/lives/agr-directos/{id}/directos.json``
    (colecciones 1 = canales lineales, 10187 = canales temáticos) y
    ``www.rtve.es/api/lives/directos/{permalink}.json`` (before/now/next).
  * Directo reproducible: cada canal lleva ``idGolumi`` (p. ej.
    ``rtvesec/la1/la1_main_``); la variante **sin** sufijo ``_drm`` de su HLS
    (``rtvelivestream.rtve.es/{idGolumi}dvr.m3u8``) se sirve limpia de DRM y
    sin token. La variante ``_drm`` es FairPlay: nunca se usa desde aquí.
  * VOD: la búsqueda real es ``api.rtve.es/api/search/programs?search=`` (el
    ``q`` de la API clásica se ignora). La clasificación en películas/series
    usa ``programType`` («Contenedor Películas», «Series Diarias»…), el
    ``mainTopic`` (``…/Cine/…``) y los géneros ``GEN_CINE*``. De cada programa
    se traen sus vídeos con ``programas/{id}/videos.json`` (en RTVE una
    película es además un programa cuyo id es el del asset). La URL de play
    se obtiene de la redirección de ``ztnr.rtve.es/ztnr/{id}.m3u8``; cuando el
    destino apunta a ``..._drm.m3u8`` se prueba la ruta gemela sin ``_drm``,
    que RTVE sirve sin cifrar (verificado sobre assets marcados hasDRM).
  * Login myRTVE: Gigya (``accounts.eu1.gigya.com/accounts.login`` con la
    apiKey pública del sitio) y las cookies de sesión que el propio portal se
    pone en ``.rtve.es`` (``UID``, ``Username``, ``jwt_rtve``). No hace falta
    estar logueado para el directo ni para el VOD público; el login se ofrece
    por si RTVE endurece ``requireLogged``.

Credenciales: en el config del plugin (``username`` / ``password``, vía
``PUT /api/plugins/va_tve/config``) o, para probar, en las variables de
entorno ``VASS_TVE_USER`` / ``VASS_TVE_PASSWORD``. Nada va hardcodeado.

El módulo es autocontenido a propósito: el mismo fichero puede copiarse como
drop-in a ``<VASS_DATA_DIR>/plugins/va_tve.py`` (con su ``va_tve.manifest.json``
al lado) y carga en caliente sin reiniciar.
"""
from __future__ import annotations

import asyncio
import base64
import html as _html
import logging
import os
import re
import time
from urllib.parse import quote

import httpx
from fastapi import APIRouter, HTTPException

__version__ = "0.6.2"

log = logging.getLogger("va.tve")

_api = None  # el PluginApi del core (escopado a este plugin)

# ---- endpoints de RTVE ------------------------------------------------------

GIGYA_API_KEY = "3_MVrnwOzwUbykkDXOuSGkJfyMFEpG8k4MI3A66RsIKg91icSRNMZ4XnfzYXsU6cmm"
GIGYA_LOGIN = "https://accounts.eu1.gigya.com/accounts.login"
API_RTVE = "https://api.rtve.es/api"
WWW_RTVE = "https://www.rtve.es/api"
LIVE_HOST = "https://rtvelivestream.rtve.es"
ZTNR = "https://ztnr.rtve.es/ztnr"

# colecciones de directos (api.rtve.es/api/lives/agr-directos/{id}/directos.json)
LIVE_COLLECTIONS = {
    "1": "Canales lineales",
    "10187": "Canales temáticos",
}

# catálogos «de escaparate» para browse sin consulta: Somos cine es el
# contenedor de películas (su id de programa es también el del asset), y el
# agrupador 42170 es la colección «Series» del portal (389 programas).
SOMOS_CINE = "61150"
AGR_SERIES = "42170"
AGR_DOCS = "42171"      # «Documentales» del portal (incluye el Canal ARTE)
AGR_KIDS = "42431"      # «Infantiles» (el VOD de Clan)
AGR_CINE = "42173"      # «Cine» (contenedores: Somos cine, Cine Club Play…)
AGR_NEWS = "39814"      # «Informativos»
AGR_SPORTS = "42191"    # «Deportes» (la oferta VOD de Teledeporte)

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
BASE_HEADERS = {"User-Agent": UA, "Accept-Language": "es-ES,es;q=0.9"}

MOVIE_RE = re.compile(r"pel[ií]cul|estreno", re.I)
# RTVE etiqueta «Completo» también a presentaciones, coloquios y tráilers que
# viven en los contenedores de cine; el rótulo del título los delata.
MOVIE_EXTRA_RE = re.compile(
    r"\b(presentaci[oó]n|coloquio|entrevista|tr[aá]iler|making of|gala)\b", re.I)
SERIES_RE = re.compile(r"serie|ficci[oó]n", re.I)
KIDS_RE = re.compile(r"infantil|animaci|dibujos|clan", re.I)

TTL_CHANNELS = 600.0    # lista de canales: 10 min
TTL_CHANNEL = 120.0     # info/EPG de un canal: 2 min
TTL_SEARCH = 300.0      # resultados de búsqueda: 5 min
TTL_RESOLVE = 60.0      # URLs resueltas: 1 min (los tokens caducan)


def _norm(s: str) -> str:
    return (s or "").lower().strip()


# ---- HTTP --------------------------------------------------------------------

_client: httpx.AsyncClient | None = None
_client_loop = None


def _http() -> httpx.AsyncClient:
    """Cliente compartido, ligado al loop que lo creó: si el loop cambia
    (pruebas, rescan en otro contexto) se rehace antes de reventar."""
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


# ---- cachilla con TTL ----------------------------------------------------------

_cache: dict[str, tuple[float, object]] = {}


async def _cached(key: str, ttl: float, fn):
    now = time.monotonic()
    hit = _cache.get(key)
    if hit and hit[0] > now:
        return hit[1]
    value = await fn()
    _cache[key] = (now + ttl, value)
    return value


# ---- login myRTVE (Gigya) -------------------------------------------------------

class _Auth:
    """Sesión myRTVE: login Gigya → cookies de rtve.es. Best effort."""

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
                self.error = "sin credenciales (config o VASS_TVE_USER/VASS_TVE_PASSWORD)"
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
                # las cookies que el portal se pone a sí mismo (cookiesRtveGigya.js)
                self.cookies = {
                    "UID": b64(uid),
                    "Username": b64(f"{nick}@-@-@ADULT"),
                    "jwt_rtve": token,
                }
                self.who, self.error = user, ""
                log.info("va-tve: login myRTVE ok (%s)", user)
                return True
            except Exception as e:  # noqa: BLE001 — login es opcional
                self.error = f"{type(e).__name__}: {e}"
                self.cookies = None
                log.warning("va-tve: login myRTVE falló: %s", self.error)
                return False

    async def get(self, url: str, **kw):
        """GET con la sesión si la hay (para lo que exija requireLogged)."""
        if not self.cookies and self.has_creds():
            await self.login()
        cookies = self.cookies or {}
        return await _http().get(url, cookies=cookies, **kw)


auth = _Auth()


# ---- catálogo de directos ---------------------------------------------------------

def _live_item(c: dict) -> dict | None:
    perma = c.get("permalink")
    golumi = c.get("idGolumi")
    if not perma or not golumi:
        return None          # evento sin stream asociado: fuera
    canal = c.get("canal") or perma
    now = c.get("now") or {}
    nxt = c.get("next") or {}
    title = canal if not now.get("titulo") else f"{canal} · {now['titulo']}"
    return {
        "ref": f"live:{perma}",
        "title": title,
        "poster": c.get("imagen") or c.get("thumb") or c.get("logo_desktop"),
        "channel": canal,
        "permalink": perma,
        "live": True,
        "epg": {"now": now or None, "next": nxt or None},
    }


async def live_channels() -> list[dict]:
    async def fetch():
        out, seen = [], set()
        for cid in LIVE_COLLECTIONS:
            try:
                d = await _get_json(f"{API_RTVE}/lives/agr-directos/{cid}/directos.json",
                                     {"size": 60})
            except Exception as e:  # noqa: BLE001 — una colección caída no tumba
                log.warning("va-tve: colección %s no respondió: %s", cid, e)
                continue
            for c in d.get("page", {}).get("items", []):
                item = _live_item(c)
                if item and item["permalink"] not in seen:
                    seen.add(item["permalink"])
                    out.append(item)
        if not out:
            raise RuntimeError("RTVE no devolvió ningún canal de TV")
        return out

    return await _cached("live_channels", TTL_CHANNELS, fetch)


async def channel_info(permalink: str) -> dict:
    async def fetch():
        d = await _get_json(f"{WWW_RTVE}/lives/directos/{quote(permalink)}.json")
        items = d.get("page", {}).get("items", [])
        if not items:
            raise LookupError(f"directo desconocido: {permalink}")
        return items[0]

    return await _cached(f"channel:{permalink}", TTL_CHANNEL, fetch)


# ---- resolución de reproducción ------------------------------------------------------

async def ztnr_plain(asset_id: str) -> str:
    """URL HLS «en claro» de un asset: sigue la redirección de ztnr y, si
    apunta a la variante ``_drm``, usa la ruta gemela sin ``_drm`` que RTVE
    sirve sin cifrar."""
    async def fetch():
        r = await _http().head(f"{ZTNR}/{asset_id}.m3u8")
        loc = r.headers.get("location", "")
        if r.status_code not in (301, 302, 303, 307, 308) or not loc:
            raise RuntimeError(f"ztnr no redirigió ({r.status_code})")
        if "_drm" in loc:
            loc = loc.replace("_drm.m3u8", ".m3u8")
        return loc

    return await _cached(f"ztnr:{asset_id}", TTL_RESOLVE, fetch)


async def _alive(url: str) -> bool:
    """¿Vive esa playlist? (los idGolumi de canales-evento y de algún
    temático están caducos y devuelven 404 hasta que empieza el evento)."""
    async def probe():
        try:
            return (await _http().head(url)).status_code == 200
        except Exception:  # noqa: BLE001 — si no se puede sondear, no está
            return False

    return await _cached(f"alive:{url}", TTL_RESOLVE, probe)


def _golumi_url(golumi: str) -> str:
    # los lineales traen idGolumi con guion bajo final («rtvesec/la1/la1_main_»)
    # y los eventos sin él («eventual/oca/irtve24_main»): normalizamos el pegamento
    base = golumi if golumi.endswith("_") else golumi + "_"
    return f"{LIVE_HOST}/{base}dvr.m3u8"


_ATTR_RE = re.compile(r'([A-Z-]+)=("([^"]*)"|[^,]*)')


async def tracks_for(url: str) -> tuple[list[dict], list[dict]]:
    """Pistas de audio y subtítulos declaradas en el master HLS (EXT-X-MEDIA).
    RTVE publica V.O. («Idioma Original», qaa) y subtítulos en varias lenguas."""
    async def fetch():
        try:
            r = await _http().get(url)
            r.raise_for_status()
        except Exception as e:  # noqa: BLE001 — sin pistas mejor que petar
            log.debug("va-tve: pistas de %s no legibles: %s", url, e)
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


# ---- proveedores -----------------------------------------------------------------------

class TveLiveProvider:
    id = "tve_live"
    title = "RTVE Play · TV en directo"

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
        # Sin consulta, la parrilla entera; con consulta, lo mismo que la
        # búsqueda (canales cuyo nombre o parrilla casan).
        items = await self.search(query or "", limit + offset)
        return items[offset:]

    async def resolve(self, ref: str) -> dict:
        perma = ref.split(":", 1)[1]
        info = await channel_info(perma)
        url = None
        if info.get("idGolumi"):
            cand = _golumi_url(info["idGolumi"])
            # hay canales (Radio 3 Webcam) cuyo idGolumi está caducado o que
            # vienen con requireLogged: si el directo no responde, ztnr da la
            # ruta buena vía su idAsset
            if await _alive(cand):
                url = cand
        if url is None and info.get("idAsset"):
            url = await ztnr_plain(str(info["idAsset"]))
        if url is None:
            raise LookupError(f"el directo {perma} no tiene stream")
        return {"url": url, "headers": _vod_headers()}


def _strip_html(s: str | None) -> str | None:
    if not s:
        return None
    return _html.unescape(re.sub(r"<[^>]+>", " ", s)).strip() or None


def _year(d: str | None) -> str | None:
    # dateOfEmission llega como «01-12-2026 02:55:00» (dd-mm-aaaa)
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
        "title": v.get("title") or "(sin título)",
        "poster": poster,
        "backdrop": prev.get("horizontal2") or prev.get("horizontal"),
        "program": pi.get("title") or (prog or {}).get("title"),
        "program_type": pi.get("programType") or (prog or {}).get("programType"),
        "age": pi.get("ageRange") or v.get("ageRange"),
        "duration_ms": _dur_ms(v.get("duration")) or None,
        "geographic_restriction": bool(v.get("geolocalizado")),
        "html_url": v.get("htmlUrl"),
        # metadatos de ficha (lo que traiga la lista; el detail() completa)
        "synopsis": (v.get("shortDescription") or _strip_html(v.get("description"))
                     or _strip_html((prog or {}).get("description"))),
        "year": _year(v.get("dateOfEmission")),
        "cast": v.get("casting") or (prog or {}).get("casting"),
        "director": v.get("director") or (prog or {}).get("director"),
        "genres": genres,
        "imdb": v.get("idImdb") or (prog or {}).get("idImdb"),
    }


def _dur_ms(v) -> int:
    """Duración en ms: la API la devuelve int en videos.json y string en
    search/programs; mezclarlas daba TypeError silencioso."""
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _is_feature(duration_ms: int | str | None, title: str | None) -> bool:
    """Película de verdad (no extra): metraje largo y sin rótulo de extra.
    La API marca «Completo» también a presentaciones de 4 min y coloquios de
    media hora; duración (en ms) y título son lo que los separan."""
    dur = _dur_ms(duration_ms)
    if dur and dur < 45 * 60 * 1000:
        return False
    return not MOVIE_EXTRA_RE.search(title or "")


def _is_full(v: dict) -> bool:
    """Vídeo entero (no fragmento/teaser/resumen). El portal solo lista los
    «Completo»; los «Fragmento» son recortes sueltos que inflaban las listas
    (Informe Semanal: 41 de cada 60)."""
    t = (v.get("type") or {}).get("name") or ""
    return (not t) or t.lower().startswith("complet")


def _audio_item(a: dict) -> dict:
    """Programa de RNE/podcast: solo audio (el portal lo reproduce igual)."""
    return {
        "ref": f"aud:{a['id']}",
        "title": a.get("title") or "(sin título)",
        "poster": a.get("thumbnail"),
        "duration_ms": _dur_ms(a.get("duration")) or None,
        "synopsis": _strip_html(a.get("description")),
        "year": _year(a.get("dateOfEmission")),
        "html_url": a.get("htmlUrl"),
        "audio_only": True,
    }


def _prog_item(p: dict) -> dict:
    """Item a nivel de PROGRAMA (una serie, no un capítulo): la rejilla de
    series/docs/kids debe parecerse a las bibliotecas de siempre, y la lista
    de episodios la trae luego detail()."""
    genres = [g.get("generoInf") for g in (p.get("generos") or [])
              if g.get("generoInf")] or None
    return {
        "ref": f"prog:{p['id']}",
        "title": p.get("title") or "(sin título)",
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
    # «28-10-2026 11:24:14» → «20261028 112414» para ordenar desc sin fechas
    m = (p.get("modificationDate") or p.get("publicationDate") or "").strip()
    try:
        d, t = m.split(" ")
        dd, mm, yy = d.split("-")
        return f"{yy}{mm}{dd} {t.replace(':', '')}"
    except ValueError:
        return ""


class _TveVodProvider:
    """Base de los proveedores de catálogo (películas, series, documentales,
    infantil).

    La búsqueda real es `api.rtve.es/api/search/programs?search=` (el `q` de
    la API clásica se ignora). Los programas casan con el tipo; de cada uno
    traemos sus vídeos (episodios o la película completa, que en RTVE es un
    programa cuyo id es también el del asset) y los exponemos como items
    directamente reproducibles. El escaparate (browse sin consulta) sale del
    agrupador del portal correspondiente, ordenado por actividad reciente —
    el orden nativo del agrupador es alfabético y entierra los estrenos bajo
    el archivo. Las subclases fijan `id` como atributo de clase."""

    def __init__(self, kind: str, title: str, agr: str | None = None) -> None:
        self.kind = kind
        self.title = title
        self.agr = agr

    @property
    def prog_level(self) -> bool:
        # series, docs, kids… se navegan a nivel de programa (una tarjeta por
        # serie); las pelis son assets en sí mismas y van a nivel de vídeo
        return self.kind != "movies"

    def _matches(self, p: dict) -> bool:
        if self.kind == "movies":
            return _is_movie(p)
        if self.kind == "series":
            return _is_series(p)
        if self.kind == "docs":
            return _is_docs(p)
        if self.kind == "news":
            # en búsqueda (que es global) el agrupador no filtra: hay que
            # casar el tipo, si no «Happy Valley» sale también en Telediarios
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
        except Exception as e:  # noqa: BLE001 — un programa raro no tumba la búsqueda
            log.debug("va-tve: vídeos de %s no disponibles: %s", prog.get("id"), e)
            d = {}
        vids = d.get("page", {}).get("items", [])
        if vids:
            return [_vod_item(v, prog) for v in vids]
        # programa-película sin subvídeos: el propio programa es el asset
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
        except Exception as e:  # noqa: BLE001 — búsqueda vacía mejor que explosión
            log.warning("va-tve: búsqueda %s falló: %s", self.kind, e)
            return []
        return items[:limit]

    async def browse(self, query: str | None, limit: int,
                     offset: int = 0) -> list[dict]:
        if query and query.strip():
            items = await self.search(query, limit + offset)
            return items[offset:]
        try:
            items = await self._catalog()
        except Exception as e:  # noqa: BLE001 — escaparate vacío mejor que 500
            log.warning("va-tve: catálogo %s falló: %s", self.kind, e)
            return []
        return items[offset:offset + limit]

    async def _catalog(self) -> list[dict]:
        """Escaparate sin consulta (lo que pinta la rejilla de Browse al entrar)."""
        if self.kind == "movies":
            return await _cached("vod:movies:catalog", TTL_SEARCH,
                                 self._movie_catalog)

        async def fetch():
            progs = await self._agrupador_programs()
            progs.sort(key=_modkey, reverse=True)
            return [_prog_item(p) for p in progs]

        return await _cached(f"vod:{self.kind}:catalog", TTL_SEARCH, fetch)

    async def _movie_catalog(self) -> list[dict]:
        """La sección «Cine» del portal: los contenedores de tipo «Contenedor
        Películas» (Versión española, Cine de La 2, Cine internacional, Somos
        cine…) con sus largometrajes. El resto del agrupador son magacines,
        premios y galas que no son películas."""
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
        """Todas las páginas de una lista de la API (máx. cap_pages × 60)."""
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
        """Todos los programas del agrupador del portal (paginado)."""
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
            # audio de RNE/podcast: mp3 directo
            return {"url": f"https://ztnr.rtve.es/ztnr/{ident}.mp3",
                    "headers": _vod_headers()}
        if kind == "prog":
            # ref de serie/programa: se reproduce su episodio más reciente
            # entero (los fragmentos no cuentan)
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
                    raise LookupError(f"el programa {ident} no tiene medios")
                return {"url": f"https://ztnr.rtve.es/ztnr/{auds[0]['id']}.mp3",
                        "headers": _vod_headers()}
        url = await ztnr_plain(ident)
        return {"url": url, "headers": _vod_headers()}

    async def detail(self, ref: str) -> dict:
        """Ficha completa: metadatos + pistas reales del master HLS y, si el
        ref es de programa (serie/docs/kids…), la lista de episodios en
        `episodes` para que el core la pinte como la de cualquier serie."""
        kind, _, ident = ref.partition(":")

        if kind == "prog":
            async def fetch_prog():
                d = await _get_json(f"{API_RTVE}/programas/{ident}.json")
                items = d.get("page", {}).get("items", [])
                if not items:
                    raise LookupError(f"programa desconocido: {ident}")
                prog = items[0]
                item = _prog_item(prog)
                try:
                    item["episodes"] = await self._episodes(ident)
                except Exception:  # noqa: BLE001 — ficha sin episodios, no sin ficha
                    item["episodes"] = []
                return item

            return await _cached(f"detail:prog:{ident}", TTL_SEARCH, fetch_prog)

        async def fetch():
            d = await _get_json(f"{API_RTVE}/videos/{ident}.json")
            items = d.get("page", {}).get("items", [])
            if not items:
                raise LookupError(f"vídeo desconocido: {ident}")
            v = items[0]
            item = _vod_item(v)
            item["synopsis"] = (_strip_html(v.get("description"))
                                or item.get("synopsis"))
            try:
                url = await ztnr_plain(ident)
                audio, subtitles = await tracks_for(url)
            except Exception:  # noqa: BLE001 — ficha sin pistas, no sin ficha
                audio, subtitles = [], []
            item["audio"] = audio
            item["subtitles"] = subtitles
            return item

        return await _cached(f"detail:{ident}", TTL_SEARCH, fetch)

    async def _episodes(self, prog_id: str) -> list[dict]:
        """Todos los episodios del programa (paginado), del más reciente al más
        antiguo. Si no tiene vídeo (RNE y podcasts), se listan sus audios."""
        vids = await self._paged(f"{API_RTVE}/programas/{prog_id}/videos.json")
        if vids:
            return [_vod_item(v) for v in vids if _is_full(v)]
        auds = await self._paged(f"{API_RTVE}/programas/{prog_id}/audios.json")
        return [_audio_item(a) for a in auds]


class TveMoviesProvider(_TveVodProvider):
    id = "tve_movies"

    def __init__(self) -> None:
        super().__init__("movies", "RTVE Play · Películas", AGR_CINE)


class TveSeriesProvider(_TveVodProvider):
    id = "tve_series"

    def __init__(self) -> None:
        super().__init__("series", "RTVE Play · Series", AGR_SERIES)


class TveDocsProvider(_TveVodProvider):
    id = "tve_docs"

    def __init__(self) -> None:
        super().__init__("docs", "RTVE Play · Documentales (ARTE)", AGR_DOCS)


class TveKidsProvider(_TveVodProvider):
    id = "tve_kids"

    def __init__(self) -> None:
        super().__init__("kids", "RTVE Play · Infantil (Clan)", AGR_KIDS)


class TveNewsProvider(_TveVodProvider):
    id = "tve_news"

    def __init__(self) -> None:
        super().__init__("news", "RTVE Play · Informativos", AGR_NEWS)


class TveSportsProvider(_TveVodProvider):
    id = "tve_sports"

    def __init__(self) -> None:
        super().__init__("sports", "RTVE Play · Deportes (TDP)", AGR_SPORTS)


# ---- router propio -----------------------------------------------------------------------

router = APIRouter(prefix="/api/x-tve", tags=["va-tve"])


@router.get("/channels")
async def channels():
    """Canales de TV en directo con EPG ahora/después."""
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
        raise HTTPException(401, f"login myRTVE falló: {auth.error}")
    return {"ok": True, "user": auth.who}


@router.get("/resolve")
async def resolve(ref: str):
    """Atajo: resuelve un ref del plugin (``live:la-1``, ``vod:12345``,
    ``prog:169690`` → su episodio más reciente)."""
    try:
        if ref.startswith("live:"):
            return await TveLiveProvider().resolve(ref)
        if ref.startswith(("vod:", "prog:", "aud:")):
            return await TveSeriesProvider().resolve(ref)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(404, f"no se pudo resolver {ref}: {e}")
    raise HTTPException(400, "ref desconocido (esperado live:…, vod:…, prog:… o aud:…)")


@router.get("/detail")
async def detail(ref: str):
    """Ficha de un VOD o de un programa (metadatos + pistas + episodios)."""
    if ref.startswith("vod:"):
        prov = TveMoviesProvider()
    elif ref.startswith("prog:"):
        prov = TveSeriesProvider()
    else:
        raise HTTPException(400, "ref desconocido (esperado vod:… o prog:…)")
    try:
        return await prov.detail(ref)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"no se pudo la ficha de {ref}: {e}")


# ---- registro -----------------------------------------------------------------------------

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
    # Si hay credenciales, intentamos login una vez; si no, ni lo intentamos:
    # directo y VOD público funcionan sin sesión. Un fallo de login no degrada
    # el plugin (lo dejamos en ok y avisamos).
    if auth.has_creds():
        try:
            await auth.login()
        except Exception:  # noqa: BLE001
            log.exception("va-tve: login de arranque")
    try:
        chans = await live_channels()
        log.info("va-tve en marcha: %d canales de TV en directo", len(chans))
    except Exception as e:  # noqa: BLE001 — sin red el plugin sigue registrable
        log.warning("va-tve: no se pudo cargar la lista de canales: %s", e)


async def _paro() -> None:
    await _close_http()

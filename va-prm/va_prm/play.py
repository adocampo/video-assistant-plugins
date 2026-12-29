"""The playback leg: DASH manifest + Widevine license, courier only.

Live-proven end to end (29-dic, RESEARCH-primevideo.md §3b): the web
player asks `GetVodPlaybackResources` as a POST carrying a `playbackEnvelope`
— a JWE only the player's own JS knows how to seal (the key is baked into
the bundle, not in the acm configs). Sealing it ourselves would be
reverse-engineering Amazon's DRM plumbing: not our lane. The honest road
is the courier one: a headful browser (the same Xvfb rails as the login)
opens the detail page with the sealed cookies, presses «Reproducir», and
we read over its shoulder the 200 answer the player itself received —
MPD urls, audio tracks, duration. Headless does not pass (proven 29-dic).

The MPD itself is open (the CDN signs by URL) and the license door is
plainly proxiable: `POST /playback/drm-vod/GetWidevineLicense` with the
session jar answers a garbage challenge with 400 «Invalid», not 404 —
the same open door va-hbo walks through. The CDM lives in the device's
browser (Shaka in the web player); VA never holds one and never decrypts
anything: it hands the manifest and carries the challenge to Amazon and
the license back, with the same deviceID the player used.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import struct
import time
import uuid

from .session import BASE, DEVICE_TYPE, Session

log = logging.getLogger("va-prm")

ATV = "https://atv-ps-eu.primevideo.com"
LICENSE_PATH = "/playback/drm-vod/GetWidevineLicense"

WIDEVINE_SYS_ID = bytes.fromhex("edef8ba979d64acea3c827dcd51d21ed")
_WV_CP = re.compile(
    r'(<ContentProtection schemeIdUri="urn:uuid:EDEF8BA9-79D6-4ACE-A3C8-'
    r'27DCD51D21ED"[^>]*>)\s*<cenc:pssh>([^<]+)</cenc:pssh>', re.S)


def fix_widevine_pssh(mpd_text: str) -> str:
    """Amazon writes the raw Widevine protobuf into cenc:pssh; the spec (and
    Chrome's CDM, error 6006 «Initialization data for CENC is incorrect»,
    proven 29-dic) demands a full PSSH box. Wrap each raw payload:
    [size][pssh][version 0][system_id][data_size][data]."""
    def wrap(m):
        head, b64 = m.group(1), m.group(2).strip()
        try:
            raw = base64.b64decode(b64)
        except Exception:  # noqa: BLE001 — leave what we can't read alone
            return m.group(0)
        if raw[4:8] == b"pssh":            # already a box: hands off
            return m.group(0)
        payload = (b"\x00\x00\x00\x00" + WIDEVINE_SYS_ID
                   + struct.pack(">I", len(raw)) + raw)
        box = struct.pack(">I", 8 + len(payload)) + b"pssh" + payload
        return head + "<cenc:pssh>" + base64.b64encode(box).decode() + "</cenc:pssh>"
    return _WV_CP.sub(wrap, mpd_text)


def browser_playback(cookies: list[dict], detail_id: str, region: str,
                     device_id: str) -> dict:
    """Open the detail page in a real browser and capture the player's own
    GetVodPlaybackResources answer. Runs in a thread (sync Playwright)."""
    import os as _os
    import subprocess
    import time as _time
    from pathlib import Path

    from playwright.sync_api import sync_playwright

    def free_xvfb():
        for n in range(95, 110):
            if Path(f"/tmp/.X{n}-lock").exists():
                continue
            p = subprocess.Popen(
                ["Xvfb", f":{n}", "-screen", "0", "1280x800x24", "-nolisten", "tcp"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            _time.sleep(1.0)
            if p.poll() is None:
                return p, f":{n}"
        raise RuntimeError("no hay display Xvfb libre para el playback")

    xvfb = display = None
    try:
        xvfb, display = free_xvfb()
        env = dict(_os.environ, DISPLAY=display)
        with sync_playwright() as pw:
            try:
                b = pw.chromium.launch(channel="chrome", headless=False, env=env)
            except Exception:  # noqa: BLE001 — no system Chrome: bundled one
                b = pw.chromium.launch(headless=False, env=env)
            ctx = b.new_context(locale=f"es-{region.upper()}",
                                viewport={"width": 1280, "height": 800})
            ctx.add_cookies(cookies)
            # the web keeps its device id in localStorage: ours rides as the
            # pvweb-<uuid> so the license call can repeat it verbatim
            ctx.add_cookies([{"name": "av-device-id", "value": f"pvweb-{device_id}",
                              "domain": ".primevideo.com", "path": "/"}])
            page = ctx.new_page()
            got: dict = {}

            def on_resp(resp):
                if "GetVodPlaybackResources" in resp.url and "data" not in got:
                    try:
                        got["data"] = resp.json()
                        got["url"] = resp.url
                        # Amazon ties the license to the SAME deviceID and
                        # nerid the playback used (the browser mints its own
                        # in localStorage): steal them from the request URL
                        from urllib.parse import parse_qs, urlparse
                        q = parse_qs(urlparse(resp.url).query)
                        got["device"] = (q.get("deviceID") or [""])[0]
                        got["nerid"] = (q.get("nerid") or [""])[0]
                    except Exception:  # noqa: BLE001
                        pass

            def strip_handoff(route):
                # the player's license POST carries a fresh single-use
                # sessionHandoffToken: Amazon grades the license policy on it
                # (without one, video keys come back output-restricted and
                # don't decrypt — proven 29-dic). The player doesn't need it
                # (proven: it plays without), so we strip it here and spend
                # it at our own license door instead.
                req = route.request
                try:
                    body = json.loads(req.post_data_buffer)
                except Exception:  # noqa: BLE001
                    route.continue_()
                    return
                tok = body.pop("sessionHandoffToken", None)
                if tok:
                    got.setdefault("handoffs", []).append(tok)
                    route.continue_(post_data=json.dumps(body).encode())
                else:
                    route.continue_()
            ctx.route("**/GetWidevineLicense**", strip_handoff)

            def on_req(req):
                # the player's own license POST carries the playbackEnvelope:
                # a sealed blob only its JS can mint, but reusable (proven
                # 29-dic: the licensor answers it twice). We steal it and
                # wrap our Shaka challenge inside at the license door.
                if "GetWidevineLicense" in req.url and "env" not in got:
                    try:
                        body = json.loads(req.post_data_buffer)
                        got["env"] = body.get("playbackEnvelope") or ""
                        got["hdcp"] = bool(body.get("includeHdcpTestKey"))
                    except Exception:  # noqa: BLE001
                        pass
            ctx.on("response", on_resp)
            ctx.on("request", on_req)
            try:
                page.goto(f"{BASE}/region/eu/detail/{detail_id}?tr=es",
                          wait_until="domcontentloaded", timeout=60_000)
                page.wait_for_timeout(6000)
                for sel in ('button:has-text("Reproducir")',
                            'button[aria-label*="Reprod"]',
                            'button:has-text("Play")'):
                    try:
                        page.locator(sel).first.click(timeout=5000)
                        break
                    except Exception:  # noqa: BLE001
                        continue
                for _ in range(30):        # up to ~36 s for the player
                    page.wait_for_timeout(1000)
                    if "data" in got:
                        break
                for _ in range(12):        # the license POST rides right after
                    page.wait_for_timeout(1000)
                    if "env" in got and len(got.get("handoffs") or []) >= 2:
                        break
                return got
            finally:
                b.close()
    finally:
        if xvfb is not None:
            xvfb.terminate()
            try:
                xvfb.wait(timeout=5)
            except Exception:  # noqa: BLE001 — a stubborn Xvfb dies with the shell
                xvfb.kill()


class Playback:
    def __init__(self, session: Session) -> None:
        self.session = session
        self.language = ""            # fallback preference (config)
        self._mpds: dict[str, tuple[str, float]] = {}   # token → (origin, ts)
        self._lics: dict[str, dict] = {}     # license sess → envelope context

    async def serve_mpd(self, token: str) -> tuple[int, bytes]:
        """The MPD door the core's relay fetches: the courier's manifest with
        the PSSH boxes repaired (fix_widevine_pssh) and its relative BaseURLs
        made absolute. The repair matters: the core injects its own MPD-level
        BaseURL (this door's URL) as the first one, so Amazon's per-rep
        relative mp4 names would resolve here and 404; absolute ones ride
        the seg relay to the CDN, which the core allow-lists from the text.
        The CDN is open, so no cookies ride here."""
        hit = self._mpds.get(token)
        if not hit:
            return 404, b"unknown mpd token"
        url, ts = hit
        if time.monotonic() - ts > 6 * 3600:       # a play lives hours, not days
            self._mpds.pop(token, None)
            for k in [k for k, v in self._lics.items()
                      if time.monotonic() - v["ts"] > 6 * 3600]:
                self._lics.pop(k, None)
            return 410, b"this stream's manifest expired: hit play again"
        try:
            r = await self.session._client.get(url, timeout=30.0)
        except Exception as e:  # noqa: BLE001 — the relay answers honest 502
            log.warning("va-prm: mpd fetch failed: %s", e)
            return 502, b"the manifest CDN didn't answer"
        if r.status_code != 200:
            return r.status_code, r.content[:200]
        text = fix_widevine_pssh(r.text)
        cdn_dir = url.rsplit("/", 1)[0] + "/"
        text = re.sub(r"<BaseURL>(?!https?://)([^<]+)</BaseURL>",
                      lambda m: f"<BaseURL>{cdn_dir}{m.group(1)}</BaseURL>",
                      text)
        return 200, text.encode()

    @staticmethod
    def _summary(detail: dict) -> dict:
        """The headerDetail's facts for the ficha (the core's announced_card
        road: title/year/genres/description/duration)."""
        hd = ((detail.get("body") or {}).get("atf") or {}).get("state", {}) \
            .get("detail", {}).get("headerDetail", {})
        h = next(iter(hd.values()), {})
        out: dict = {}
        if h.get("title"):
            out["title"] = str(h["title"])
        if h.get("synopsis"):
            out["description"] = str(h["synopsis"])
        if h.get("releaseYear"):
            out["year"] = str(h["releaseYear"])
        gen = [str(g.get("text")) for g in h.get("genres") or [] if g.get("text")]
        if gen:
            out["genres"] = gen
        secs = _runtime_seconds(str(h.get("runtime") or ""))
        if secs:
            out["duration"] = secs
        return out

    @staticmethod
    def _announce(main_seg: dict, language: str) -> dict:
        """The Main segment's own track list → the core's announcement.
        Prime marks its default with `defaultAudioTrackId` (the profile's
        language): that gets the flag, with the config language as the
        fallback and the first track as the last resort."""
        out: dict = {}
        tracks = main_seg.get("audioTracks") or []
        auds = []
        for x in tracks:
            lang = str(x.get("languageCode") or "")
            if not lang:
                continue
            name = str(x.get("displayName") or lang)
            ad = str(x.get("audioSubtype") or "") not in ("", "dialog") \
                or "descri" in name.lower()
            auds.append({"name": name, "language": lang, "default": False,
                         "_id": str(x.get("audioTrackId") or ""), "_ad": ad})
        want_default = str(main_seg.get("defaultAudioTrackId") or "")
        want = (language or "").strip().lower()
        if auds:
            hit = next((t for t in auds if t["_id"] == want_default), None)
            if hit is None and want:
                hit = next((t for t in auds if not t["_ad"] and
                            t["language"].lower().split("-")[0] == want), None)
            if hit is None:
                hit = next((t for t in auds if not t["_ad"]), auds[0])
            hit["default"] = True
        out["audio"] = [{k: v for k, v in t.items() if not k.startswith("_")}
                        for t in auds]
        return out

    async def resolve(self, ref: str) -> dict:
        """The core's play contract: the MPD the player itself was handed
        and our license door (which stamps the session at send time)."""
        if not self.session.state.get("logged_in"):
            raise LookupError("no estás conectado a Prime Video")
        detail_id = ref.split(":", 1)[1] if ":" in ref else ref
        r = await self.session.api("GET", f"{BASE}/region/eu/detail/{detail_id}")
        detail = r.json() if r.status_code == 200 else {}
        data = await asyncio.to_thread(
            browser_playback, list(self.session._cookies), detail_id,
            self.session.region, self.session.device_id())
        cour_dev = data.get("device") or f"pvweb-{self.session.device_id()}"
        cour_nerid = data.get("nerid") or ""
        try:
            pu = (data.get("data") or {})["vodPlaylistedPlaybackUrls"]["result"]["playbackUrls"]
            main = next(s for s in pu["intraTitlePlaylist"] if s.get("urls"))
            url = main["urls"][0]["url"]
        except (KeyError, StopIteration, TypeError) as e:
            log.warning("va-prm: playback answer had no manifest: %s",
                        str(data)[:200])
            raise LookupError("Prime Video no dio el manifiesto (¿título "
                              "alquilado en vez de incluido con Prime?)") from e
        # Amazon ties the license to the title: the browser's own license URL
        # carries titleId (proven 29-dic: without it, 400 «Invalid» even with
        # a real challenge and the service cert). It's the gti inside the
        # xray serviceToken — NOT the detail's headerDetail key, which is a
        # different id and gets the honest challenge answered «Invalid».
        title_id = ""
        try:
            st = (data.get("data") or {}).get("vodXrayMetadata", {}) \
                .get("result", {}).get("parameters", {}).get("serviceToken")
            title_id = str(json.loads(st).get("gti") or "") if st else ""
        except Exception:  # noqa: BLE001 — fall through to the detail's key
            pass
        if not title_id:
            hd = ((detail.get("body") or {}).get("atf") or {}).get("state", {}) \
                .get("detail", {}).get("headerDetail", {})
            title_id = next(iter(hd), "")
        port = os.environ.get("PORT", "8098")
        # Amazon's licensor only answers licenses from a CDM that holds its
        # service certificate (proven 29-dic: a real challenge without it
        # gets 400 «Invalid»). It's public — the player hands it to the CDM
        # — so it rides the contract for Shaka's drm.drms.
        cert = (((data.get("data") or {}).get("widevineServiceCertificate")
                 or {}).get("result")
                or {}).get("encodedServiceCertificate") or ""
        # the license is sealed: the honest Widevine challenge must ride a
        # JSON body with the courier's playbackEnvelope (the handoff token
        # is single-use and optional: leave it out, proven 29-dic). The
        # envelope is the courier's own, minted for this very playback.
        env_blob = data.get("env") or ""
        lic_tok = uuid.uuid4().hex
        self._lics[lic_tok] = {"env": env_blob, "hdcp": bool(data.get("hdcp")),
                               "title": title_id, "device": cour_dev,
                               "nerid": cour_nerid,
                               "handoffs": list(data.get("handoffs") or []),
                               "ts": time.monotonic()}
        # the MPD rides through our own door: Amazon's cenc:pssh is a raw
        # Widevine protobuf (not a PSSH box) and Chrome's CDM chokes on it
        # (Shaka 6006); serve_mpd repairs the boxes on the way past. The
        # path ends .mpd so the core's relay treats it as a manifest.
        mpd_tok = uuid.uuid4().hex
        self._mpds[mpd_tok] = (url, time.monotonic())
        out = {"url": f"http://127.0.0.1:{port}/api/x-prm/mpd/{mpd_tok}.mpd",
               "license_url": f"http://127.0.0.1:{port}/api/x-prm/license?s={lic_tok}",
               "keySystem": "com.widevine.alpha",
               "headers": {},                       # the CDN is signed by URL
               "file": {"container": "dash", "drm": "widevine",
                        "duration": (pu.get("fullTitleDurationMs") or 0) // 1000
                        or None}}
        if cert:
            out["license_certificate"] = cert
        # Prime marks its video keys output-restricted, but Chrome's L3 CDM
        # decrypts them anyway (proven 29-dic: Amazon's own player plays with
        # exactly these statuses). Shaka's 4012 guard is stricter than the
        # CDM; the web player is patched to relax it when the licensor says so.
        out["tolerate_restricted"] = True
        out.update(self._announce(main, self.language))
        summary = self._summary(detail)
        if summary.get("duration") is None:
            summary.pop("duration", None)
        out.update(summary)
        return out

    async def license(self, challenge: bytes, sess: str = "") -> tuple[int, bytes, str]:
        """Seal the browser's Widevine challenge the way Amazon's own player
        does: a JSON body with the courier's playbackEnvelope (stolen at
        the courier's license POST) and the challenge in `licenseChallenge`
        (proven 29-dic: this exact shape answers 200; the raw protobuf or
        a missing envelope get «Invalid», and the handoff token is
        single-use so we never send it)."""
        if not self.session.state.get("logged_in"):
            raise LookupError("no estás conectado a Prime Video")
        ent = self._lics.get(sess) or {}
        env_blob = ent.get("env") or ""
        if not env_blob:
            log.warning("va-prm: license without a playback envelope "
                        "(the courier's player never played): Amazon will refuse")
        body = {"playbackEnvelope": env_blob,
                "licenseChallenge": base64.b64encode(challenge).decode(),
                "includeHdcpTestKey": bool(ent.get("hdcp", True))}
        # one handoff per license: single-use, and without one Amazon hands
        # back output-restricted video keys (the courier pre-fetched a pool)
        handoff = (ent.get("handoffs") or [""])[0]
        if ent.get("handoffs"):
            ent["handoffs"].pop(0)
        if handoff:
            body["sessionHandoffToken"] = handoff
        log.info("va-prm: license for title=%r nerid=%r env=%s handoff=%s",
                    ent.get("title", "")[-13:], ent.get("nerid", ""),
                    "yes" if env_blob else "NO", "yes" if handoff else "NO")
        r = await self.session._client.post(
            ATV + LICENSE_PATH,
            params={"deviceID": ent.get("device") or f"pvweb-{self.session.device_id()}",
                    "deviceTypeID": DEVICE_TYPE, "gascEnabled": "true",
                    "marketplaceID": self.session.marketplace,
                    "uxLocale": "es_ES", "firmware": "1",
                    **({"titleId": ent["title"]} if ent.get("title") else {}),
                    **({"nerid": ent["nerid"]} if ent.get("nerid") else {})},
            headers={"cookie": self.session.cookie_header(),
                     "content-type": "text/plain",
                     "origin": BASE, "referer": f"{BASE}/",
                     "user-agent": ("Mozilla/5.0 (X11; Linux x86_64) "
                                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                                    "Chrome/131.0.0.0 Safari/537.36")},
            content=json.dumps(body).encode(), timeout=20.0)
        if r.status_code == 200:
            # Amazon answers the license wrapped in JSON; Shaka wants the
            # raw Widevine protobuf inside: unwrap and hand it over clean
            try:
                lic = base64.b64decode(r.json()["widevineLicense"]["license"])
                return 200, lic, "application/octet-stream"
            except Exception as e:  # noqa: BLE001 — say it, don't hide it
                log.warning("va-prm: license answer wasn't the usual JSON: %s",
                            str(r.text)[:120])
                return 502, f"licencia inesperada de Amazon: {str(r.text)[:120]}".encode(), "text/plain"
        return (r.status_code, r.content,
                r.headers.get("content-type") or "application/octet-stream")


def _runtime_seconds(text: str) -> int:
    """'2 h 21 min' / '1 h 33 min' / '45 min' → seconds (0 when unknown)."""
    import re
    h = re.search(r"(\d+)\s*h", text)
    m = re.search(r"(\d+)\s*min", text)
    return (int(h.group(1)) * 3600 if h else 0) + (int(m.group(1)) * 60 if m else 0)

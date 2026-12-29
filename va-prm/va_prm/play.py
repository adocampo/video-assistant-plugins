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
import logging
import os

from .session import BASE, DEVICE_TYPE, Session

log = logging.getLogger("va-prm")

ATV = "https://atv-ps-eu.primevideo.com"
LICENSE_PATH = "/playback/drm-vod/GetWidevineLicense"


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
                    except Exception:  # noqa: BLE001
                        pass
            ctx.on("response", on_resp)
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
                return got.get("data") or {}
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
        try:
            pu = data["vodPlaylistedPlaybackUrls"]["result"]["playbackUrls"]
            main = next(s for s in pu["intraTitlePlaylist"] if s.get("urls"))
            url = main["urls"][0]["url"]
        except (KeyError, StopIteration, TypeError) as e:
            log.warning("va-prm: playback answer had no manifest: %s",
                        str(data)[:200])
            raise LookupError("Prime Video no dio el manifiesto (¿título "
                              "alquilado en vez de incluido con Prime?)") from e
        port = os.environ.get("PORT", "8098")
        out = {"url": url,
               "license_url": f"http://127.0.0.1:{port}/api/x-prm/license",
               "keySystem": "com.widevine.alpha",
               "headers": {},                       # the CDN is signed by URL
               "file": {"container": "dash", "drm": "widevine",
                        "duration": (pu.get("fullTitleDurationMs") or 0) // 1000
                        or None}}
        out.update(self._announce(main, self.language))
        summary = self._summary(detail)
        if summary.get("duration") is None:
            summary.pop("duration", None)
        out.update(summary)
        return out

    async def license(self, challenge: bytes) -> tuple[int, bytes, str]:
        """Forward the browser's Widevine challenge to Amazon with the
        session jar and the same deviceID the player used; pass Amazon's
        answer through untouched."""
        if not self.session.state.get("logged_in"):
            raise LookupError("no estás conectado a Prime Video")
        r = await self.session._client.post(
            ATV + LICENSE_PATH,
            params={"deviceID": f"pvweb-{self.session.device_id()}",
                    "deviceTypeID": DEVICE_TYPE, "gascEnabled": "true",
                    "marketplaceID": self.session.marketplace,
                    "uxLocale": "es_ES", "firmware": "1"},
            headers={"cookie": self.session.cookie_header(),
                     "content-type": "application/octet-stream",
                     "origin": BASE, "referer": f"{BASE}/",
                     "user-agent": ("Mozilla/5.0 (X11; Linux x86_64) "
                                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                                    "Chrome/131.0.0.0 Safari/537.36")},
            content=challenge, timeout=20.0)
        return (r.status_code, r.content,
                r.headers.get("content-type") or "application/octet-stream")


def _runtime_seconds(text: str) -> int:
    """'2 h 21 min' / '1 h 33 min' / '45 min' → seconds (0 when unknown)."""
    import re
    h = re.search(r"(\d+)\s*h", text)
    m = re.search(r"(\d+)\s*min", text)
    return (int(h.group(1)) * 3600 if h else 0) + (int(m.group(1)) * 60 if m else 0)

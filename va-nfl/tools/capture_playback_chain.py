#!/usr/bin/env python3
"""capture_playback_chain.py — captura la cadena de reproducción REAL del
reproductor web de Netflix, con el Chrome de esta máquina (trae Widevine) y
la sesión del vault.

A diferencia del PoC-A (que miraba respuestas), aquí se guardan los **cuerpos
de petición**: el body exacto de `playapi/cadmium/manifest/1` (el 400 de hoy
dice que el nuestro está incompleto) y las formas vivas de los mensajes MSL
(`pbo_tokens/…/router`, `licensedmanifest`).

    python tools/capture_playback_chain.py [viewableId]   # 81578475 tráiler
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
OUT = ROOT / "probe-out"

from va_nfl.session import Session, Vault  # noqa: E402


async def session_cookies() -> list[dict]:
    s = Session(Vault())
    if not await s.restore():
        raise SystemExit(f"el vault no da sesión viva: {dict(s.state)}")
    jar = s._http().cookies
    return [{"name": n, "value": v, "domain": ".netflix.com",
             "path": "/", "secure": True, "sameSite": "None"}
            for n, v in jar.items()]


async def main(viewable_id: str) -> None:
    calls: list[dict] = []
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            executable_path="/opt/google/chrome/chrome",
            headless=True,
            args=["--disable-gpu", "--no-sandbox"])
        ctx = await browser.new_context(
            viewport={"width": 1280, "height": 720}, locale="es-ES")
        await ctx.add_cookies(await session_cookies())
        page = await ctx.new_page()

        def on_request(req):
            u = req.url.lower()
            if any(k in u for k in ("playapi", "msl", "pbo_", "drm", "licen")):
                calls.append({"method": req.method, "url": req.url,
                              "headers": {k: v for k, v in req.headers.items()
                                          if k.lower() in
                                          ("content-type", "x-netflix.clienttype",
                                           "ovp", "x-netflix.esn", "accept")},
                              "post": req.post_data})

        page.on("request", on_request)
        print(f"→ watch/{viewable_id}")
        await page.goto(f"https://www.netflix.com/watch/{viewable_id}",
                        wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(6000)
        for name in ("Angel", "Ángel"):
            try:
                await page.get_by_text(name, exact=True).first.click(timeout=2500)
                await page.wait_for_timeout(4000)
                break
            except Exception:
                pass
        for _ in range(5):
            await page.wait_for_timeout(5000)
            st = await page.evaluate("""() => {
                const v = document.querySelector('video');
                return v ? {t: v.currentTime, w: v.videoWidth} : null}""")
            print("  video:", st)
            if st and st.get("w"):
                await page.wait_for_timeout(4000)
                break
        await browser.close()

    keep = [c for c in calls if not c["url"].lower().endswith((".js", ".css", ".png"))]
    (OUT / "chain-capture.json").write_text(json.dumps(keep, indent=1))
    print(f"\n{len(keep)} llamadas capturadas → probe-out/chain-capture.json")
    for c in keep:
        print(f"  {c['method']} {c['url'][:110]}  post={len(c['post'] or '')}")


asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "81578475"))

#!/usr/bin/env python3
"""poc_a_renderer.py — PoC de la ruta A: ¿el Chrome del Show 8 (Cocina)
puede reproducir Netflix con la sesión exportada?

Requisitos: Chrome headless del bench corriendo en Athena con
--remote-debugging-port=9222 y un túnel SSH -L 9222:127.0.0.1:9222.

    python tools/poc_a_renderer.py [titleId]     # por defecto 80057281

Veredictos posibles: la licencia Widevine pasa y el vídeo avanza (A viva),
o Netflix rechaza el dispositivo / la licencia (A muerta → ruta C).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
CREDS = ROOT / ".netflix-creds"
OUT = ROOT / "probe-out"
CDP = "http://127.0.0.1:9222"


def cookies():
    line = [l for l in CREDS.read_text().splitlines() if l.strip()][0]
    out = []
    for pair in line.split(";"):
        name, _, val = pair.strip().partition("=")
        out.append({"name": name, "value": val, "domain": ".netflix.com",
                    "path": "/", "secure": True, "sameSite": "None"})
    return out


def main(title_id: str) -> None:
    lic = []
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(CDP)
        ctx = browser.contexts[0] if browser.contexts else browser.new_context()
        ctx.add_cookies(cookies())
        page = ctx.new_page()

        def on_resp(resp):
            u = resp.url.lower()
            if "licen" in u or "msl" in u or "playapi" in u:
                entry = {"url": resp.url[:140], "status": resp.status}
                try:
                    entry["body_head"] = resp.text()[:400]
                except Exception:
                    pass
                lic.append(entry)

        page.on("response", on_resp)
        print(f"→ https://www.netflix.com/watch/{title_id}")
        page.goto(f"https://www.netflix.com/watch/{title_id}",
                  wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(8000)
        # gate de perfil: picar Angel si aparece
        try:
            page.get_by_text("Angel", exact=True).first.click(timeout=3000)
            page.wait_for_timeout(5000)
        except Exception:
            pass
        # dejar que arranque el reproductor
        for _ in range(6):
            page.wait_for_timeout(5000)
            st = page.evaluate("""() => {
                const v = document.querySelector('video');
                return v ? {t: v.currentTime, w: v.videoWidth, h: v.videoHeight,
                            paused: v.paused, err: v.error ? v.error.code : 0}
                         : null;
            }""")
            if st and st.get("t", 0) > 2:
                break
        final = page.evaluate("""() => {
            const v = document.querySelector('video');
            const msg = document.querySelector('[data-uia="action-button"], .title-message, [role="dialog"]');
            return {video: v ? {t: v.currentTime, w: v.videoWidth, h: v.videoHeight,
                                paused: v.paused, err: v.error ? v.error.code : 0} : null,
                    text: msg ? msg.textContent.slice(0, 200) : null,
                    url: location.href, title: document.title};
        }""")
        page.screenshot(path=str(OUT / "poc-a.png"))
        browser.close()

    OUT.mkdir(exist_ok=True)
    (OUT / "poc-a.json").write_text(json.dumps(
        {"final": final, "license_calls": lic}, indent=1, ensure_ascii=False))
    print("\nestado final:", json.dumps(final, ensure_ascii=False))
    print("\nllamadas de licencia/playback:")
    for e in lic:
        print(f"  [{e['status']}] {e['url']}")
        if e.get("body_head"):
            print(f"        {e['body_head'][:200]}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "80057281")

#!/usr/bin/env python3
"""capture_graphql.py — con la sesión de .netflix-creds, abre Netflix en
Playwright y captura cada llamada real que el sitio hace a shakti (o a
cualquier API): URL, headers, body de petición y un trozo de respuesta.

Es el ojo por la cerradura: de aquí salen los docIds y contratos que el
probe luego reproduce sin navegador.

    python tools/capture_graphql.py "https://www.netflix.com/search?q=stranger"
    python tools/capture_graphql.py "https://www.netflix.com/browse"
    python tools/capture_graphql.py "https://www.netflix.com/title/80057281"
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
CREDS = ROOT / ".netflix-creds"
OUT = ROOT / "probe-out"

API_HINTS = ("shakti", "graphql", "pathEvaluator", "playout", "licen",
             "msl", "appboot", "rendezvous", "pin")


def load_creds() -> tuple[str, str]:
    lines = [ln.strip() for ln in CREDS.read_text().splitlines() if ln.strip()]
    return lines[0], (lines[1] if len(lines) > 1 else
                      "Mozilla/5.0 (X11; Linux x86_64; rv:143.0) "
                      "Gecko/20100101 Firefox/143.0")


def main(url: str) -> None:
    cookie_str, ua = load_creds()
    cookies = []
    for pair in cookie_str.split(";"):
        name, _, val = pair.strip().partition("=")
        cookies.append({"name": name, "value": val, "domain": ".netflix.com",
                        "path": "/", "secure": True, "sameSite": "None"})

    captured = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        ctx = browser.new_context(user_agent=ua, locale="es-ES",
                                  viewport={"width": 1280, "height": 800})
        ctx.add_cookies(cookies)
        page = ctx.new_page()

        def on_response(resp):
            u = resp.url
            low = u.lower()
            static = any(low.endswith(x) for x in (".js", ".css", ".png", ".jpg",
                                                   ".webp", ".svg", ".woff", ".woff2",
                                                   ".ico", ".gif"))
            if static or "netflix.com" not in low:
                return
            if not any(h in low for h in API_HINTS) and "/graphql" not in low \
                    and "shakti" not in low and "msl" not in low \
                    and "api" not in low and "path" not in low:
                return
            try:
                req_body = resp.request.post_data
            except Exception:
                req_body = None
            entry = {"url": u, "status": resp.status,
                     "method": resp.request.method,
                     "req_headers": {k: v for k, v in resp.request.headers.items()
                                     if k.lower() in ("content-type", "x-netflix.clienttype",
                                                      "x-netflix.navigationid", "x-netflix.pageviewid",
                                                      "x-netflix.applicationname", "accept")},
                     "req_body": req_body[:4000] if req_body else None}
            try:
                entry["resp_head"] = resp.text()[:6000]
            except Exception as e:
                entry["resp_head"] = f"<sin cuerpo: {e}>"
            captured.append(entry)
            print(f"[{resp.status}] {resp.request.method} {u[:110]}")

        page.on("response", on_response)
        # 1) aceptar cookies si aparece el banner (OneTrust)
        page.goto("https://www.netflix.com/browse", wait_until="domcontentloaded",
                  timeout=45000)
        page.wait_for_timeout(2500)
        for label in ("Aceptar", "Accept", "Rechazar"):
            try:
                page.get_by_role("button", name=label).first.click(timeout=2500)
                break
            except Exception:
                continue
        # 2) elegir perfil (Angel por defecto) si está el gate
        for name in ("Angel", "Ricardo"):
            try:
                page.get_by_text(name, exact=True).first.click(timeout=2500)
                page.wait_for_timeout(3500)
                break
            except Exception:
                continue
        # 3) ahora sí, la URL objetivo
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        try:
            page.wait_for_timeout(9000)  # dejar que la SPA dispare sus XHR
        except Exception:
            pass
        # scroll para despertar perezosos
        page.mouse.wheel(0, 800)
        page.wait_for_timeout(4000)
        title = page.title()
        try:
            page.screenshot(path=str(OUT / "capture.png"))
        except Exception:
            pass
        browser.close()

    OUT.mkdir(exist_ok=True)
    stem = re.sub(r"[^a-z0-9]+", "-", url.lower()).strip("-")[-60:]
    p = OUT / f"capture-{stem}.json"
    p.write_text(json.dumps(captured, indent=1, ensure_ascii=False))
    print(f"\npágina: {title!r} — {len(captured)} llamadas capturadas → {p.relative_to(ROOT)}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "https://www.netflix.com/browse")

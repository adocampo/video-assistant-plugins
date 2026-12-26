#!/usr/bin/env python3
"""capture_ops.py — same eye as capture_graphql.py, but it keeps the **whole**
request body of every call to /graphql (the old capture truncates at 4 KB and
the persistedQuery id lives at the end of the body).

    python tools/capture_ops.py "https://www.netflix.com/search?q=stranger"

Writes probe-out/ops-<slug>.json: [{url, operationName, variables, extensions,
status, resp_head}]. The variables are what the plugin replays verbatim.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
CREDS = ROOT / ".netflix-creds"
OUT = ROOT / "probe-out"


def load_creds() -> tuple[str, str]:
    lines = [ln.strip() for ln in CREDS.read_text().splitlines() if ln.strip()]
    return lines[0], (lines[1] if len(lines) > 1 else
                      "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def main(url: str) -> None:
    cookie_str, ua = load_creds()
    cookies = [{"name": n.strip(), "value": v, "domain": ".netflix.com",
                "path": "/", "secure": True, "sameSite": "None"}
               for n, _, v in (p.partition("=") for p in cookie_str.split(";"))]

    ops: list[dict] = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        ctx = browser.new_context(user_agent=ua, locale="es-ES",
                                  viewport={"width": 1280, "height": 800})
        ctx.add_cookies(cookies)
        page = ctx.new_page()

        def save(resp):
            req = resp.request
            if not req.url.endswith("/graphql") or req.method != "POST":
                return
            body = req.post_data
            if not body:
                return
            try:
                j = json.loads(body)
            except ValueError:
                return
            try:
                head = (resp.text() or "")[:1500]
            except Exception:
                head = ""
            ops.append({"operationName": j.get("operationName"),
                        "variables": j.get("variables"),
                        "extensions": j.get("extensions"),
                        "status": resp.status,
                        "resp_head": head})

        page.on("response", save)
        # networkidle never settles on Netflix (it keeps polling): land on the
        # DOM and give the app time to fire its queries.
        page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_timeout(12000)
        browser.close()

    slug = re.sub(r"[^a-z0-9]+", "-", urlparse(url).path + urlparse(url).query)
    dest = OUT / f"ops-{slug.strip('-')[:60]}.json"
    OUT.mkdir(exist_ok=True)
    dest.write_text(json.dumps(ops, ensure_ascii=False, indent=1))
    print(f"{len(ops)} graphql ops → {dest}")
    for o in ops:
        ext = (o.get("extensions") or {}).get("persistedQuery") or {}
        print(f"  {o['operationName']:<32} {o['status']}  {ext.get('id', '-')}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "https://www.netflix.com/search?q=stranger")

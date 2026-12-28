#!/usr/bin/env python3
"""Live reconnaissance of Disney+'s web API — the probe that writes
RESEARCH-disneyplus.md. Read-only against the account; nothing is played.

    python tools/recon.py            # public part: the bundle, the apikey
    python tools/recon.py EMAIL PASS # the login dance and the catalogue

Every answer is dumped raw (truncated) so the truth, not the guess, ends up
in the research note. Credentials never print.
"""
import asyncio
import json
import re
import sys

import httpx

UA = ("Mozilla/5.0 (X11; Linux x86_64; rv:132.0) Gecko/20100101 Firefox/132.0")
HOME = "https://www.disneyplus.com"


def show(tag, r, body=600):
    print(f"\n### {tag}: {r.request.method} {r.url} → {r.status_code}")
    txt = r.text or ""
    print(txt[:body] + ("…" if len(txt) > body else ""))


async def public(client):
    # 1. the homepage: where the app's JS lives
    r = await client.get(HOME, headers={"user-agent": UA})
    show("home", r, 300)
    scripts = re.findall(r'src="([^"]+\.js)"', r.text or "")
    print("scripts:", len(scripts), scripts[:5])
    # 2. fish the public apikey out of the bundles (x-apikey rides every call)
    key = ""
    for s in scripts[:12]:
        url = s if s.startswith("http") else HOME + s
        try:
            j = await client.get(url, headers={"user-agent": UA})
        except Exception as e:  # noqa: BLE001
            print("  bundle fail:", url[:70], e)
            continue
        m = (re.search(r'x-apikey["\']?\s*[:=]\s*["\']([0-9a-f]{32})', j.text, re.I)
             or re.search(r'apiKey["\']?\s*[:=]\s*["\']([0-9a-f]{32})', j.text, re.I))
        if m:
            key = m.group(1)
            print("  apikey candidate:", key, "in", url[:80])
            break
    print("\nAPI_KEY =", key or "NOT FOUND — dig the bundles by hand")
    return key


async def main():
    async with httpx.AsyncClient(follow_redirects=True, timeout=25) as client:
        await public(client)
        if len(sys.argv) >= 3:
            print("\n(login part: filled in as the flow gets proven)")


if __name__ == "__main__":
    asyncio.run(main())

#!/usr/bin/env python3
"""Dig login.disney.com (and friends) for the app bundles and the apikey."""
import asyncio
import re

import httpx

UA = ("Mozilla/5.0 (X11; Linux x86_64; rv:132.0) Gecko/20100101 Firefox/132.0")


async def dig(c, url):
    try:
        r = await c.get(url, headers={"user-agent": UA})
    except Exception as e:  # noqa: BLE001
        print(url, "→ fail:", e)
        return []
    print(f"{url} → {r.status_code}, {len(r.text)} bytes")
    scripts = sorted(set(re.findall(r'src="([^"]+\.js)"', r.text or "")))
    for s in scripts:
        print("   js:", s[:110])
    return scripts, r


async def main():
    async with httpx.AsyncClient(follow_redirects=True, timeout=30) as c:
        for url in ("https://login.disney.com/",
                    "https://www.disneyplus.com/login",
                    "https://www.disneyplus.com/identity-landing"):
            out = await dig(c, url)
            if not out:
                continue
            scripts, r = out
            base = url.rstrip("/")
            for s in scripts:
                u = s if s.startswith("http") else base + s
                try:
                    j = (await c.get(u, headers={"user-agent": UA})).text
                except Exception:  # noqa: BLE001
                    continue
                for m in re.finditer(r'x-apikey', j, re.I):
                    i = m.start()
                    print("   !! x-apikey ctx:", j[max(0, i-80):i+120].replace("\n", " "))
                for m in re.finditer(r'([0-9a-f]{32})["\']?\s*[,;]?\s*(?:;|$)', j):
                    pass  # too noisy; the x-apikey context above is the tell
                for m in re.finditer(r'[a-z0-9.-]+\.(?:api\.)?(?:disney|bamgrid)[a-z.-]*\.(?:com|net)', j):
                    pass
                hosts = sorted(set(re.findall(r'https://[a-z0-9.-]+\.(?:disney|bamgrid)[a-z.-]*\.com', j)))
                if hosts:
                    print("   hosts in", u[:70], ":", hosts[:8])


asyncio.run(main())

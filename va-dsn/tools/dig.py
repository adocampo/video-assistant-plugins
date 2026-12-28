#!/usr/bin/env python3
"""Dig the Disney+ bundles for the public apikey and the service hosts."""
import asyncio
import re
import sys

import httpx

UA = ("Mozilla/5.0 (X11; Linux x86_64; rv:132.0) Gecko/20100101 Firefox/132.0")
HOME = "https://www.disneyplus.com"


async def main():
    async with httpx.AsyncClient(follow_redirects=True, timeout=30) as c:
        r = await c.get(HOME, headers={"user-agent": UA})
        scripts = sorted(set(re.findall(r'src="([^"]+\.js)"', r.text or "")))
        print("bundles:", len(scripts))
        hosts: set[str] = set()
        keys: set[str] = set()
        for s in scripts:
            url = s if s.startswith("http") else HOME + s
            try:
                j = (await c.get(url, headers={"user-agent": UA})).text
            except Exception as e:  # noqa: BLE001
                print("fail", url[:70], e)
                continue
            for m in re.finditer(r'[a-z0-9.-]+\.(?:api\.)?(?:disney|bamgrid|disneyplus)\.[a-z.]+', j):
                hosts.add(m.group(0))
            for m in re.finditer(r'x-apikey[^0-9a-f]{0,4}([0-9a-f]{32})', j, re.I):
                keys.add(m.group(1))
            for m in re.finditer(r'["\']x-apikey["\']', j, re.I):
                i = m.start()
                print("  x-apikey context:", j[max(0, i-60):i+80].replace("\n", " "))
        print("\nhosts:")
        for h in sorted(hosts):
            print(" ", h)
        print("\nkeys:", keys or "none")


asyncio.run(main())

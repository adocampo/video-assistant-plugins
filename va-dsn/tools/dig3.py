#!/usr/bin/env python3
"""Grep the login-page chunks for the apikey and the identification host."""
import asyncio
import re

import httpx

UA = ("Mozilla/5.0 (X11; Linux x86_64; rv:132.0) Gecko/20100101 Firefox/132.0")
BASE = "https://prod-static.disney-plus.net/eu-west-1/disneyPlus/commerce/_next/static/chunks"
CHUNKS = [
    "54616-64c125f72e9b6092.js", "68548-f1a4f7000fda6eea.js",
    "8856-0e432ffeab05dbbd.js", "main-0a60352e46ee0bcc.js",
]


async def main():
    async with httpx.AsyncClient(timeout=40) as c:
        # the _app and login page chunks, names from the page source
        page = (await c.get("https://www.disneyplus.com/login",
                            headers={"user-agent": UA})).text
        names = re.findall(r'(https://prod-static\.disney-plus\.net/[\w/.-]+\.js)', page)
        names = sorted(set(names))
        print("page len:", len(page)); print("chunks:", len(names))
        for url in names:
            n = url.rsplit("/", 1)[-1]
            try:
                j = (await c.get(url, headers={"user-agent": UA})).text
            except Exception as e:  # noqa: BLE001
                print("fail", n, e)
                continue
            pats = [r'x-apikey', r'identification', r'graphql', r'bamgrid\.com',
                    r'api\.disney\.com']
            for p in pats:
                for m in list(re.finditer(p, j, re.I))[:3]:
                    i = m.start()
                    print(f"\n[{n}] {p}: …{j[max(0,i-70):i+90]}…".replace("\n", " "))
            for m in list(re.finditer(r'["\']([0-9a-f]{32})["\']', j))[:6]:
                i = m.start()
                ctx = j[max(0, i-60):i+40].replace("\n", " ")
                if any(k in ctx.lower() for k in ("key", "api", "auth")):
                    print(f"\n[{n}] KEY ctx: …{ctx}…")


asyncio.run(main())

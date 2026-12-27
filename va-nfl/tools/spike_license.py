#!/usr/bin/env python3
"""spike_license.py — el test de verdad: ¿el CDM de este navegador saca
licencia de Netflix a través del relay del plugin?

Flujo exacto del SPA, sin SPA: PSSH del MPD → challenge del Widevine local
(Chrome de /opt/google) → POST al relay de licencia → licencia de vuelta.

    python tools/spike_license.py <mpd_url> <license_url>
"""
from __future__ import annotations

import base64
import re
import sys

import httpx
from playwright.sync_api import sync_playwright

mpd_url, lic_url = sys.argv[1], sys.argv[2]

xml = httpx.get(mpd_url, timeout=30).text
pssh_b64 = re.search(r"<cenc:pssh>([^<]+)</cenc:pssh>", xml).group(1)
print(f"PSSH: {len(pssh_b64)} b64 chars")

with sync_playwright() as pw:
    browser = pw.chromium.launch(executable_path="/opt/google/chrome/chrome",
                                 headless=True, args=["--no-sandbox"])
    page = browser.new_page()
    page.goto("http://localhost:8099/login")   # cualquier origen seguro
    challenge = page.evaluate("""async (psshB64) => {
        const cfg = [{
            keySystemNames: ['com.widevine.alpha'],
            initDataTypes: ['cenc'],
            audioCapabilities: [{contentType: 'audio/mp4;codecs="mp4a.40.2"'}],
            videoCapabilities: [{contentType: 'video/mp4;codecs="avc1.42c01e"'}],
        }]
        const access = await navigator.requestMediaKeySystemAccess(
            'com.widevine.alpha', cfg)
        const keys = await access.createMediaKeys()
        const session = keys.createSession()
        const raw = atob(psshB64)
        const buf = new Uint8Array(raw.length)
        for (let i = 0; i < raw.length; i++) buf[i] = raw.charCodeAt(i)
        await session.generateRequest('cenc', buf)
        const ch = await new Promise((res, rej) => {
            session.onmessage = (ev) => res(ev.message)
            session.onerror = (e) => rej(new Error('cdm error ' + e.code))
            setTimeout(() => rej(new Error('timeout: el CDM no respondió')), 15000)
        })
        let bin = ''
        const bytes = new Uint8Array(ch)
        for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i])
        return btoa(bin)
    }""", pssh_b64)
    browser.close()

raw = base64.standard_b64decode(challenge)
print(f"challenge: {len(raw)} bytes → POST {lic_url[:60]}…")
r = httpx.post(lic_url, content=raw, timeout=45)
print(f"licencia: {r.status_code}, {len(r.content)} bytes")
if r.status_code == 200 and len(r.content) > 100:
    print("✅ EL RELAY DE LICENCIA FUNCIONA — Netflix respondió al CDM del navegador")
else:
    print("❌ respuesta:", r.text[:300])

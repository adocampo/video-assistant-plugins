"""The browser door: Amazon's identity only opens for a real browser.

Live-proven (29-dic, RESEARCH-primevideo.md §3b): the anonymous home falls
to /offers/nonprimehomepage, and the real signin is the `CrossDomainSSOUrl`
the SPA itself publishes in its JSON (amazon.<region>, with the return_to
baked in — the params arrive escaped \\u0026 and the SPA unescapes them, so
we do exactly the same rather than invent openid params). The flow is the
classic #ap_email → #continue → #ap_password → #signInSubmit, and the
first time on a device Amazon answers with an SMS code: `otp_cb` is the
plugin's channel to ask the owner for it once, through its own page. No
bypass: the code is typed like any human would type it.

The login rides the real Chrome, headful under a private Xvfb — invisible
to the desktop, the signin invisible to the house (va-hbo's proven rails).
The loot is the whole cookie jar: at-main-av and friends, which every
catalogue call reads as plain httpx afterwards.
"""
from __future__ import annotations

import logging
import re
import subprocess
import time
from pathlib import Path

log = logging.getLogger("va-prm")

HOME = "https://www.primevideo.com/"

_CONSENT = ('input[name="accept-cookies"]', '#accept-cookies-checkbox',
            'button:has-text("Aceptar")', 'button:has-text("Accept")')


class LoginRefused(RuntimeError):
    """The page would not let us in — it says why, when it says anything."""


def _free_xvfb():
    """Start an Xvfb on a free display: (proc, display). The login must be
    headful (Amazon) but invisible (the house), so it gets its own screen
    even when the server already has a desktop."""
    for n in range(95, 110):
        if Path(f"/tmp/.X{n}-lock").exists():
            continue
        proc = subprocess.Popen(
            ["Xvfb", f":{n}", "-screen", "0", "1280x800x24", "-nolisten", "tcp"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1.0)
        if proc.poll() is None:
            return proc, f":{n}"
    raise LoginRefused("no hay display virtual libre para el login (Xvfb)")


def _sso_url(page) -> str:
    """The signin door the page itself publishes (with \\u0026 unescaped,
    like the SPA does when you click «Iniciar sesión»)."""
    m = re.search(r'CrossDomainSSOUrl"\s*:\s*"([^"]+)"', page.content())
    if not m:
        raise LoginRefused("la página de Prime Video no publicó su URL de signin")
    return m.group(1).encode().decode("unicode_escape")


def _refusal(page) -> str:
    """What Amazon says when it will not let you in, if it says anything."""
    try:
        if page.locator("#auth-error-message-box").count():
            text = (page.locator("#auth-error-message-box").inner_text() or "").strip()
            if text:
                return f"Amazon dice: {text[:160]}"
    except Exception:  # noqa: BLE001
        pass
    return ("Amazon dejó la pantalla de login abierta sin decir por qué "
            "— quizá pide una comprobación que solo un humano puede pasar")


def browser_login(email: str, password: str, region: str,
                  device_id: str, otp_cb) -> list[dict]:
    """One real-browser sign-in. `otp_cb` is called (from this thread) when
    Amazon asks for the SMS code and must return it. Returns the cookie
    jar: the list of dicts Playwright saw, ready for httpx and the vault."""
    import os

    from playwright.sync_api import sync_playwright

    xvfb = display = None
    try:
        xvfb, display = _free_xvfb()
        env = dict(os.environ, DISPLAY=display)
        with sync_playwright() as pw:
            try:
                browser = pw.chromium.launch(channel="chrome", headless=False,
                                             env=env)
            except Exception:  # noqa: BLE001 — no system Chrome: bundled one
                browser = pw.chromium.launch(headless=False, env=env)
            ctx = browser.new_context(locale=f"es-{region.upper()}",
                                      viewport={"width": 1280, "height": 800})
            page = ctx.new_page()
            try:
                page.goto(HOME, wait_until="domcontentloaded", timeout=60_000)
                page.wait_for_timeout(5000)
                for sel in _CONSENT:
                    try:
                        page.locator(sel).first.click(timeout=2500)
                        page.wait_for_timeout(1500)
                        break
                    except Exception:  # noqa: BLE001 — no banner, no problem
                        pass
                # already in? the anonymous home falls to the offers page;
                # anything else on primevideo.com is a live session
                if "nonprimehomepage" in page.url or "signin" in page.url:
                    page.goto(_sso_url(page), wait_until="domcontentloaded",
                              timeout=60_000)
                    page.wait_for_selector("#ap_email", timeout=20_000)
                    page.fill("#ap_email", email)
                    page.click("#continue", timeout=10_000)
                    page.wait_for_selector("#ap_password", timeout=20_000)
                    page.fill("#ap_password", password)
                    page.click("#signInSubmit", timeout=10_000)
                    page.wait_for_timeout(4000)
                    # an SMS challenge? ask the owner once, through the page
                    for _ in range(30):
                        if page.locator("#auth-mfa-otpcode").count():
                            break
                        if "ap/signin" not in page.url:
                            break
                        if page.locator("#auth-error-message-box").count():
                            raise LoginRefused(_refusal(page))
                        page.wait_for_timeout(1000)
                    if page.locator("#auth-mfa-otpcode").count():
                        code = otp_cb()
                        page.fill("#auth-mfa-otpcode", code)
                        for sel in ("#auth-signin-button", 'input[type="submit"]'):
                            try:
                                page.click(sel, timeout=5000)
                                break
                            except Exception:  # noqa: BLE001
                                pass
                        page.wait_for_timeout(5000)
                    for sel in ('input#auth-device-dont-track-me-button',
                                '#auth-signin-button', 'input[type="submit"]'):
                        try:
                            page.click(sel, timeout=2000)
                            page.wait_for_timeout(2000)
                        except Exception:  # noqa: BLE001
                            pass
                if "primevideo.com" not in page.url:
                    page.goto(HOME, wait_until="domcontentloaded", timeout=60_000)
                    page.wait_for_timeout(5000)
                jar = [c for c in ctx.cookies() if "primevideo" in c["domain"]]
                if not any(c["name"] == "at-main-av" for c in jar):
                    raise LoginRefused(_refusal(page))
                log.info("va-prm: browser login landed on %s", page.url[:60])
                return jar
            finally:
                browser.close()
    finally:
        if xvfb is not None:
            xvfb.terminate()
            try:
                xvfb.wait(timeout=5)
            except Exception:  # noqa: BLE001 — a stubborn Xvfb dies with the shell
                xvfb.kill()

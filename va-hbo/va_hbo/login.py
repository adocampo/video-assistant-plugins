"""The browser door: HBO Max's identity only opens for a real browser.

Live-proven (28-dic, RESEARCH-hbomax.md §3): Akamai answers 403 «Access
Denied» to headless chromium (even the system Chrome), and the password
POST itself is guarded by Arkose — httpx with a perfect pair gets
`arkose.required`. So the login rides the real Chrome, headful under a
private Xvfb: invisible to the desktop (the signin stays invisible to the
house, like va-nfl's CLCS and va-dsn's identity page), and Arkose solves
itself there without ever showing a captcha.

The loot is the `st` cookie on .api.hbomax.com — a JWT that lives ~10
years and rides every API as a plain Bearer. A refusal is reported with
whatever the page itself says: the plugin never guesses.
"""
from __future__ import annotations

import logging
import re
import subprocess
import time
from pathlib import Path

log = logging.getLogger("va-hbo")

LOGIN_URL = "https://www.hbomax.com/auth/login?flow=login"

_CONSENT = ('button:has-text("Aceptar todo")', 'button:has-text("Accept all")')


class LoginRefused(RuntimeError):
    """The page would not let us in — it says why, when it says anything."""


def _free_xvfb():
    """Start an Xvfb on a free display: (proc, display). The login must be
    headful (Akamai) but invisible (the house), so it gets its own screen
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


def browser_login(email: str, password: str, device_id: str) -> str:
    """One real-browser sign-in. Returns the `st` JWT."""
    import os

    from playwright.sync_api import sync_playwright

    xvfb = display = None
    try:
        xvfb, display = _free_xvfb()
        env = dict(os.environ, DISPLAY=display)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=False,
                                         env=env)
            ctx = browser.new_context(locale="es-ES",
                                      viewport={"width": 1280, "height": 800})
            page = ctx.new_page()
            try:
                page.goto(LOGIN_URL, wait_until="domcontentloaded",
                          timeout=60_000)
                page.wait_for_timeout(4000)
                for sel in _CONSENT:
                    try:
                        page.locator(sel).first.click(timeout=3000)
                        break
                    except Exception:  # noqa: BLE001 — no banner, no problem
                        pass
                page.fill("#sign-in-phoneEmail-input", email, timeout=15_000)
                page.fill("#sign-in-password-input", password, timeout=10_000)
                page.get_by_role("button", name=re.compile("Contin", re.I)) \
                    .first.click(timeout=10_000)
                for _ in range(45):            # up to ~90 s: Arkose, 2FA…
                    page.wait_for_timeout(1000)
                    if "profile-picker" in page.url or "/auth/" not in page.url:
                        break
                st = next((c["value"] for c in ctx.cookies()
                           if c["name"] == "st" and "hbomax" in c["domain"]), "")
                if not st:
                    raise LoginRefused(_refusal(page))
                log.info("va-hbo: browser login landed on %s", page.url[:60])
                return st
            finally:
                browser.close()
    finally:
        if xvfb is not None:
            xvfb.terminate()
            try:
                xvfb.wait(timeout=5)
            except Exception:  # noqa: BLE001 — a stubborn Xvfb dies with the shell
                xvfb.kill()


def _refusal(page) -> str:
    """What the page says when it will not let you in, if it says anything."""
    for sel in ('[role="alert"]', '[data-testid*="error"]', '.form-error',
                'input:invalid ~ *'):
        try:
            found = page.locator(sel)
            if found.count():
                text = (found.first.inner_text() or "").strip()
                if text:
                    return f"HBO Max dice: {text[:160]}"
        except Exception:  # noqa: BLE001
            continue
    return ("HBO Max dejó la pantalla de login abierta sin decir por qué "
            "— quizá pide un código o una comprobación que solo un humano "
            "puede pasar")

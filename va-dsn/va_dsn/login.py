"""The browser door: Disney+'s identity only opens for a real browser.

Live-proven (28-dic, RESEARCH-disneyplus.md §0 and §5): the identity moved
to login.disney.com (OAuth), and bamgrid's old `login` mutation refuses even
the right password without an identity session already open — so there is no
POST to ride. The plugin drives the real login page with Playwright chromium
headless (the same tool va-nfl uses for Netflix's CLCS): Akamai lets it
through, and the loot — the access/refresh pair — is read out of the page's
own localStorage when it lands on /profiles.

The flow (Spanish locale; the page answers in the visitor's language, so the
password door is matched in ES and EN): consent → email → the «Escribe la
contraseña» link → password → /profiles. A refusal is reported with whatever
the page itself says: the plugin never guesses.
"""
from __future__ import annotations

import json
import logging

log = logging.getLogger("va-dsn")

LOGIN_URL = "https://www.disneyplus.com/login"
TOKEN_KEY = "DTCI-DISNEYPLUS.WEB-PROD.token"

_CONSENT = ('#onetrust-accept-btn-handler',
            'button:has-text("Aceptar todo")',
            'button:has-text("Accept all")')
_PASSWORD_DOOR = ('text=Escribe la contraseña', 'text=Enter your password',
                  'a:has-text("contraseña")', 'button:has-text("contraseña")')


class LoginRefused(RuntimeError):
    """The page would not let us in — it says why, when it says anything."""


def browser_login(email: str, password: str) -> dict:
    """One real-browser sign-in. Returns {'access_token', 'refresh_token'}."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        ctx = browser.new_context(locale="es-ES",
                                  viewport={"width": 1280, "height": 900})
        page = ctx.new_page()
        try:
            page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60_000)
            page.wait_for_timeout(4000)
            log.info("va-dsn: login step 1 — landed on %s", page.url[:100])
            _click_first(page, _CONSENT)
            page.fill("input#email", email, timeout=15_000)
            page.click('button[type="submit"]')
            page.wait_for_timeout(5000)
            log.info("va-dsn: login step 2 — after email: %s", page.url[:100])
            _click_first(page, _PASSWORD_DOOR)
            page.wait_for_timeout(3000)
            if page.locator("input#password").count():
                page.fill("input#password", password)
                page.click('button[type="submit"]')
            else:
                log.info("va-dsn: login step 3 — no password field on %s",
                         page.url[:100])
            for _ in range(30):
                page.wait_for_timeout(1000)
                if "profiles" in page.url or "home" in page.url:
                    break
            raw = page.evaluate(f"localStorage.getItem({TOKEN_KEY!r})")
            if not raw:
                # the page kept its reasons to itself: leave evidence on disk
                # (url, and a screenshot the maintainer can actually look at)
                log.info("va-dsn: login stalled on %s", page.url[:100])
                try:
                    page.screenshot(path="/tmp/va-dsn-login.png")
                    log.info("va-dsn: refusal screenshot: /tmp/va-dsn-login.png")
                except Exception:  # noqa: BLE001 — evidence is a courtesy
                    pass
                raise LoginRefused(_refusal(page))
            log.info("va-dsn: browser login landed on %s", page.url[:60])
        finally:
            browser.close()
    d = json.loads(raw)
    if not (d.get("access_token") and d.get("refresh_token")):
        raise LoginRefused("the page handed back a token without a refresh "
                           "chain — it is not the loot we expect")
    return d


def _click_first(page, selectors) -> None:
    """Click the first selector that answers; silence is fine (no consent
    banner on a profile that already accepted, no password door on a page
    that went straight to it)."""
    for sel in selectors:
        try:
            loc = page.locator(sel)
            if loc.count():
                loc.first.click(timeout=4000)
                return
        except Exception:  # noqa: BLE001 — one more try at the next selector
            continue


def _refusal(page) -> str:
    """What the page says when it will not let you in, if it says anything."""
    for sel in ('[role="alert"]', '[data-testid*="error"]', '.form-error',
                'input:invalid ~ *'):
        try:
            found = page.locator(sel)
            if found.count():
                text = (found.first.inner_text() or "").strip()
                if text:
                    return f"disney+ says: {text[:160]}"
        except Exception:  # noqa: BLE001
            continue
    return ("disney+ kept the login page open without a reason it will show "
            "— it may want a code or a check only a human can pass")

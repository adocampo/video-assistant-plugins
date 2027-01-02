"""The browser door: Disney+'s identity only opens for a real browser.

The flow changed under our feet (owner, 2-ene, screenshot evidence): the
password door is gone. Disney+ now emails a 6-digit one-time code after the
email (`/identity/login/enter-passcode`) and there is no «use password
instead» anywhere — so a headless browser alone cannot get in: a human must
read the mail. The login is therefore two-beat:

* `start_flow(email)` drives the browser to the code page and waits there
  (a thread of its own: playwright's sync API lives and dies in one thread);
* `send_code(flow, code)` hands over what the human read from the mail, the
  browser types it, lands on /profiles, and the loot — the access/refresh
  pair in localStorage — comes out of the page.

The password path stays for the day the door returns (if a password field
appears where the code page used to be, it is used). A refusal is reported
with whatever the page itself says, plus a screenshot at /tmp/va-dsn-login.png
for the maintainer: the plugin never guesses.
"""
from __future__ import annotations

import json
import logging
import queue
import threading

log = logging.getLogger("va-dsn")

LOGIN_URL = "https://www.disneyplus.com/login"
TOKEN_KEY = "DTCI-DISNEYPLUS.WEB-PROD.token"
CODE_WAIT = 10 * 60.0        # Disney's own code dies at 15 min; we wait less
SCREENSHOT = "/tmp/va-dsn-login.png"

_CONSENT = ('#onetrust-accept-btn-handler',
            'button:has-text("Aceptar todo")',
            'button:has-text("Accept all")')
_PASSWORD_DOOR = ('text=Escribe la contraseña', 'text=Enter your password',
                  'a:has-text("contraseña")', 'button:has-text("contraseña")')


class LoginRefused(RuntimeError):
    """The page would not let us in — it says why, when it says anything."""


class LoginFlow:
    """One sign-in in flight. The browser thread fills `stage`, `tokens` and
    `error`; the web side only reads them and pushes the code in the queue."""

    def __init__(self, email: str, password: str = "") -> None:
        self.email = email
        self.password = password
        self.code_q: queue.Queue = queue.Queue()
        self.stage = "starting"        # starting | awaiting_code | done | failed
        self.tokens: dict | None = None
        self.error = ""

    @property
    def alive(self) -> bool:
        return self.stage in ("starting", "awaiting_code")


def start_flow(email: str, password: str = "") -> LoginFlow:
    flow = LoginFlow(email, password)
    threading.Thread(target=_drive, args=(flow,), daemon=True).start()
    return flow


def send_code(flow: LoginFlow, code: str) -> None:
    flow.code_q.put(code)


def _drive(f: LoginFlow) -> None:
    from playwright.sync_api import sync_playwright

    page = None
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                ctx = browser.new_context(locale="es-ES",
                                          viewport={"width": 1280, "height": 900})
                page = ctx.new_page()
                page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60_000)
                page.wait_for_timeout(4000)
                log.info("va-dsn: login step 1 — landed on %s", page.url[:100])
                _click_first(page, _CONSENT)
                page.fill("input#email", f.email, timeout=15_000)
                page.click('button[type="submit"]')
                page.wait_for_timeout(5000)
                log.info("va-dsn: login step 2 — after email: %s", page.url[:100])
                if "passcode" in page.url or _boxes(page).count() >= 6:
                    _passcode(page, f)
                else:
                    _password(page, f)
                if f.stage == "failed":
                    return
                raw = _wait_loot(page)
                if not raw:
                    _evidence(page)
                    f.error, f.stage = _refusal(page), "failed"
                    return
                d = json.loads(raw)
                if not (d.get("access_token") and d.get("refresh_token")):
                    f.error = ("the page handed back a token without a refresh "
                               "chain — it is not the loot we expect")
                    f.stage = "failed"
                    return
                f.tokens = d
                f.stage = "done"
                log.info("va-dsn: browser login landed on %s", page.url[:60])
            finally:
                browser.close()
    except Exception as e:  # noqa: BLE001 — the thread must die saying why
        log.warning("va-dsn: login flow crashed: %s", e)
        if page is not None:
            _evidence(page)
        f.error, f.stage = str(e)[:200], "failed"


def _boxes(page):
    """The six one-digit boxes of the passcode page (maxlength says one)."""
    return page.locator('input[maxlength="1"], input[inputmode="numeric"]')


def _passcode(page, f: LoginFlow) -> None:
    """The door that needs a human: wait for the code from the mail, type it
    into the six boxes, and let the page do the rest."""
    log.info("va-dsn: disney+ wants a one-time code — waiting for it")
    f.stage = "awaiting_code"
    try:
        code = f.code_q.get(timeout=CODE_WAIT)
    except queue.Empty:
        f.error = ("the code never arrived (10 minutes): start the sign-in "
                   "again when you have the mail in hand")
        f.stage = "failed"
        return
    digits = [c for c in str(code) if c.isdigit()][:6]
    boxes = _boxes(page)
    if boxes.count() >= len(digits) and digits:
        for i, d in enumerate(digits):
            boxes.nth(i).fill(d)
    else:
        page.fill("input", "".join(digits))
    page.click('button[type="submit"]')
    log.info("va-dsn: code typed (%d digits), page on %s",
             len(digits), page.url[:80])


def _password(page, f: LoginFlow) -> None:
    """The old door, kept for the day it returns: the «Escribe la contraseña»
    link and the password field."""
    if not page.locator("input#password").count():
        _click_first(page, _PASSWORD_DOOR)
        page.wait_for_timeout(3000)
    if page.locator("input#password").count() and f.password:
        page.fill("input#password", f.password)
        page.click('button[type="submit"]')
    else:
        log.info("va-dsn: no password door on %s", page.url[:100])


def _wait_loot(page) -> str:
    for _ in range(30):
        page.wait_for_timeout(1000)
        if "profiles" in page.url or "home" in page.url:
            break
    return page.evaluate(f"localStorage.getItem({TOKEN_KEY!r})") or ""


def _evidence(page) -> None:
    try:
        page.screenshot(path=SCREENSHOT)
        log.info("va-dsn: refusal screenshot: %s (url %s)", SCREENSHOT,
                 page.url[:100])
    except Exception:  # noqa: BLE001 — evidence is a courtesy
        pass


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

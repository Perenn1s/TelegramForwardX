"""Publish through X's visible website. No API calls, cookies exports or passwords."""

import asyncio
from contextlib import suppress
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
import time
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import async_playwright, Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError, expect
from manual_browser import (BACKGROUND_WINDOW, ZERO_CACHE_ARGS, port_in_use, profile_directory, prune_everything,
                            reclaim_profile_space, saved_endpoint, open_browser)
from local_storage import diagnostics_dir, migrate_legacy_storage, profile_in_use, prune_diagnostics

log = logging.getLogger(__name__)
# X serves two website clients. The older one marks its controls with
# data-testid. The one that replaced it for this account on 2026-12-30, between
# the login check and the composer, has almost none of those: its composer is a
# dialog with data-composer around a <textarea>. Every selector below names the
# older client's control first and the newer client's second.
PROFILE_LINK = ('[data-testid="AppTabBar_Profile_Link"], '
                'nav a[href^="/"]:not([href^="/i/"]):has([data-icon^="icon-person"])')
# Inside one composer. Playwright does not count that composer itself as an
# ancestor there, so the PAGE_ forms, which find every composer, are separate.
EDITOR = '[data-testid="tweetTextarea_0"][contenteditable="true"], textarea[aria-multiline="true"]'
PAGE_EDITORS = '[data-testid="tweetTextarea_0"][contenteditable="true"], [data-composer] textarea'
# A <textarea> keeps what was typed in its value; its innerText stays empty.
EDITOR_TEXT = 'e => e.value ?? e.innerText'
EDITOR_TEXTS = 'editors => editors.map(e => e.value ?? e.innerText)'
# The newer client's only footer button without an aria-label is Post/Reply.
POST_BUTTON = ('[data-testid="tweetButton"], [data-testid="tweetButtonInline"], '
               '[data-slot="xds-modal-footer"] button[data-slot="xds-button"]:not([aria-label])')
FILE_INPUT = 'input[type="file"][data-testid="fileInput"], [data-slot="xds-modal-footer"] input[type="file"]'
ATTACHMENTS = '[data-testid="attachments"], [data-media-tile]'
PAGE_ATTACHMENTS = '[data-testid="attachments"], [data-composer] [data-media-tile]'
ATTACHMENT_PREVIEW = '[data-testid="attachments"] [role="group"], [data-media-tile]'
REPLY_BUTTON = '[data-testid="reply"], [data-engagement-action="reply"] button'
# Scope to the visible dialog containing the editor. X can omit aria-modal
# during rendering; the home timeline's inline editor must never be selected.
COMPOSER = '[role="dialog"]:not([data-slot]):visible, [role="dialog"][data-composer]:visible'
SAVE_POST_DIALOG = ('[data-testid="confirmationSheetDialog"], '
                    '[role="dialog"][data-slot="xds-modal-surface"]:not([data-composer])')
SAVE_POST_TITLE = re.compile(r'Save (?:post|Tweet)\?|保存(?:帖子|推文)[？?]?', re.IGNORECASE)
# X retains both the character counter and a zero-width idle upload bar.
# Real/indeterminate progress remains blocking; Post must also be enabled.
# The newer client enables Post while files are still uploading, so there only
# the <progress> on each preview tells; its footer holds the character counter.
UPLOAD_PROGRESS = ('[role="progressbar"]:visible:not([data-testid="countdown-circle"] *)'
                   ':not([data-slot="xds-modal-footer"] *)'
                   ':not([aria-valuenow="0"]:has([data-testid="progressBar-bar"][style*="width: 0%"])), '
                   '[data-media-tile] progress')
# The newer client's "sent" and error messages. Its "View" is a button without
# a link, so the new post's address is known only once View has been followed.
TOAST = '[data-sonner-toast]:not([data-removed="true"])'
SENT_TEXT = re.compile(r"Your posts? (?:was|were) sent|(?:帖子|推文)已?(?:发送|發送|发布|發佈)", re.IGNORECASE)
VIEW_TEXT = re.compile(r"^\s*(?:View|查看|檢視)\s*$", re.IGNORECASE)
# The newer client draws the page 2-3 s before its scripts take over (measured);
# what is typed or clicked before that can be lost. React marks what it runs.
INTERACTIVE = """e => !e.closest('[data-composer], [data-engagement-action]')
  || Object.keys(e).some(key => key.startsWith('__react'))"""
INTERACTIVE_SECONDS = 15
# Where X sends a visitor who is not signed in, or who must pass a checkpoint.
SIGNED_OUT_PATH = re.compile(r"^/(?:$|login(?:/|$)|logout(?:/|$)|i/flow/|i/jf/onboarding|account/(?:access|login))")
SIGNED_OUT_LINK = ('[data-testid="loginButton"]:visible, a[href^="/login"]:visible, a[href*="/i/flow/login"]:visible, '
                   'a[href*="/i/jf/onboarding"]:visible')
LOGIN_EXPIRED = "X login expired or a checkpoint appeared. Run MemeBot.exe --login-x."
# Where "View" in the page's own "sent" message may lead if X omits the handle.
OWN_STATUS_PATH = re.compile(r"^/i/(?:web/)?status/(\d+)$")
STATUS_PATH = re.compile(r"^/([A-Za-z0-9_]{1,15})/status/(\d+)(?:/.*)?$")
# Post is re-checked in short slices, closing suggestions between them, so
# suggestions that reopen during an upload do not block one long check.
POST_CHECK_SLICE_MS = 2000
# X shows the "sent" toast while the composer it is closing can still hold
# the published text; the next post waits up to this long for it to clear.
POST_SETTLE_SECONDS = 5
# Lines of Playwright's call log that say what kept an element from being used.
BLOCKER = re.compile(r"intercepts pointer events|not visible|not enabled|not stable|outside of the viewport"
                     r"|detached|waiting for")
# The browser itself says X cannot be reached. Right after an outage Windows may
# still be switching between cable and Wi-Fi, just when the saved posts are due.
NETWORK_ERROR = re.compile(r"net::ERR_(?:INTERNET_DISCONNECTED|NETWORK_\w+|NAME_\w+|DNS_\w+|ADDRESS_UNREACHABLE"
                           r"|CONNECTION_\w+|TIMED_OUT|EMPTY_RESPONSE|PROXY_CONNECTION_FAILED"
                           r"|TUNNEL_CONNECTION_FAILED|SOCKS_CONNECTION_\w+)")
# A browser that has closed needs a moment to release its port and profile.
BROWSER_EXIT_SECONDS = 20
# X moves the profile link (our account check) into "More" in short or narrow
# windows, e.g. after a monitor sleeps and Windows shrinks the window. Managed
# mode already launches at this size.
DESKTOP_VIEWPORT = {"width": 1280, "height": 900}
MIN_LAYOUT = (1280, 800)
# X keeps the composer open with this banner (or toast) and publishes nothing.
POST_LIMIT = re.compile(r"over the daily limit for sending (?:posts|tweets)|hit the daily (?:post|tweet) limit|daily (?:post|tweet) limit|每日(?:发帖|推文)(?:数量)?上限|发帖(?:数量)?已达.{0,6}上限",
                        re.IGNORECASE)
# Text over X's limit leaves Post disabled and shows how far over it is as a
# negative count beside Post, e.g. "-1,009". Returns that count, or null.
OVER_LIMIT_COUNT = r"""root => {
  // The newer client repeats the typed text and the parent post outside its footer.
  const scope = root.querySelector('[data-slot="xds-modal-footer"]') || root;
  for (const element of scope.querySelectorAll('*')) {
    // Not the text being typed, nor the post being replied to.
    if (element.children.length || element.closest('[contenteditable="true"], [data-testid="tweetText"]')) continue;
    const text = element.textContent.trim();
    if (/^[-\u2212]\d[\d,.\s]*$/.test(text)) return text;
  }
  return null;
}"""


class BrowserAttention(RuntimeError):
    """Login, account selection, or website UI needs a human before posting."""


class PostLimitReached(BrowserAttention):
    """X refused the post at its daily limit; nothing was published."""


class PostTooLong(BrowserAttention):
    """X says the text is over its length limit; nothing was published."""


class ComposerNotReady(BrowserAttention):
    """X was not ready in time before any publish click; nothing was posted.

    Any text or media typed so far was discarded with its tab, so the
    delivery can safely be composed again later.
    """

    def __init__(self, message, *, stage=""):
        super().__init__(message)
        self.stage = stage


class BrowserUnavailable(BrowserAttention):
    """Browser/tab or X unreachable before any publish click; safe to retry."""


@dataclass(frozen=True)
class BrowserSettings:
    channel: str = "msedge"
    expected_username: str = ""
    timeout_seconds: int = 45
    upload_timeout_seconds: int = 180
    login_timeout_seconds: int = 600
    headless: bool = False
    mode: str = "manual"
    debug_port: int = 9223
    # Manual mode: "background" keeps the window off screen and inactive
    # except when a person must sign in; "normal" always shows it.
    window: str = "background"

    @classmethod
    def from_config(cls, config):
        section = config["Browser"] if config.has_section("Browser") else {}
        channel = section.get("channel", "msedge" if os.name == "nt" else "chromium").strip()
        username = section.get("expected_username", "").strip().lstrip("@")
        if channel not in ("msedge", "chrome", "chromium"):
            raise ValueError("Browser.channel must be msedge, chrome or chromium")
        if username and not re.fullmatch(r"[A-Za-z0-9_]{1,15}", username):
            raise ValueError("Browser.expected_username must be an X handle")
        times = {key: int(section.get(key, default)) for key, default in (
            ("timeout_seconds", 45), ("upload_timeout_seconds", 180), ("login_timeout_seconds", 600))}
        if any(value < 1 or value > 3600 for value in times.values()):
            raise ValueError("Browser timeouts must be between 1 and 3600 seconds")
        headless = str(section.get("headless", "false")).lower()
        if headless not in ("true", "false"):
            raise ValueError("Browser.headless must be true or false")
        mode = section.get("mode", "manual" if channel in ("msedge", "chrome") else "managed").strip().lower()
        port = int(section.get("debug_port", "9223"))
        # max_profile_mb from older configs is ignored: caches are always cleared.
        if mode not in ("manual", "managed"):
            raise ValueError("Browser.mode must be manual or managed")
        if mode == "manual" and channel not in ("msedge", "chrome"):
            raise ValueError("Manual browser mode supports Edge or Chrome")
        if not 1024 <= port <= 65535:
            raise ValueError("Browser.debug_port must be between 1024 and 65535")
        if mode == "manual" and headless == "true":
            raise ValueError("Manual browser mode requires headless=false")
        window = section.get("window", "background").strip().lower()
        if window not in ("background", "normal"):
            raise ValueError("Browser.window must be background or normal")
        return cls(channel, username, **times, headless=headless == "true", mode=mode,
                   debug_port=port, window=window)


def status_id(href, username):
    """Only accept a permalink belonging to the pinned publishing account."""
    parsed = urlsplit(href or "")
    if parsed.netloc and parsed.netloc.lower() not in ("x.com", "www.x.com", "twitter.com", "www.twitter.com"):
        return None
    match = STATUS_PATH.fullmatch(parsed.path)
    return match[2] if match and match[1].lower() == username.lower() else None


def timeout_reason(error):
    """Playwright's last word on why it waited, e.g. which element covers Post."""
    lines = [line.strip(" -\t") for line in str(error).splitlines()]
    for line in reversed(lines):
        if BLOCKER.search(line):
            return line[:240]
    return ""


def network_error(error):
    """The browser's own code for not reaching X, e.g. net::ERR_NETWORK_CHANGED."""
    found = NETWORK_ERROR.search(str(error))
    return found[0] if found else ""


def reply_target(url):
    """The post the newer client's composer replies to, from its address."""
    return parse_qs(urlsplit(url).query).get("in_reply_to", [""])[0]


def composer_text_matches(actual, expected):
    """An empty contenteditable's placeholder <br> renders as one newline."""
    actual = actual.replace("\r\n", "\n")
    expected = expected.replace("\r\n", "\n")
    if not expected:
        return actual in ("", "\n")
    # Preserve every character for captions, including intentional whitespace.
    return actual == expected


class BrowserPublisher:
    def __init__(self, base_dir, settings, proxy=None):
        self.settings, self.proxy = settings, proxy
        self.state_dir = Path(base_dir) / "state"
        self.profile_dir = profile_directory(settings)
        self.account_file = self.state_dir / "x-browser-account.json"
        self.playwright = self.context = self.page = None
        self.username = ""
        self.prepared = False
        self.seen_statuses = set()
        self.prepared_text = ""
        # (tab, text) of the post last confirmed, until the next prepare.
        self.just_posted = None
        # Posts confirmed since the program started; none can confirm another.
        self.posted_ids = set()
        self.attached_browser = None
        self.keep_page = False
        self.restart_requested = False
        self.focus_session = None
        # This connection's window was created off screen by new_background_page.
        self.background_window = False
        # A person is expected to sign in in this window; never close it on them.
        self.awaiting_login = False
        # X was repeatedly not ready in a background window: show the next ones.
        self.show_window = False

    async def start(self, *, allow_login=False):
        self.state_dir.mkdir(exist_ok=True)
        self.awaiting_login = allow_login
        if self.settings.mode == "manual":
            return await self.start_manual(allow_login=allow_login)
        # The managed profile is launched below, so it is closed right now;
        # pruning still refuses it if another browser holds it.
        try:
            await asyncio.to_thread(migrate_legacy_storage, self.state_dir.parent, prune_everything)
            await asyncio.to_thread(reclaim_profile_space, self.profile_dir)
        except ValueError as error:
            raise BrowserAttention(str(error)) from error
        self.playwright = await async_playwright().start()
        options = dict(channel=self.settings.channel,
                       headless=False if allow_login else self.settings.headless,
                       viewport={"width": 1280, "height": 900}, locale="en-US",
                       accept_downloads=False, chromium_sandbox=True, args=list(ZERO_CACHE_ARGS))
        if self.proxy:
            if self.proxy.scheme == "socks5" and self.proxy.username:
                raise BrowserAttention("Browser SOCKS5 authentication is unsupported; use HTTP proxy or system TUN.")
            options["proxy"] = {"server": self.proxy.label}
            if self.proxy.username:
                options["proxy"].update(username=self.proxy.username, password=self.proxy.password)
        else:
            options["args"].append("--no-proxy-server")
        try:
            self.context = await self.playwright.chromium.launch_persistent_context(
                str(self.profile_dir), **options)
            self.page = await self.select_page()
            self.keep_page = True
            self.page.set_default_timeout(self.settings.timeout_seconds * 1000)
            if not self.is_x_page(self.page):
                await self.page.goto("https://x.com/home", wait_until="domcontentloaded")
            await self.verify_login(allow_login=allow_login)
            log.info("X browser ready: @%s (%s). Publishing uses the website, not the developer API.",
                     self.username, self.settings.channel)
        except PlaywrightError as error:
            if self.page is not None and self.is_disconnected():
                raise BrowserUnavailable('Browser closed during startup; no publish click was made.') from error
            if code := network_error(error):
                self.keep_page = False
                await self.close()
                raise BrowserUnavailable(f'X could not be reached ({code}); no publish click was made.') from error
            if isinstance(error, PlaywrightTimeoutError) and not allow_login:
                raise await self.account_not_shown() from error
            raise BrowserAttention("Cannot open X or verify login. Install Edge/Chrome, close any other MemeBot browser, "
                                   "then run MemeBot.exe --login-x. Complete login/checkpoints in that window.") from error

    async def start_manual(self, *, allow_login=False):
        # The window stays out of sight unless a person has to sign in: on a
        # computer with no pinned account yet, or when the saved login fails.
        pinned = bool(self.settings.expected_username) or self.account_file.exists()
        background = (self.settings.window == "background" and not self.show_window
                      and (pinned or not allow_login))
        self.awaiting_login = allow_login and not background
        try:
            await self.attach_manual(background)
            if background and allow_login:
                try:
                    await self.verify_login()
                except (BrowserAttention, PlaywrightError):
                    if self.is_disconnected():
                        raise
                    log.info("The saved X login could not be verified in the background; "
                             "opening a visible window to sign in.")
                    if not await self.close_browser(wait_for_exit=True):
                        raise
                    self.awaiting_login = True
                    await self.attach_manual(False)
                    await self.verify_login(allow_login=True)
            else:
                await self.verify_login(allow_login=allow_login)
            log.info("X browser ready: @%s (attached %s). Browser uses its existing network settings.",
                     self.username, self.settings.channel)
            log.info("The dedicated browser is open only to verify the login and while sending. "
                     "It closes when idle and reopens for the next delivery.")
        except (ValueError, KeyError) as error:
            raise BrowserAttention(f"{error} Open the dedicated browser using MemeBot.exe --open-browser, "
                                   "log in manually, then run --login-x.") from error
        except PlaywrightError as error:
            if self.is_disconnected():
                raise BrowserUnavailable('Browser disconnected while connecting; the saved task can be retried.') from error
            if code := network_error(error):
                # X never opened, so there is no login or draft in this window.
                self.keep_page = False
                await self.close_browser(wait_for_exit=True)
                raise BrowserUnavailable(f'X could not be reached ({code}); the saved task can be retried.') from error
            if isinstance(error, PlaywrightTimeoutError) and not allow_login:
                raise await self.account_not_shown() from error
            raise BrowserAttention("Cannot connect to the dedicated browser or verify X login. " + (
                "Complete login in that window, then restart MemeBot or run --login-x." if self.awaiting_login
                else "Run MemeBot.exe --login-x and complete login in the window it opens.")) from error

    async def account_not_shown(self):
        """An unattended start found neither the account nor a sign-in page.

        X was slow or changed its layout; signing in again would not help.
        Nothing is open to lose, so close the browser and let the queue retry.
        """
        screenshot = await self.save_diagnostics("account not shown")
        self.keep_page = False
        if not await self.close_browser(wait_for_exit=True):
            await self.close()
        return BrowserUnavailable("X did not show the signed-in account in time; no publish click was made. If this "
                                  f"repeats, X may have changed its website or need a login (--login-x).{screenshot}")

    async def attach_manual(self, background):
        await asyncio.to_thread(open_browser, self.state_dir.parent, self.settings, background=background)
        endpoint = saved_endpoint(self.settings)
        self.playwright = await async_playwright().start()
        self.attached_browser = await self.playwright.chromium.connect_over_cdp(
            endpoint, timeout=self.settings.timeout_seconds * 1000, no_defaults=True)
        self.context = self.attached_browser.contexts[0]
        # A browser started in the background has no window yet. One that was
        # already open (e.g. --open-browser) keeps the window it has.
        self.background_window = background and not self.context.pages
        # The endpoint belongs to our dedicated profile. Reuse its startup
        # X/login tab instead of opening a second tab on every connection.
        self.page = await (self.new_background_page() if self.background_window else self.select_page())
        await self.keep_rendering()
        await self.ensure_desktop_layout()
        self.keep_page = True
        self.page.set_default_timeout(self.settings.timeout_seconds * 1000)
        if not self.is_x_page(self.page):
            await self.page.goto("https://x.com/home", wait_until="domcontentloaded")

    async def new_background_page(self):
        """A tab in a new window that is off screen and never activated.

        The browser creates the window inactive itself, so the window the
        user is typing in keeps the keyboard (0 of 5 measured launches took
        the foreground). Falls back to an ordinary visible tab.
        """
        session = None
        try:
            session = await self.attached_browser.new_browser_cdp_session()
            async with self.context.expect_page(timeout=self.settings.timeout_seconds * 1000) as opened:
                await session.send("Target.createTarget", {
                    "url": "about:blank", "newWindow": True, "background": True, **BACKGROUND_WINDOW})
            return await opened.value
        except PlaywrightError as error:
            if not self.attached_browser.is_connected():
                raise
            log.warning("Could not open the browser window in the background (%s); using a visible window.",
                        type(error).__name__)
            self.background_window = False
            return await self.context.new_page()
        finally:
            if session is not None:
                with suppress(Exception):
                    await session.detach()

    async def keep_rendering(self):
        """Have X draw and take input wherever its window is.

        A window that is covered by other windows, minimised or off screen
        stops drawing frames. Playwright then never sees Post as "stable"
        and every click times out (reproduced with a covered Edge window);
        a restarted browser probably only helped because its new window
        came to the front. Focus emulation keeps the page drawn and focused, so
        it also never asks Windows to bring its window forward. Managed
        mode gets this from Playwright's defaults, which manual mode skips.
        """
        if self.settings.mode != "manual" or self.page is None:
            return
        try:
            # The emulation lasts as long as this session stays attached.
            self.focus_session = await self.page.context.new_cdp_session(self.page)
            await self.focus_session.send("Emulation.setFocusEmulationEnabled", {"enabled": True})
        except PlaywrightError as error:
            log.warning("Could not keep X rendering while its window is hidden (%s); "
                        "posting may wait until the window is visible.", type(error).__name__)

    @staticmethod
    def is_x_page(page):
        return urlsplit(page.url).hostname in ("x.com", "www.x.com", "twitter.com", "www.twitter.com")

    async def select_page(self):
        pages = [page for page in self.context.pages if not page.is_closed()]
        if not pages:
            # CDP can become ready just before the launcher's first tab appears.
            try:
                pages = [await self.context.wait_for_event("page", timeout=1000)]
            except PlaywrightTimeoutError:
                pass
        for page in pages:
            if self.is_x_page(page):
                return page
        for page in pages:
            if page.url in ("about:blank", "edge://newtab/", "chrome://newtab/"):
                return page
        return await self.context.new_page()

    async def verify_login(self, *, allow_login=False):
        if allow_login:
            log.info("If X asks you to sign in, complete login/checkpoints in the MemeBot browser. "
                     "Waiting up to %ss. No posts are sent during this check; the selected command continues after verification.",
                     self.settings.login_timeout_seconds)
        try:
            await self.page.locator(PROFILE_LINK).wait_for(
                state="visible", timeout=(self.settings.login_timeout_seconds if allow_login
                                           else self.settings.timeout_seconds) * 1000)
        except PlaywrightTimeoutError as error:
            if not allow_login and await self.signed_out():
                raise BrowserAttention(LOGIN_EXPIRED) from error
            raise
        await self.check_account(bind=allow_login)
        self.keep_page = False
        self.awaiting_login = False

    async def ensure_desktop_layout(self):
        """Keep X's full desktop layout even if the dedicated window shrinks.

        Only the page's rendering size is emulated; the window and the
        user's own browser are untouched. Large windows are left as they are.
        """
        if self.settings.mode != "manual" or self.page is None:
            return
        try:
            width, height = await self.page.evaluate("[innerWidth, innerHeight]")
            if width < MIN_LAYOUT[0] or height < MIN_LAYOUT[1]:
                await self.page.set_viewport_size(DESKTOP_VIEWPORT)
                log.info("Browser window is small (%sx%s); X is laid out at %sx%s so the account stays visible.",
                         width, height, DESKTOP_VIEWPORT["width"], DESKTOP_VIEWPORT["height"])
        except PlaywrightError:
            pass  # A closed page is handled by the caller's own checks.

    def is_disconnected(self):
        return (self.page is None or self.page.is_closed() or
                (self.attached_browser is not None and not self.attached_browser.is_connected()))

    def request_restart(self):
        """Start the next delivery in a freshly launched browser.

        Live, X once stayed unready in one window for hours and posted within
        seconds after that window was reopened. Nothing typed is kept by then.
        A background window is also replaced by a visible one until a post
        succeeds, which is how every window was opened before.
        """
        self.restart_requested = True
        if self.settings.mode == "manual" and self.settings.window == "background" and not self.show_window:
            self.show_window = True
            log.info("X was not ready several times in a row; the browser window is shown until a post succeeds.")

    async def ensure_ready(self):
        if self.restart_requested and not self.is_disconnected() and not (self.keep_page or self.prepared):
            self.restart_requested = False
            log.info('Restarting the dedicated browser: X was not ready in it several times in a row.')
            await self.close_browser(wait_for_exit=True)
        if not self.is_disconnected():
            return
        self.restart_requested = False
        log.info('Opening the dedicated browser for the next delivery.')
        await self.close()
        await self.start()

    async def signed_out(self):
        """True only if X itself shows a sign-in page or link.

        A missing account link alone proves nothing: on 2026-12-30 X renamed
        it, and a signed-in account was reported as an expired login.
        """
        try:
            return (self.is_x_page(self.page) and bool(SIGNED_OUT_PATH.match(urlsplit(self.page.url).path))
                    or await self.page.locator(SIGNED_OUT_LINK).count() > 0)
        except PlaywrightError:
            return False

    async def check_account(self, *, bind=False):
        """Raises Playwright's own timeout if X shows neither account nor sign-in."""
        link = self.page.locator(PROFILE_LINK)
        try:
            await link.wait_for(state="visible")
            path = urlsplit(await link.get_attribute("href") or "").path.strip("/")
        except PlaywrightError as error:
            if self.is_disconnected():
                raise BrowserUnavailable('Browser/tab closed before publishing; delivery remains saved.') from error
            if await self.signed_out():
                raise BrowserAttention(LOGIN_EXPIRED) from error
            raise
        if not re.fullmatch(r"[A-Za-z0-9_]{1,15}", path):
            raise BrowserAttention("Cannot identify the active X account; website layout may have changed.")
        stored = (json.loads(self.account_file.read_text(encoding="utf-8"))["username"]
                  if self.account_file.exists() else "")
        pinned = self.settings.expected_username or stored
        if pinned and path.lower() != pinned.lower():
            raise BrowserAttention(f"Wrong X account: @{path}; expected @{pinned}. Switch accounts in --login-x.")
        if not pinned and not bind:
            raise BrowserAttention("No publishing account pinned. Run MemeBot.exe --login-x first.")
        self.username = path
        if bind and stored != path:
            # Rewritten only on change: the program folder may be cloud-synced.
            temporary = self.account_file.with_suffix(".tmp")
            temporary.write_text(json.dumps({"username": path}), encoding="utf-8")
            temporary.replace(self.account_file)

    async def prepare(self, text, media_path=None, *, reply_to=None):
        """All failures here precede the publish click and cannot create a post."""
        self.prepared = False
        media_paths = list(media_path) if isinstance(media_path, (list, tuple)) else [media_path] if media_path else []
        if len(media_paths) > 4:
            raise BrowserAttention('One X post supports at most 4 media items; the album needs manual review')
        await self.ensure_ready()
        await self.ensure_desktop_layout()
        await self.settle_after_post()
        self.keep_page = True
        stage = 'opening composer'
        composer = None
        save_dialog = self.page.locator(SAVE_POST_DIALOG).filter(has_text=SAVE_POST_TITLE)

        async def keep_current_post(dialog):
            # Dismiss the topmost save sheet back to editing. Its buttons are
            # Save/Discard: an internal "Cancel" test ID can mean Discard.
            # Never select either of those destructive navigation actions.
            await dialog.get_by_role('button').first.press('Escape')

        try:
            await self.page.add_locator_handler(save_dialog, keep_current_post)
            composer = await self.open_composer(reply_to=reply_to) if reply_to else await self.open_composer()
            editor = composer.locator(EDITOR)
            if await self.post_limit_shown(composer):
                raise PostLimitReached('X daily post limit reached; nothing was entered or published.')
            if text:
                stage = 'entering text'
                await editor.fill(text)
                await self.verify_composer_text(editor, text, stage)
                await self.dismiss_typeahead(editor)
                await self.check_length(composer, stage)
            if media_paths:
                stage = 'uploading media'
                await composer.locator(FILE_INPUT).set_input_files([str(path) for path in media_paths])
                await composer.locator(ATTACHMENTS).first.wait_for(
                    state="visible", timeout=self.settings.upload_timeout_seconds * 1000)
                # Wait for upload completion even if X enables Post prematurely.
                await expect(composer.locator(UPLOAD_PROGRESS)).to_have_count(
                    0, timeout=self.settings.upload_timeout_seconds * 1000)
                stage = 'checking media previews'
                await expect(composer.locator(ATTACHMENT_PREVIEW)).to_have_count(
                    len(media_paths), timeout=self.settings.upload_timeout_seconds * 1000)
                # Again, now that every preview (and so every upload) exists.
                await expect(composer.locator(UPLOAD_PROGRESS)).to_have_count(
                    0, timeout=self.settings.upload_timeout_seconds * 1000)
            stage = 'waiting for Post button'
            button = composer.locator(POST_BUTTON)
            await expect(button).to_be_enabled(timeout=self.settings.upload_timeout_seconds * 1000)
            stage = 'checking Post button is unobstructed'
            await self.wait_post_unobstructed(editor, button)
            stage = 'verifying final post content'
            await self.verify_composer_text(editor, text, stage)
            if media_paths:
                await expect(composer.locator(ATTACHMENT_PREVIEW)).to_have_count(
                    len(media_paths), timeout=self.settings.upload_timeout_seconds * 1000)
            stage = 'verifying account before posting'
            await self.check_account()
            self.seen_statuses = await self.visible_statuses()
            self.prepared_text = text
            self.prepared = True
        except ComposerNotReady as error:
            # From open_composer: nothing was typed, so the tab need not be kept
            # for review (and a browser restart may replace it). Keep a picture.
            error.args = (error.args[0] + await self.save_diagnostics(error.stage),)
            self.keep_page = False
            raise
        except (PlaywrightError, AssertionError) as error:
            if self.is_disconnected():
                raise BrowserUnavailable(f'Browser/tab closed during {stage}; no publish click was made.') from error
            if code := network_error(error):
                await self.drop_unsent_page()
                raise BrowserUnavailable(f'X could not be reached during {stage} ({code}); '
                                         'no publish click was made.') from error
            if isinstance(error, (PlaywrightTimeoutError, AssertionError)):
                # Slow loading/upload or a passing overlay, before any click:
                # discard our own unsent draft and let the queue retry later.
                with suppress(PlaywrightError):
                    await self.page.remove_locator_handler(save_dialog)
                if composer is not None and text:
                    # Post stays disabled for over-long text: no retry helps.
                    await self.check_length(composer, stage)
                reason = timeout_reason(error)
                screenshot = await self.save_diagnostics(stage)
                await self.drop_unsent_page()
                raise ComposerNotReady(f"X composer/upload did not become ready ({stage}; {type(error).__name__}"
                                       f"{': ' + reason if reason else ''}). "
                                       "The unsent draft was discarded; no publish click was made." + screenshot,
                                       stage=stage) from error
            raise BrowserAttention(f"X composer/upload did not become ready ({stage}; {type(error).__name__}). Check the browser for login, "
                                   "media errors or a changed layout; no publish click was made.") from error
        finally:
            with suppress(PlaywrightError):
                await self.page.remove_locator_handler(save_dialog)

    async def check_length(self, composer, stage):
        """Stop at once if X counts the typed text as too long.

        The forwarder splits text to fit first, so this is a safety net:
        waiting for Post would only time out and retry forever.
        """
        try:
            over = await composer.first.evaluate(OVER_LIMIT_COUNT)
        except PlaywrightError:
            return
        if over:
            screenshot = await self.save_diagnostics("text too long")
            await self.drop_unsent_page()
            raise PostTooLong(f"X counts the text as too long ({over.replace(chr(0x2212), '-')} characters left; "
                              f"{stage}). The unsent draft was discarded; no publish click was made.{screenshot}")

    async def wait_post_unobstructed(self, editor, button):
        """Trial-click Post in short slices, closing suggestions between them.

        Suggestions can reopen after the typing check, e.g. if X puts the
        caret back at the end of the text during an upload. Anything else
        covering Post still times out here and is reported; nothing is
        ever clicked for real.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.settings.timeout_seconds
        while True:
            await self.dismiss_typeahead(editor)
            remaining_ms = (deadline - loop.time()) * 1000
            try:
                await button.click(trial=True, timeout=max(100, min(POST_CHECK_SLICE_MS, remaining_ms)))
                return
            except PlaywrightTimeoutError:
                if loop.time() >= deadline:
                    raise

    async def save_diagnostics(self, stage):
        """Keep a screenshot of what X showed when it was not ready.

        It stays on this computer (never the program folder); only the newest
        few are kept. Returns text to append to the error, or "".
        """
        if self.page is None or self.page.is_closed():
            return ""
        slug = re.sub(r"[^a-z]+", "-", (stage or "not-ready").lower()).strip("-")[:60]
        path = diagnostics_dir() / f"{time.strftime('%Y%m%d-%H%M%S')}-{slug}.png"
        try:
            await self.page.screenshot(path=str(path), timeout=5000)
        except PlaywrightError:
            return ""
        with suppress(OSError):
            await asyncio.to_thread(prune_diagnostics)
        return f" Screenshot: {path}"

    async def dismiss_typeahead(self, editor):
        """Close hashtag/mention suggestions by moving the caret to the start.

        X suggests for the tag just before the caret, behind a transparent
        full-page backdrop that covers Post. The backdrop opens on typing
        and stays even when there is nothing to suggest. Live, "#传菜" left
        only the backdrop, with no list, and Post stayed covered on every
        retry. With the caret at the start of the text no tag precedes it,
        so X closes the suggestions and does not reopen them when a slow
        search answers; the text is unchanged.

        Not Tab: live, it accepted the highlighted suggestion ("#meme"
        became "#meme "), and with no list it only moved focus away. Not
        Escape: it can bubble up and open X's "Save post?" sheet.
        """
        await editor.press('Control+Home')

    async def settle_after_post(self):
        """Let the composer of the post just confirmed close before the next.

        X shows the "sent" toast while that composer can still hold the
        published text. Live, part 3 of a thread started 0.2 s after part 2
        was confirmed, and the draft check took part 2's text for an unsent
        draft. Wait for it to clear. If only our published text stays, the
        tab is replaced: what it holds is a copy of a post already on X.
        Anything else is left for the draft check to report.
        """
        posted, self.just_posted = self.just_posted, None
        if posted is None or self.page is None or posted[0] is not self.page or self.page.is_closed():
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + min(POST_SETTLE_SECONDS, self.settings.timeout_seconds)
        try:
            while True:
                left = [value for value in await self.page.locator(PAGE_EDITORS).evaluate_all(EDITOR_TEXTS)
                        if value.strip()]
                if not left and not await self.page.locator(PAGE_ATTACHMENTS).count():
                    return
                if loop.time() >= deadline:
                    break
                await asyncio.sleep(0.2)
        except PlaywrightError:
            return
        if all(composer_text_matches(value, posted[1]) for value in left):
            log.info('X still shows the composer of the post just sent; replacing the tab before the next post. '
                     'It held only that published post.')
            await self.drop_unsent_page()

    async def assert_no_draft(self, root):
        # Read a single DOM snapshot, rather than retaining positional locators
        # for editors that X may remove while hydrating the restored home tab.
        editors, attachments = ((PAGE_EDITORS, PAGE_ATTACHMENTS) if root is self.page else (EDITOR, ATTACHMENTS))
        texts = await root.locator(editors).evaluate_all(EDITOR_TEXTS)
        if any(text.strip() for text in texts) or await root.locator(attachments).count():
            raise BrowserAttention("X composer contains an existing draft. Clear it manually before retrying.")

    async def open_composer(self, *, reply_to=None):
        """Retry only empty-page startup, before typing or attaching any files."""
        if reply_to is not None and (not isinstance(reply_to, str) or not reply_to.isdigit()):
            raise BrowserAttention('Invalid reply target')
        for attempt in range(2):
            stage = 'checking existing drafts before navigation'
            try:
                # Also check before a retry: the user may have started a draft
                # while we were waiting. Never reload their content away.
                await self.assert_no_draft(self.page)
                stage = 'navigating to composer'
                # The actual account/editor below are the readiness checks.
                # Waiting for DOMContentLoaded can time out on unrelated scripts
                # even when the composer has already rendered and is usable.
                target = (f'https://x.com/{self.username}/status/{reply_to}'
                          if reply_to else 'https://x.com/compose/post')
                await self.page.goto(target, wait_until='commit')
                stage = 'verifying account in composer'
                await self.check_account()
                if reply_to:
                    stage = 'opening reply to the saved main post'
                    # Use the timestamp permalink, not a quoted post or a reply
                    # elsewhere in the conversation. Ambiguity fails closed.
                    permalink = f'a[href="/{self.username}/status/{reply_to}"]'
                    parent = self.page.locator('article[data-testid="tweet"]').filter(
                        has=self.page.locator(f'{permalink}:has(time)')).or_(
                        self.page.locator('article:not([data-testid])').filter(has=self.page.locator(permalink)))
                    await expect(parent).to_have_count(1)
                    reply = parent.locator(REPLY_BUTTON)
                    await self.wait_interactive(reply)
                    await reply.click()
                stage = 'waiting for visible composer editor'
                composer = self.page.locator(COMPOSER).filter(has=self.page.locator(EDITOR))
                await composer.locator(EDITOR).wait_for(state='visible')
                await self.wait_interactive(composer.locator(EDITOR))
                if (reply_to and await composer.and_(self.page.locator('[data-composer]')).count()
                        and reply_target(self.page.url) != reply_to):
                    raise BrowserAttention('X opened a reply to a different post; nothing was entered or published.')
                stage = 'checking composer for a restored draft'
                await self.assert_no_draft(composer)
                return composer
            except PlaywrightTimeoutError as error:
                if self.is_disconnected():
                    raise BrowserUnavailable(f'Browser/tab closed during {stage}; no publish click was made.') from error
                if attempt == 0:
                    await self.assert_no_draft(self.page)
                    log.warning('X composer startup timed out (%s); retrying the empty composer once. '
                                'No text or media entered and no publish click made.', stage)
                    continue
                reason = timeout_reason(error)
                raise ComposerNotReady(
                    f'X composer did not become ready ({stage}; TimeoutError; 2 attempts'
                    f'{"; " + reason if reason else ""}). '
                    'No text or media entered and no publish click was made. Check the browser for login or a changed layout.',
                    stage=stage) from error

    async def wait_interactive(self, control):
        """Wait until X's newer client reacts to this control, not just shows it.

        If React's mark never appears, go on: the text, the previews and Post
        are all checked again before any click.
        """
        deadline = time.monotonic() + min(INTERACTIVE_SECONDS, self.settings.timeout_seconds)
        while not await control.evaluate(INTERACTIVE):
            if time.monotonic() >= deadline:
                log.warning("X's scripts did not report ready in time; continuing with the usual checks.")
                return
            await asyncio.sleep(0.1)

    async def verify_composer_text(self, editor, text, stage):
        actual = await editor.evaluate(EDITOR_TEXT)
        if not composer_text_matches(actual, text):
            raise BrowserAttention(
                f"X composer text differs from the saved message ({stage}; "
                f"expected {len(text)} characters, read {len(actual)}); review it manually.")

    async def visible_statuses(self):
        links = self.page.locator('a[href*="/status/"]')
        return {value for href in await links.evaluate_all("links => links.map(a => a.getAttribute('href'))")
                if (value := status_id(href, self.username))}

    async def submit(self):
        """Exactly one click. Caller must persist 'sending' before entering here."""
        if not self.prepared:
            raise BrowserAttention("No prepared X post")
        self.prepared = False
        try:
            await self.check_account()
        except PlaywrightTimeoutError as error:
            # Before the click: discard our own unsent draft, compose it later.
            screenshot = await self.save_diagnostics("verifying account before click")
            await self.drop_unsent_page()
            raise ComposerNotReady("X stopped showing the signed-in account before the publish click. "
                                   f"The unsent draft was discarded; nothing was posted.{screenshot}",
                                   stage="verifying account before click") from error
        # No network API interception/replay. Confirm only the visible success
        # toast's View link, never a similar old post in the home timeline.
        composer = self.page.locator(COMPOSER).filter(has=self.page.locator(EDITOR))
        await composer.locator(POST_BUTTON).click(timeout=self.settings.timeout_seconds * 1000)
        deadline = asyncio.get_running_loop().time() + self.settings.timeout_seconds
        while asyncio.get_running_loop().time() < deadline:
            for href in await self.page.locator(
                    '[data-testid="toast"] a[href*="/status/"], [role="alert"] a[href*="/status/"]'
            ).evaluate_all("links => links.map(a => a.getAttribute('href'))"):
                tweet_id = status_id(href, self.username)
                if tweet_id and tweet_id not in self.seen_statuses:
                    return self.confirmed(tweet_id)
            if tweet_id := await self.follow_sent_toast():
                return self.confirmed(tweet_id)
            # A refused post leaves our own content in the open composer
            # under X's limit banner; a published one closes the composer.
            if await self.post_limit_shown(composer) and await composer.locator(EDITOR).count():
                await self.drop_unsent_page()
                raise PostLimitReached('X daily post limit reached; the post was refused and not published.')
            await asyncio.sleep(0.2)
        raise BrowserAttention("Publish was clicked but no new post permalink was confirmed. Check X before retrying.")

    def confirmed(self, tweet_id):
        self.keep_page = False
        self.show_window = False
        self.just_posted = (self.page, self.prepared_text)
        self.posted_ids.add(tweet_id)
        return tweet_id

    async def follow_sent_toast(self):
        """The new post's ID from the newer client's "sent" toast, or None.

        Its View button only opens the post: clicking it cannot publish. The
        address then has to be a post of the pinned account (or X's short form
        without a handle) neither on the page before nor confirmed earlier.
        """
        view = self.page.locator(TOAST).filter(has_text=SENT_TEXT).locator('button').filter(has_text=VIEW_TEXT)
        try:
            if not await view.count():
                return None
            await view.first.click(timeout=2000)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                short = OWN_STATUS_PATH.match(urlsplit(self.page.url).path)
                tweet_id = status_id(self.page.url, self.username) or (short and short[1])
                if tweet_id:
                    return None if tweet_id in self.seen_statuses | self.posted_ids else tweet_id
                await asyncio.sleep(0.1)
        except PlaywrightTimeoutError:
            pass  # Still sliding in, or already gone; the caller looks again.
        return None

    async def post_limit_shown(self, composer):
        try:
            # Not the newer composer: it repeats the typed text, and shows the limit as a toast.
            banner = composer.and_(self.page.locator('[role="dialog"]:not([data-composer])'))
            return await banner.or_(self.page.locator(TOAST)).filter(has_text=POST_LIMIT).count() > 0
        except PlaywrightError:
            return False

    async def drop_unsent_page(self):
        """Replace the tab holding our refused, unpublished composer content.

        Closing the tab skips X's Save/Discard prompt; the delivery stays
        queued and is composed again from Telegram on the next attempt.
        """
        old = self.page
        try:
            # An ordinary new tab would bring a background window forward.
            self.page = await (self.new_background_page() if self.background_window else old.context.new_page())
            self.page.set_default_timeout(self.settings.timeout_seconds * 1000)
            await self.keep_rendering()
            await self.ensure_desktop_layout()
            await self.page.goto('https://x.com/home', wait_until='commit',
                                 timeout=self.settings.timeout_seconds * 1000)
        except PlaywrightError as error:
            log.warning('Could not open a fresh X tab (%s).', type(error).__name__)
        with suppress(PlaywrightError):
            await old.close()
        self.keep_page = False

    async def close_idle(self):
        """Nothing is due soon: free the browser until the next delivery.

        Never while a composer is prepared or kept; outcomes are already
        recorded on disk by the time the queue is idle.
        """
        if self.keep_page or self.prepared or self.context is None:
            return
        if await self.close_browser():
            log.info("Nothing to send right now; dedicated browser closed. It will reopen for the next delivery.")

    async def shutdown(self):
        """The program is stopping: do not leave the dedicated browser behind.

        Only a window in which a person is signing in stays open. A composer
        that was not confirmed is photographed for review and closed with
        its tab, which neither saves a draft nor publishes anything.
        """
        if self.settings.mode != "manual" or self.attached_browser is None or self.awaiting_login:
            await self.close()
            return
        if (self.keep_page or self.prepared) and not self.is_disconnected():
            log.warning("Closing the dedicated browser with a composer that was not confirmed.%s",
                        await self.save_diagnostics("stopped before confirming")
                        or " No screenshot could be taken.")
            with suppress(Exception):
                await self.page.close()
        self.keep_page = self.prepared = False
        if not await self.close_browser():
            await self.close()

    async def close_browser(self, *, wait_for_exit=False):
        """Close the dedicated browser instance; False if it stayed open."""
        launched = False
        if self.settings.mode == "manual" and self.attached_browser is not None:
            browser = self.attached_browser
            if browser.is_connected():
                close_timeout = min(5, self.settings.timeout_seconds)
                session = None
                try:
                    # This connection was checked against the saved dedicated
                    # endpoint at launch. Close that instance, never processes
                    # selected by executable name or the user's daily browser.
                    session = await asyncio.wait_for(browser.new_browser_cdp_session(), close_timeout)
                    await asyncio.wait_for(session.send("Browser.close"), close_timeout)
                    launched = True
                except Exception as error:
                    if not self.is_disconnected():
                        if session is not None:
                            with suppress(Exception):
                                await asyncio.wait_for(session.detach(), close_timeout)
                        log.warning("Dedicated browser did not close normally (%s); leaving it open. Sent records are unchanged.",
                                    type(error).__name__)
                        return False
                    launched = True
        # Release the CDP transport after the close request. In Edge, waiting
        # for browser-level disconnection first can keep the process alive even
        # after its pages close. A closed page/transport also permits cleanup
        # when the request loses its reply during shutdown.
        await self.close()
        if wait_for_exit and launched:
            # Reopening at once would find the old port or profile still held.
            deadline = time.monotonic() + BROWSER_EXIT_SECONDS
            while time.monotonic() < deadline and (
                    port_in_use(self.settings.debug_port) or profile_in_use(self.profile_dir)):
                await asyncio.sleep(0.25)
        return True

    async def close(self):
        if self.settings.mode == "manual":
            if self.page and not self.keep_page:
                with suppress(Exception):
                    await self.page.close()
            # Stop only the client transport. Never close the user-owned
            # browser/context; failed composers remain available for review.
        elif self.context:
            with suppress(Exception):
                await self.context.close()
        if self.playwright:
            with suppress(Exception):
                await self.playwright.stop()
        self.playwright = self.context = self.page = self.attached_browser = self.focus_session = None
        self.keep_page = self.prepared = self.awaiting_login = self.background_window = False


async def login_x(base_dir, config, proxy=None):
    from delivery_store import instance_lock
    from local_storage import runtime_lock
    settings = BrowserSettings.from_config(config)
    state = Path(base_dir) / "state"
    state.mkdir(exist_ok=True)
    with instance_lock(state / "forwarder.lock"), runtime_lock():
        publisher = BrowserPublisher(base_dir, settings, proxy)
        try:
            await publisher.start(allow_login=True)
        finally:
            await publisher.shutdown()

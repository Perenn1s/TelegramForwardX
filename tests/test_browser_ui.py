import _local_dir  # noqa: F401  (isolates local data; must stay first)
"""Real local browser + simulated X UI. Opt in with MEMEBOT_BROWSER_TESTS=1.

Every request is intercepted; these tests cannot contact X or publish a post.
"""

import asyncio
import os
from pathlib import Path
import tempfile
import socket
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from playwright.async_api import async_playwright

from browser_publisher import (BrowserPublisher, BrowserSettings, BrowserAttention, BrowserUnavailable, ComposerNotReady,
                               PostLimitReached, PostTooLong, composer_text_matches, timeout_reason)
from local_storage import DIAGNOSTICS_KEEP, diagnostics_dir, prune_diagnostics
from manual_browser import browser_executable, current_endpoint, open_browser, saved_endpoint


FIXTURE = """<!doctype html><html><body>
<a data-testid="AppTabBar_Profile_Link" href="/example_user">Profile</a>
<div role="dialog" aria-modal="true">
<div contenteditable="true" role="textbox" data-testid="tweetTextarea_0"></div>
<input type="file" data-testid="fileInput" multiple>
<button data-testid="tweetButton">Post</button>
</div>
<div data-testid="toast"></div>
<a href="/example_user/status/100">Old post</a>
<script>
window.clicks=0;
document.querySelector('input').onchange=()=>{
  const attachments=document.createElement('div');
  attachments.dataset.testid='attachments';
  attachments.textContent='Media preview';
  for (const file of document.querySelector('input').files) {
    const preview=document.createElement('div');
    preview.setAttribute('role','group'); preview.textContent=file.name;
    attachments.append(preview);
  }
  document.querySelector('[role=dialog]').append(attachments);
};
document.querySelector('button').onclick=()=>{
  window.clicks++;
  if (window.recordPublishClick) window.recordPublishClick();
  const toast=document.querySelector('[data-testid="toast"]');
  toast.innerHTML='<a href="/example_user/status/123">View</a>';
};
</script></body></html>"""

# As on live X: suggestions follow the tag just before the caret, behind a
# transparent full-page backdrop that opens even with nothing to list
# ("#传菜"). Tab accepts a listed suggestion, or else only moves focus.
# Set window.suggestion to list one; window.backdrops counts openings.
SUGGESTIONS = """<script>
const editor=document.querySelector('[contenteditable]');
window.backdrops=0;
window.caretToEnd=()=>{
  editor.focus(); const selection=getSelection(); selection.selectAllChildren(editor); selection.collapseToEnd();
  update();
};
const update=()=>{
  const selection=getSelection();
  if(document.activeElement!==editor || !selection.rangeCount) return;
  const before=document.createRange(); before.selectNodeContents(editor);
  before.setEnd(selection.anchorNode, selection.anchorOffset);
  const open=selection.isCollapsed && /[#@＃][^\\s#@＃]+$/.test(before.toString());
  const layer=document.querySelector('#suggestions');
  if(open && !layer){
    const added=document.createElement('div'); added.id='suggestions';
    added.innerHTML='<div style="position:fixed;inset:0;z-index:9999"></div>' +
      (window.suggestion ? '<div role="listbox" style="position:fixed;z-index:10000">' + window.suggestion + '</div>' : '');
    document.body.append(added); window.backdrops++;
  } else if(!open && layer) layer.remove();
};
// Like X's editor, also follow the caret on keys: selectionchange arrives late.
document.addEventListener('selectionchange', update);
editor.addEventListener('input', update);
editor.addEventListener('keyup', update);
editor.addEventListener('keydown', e=>{
  if(e.key!=='Tab' || !document.querySelector('#suggestions [role=listbox]')) return;
  e.preventDefault();
  editor.textContent=editor.textContent.replace(/[#@＃][^\\s#@＃]+$/, window.suggestion + ' ');
  window.caretToEnd(); document.querySelector('#suggestions')?.remove();
});
</script></body>"""


# As on live X without Premium: CJK counts 2 toward 280. Over the limit,
# Post is disabled and the count beside it turns negative ("-1,009").
# window.counterDelay postpones the count, as a slow page would.
COUNTER = """<script>
const counted=document.querySelector('[contenteditable]'), post=document.querySelector('[data-testid=tweetButton]');
const left=document.createElement('span'); post.before(left);
post.disabled = true;  // as on X, until something postable is typed
counted.addEventListener('input', () => setTimeout(() => {
  const remaining = 280 - [...counted.innerText].reduce((sum, c) => sum + (c.charCodeAt(0) > 4351 ? 2 : 1), 0);
  left.textContent = remaining < 0 ? '-' + (-remaining).toLocaleString('en-US') : '';
  post.disabled = remaining < 0;
}, window.counterDelay || 0));
</script></body>"""


# X's newer website client, as captured live on 2027-01-01. It has almost no
# data-testid; its scripts take over (React's marks) only after the page shows,
# wiping what was typed before; Post is enabled while files still upload; and
# "View" in the sent message is a button without a link.
# Set window.hydrateAfter / uploadTakes (ms), sentText, answer before it runs.
NEW_CLIENT = """<!doctype html><html><body>
<nav><a aria-label="Home" href="/home"><svg data-icon="icon-home"></svg></a>
<a aria-label="Follow" href="/i/connect_people"><svg data-icon="icon-person-plus"></svg></a>
<a aria-label="Profile" href="/example_user"><svg data-icon="icon-person"></svg>Profile</a></nav>
<main><div data-composer="v1"><textarea aria-label="inline"></textarea>
<button data-slot="xds-button" type="button" onclick="window.wrongClick=true"><span>Post</span></button></div></main>
<!--ARTICLES-->
<div role="dialog" data-slot="xds-modal-surface" data-composer="v1" id="composer">
<div data-slot="xds-modal-header"><button data-slot="xds-button" aria-label="Close">x</button>
<button data-slot="xds-button"><span>Drafts</span></button></div>
<div data-slot="xds-modal-body"><!--PARENT--><div aria-hidden="true" id="mirror"></div>
<textarea aria-multiline="true" placeholder="What's happening?"></textarea><ul id="tiles"></ul></div>
<div data-slot="xds-modal-footer"><button data-slot="xds-button" aria-label="Add media">+</button>
<input type="file" multiple aria-hidden="true" style="opacity:0">
<button data-slot="xds-menu-trigger" aria-label="More">...</button>
<div aria-live="polite" id="left"></div><div role="progressbar" aria-valuenow="270" id="counter">o</div>
<button data-slot="xds-button" type="button" disabled id="post"><span>Post</span></button></div></div>
<ol data-sonner-toaster id="toasts"></ol>
<script>
window.clicks=0; window.log=[];
const box=document.querySelector('#composer'), area=box.querySelector('textarea'), post=box.querySelector('#post');
const files=box.querySelector('input'), tiles=box.querySelector('#tiles');
const update=()=>{
  const used=[...area.value].reduce((sum, c) => sum + (c.charCodeAt(0) > 4351 ? 2 : 1), 0);
  box.querySelector('#left').textContent = used > 280 ? String(280 - used) : '';
  box.querySelector('#mirror').innerHTML=''; const line=document.createElement('span');
  line.textContent=area.value; box.querySelector('#mirror').append(line);
  post.disabled = used > 280 || !(area.value.trim() || tiles.children.length);
};
window.toast=(text, label, action)=>{
  const item=document.createElement('li'); item.setAttribute('data-sonner-toast', ''); item.dataset.removed='false';
  item.innerHTML='<div data-title=""><span></span><button data-slot="xds-button" type="button"><span></span></button></div>';
  item.querySelector('span').textContent=text; item.querySelector('button span').textContent=label;
  item.querySelector('button').onclick=()=>{ action(); item.remove(); };
  document.querySelector('#toasts').append(item);
};
setTimeout(()=>{
  area.value=''; update();
  for (const e of document.querySelectorAll('textarea, button')) e['__reactProps$test']={};
  area.addEventListener('input', update);
  files.onchange=()=>{ for (const file of files.files) {
    const tile=document.createElement('li'); tile.dataset.mediaTile=file.name;
    tile.innerHTML='<img alt="Preview" width="9" height="9"><progress max="100"></progress>'; tiles.append(tile);
    setTimeout(()=>{ tile.querySelector('progress').remove(); window.log.push('uploaded'); }, window.uploadTakes || 0);
  } update(); };
  post.onclick=()=>{
    window.clicks++; window.log.push('post'); if (window.recordPublishClick) window.recordPublishClick();
    if (window.answer) return window.answer();
    box.remove(); history.pushState({}, '', '/home');
    setTimeout(()=>toast(window.sentText || 'Your post was sent.', 'View',
      () => history.pushState({}, '', window.sentPath || '/example_user/status/123')), 120);
  };
}, window.hydrateAfter || 0);
</script></body></html>"""


def new_client(**settings):
    values = "".join(f"window.{name}={value};" for name, value in settings.items())
    return NEW_CLIENT.replace("<html>", f"<html><script>{values}</script>")


class ComposerTextTests(unittest.TestCase):
    def test_empty_editor_placeholder(self):
        for actual in ('', '\n', '\r\n'):
            with self.subTest(actual=actual):
                self.assertTrue(composer_text_matches(actual, ''))

    def test_unexpected_content_is_rejected_for_media_only_post(self):
        for actual in ('unexpected text', ' ', '\u200b', '\n\n'):
            with self.subTest(actual=actual):
                self.assertFalse(composer_text_matches(actual, ''))

    def test_captions_preserve_whitespace_and_unicode(self):
        self.assertTrue(composer_text_matches('中文 🐈\r\nsecond line', '中文 🐈\nsecond line'))
        for actual, expected in [('caption\n', 'caption'), ('caption', 'caption '),
                                 ('cat', 'cat #猫猫'), ('', '\n')]:
            with self.subTest(actual=actual, expected=expected):
                self.assertFalse(composer_text_matches(actual, expected))


class PublisherHousekeepingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        (self.directory / "state").mkdir()
        self.publisher = BrowserPublisher(self.directory, BrowserSettings(timeout_seconds=1))

    def connect(self):
        self.publisher.page = Mock(is_closed=Mock(return_value=False))
        self.publisher.close_browser = AsyncMock(side_effect=lambda **_: setattr(self.publisher, "page", None))
        self.publisher.start = AsyncMock()
        self.publisher.close = AsyncMock()

    async def test_requested_restart_closes_and_reopens_browser_once(self):
        self.connect()
        self.publisher.request_restart()
        await self.publisher.ensure_ready()
        self.publisher.close_browser.assert_awaited_once_with(wait_for_exit=True)
        self.publisher.start.assert_awaited_once()
        self.assertFalse(self.publisher.restart_requested)

    async def test_restart_never_closes_a_tab_kept_for_review(self):
        self.connect()
        self.publisher.keep_page = True
        self.publisher.request_restart()
        await self.publisher.ensure_ready()
        self.publisher.close_browser.assert_not_awaited()
        self.publisher.start.assert_not_awaited()

    async def test_reopened_browser_clears_pending_restart(self):
        self.publisher.start = AsyncMock()
        self.publisher.close = AsyncMock()
        self.publisher.request_restart()
        await self.publisher.ensure_ready()  # Disconnected: it opens fresh anyway.
        self.publisher.start.assert_awaited_once()
        self.assertFalse(self.publisher.restart_requested)

    async def test_pinned_account_file_is_rewritten_only_when_it_changes(self):
        link = Mock(wait_for=AsyncMock(), get_attribute=AsyncMock(return_value="/example_user"))
        self.publisher.page = Mock(locator=Mock(return_value=link))
        await self.publisher.check_account(bind=True)
        account = self.directory / "state" / "x-browser-account.json"
        self.assertEqual(account.read_text(encoding="utf-8"), '{"username": "example_user"}')
        os.utime(account, ns=(10 ** 15, 10 ** 15))
        await self.publisher.check_account(bind=True)
        self.assertEqual(account.stat().st_mtime_ns, 10 ** 15)
        link.get_attribute.return_value = "/Example_User"  # Handle case changed on X.
        await self.publisher.check_account(bind=True)
        self.assertEqual(account.read_text(encoding="utf-8"), '{"username": "Example_User"}')

    def test_timeout_reason_names_the_covering_element(self):
        error = ("Locator.click: Timeout 2000ms exceeded.\nCall log:\n"
                 "  - waiting for locator('[data-testid=\"tweetButton\"]')\n"
                 "    - element is visible, enabled and stable\n"
                 "    - <div role=\"listbox\" id=\"typeaheadDropdownWrapped-7\"></div> intercepts pointer events\n"
                 "  - retrying click action\n")
        self.assertEqual(timeout_reason(error),
                         '<div role="listbox" id="typeaheadDropdownWrapped-7"></div> intercepts pointer events')
        live = ('<div class="css-g5y9jx r-1p0dtai r-1d2f490 r-1xcajam r-zchlnj r-ipm5af"></div> from '
                '<div class="css-g5y9jx r-aqfbo4 r-zchlnj r-1d2f490 r-1xcajam r-1p0dtai r-12vffkv">…</div> '
                'subtree intercepts pointer events')
        self.assertEqual(timeout_reason(f"Timeout 2000ms exceeded.\n  -   {live}\n  - retrying"), live)
        self.assertEqual(timeout_reason("Timeout 45000ms exceeded."), "")

    def test_only_newest_own_screenshots_are_kept(self):
        # Own local folder: browser tests in this run leave real screenshots.
        local = self.directory / "local"
        self.enterContext(patch.dict(os.environ, {"MEMEBOT_LOCAL_DIR": str(local)}))
        folder = diagnostics_dir()
        self.assertEqual(folder, local / "diagnostics")
        names = [f"202612{day:02d}-120000-checking-post-button.png" for day in range(1, DIAGNOSTICS_KEEP + 6)]
        for name in names:
            (folder / name).write_bytes(b"png")
        (folder / "notes.txt").write_text("user file", encoding="utf-8")
        prune_diagnostics()
        kept = sorted(entry.name for entry in folder.iterdir())
        self.assertEqual(kept, sorted(names[-DIAGNOSTICS_KEEP:] + ["notes.txt"]))


@unittest.skipUnless(os.environ.get("MEMEBOT_BROWSER_TESTS") == "1", "Set MEMEBOT_BROWSER_TESTS=1 for local browser integration tests")
class BrowserUITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.runtime = await async_playwright().start()
        self.browser = await self.runtime.chromium.launch(
            channel="msedge" if os.name == "nt" else "chromium", headless=True, chromium_sandbox=True)
        # A real context lets the publisher open a replacement tab.
        self.page = await (await self.browser.new_context()).new_page()
        self.page.set_default_timeout(1000)
        self.html = FIXTURE
        # Context-wide, so a replacement tab never reaches the real x.com and
        # publish clicks are still counted after a tab with a draft is closed.
        await self.page.context.route("**/*", lambda route: route.fulfill(status=200, content_type="text/html", body=self.html))
        self.publish_clicks = 0

        def record_publish_click():
            self.publish_clicks += 1

        await self.page.context.expose_function("recordPublishClick", record_publish_click)
        self.publisher = BrowserPublisher(self.directory.name, BrowserSettings(
            expected_username="example_user", timeout_seconds=1, upload_timeout_seconds=1))
        self.publisher.page = self.page

    async def asyncTearDown(self):
        await self.browser.close()
        await self.runtime.stop()

    async def test_network_loss_before_the_click_is_retried_once_it_is_back(self):
        offline = lambda route: route.abort('internetdisconnected')
        context = self.page.context
        await context.route('**/*', offline)
        with self.assertRaisesRegex(BrowserUnavailable, 'ERR_INTERNET_DISCONNECTED'):
            await self.publisher.prepare('hello')
        self.assertFalse(self.publisher.keep_page)
        await context.unroute('**/*', offline)
        await self.publisher.prepare('hello')
        self.assertEqual(await self.publisher.submit(), '123')
        self.assertEqual(self.publish_clicks, 1)

    async def clicks(self):
        """Publish clicks on the test tab, even if a failed draft's tab was closed."""
        if self.page.is_closed():
            return self.publish_clicks
        return await self.page.evaluate("window.clicks")

    async def test_unicode_text_and_local_media_publish_once(self):
        path = Path(self.directory.name) / "test.jpg"
        path.write_bytes(b"local fixture")
        await self.publisher.prepare("中文 🐈\nsecond line", path)
        self.assertEqual(await self.page.locator('input').evaluate("input => input.files[0].name"), "test.jpg")
        self.assertEqual(await self.clicks(), 0)
        self.assertEqual(await self.publisher.submit(), "123")
        self.assertEqual(await self.clicks(), 1)
        with self.assertRaises(BrowserAttention):
            await self.publisher.submit()
        self.assertEqual(await self.clicks(), 1)

    async def test_existing_draft_is_not_overwritten(self):
        self.html = FIXTURE.replace('data-testid="tweetTextarea_0"></div>', 'data-testid="tweetTextarea_0">existing draft</div>')
        with self.assertRaisesRegex(BrowserAttention, "existing draft"):
            await self.publisher.prepare("new message")
        self.assertEqual(await self.clicks(), 0)

    async def test_reply_opens_saved_parent_instead_of_another_post(self):
        self.publisher.username = 'example_user'
        self.html = FIXTURE.replace('</body>', '''
        <article data-testid="tweet"><a href="/example_user/status/900"><time>now</time></a>
        <button data-testid="reply" onclick="window.parentClicked='900'; document.querySelector('[role=dialog]').style.display='block'">Reply</button></article>
        <article data-testid="tweet"><a href="/example_user/status/901"><time>now</time></a>
        <button data-testid="reply" onclick="window.parentClicked='901'">Reply</button></article>
        <script>document.querySelector('[role=dialog]').style.display='none'</script></body>''')
        await self.publisher.prepare('', reply_to='900')
        self.assertEqual(self.page.url, 'https://x.com/example_user/status/900')
        self.assertEqual(await self.page.evaluate('window.parentClicked'), '900')
        self.assertEqual(await self.publisher.submit(), '123')

    async def test_composer_closing_after_the_sent_toast_is_not_an_unsent_draft(self):
        # Live, X showed "sent" while the closing reply box still held the
        # text, and the next thread part started 0.2 s later.
        self.html = FIXTURE.replace(
            "toast.innerHTML=",
            "setTimeout(()=>{document.querySelector('[contenteditable]').textContent=''}, 300);\n  toast.innerHTML=")
        await self.publisher.prepare('part one')
        self.assertEqual(await self.publisher.submit(), '123')
        await self.publisher.prepare('part two')
        self.assertIs(self.publisher.page, self.page)
        self.assertEqual(await self.publisher.submit(), '123')
        self.assertEqual(self.publish_clicks, 2)

    async def test_sent_post_left_in_its_composer_is_replaced_not_reported(self):
        await self.publisher.prepare('part one')
        self.assertEqual(await self.publisher.submit(), '123')
        with self.assertLogs('browser_publisher', 'INFO') as logs:
            await self.publisher.prepare('part two')
        self.assertIn('held only that published post', '\n'.join(logs.output))
        self.assertTrue(self.page.is_closed())
        self.assertIsNot(self.publisher.page, self.page)
        self.assertEqual(await self.publisher.submit(), '123')
        self.assertEqual(self.publish_clicks, 2)

    async def test_other_text_after_a_sent_post_is_still_an_unsent_draft(self):
        await self.publisher.prepare('part one')
        self.assertEqual(await self.publisher.submit(), '123')
        await self.page.locator('[contenteditable]').fill('someone else typed this')
        with self.assertRaisesRegex(BrowserAttention, 'existing draft'):
            await self.publisher.prepare('part two')
        self.assertIs(self.publisher.page, self.page)
        self.assertEqual(await self.page.locator('[contenteditable]').inner_text(), 'someone else typed this')
        self.assertEqual(self.publish_clicks, 1)

    async def test_missing_reply_target_never_falls_back_to_standalone_post(self):
        self.publisher.username = 'example_user'
        with self.assertRaises(BrowserAttention):
            await self.publisher.prepare('reply', reply_to='900')
        self.assertEqual(await self.clicks(), 0)

    async def test_media_only_post_with_empty_editor_placeholder(self):
        self.html = FIXTURE.replace('data-testid="tweetTextarea_0"></div>',
                                   'data-testid="tweetTextarea_0"><div><br></div></div>')
        path = Path(self.directory.name) / 'photo.jpg'
        path.write_bytes(b'local fixture')
        await self.publisher.prepare('', path)
        self.assertEqual(await self.page.locator('[contenteditable]').inner_text(), '\n')
        self.assertTrue(self.publisher.prepared)
        self.assertEqual(await self.clicks(), 0)
        self.assertEqual(await self.publisher.submit(), '123')
        self.assertEqual(await self.clicks(), 1)

    async def test_visible_composer_without_aria_modal_is_used(self):
        self.html = FIXTURE.replace(' aria-modal="true"', '')
        path = Path(self.directory.name) / 'photo.jpg'
        path.write_bytes(b'local fixture')
        await self.publisher.prepare('', path)
        self.assertTrue(self.publisher.prepared)
        self.assertEqual(await self.clicks(), 0)
        self.assertEqual(await self.publisher.submit(), '123')

    async def test_ready_composer_does_not_wait_for_unrelated_deferred_script(self):
        release = asyncio.Event()
        async def slow_script(route):
            await release.wait()
            await route.fulfill(status=200, content_type='text/javascript', body='')
        self.html = FIXTURE.replace('<html>', '<html><head><script defer src="/slow.js"></script></head>')
        await self.page.route('**/slow.js', slow_script)
        try:
            await asyncio.wait_for(self.publisher.prepare('caption'), 3)
            self.assertEqual(await self.page.evaluate('document.readyState'), 'interactive')
            self.assertTrue(self.publisher.prepared)
            self.assertEqual(await self.clicks(), 0)
        finally:
            release.set()
            await self.page.wait_for_load_state('domcontentloaded')

    async def test_empty_composer_startup_timeout_retries_once(self):
        navigations = []
        async def composer_route(route):
            navigations.append(route.request.url)
            body = FIXTURE if len(navigations) == 2 else FIXTURE.replace('tweetTextarea_0', 'not-ready')
            await route.fulfill(status=200, content_type='text/html', body=body)
        await self.page.route('**/compose/post', composer_route)
        path = Path(self.directory.name) / 'photo.jpg'
        path.write_bytes(b'local fixture')
        await self.publisher.prepare('', path)
        self.assertEqual(len(navigations), 2)
        self.assertTrue(self.publisher.prepared)
        self.assertEqual(await self.clicks(), 0)
        self.assertEqual(await self.publisher.submit(), '123')
        self.assertEqual(await self.clicks(), 1)

    async def test_persistent_missing_composer_stops_after_two_attempts(self):
        self.html = FIXTURE.replace('tweetTextarea_0', 'not-ready')
        with patch.object(self.page, 'goto', wraps=self.page.goto) as navigate:
            with self.assertRaisesRegex(BrowserAttention, 'waiting for visible composer editor; TimeoutError; 2 attempts'):
                await self.publisher.prepare('caption')
            self.assertEqual(navigate.call_count, 2)
        self.assertFalse(self.publisher.prepared)
        self.assertEqual(await self.clicks(), 0)

    async def test_draft_entered_during_startup_timeout_prevents_reload(self):
        self.html = FIXTURE.replace('role="dialog"', 'role="region"').replace('</script>', '''
          setTimeout(()=>document.querySelector('[contenteditable]').textContent='manual draft', 100);
        </script>''')
        with patch.object(self.page, 'goto', wraps=self.page.goto) as navigate:
            with self.assertRaisesRegex(BrowserAttention, 'existing draft'):
                await self.publisher.prepare('queued caption')
            self.assertEqual(navigate.call_count, 1)
        self.assertEqual(await self.page.locator('[contenteditable]').inner_text(), 'manual draft')
        self.assertEqual(await self.clicks(), 0)

    async def test_unexpected_text_after_media_upload_blocks_publish(self):
        self.html = FIXTURE.replace("document.querySelector('[role=dialog]').append(attachments);", """
          document.querySelector('[role=dialog]').append(attachments);
          document.querySelector('[contenteditable]').textContent='unexpected text';
        """)
        path = Path(self.directory.name) / 'photo.jpg'
        path.write_bytes(b'local fixture')
        with self.assertRaisesRegex(BrowserAttention, 'verifying final post content; expected 0 characters'):
            await self.publisher.prepare('', path)
        self.assertFalse(self.publisher.prepared)
        self.assertEqual(await self.clicks(), 0)

    async def test_reused_tab_draft_is_preserved_before_navigation(self):
        await self.page.goto('https://x.com/home')
        await self.page.locator('[contenteditable]').fill('my unsent draft')
        with self.assertRaisesRegex(BrowserAttention, 'existing draft'):
            await self.publisher.prepare('queued message')
        self.assertEqual(self.page.url, 'https://x.com/home')
        self.assertEqual(await self.page.locator('[contenteditable]').inner_text(), 'my unsent draft')
        self.assertEqual(await self.clicks(), 0)

    async def test_two_images_attached_to_one_post_in_order(self):
        paths = [Path(self.directory.name) / name for name in ('first.jpg', 'second.jpg')]
        for path in paths:
            path.write_bytes(b'local fixture')
        await self.publisher.prepare('album caption', paths)
        self.assertEqual(await self.page.locator('input').evaluate('e => [...e.files].map(f=>f.name)'),
                         ['first.jpg', 'second.jpg'])
        self.assertEqual(await self.publisher.submit(), '123')
        self.assertEqual(await self.clicks(), 1)

    async def test_oversized_album_is_rejected_before_navigation(self):
        with self.assertRaisesRegex(BrowserAttention, 'at most 4'):
            await self.publisher.prepare('album', ['image.jpg'] * 5)
        self.assertEqual(self.page.url, 'about:blank')

    async def test_missing_second_preview_blocks_post(self):
        self.html = FIXTURE.replace("document.querySelector('input').files)",
                                    "[...document.querySelector('input').files].slice(0, 1))")
        paths = [Path(self.directory.name) / name for name in ('one.jpg', 'two.jpg')]
        for path in paths:
            path.write_bytes(b'local fixture')
        with self.assertRaisesRegex(BrowserAttention, 'did not become ready'):
            await self.publisher.prepare('album', paths)
        self.assertFalse(self.publisher.prepared)
        self.assertEqual(await self.clicks(), 0)

    async def test_background_composer_is_never_used(self):
        self.html = FIXTURE.replace('</body>', '''
          <div contenteditable="true" data-testid="tweetTextarea_0">background draft</div>
          <input type="file" data-testid="fileInput">
          <button data-testid="tweetButtonInline" onclick="window.wrongClick=true">Wrong Post</button>
        </body>''')
        await self.publisher.prepare("correct dialog")
        self.assertEqual(await self.page.locator('[contenteditable]').last.inner_text(), "background draft")
        self.assertEqual(await self.publisher.submit(), "123")
        self.assertFalse(await self.page.evaluate("!!window.wrongClick"))

    async def test_character_counter_does_not_block_media_upload(self):
        self.html = FIXTURE.replace('<button data-testid="tweetButton">', '''
          <div data-testid="countdown-circle"><div role="progressbar">Character count</div></div>
          <div role="progressbar" aria-valuenow="0"><div data-testid="progressBar-bar" style="width: 0%"></div></div>
          <button data-testid="tweetButton">''')
        path = Path(self.directory.name) / "photo.jpg"
        path.write_bytes(b"local fixture")
        await self.publisher.prepare("hello", path)
        self.assertTrue(self.publisher.prepared)
        self.assertEqual(await self.publisher.submit(), "123")

    async def test_video_upload_must_finish_before_prepare_returns(self):
        self.html = FIXTURE.replace("document.querySelector('[role=dialog]').append(attachments);", """
          document.querySelector('[role=dialog]').append(attachments);
          const progress = document.createElement('div');
          progress.setAttribute('role','progressbar'); progress.textContent='Uploading';
          document.querySelector('[role=dialog]').append(progress);
        """)
        path = Path(self.directory.name) / "video.mp4"
        path.write_bytes(b"local video fixture")
        with self.assertRaisesRegex(BrowserAttention, "did not become ready"):
            await self.publisher.prepare("video", path)
        self.assertFalse(self.publisher.prepared)
        self.assertEqual(await self.clicks(), 0)

    async def test_wrong_logged_in_account_blocks_before_typing(self):
        self.html = FIXTURE.replace('href="/example_user"', 'href="/other"')
        with self.assertRaisesRegex(BrowserAttention, "Wrong X account"):
            await self.publisher.prepare("new message")
        self.assertEqual(await self.page.locator('[contenteditable]').inner_text(), "")

    async def test_sign_in_page_is_reported_as_an_expired_login(self):
        for html in (FIXTURE.replace('AppTabBar_Profile_Link', 'loginButton'),
                     FIXTURE.replace('AppTabBar_Profile_Link', 'missing').replace(
                         '<script>', "<script>history.replaceState({}, '', '/i/jf/onboarding/web?mode=login');", 1)):
            self.html = html
            with self.subTest(html=html[:120]), self.assertRaisesRegex(BrowserAttention, "login expired") as caught:
                await self.publisher.prepare("new message")
            self.assertNotIsInstance(caught.exception, ComposerNotReady)
        self.assertEqual(await self.clicks(), 0)

    async def test_account_link_missing_without_a_sign_in_page_is_retried(self):
        # Live on 2026-12-30: X renamed the link; "login expired" stopped the program for good.
        self.html = FIXTURE.replace('AppTabBar_Profile_Link', 'missing')
        with self.assertRaisesRegex(ComposerNotReady, "verifying account in composer"):
            await self.publisher.prepare("new message")
        self.assertEqual(await self.page.locator('[contenteditable]').inner_text(), "")
        self.assertFalse(self.publisher.keep_page)
        self.html = FIXTURE
        await self.publisher.prepare("new message")
        self.assertEqual(await self.publisher.submit(), "123")

    async def test_account_lost_just_before_the_click_discards_the_draft_and_retries(self):
        for html in (FIXTURE, new_client()):
            with self.subTest(new=html != FIXTURE):
                self.html = html
                await self.publisher.prepare("hello")
                page = self.publisher.page
                await page.evaluate("document.querySelector('[data-testid=AppTabBar_Profile_Link], nav a[aria-label=Profile]').remove()")
                with self.assertRaisesRegex(ComposerNotReady, "before the publish click"):
                    await self.publisher.submit()
                self.assertEqual(self.publish_clicks, 0)
                self.assertTrue(page.is_closed(), "our unsent draft must not block the retry")

    def local_files(self, *names):
        paths = [Path(self.directory.name) / name for name in names]
        for path in paths:
            path.write_bytes(b"local fixture")
        return paths

    async def test_new_client_publishes_text_and_album_once_and_reads_the_id_behind_view(self):
        self.html = new_client(uploadTakes=400)
        await self.publisher.prepare("中文 🐈\n\n#meme", self.local_files("one.jpg", "two.jpg"))
        # Post was enabled all along, so only the previews' progress can tell.
        self.assertEqual(await self.page.evaluate("window.log"), ["uploaded", "uploaded"])
        self.assertEqual(await self.page.locator("#composer textarea").input_value(), "中文 🐈\n\n#meme")
        self.assertEqual(self.publish_clicks, 0)
        self.assertEqual(await self.publisher.submit(), "123")
        self.assertEqual(self.publish_clicks, 1)
        self.assertFalse(await self.page.evaluate("!!window.wrongClick"))
        self.assertFalse(self.publisher.keep_page)

    async def test_new_client_is_not_typed_into_before_its_scripts_take_over(self):
        self.html = new_client(hydrateAfter=700)
        await self.publisher.prepare("typed after the page is live")
        self.assertEqual(await self.page.locator("#composer textarea").input_value(), "typed after the page is live")
        self.assertEqual(await self.publisher.submit(), "123")

    async def test_new_client_unfinished_upload_never_publishes(self):
        self.html = new_client(uploadTakes=60000)
        with self.assertRaisesRegex(ComposerNotReady, "uploading media"):
            await self.publisher.prepare("album", self.local_files("one.jpg"))
        self.assertEqual(self.publish_clicks, 0)

    async def test_new_client_drafts_are_never_overwritten(self):
        self.html = new_client()
        await self.page.goto("https://x.com/home")
        await self.page.locator("main textarea").fill("my unsent draft")
        with self.assertRaisesRegex(BrowserAttention, "existing draft"):
            await self.publisher.prepare("queued message")
        self.assertEqual(await self.page.locator("main textarea").input_value(), "my unsent draft")
        self.assertEqual(self.publish_clicks, 0)

    async def test_new_client_over_limit_count_is_read_only_beside_post(self):
        self.html = new_client().replace("<!--PARENT-->", '<div dir="auto"><span>-100</span></div>')
        await self.publisher.prepare("-5")
        self.assertTrue(self.publisher.prepared)
        self.publisher.prepared = self.publisher.keep_page = False
        await self.publisher.drop_unsent_page()
        with self.assertRaisesRegex(PostTooLong, "-20 characters left"):
            await self.publisher.prepare("字" * 150)
        self.assertEqual(self.publish_clicks, 0)

    async def test_new_client_daily_limit_toast_is_a_refusal_not_an_uncertain_post(self):
        for text in ("You’ve hit the daily post limit. Subscribe to Plus for higher limits.",
                     "You are over the daily limit for sending posts."):
            with self.subTest(text=text):
                self.html = new_client(answer=f"()=>toast({text!r},'Learn more',()=>{{}})")
                # The post's own words are repeated in the composer and prove nothing.
                await self.publisher.prepare("daily post limit")
                page = self.publisher.page
                with self.assertRaises(PostLimitReached):
                    await self.publisher.submit()
                self.assertTrue(page.is_closed())
        self.assertEqual(self.publish_clicks, 2)

    async def test_new_client_other_messages_and_known_posts_never_confirm(self):
        for name, settings in (
                ("error", {"sentText": "'Something went wrong. Try sending your post again in a minute.'"}),
                ("another account", {"sentPath": "'/someone_else/status/123'"}),
                ("not a post", {"sentPath": "'/home'"}),
                ("confirmed before", {"sentPath": "'/example_user/status/77'"})):
            with self.subTest(name):
                self.publisher.posted_ids = {"77"}
                self.html = new_client(**settings)
                await self.publisher.prepare("hello")
                with self.assertRaisesRegex(BrowserAttention, "no new post permalink"):
                    await self.publisher.submit()
                self.publisher.keep_page = False

    async def test_new_client_short_address_without_handle_confirms(self):
        self.html = new_client(sentPath="'/i/status/124'")
        await self.publisher.prepare("hello")
        self.assertEqual(await self.publisher.submit(), "124")

    async def test_new_client_reply_goes_to_the_saved_parent(self):
        self.publisher.username = "example_user"
        article = ('<article><a href="/example_user/status/{0}">10:56 AM</a><div data-engagement-action="reply">'
                   '<button onclick="if(!window.ready)return; history.pushState({{}},\'\',\'/compose/post?in_reply_to={1}\');'
                   'document.querySelector(\'#composer\').hidden=false">Reply</button></div></article>')
        hide = "<script>document.querySelector('#composer').hidden=true; setTimeout(()=>{window.ready=true}, 400)</script></body>"
        page = new_client(hydrateAfter=400).replace("</body>", hide)
        self.html = page.replace("<!--ARTICLES-->", article.format(901, 901) + article.format(900, 900))
        await self.publisher.prepare("part two", reply_to="900")
        self.assertIn("in_reply_to=900", self.page.url)
        self.assertEqual(await self.publisher.submit(), "123")
        # Anything else than the saved parent stops before typing.
        self.html = page.replace("<!--ARTICLES-->", article.format(900, 901))
        with self.assertRaisesRegex(BrowserAttention, "reply to a different post"):
            await self.publisher.prepare("part three", reply_to="900")
        self.assertEqual(await self.publisher.page.locator("#composer textarea").input_value(), "")
        self.assertEqual(self.publish_clicks, 1)

    async def test_new_client_save_sheet_is_closed_without_saving_or_discarding(self):
        self.html = new_client().replace("</body>", """<script>
          document.querySelector('#composer input').addEventListener('change', () => {
            const sheet=document.createElement('div'); sheet.setAttribute('role','dialog'); sheet.dataset.slot='xds-modal-surface';
            sheet.style='position:fixed;inset:0;z-index:99;background:#fff';
            sheet.innerHTML='<h2>Save post?</h2><button>Discard</button><button>Save</button>';
            sheet.onclick=()=>{window.chosen=true}; sheet.onkeydown=e=>{ if(e.key==='Escape') sheet.remove(); };
            document.body.append(sheet);
          });</script></body>""")
        await self.publisher.prepare("hello", self.local_files("one.jpg"))
        self.assertTrue(self.publisher.prepared)
        self.assertFalse(await self.page.evaluate("!!window.chosen"))
        self.assertEqual(await self.publisher.submit(), "123")

    async def test_new_client_sends_a_second_post_right_after_the_first(self):
        self.html = new_client()
        await self.publisher.prepare("part one")
        self.assertEqual(await self.publisher.submit(), "123")
        self.html = new_client(sentPath="'/example_user/status/125'")
        await self.publisher.prepare("part two")
        self.assertEqual(await self.publisher.submit(), "125")
        self.assertEqual(self.publish_clicks, 2)

    async def test_startup_waits_for_manual_login_then_verifies_without_posting(self):
        self.publisher.state_dir.mkdir()
        self.publisher.keep_page = True
        self.html = FIXTURE.replace('data-testid="AppTabBar_Profile_Link"',
                                    'hidden data-testid="AppTabBar_Profile_Link"')
        await self.page.goto('https://x.com/home')
        task = asyncio.create_task(self.publisher.verify_login(allow_login=True))
        try:
            await asyncio.sleep(0.1)
            self.assertFalse(task.done())
            self.assertEqual(await self.clicks(), 0)
            # Simulate the account link appearing after the user signs in.
            await self.page.locator('[data-testid="AppTabBar_Profile_Link"]').evaluate('e => e.hidden=false')
            await asyncio.wait_for(task, 3)
            self.assertEqual(self.publisher.username, 'example_user')
            self.assertTrue(self.publisher.account_file.exists())
            self.assertFalse(self.publisher.keep_page)
            self.assertEqual(await self.clicks(), 0)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_no_toast_permalink_never_uses_timeline_post(self):
        await self.publisher.prepare("hello")
        await self.page.evaluate("() => { document.querySelector('button').onclick=()=>{window.clicks++}; }")
        self.assertEqual(await self.clicks(), 0)
        with self.assertRaisesRegex(BrowserAttention, "no new post permalink"):
            await self.publisher.submit()
        self.assertEqual(await self.clicks(), 1)

    async def test_old_toast_cannot_confirm_new_post(self):
        self.html = FIXTURE.replace('<div data-testid="toast"></div>', '<div data-testid="toast"><a href="/example_user/status/123">View</a></div>')
        await self.publisher.prepare("hello")
        with self.assertRaises(BrowserAttention):
            await self.publisher.submit()

    async def test_disabled_publish_button_never_clicked(self):
        self.html = FIXTURE.replace('<button data-testid=', '<button disabled data-testid=')
        with self.assertRaisesRegex(BrowserAttention, "did not become ready"):
            await self.publisher.prepare("hello")
        self.assertEqual(await self.clicks(), 0)

    async def test_over_long_text_stops_at_once_and_discards_the_draft(self):
        # Live: 1,009 over the limit, Post stayed disabled and every retry timed out.
        self.html = FIXTURE.replace('</body>', COUNTER)
        self.publisher.settings = BrowserSettings(expected_username="example_user", timeout_seconds=1,
                                                  upload_timeout_seconds=30)
        loop = asyncio.get_running_loop()
        started = loop.time()
        with self.assertRaisesRegex(PostTooLong, r"-1,009 characters left"):
            await self.publisher.prepare("字" * 644 + "a")
        self.assertLess(loop.time() - started, 10, "must not wait for Post to enable")
        self.assertFalse(self.publisher.prepared)
        # The tab with the unsent text is gone, so no draft blocks the next attempt.
        self.assertTrue(self.page.is_closed())
        self.assertIsNot(self.publisher.page, self.page)
        self.assertEqual(await self.clicks(), 0)

    async def test_late_over_limit_count_is_still_recognized(self):
        self.html = FIXTURE.replace('</body>', '<script>window.counterDelay=300</script>' + COUNTER)
        with self.assertRaises(PostTooLong):
            await self.publisher.prepare("字" * 141)
        self.assertEqual(await self.clicks(), 0)

    async def test_negative_numbers_in_the_post_or_its_parent_are_not_an_over_limit_count(self):
        self.html = FIXTURE.replace('<div contenteditable', '<div data-testid="tweetText"><span>-100</span></div>'
                                    '<div contenteditable').replace('</body>', COUNTER)
        await self.publisher.prepare("-5\n字" * 3)
        self.assertTrue(self.publisher.prepared)
        self.assertEqual(await self.publisher.submit(), "123")

    async def test_hashtag_suggestion_is_closed_without_accepting_it(self):
        # Live: Tab turned "#meme" into "#meme " by accepting X's suggestion.
        self.html = FIXTURE.replace('</body>', SUGGESTIONS).replace('<script>', '''<script>
          window.suggestion='#猫猫猫';
          document.addEventListener('keydown', e=>{if(e.key==='Escape') window.composerClosed=true;});''', 1)
        await self.publisher.prepare('cat #猫猫')
        self.assertEqual(await self.page.evaluate('window.backdrops'), 1)
        self.assertEqual(await self.page.locator('#suggestions').count(), 0)
        self.assertEqual(await self.page.locator('[contenteditable]').inner_text(), 'cat #猫猫')
        self.assertFalse(await self.page.evaluate('!!window.composerClosed'))
        self.assertEqual(await self.clicks(), 0)
        self.assertEqual(await self.publisher.submit(), '123')

    async def test_hashtag_backdrop_without_suggestions_is_closed(self):
        # Live: "#传菜" opened only X's transparent backdrop, with no list,
        # and every 45 s Post check timed out behind it.
        self.html = FIXTURE.replace('</body>', SUGGESTIONS)
        path = Path(self.directory.name) / 'clip.mp4'
        path.write_bytes(b'local fixture')
        await self.publisher.prepare('#传菜', path)
        self.assertEqual(await self.page.evaluate('window.backdrops'), 1)
        self.assertEqual(await self.page.locator('#suggestions').count(), 0)
        self.assertEqual(await self.page.locator('[contenteditable]').inner_text(), '#传菜')
        self.assertTrue(self.publisher.prepared)
        self.assertEqual(await self.clicks(), 0)
        self.assertEqual(await self.publisher.submit(), '123')
        self.assertEqual(await self.clicks(), 1)

    async def test_suggestions_reopened_by_upload_are_closed_before_post_check(self):
        # If X puts the caret back after the tag while media uploads, the
        # suggestions reopen after the typing check closed them.
        self.html = FIXTURE.replace('</body>', SUGGESTIONS).replace('</script></body>', '''
          document.querySelector('input[type="file"]').addEventListener('change', window.caretToEnd);
        </script></body>''')
        path = Path(self.directory.name) / 'clip.mp4'
        path.write_bytes(b'local fixture')
        await self.publisher.prepare('喵：找我呢？\n#猫猫', path)
        self.assertEqual(await self.page.evaluate('window.backdrops'), 2)
        self.assertEqual(await self.page.locator('#suggestions').count(), 0)
        self.assertEqual(await self.page.locator('[contenteditable]').inner_text(), '喵：找我呢？\n#猫猫')
        self.assertTrue(self.publisher.prepared)
        self.assertEqual(await self.clicks(), 0)
        self.assertEqual(await self.publisher.submit(), '123')

    async def test_daily_limit_after_click_is_unpublished_and_tab_replaced(self):
        # Observed on live X: the composer stays open with the post and a banner.
        self.html = FIXTURE.replace("toast.innerHTML='<a href=\"/example_user/status/123\">View</a>';", '''
          const banner=document.createElement('div');
          banner.textContent="You’ve hit the daily post limit. Subscribe to Plus for higher limits.";
          document.querySelector('[role=dialog]').prepend(banner);''')
        old = self.page
        await self.publisher.prepare('caption')
        with self.assertRaises(PostLimitReached):
            await self.publisher.submit()
        self.assertTrue(old.is_closed())
        self.assertIsNot(self.publisher.page, old)
        self.assertFalse(self.publisher.page.is_closed())
        self.assertFalse(self.publisher.keep_page)

    async def test_short_window_keeps_account_check_working(self):
        # Observed on live X after the monitor slept: a 1015x468 window moves
        # the profile link into "More", which looked like an expired login.
        self.html = FIXTURE.replace('<div role="dialog"', '''<style>
          @media (max-height: 600px) { [data-testid="AppTabBar_Profile_Link"] { display: none } }
        </style><div role="dialog"''')
        await self.page.set_viewport_size({'width': 1015, 'height': 468})
        await self.publisher.prepare('caption')
        self.assertEqual(await self.page.evaluate('[innerWidth, innerHeight]'), [1280, 900])
        self.assertEqual(await self.publisher.submit(), '123')

    async def test_daily_limit_banner_stops_before_typing(self):
        self.html = FIXTURE.replace('<div role="dialog" aria-modal="true">',
                                    '<div role="dialog" aria-modal="true"><div>You have hit the daily post limit.</div>')
        with self.assertRaises(PostLimitReached):
            await self.publisher.prepare('caption')
        self.assertEqual(await self.page.locator('[contenteditable]').inner_text(), '')
        self.assertFalse(self.publisher.prepared)
        self.assertEqual(await self.clicks(), 0)

    async def test_suggestions_reopening_during_post_check_are_closed_again(self):
        # The Post check closes suggestions before each short trial click, so
        # a backdrop that reopens mid-check is closed in the next slice
        # instead of blocking the whole check.
        self.publisher = BrowserPublisher(self.directory.name, BrowserSettings(
            expected_username="example_user", timeout_seconds=8, upload_timeout_seconds=1))
        self.publisher.page = self.page
        self.html = FIXTURE.replace('</body>', SUGGESTIONS).replace('</script></body>', '''
          window.homes=0;
          editor.addEventListener('keyup', e=>{if(e.key==='Home' && ++window.homes===2) window.caretToEnd();});
        </script></body>''')
        path = Path(self.directory.name) / 'photo.jpg'
        path.write_bytes(b'local fixture')
        await self.publisher.prepare('#传菜', path)
        self.assertTrue(self.publisher.prepared)
        self.assertEqual(await self.page.evaluate('[window.backdrops, window.homes]'), [2, 3])
        self.assertEqual(await self.page.locator('#suggestions').count(), 0)
        self.assertEqual(await self.page.locator('[contenteditable]').inner_text(), '#传菜')
        self.assertEqual(await self.clicks(), 0)
        self.assertEqual(await self.publisher.submit(), '123')
        self.assertEqual(await self.clicks(), 1)

    async def test_not_ready_error_names_blocker_and_keeps_local_screenshot(self):
        self.html = FIXTURE.replace('</body>', '<div id="mystery-sheet" style="position:fixed;inset:0;z-index:9999"></div></body>')
        with self.assertRaises(ComposerNotReady) as caught:
            await self.publisher.prepare('caption')
        message = str(caught.exception)
        self.assertIn('mystery-sheet', message)
        self.assertIn('intercepts pointer events', message)
        shot = Path(message.split('Screenshot: ')[1])
        self.assertTrue(shot.is_file())
        self.assertEqual(shot.parent, diagnostics_dir())
        self.assertEqual(await self.clicks(), 0)

    async def test_missing_composer_releases_tab_for_a_browser_restart(self):
        self.html = FIXTURE.replace('tweetTextarea_0', 'not-ready')
        with self.assertRaises(ComposerNotReady) as caught:
            await self.publisher.prepare('caption')
        self.assertFalse(self.publisher.keep_page)
        self.assertEqual(caught.exception.stage, 'waiting for visible composer editor')
        self.assertTrue(Path(str(caught.exception).split('Screenshot: ')[1]).is_file())

    async def test_unknown_overlay_blocks_before_prepared_and_never_clicks(self):
        self.html = FIXTURE.replace('</body>', '<div style="position:fixed;inset:0;z-index:9999"></div></body>')
        with self.assertRaisesRegex(BrowserAttention, 'unobstructed'):
            await self.publisher.prepare('caption')
        self.assertFalse(self.publisher.prepared)
        self.assertEqual(await self.clicks(), 0)

    async def test_save_prompt_returns_to_composer_without_saving_or_discarding_post(self):
        self.html = FIXTURE.replace('</script>', '''
          const editor=document.querySelector('[contenteditable]');
          document.querySelector('input[type="file"]').addEventListener('change', ()=>{
            const prompt=document.createElement('div');
            prompt.tabIndex=-1;
            prompt.dataset.testid='confirmationSheetDialog';
            prompt.style='position:fixed;inset:0;z-index:9999;background:white';
            prompt.innerHTML='<h2>Save post?</h2><p>You can save this to send later from your drafts.&#x20;</p>' +
              '<button data-testid="confirmationSheetConfirm">Save</button>' +
              '<button data-testid="confirmationSheetCancel">Discard</button>';
            prompt.querySelector('[data-testid="confirmationSheetCancel"]').onclick=()=>{
              window.discarded=true; editor.textContent=''; prompt.remove();
            };
            prompt.querySelector('[data-testid="confirmationSheetConfirm"]').onclick=()=>{
              window.saved=true; editor.textContent=''; prompt.remove();
            };
            prompt.onkeydown=e=>{if(e.key==='Escape'){
              window.dismissed=true; prompt.remove(); e.stopPropagation();
            }};
            document.body.append(prompt);
          });
        </script>''')
        path = Path(self.directory.name) / 'photo.jpg'
        path.write_bytes(b'local fixture')
        await self.publisher.prepare('cat #猫猫', path)
        self.assertTrue(await self.page.evaluate('window.dismissed'))
        self.assertFalse(await self.page.evaluate('!!window.discarded'))
        self.assertFalse(await self.page.evaluate('!!window.saved'))
        self.assertEqual(await self.page.locator('[contenteditable]').inner_text(), 'cat #猫猫')
        self.assertEqual(await self.page.locator('input').evaluate('e => e.files.length'), 1)
        self.assertTrue(self.publisher.prepared)
        self.assertEqual(await self.publisher.submit(), '123')
        self.assertEqual(await self.clicks(), 1)

    async def test_other_confirmation_is_not_automatically_cancelled(self):
        self.html = FIXTURE.replace('</body>', '''
          <div data-testid="confirmationSheetDialog" style="position:fixed;inset:0;z-index:9999">
            <h2>Delete post?</h2>
            <button data-testid="confirmationSheetCancel" onclick="window.recordCancel();this.parentNode.remove()">Cancel</button>
          </div></body>''')
        cancelled = []
        await self.page.context.expose_function("recordCancel", lambda: cancelled.append(True))
        with self.assertRaises(BrowserAttention):
            await self.publisher.prepare('caption')
        # The tab holding it may be closed for a later retry, but never by Cancel.
        self.assertEqual(cancelled, [])
        self.assertEqual(await self.clicks(), 0)


@unittest.skipUnless(os.name == "nt" and os.environ.get("MEMEBOT_BROWSER_TESTS") == "1",
                     "Opt-in local Edge attach test")
class ManualAttachUITests(unittest.IsolatedAsyncioTestCase):
    async def test_idle_close_and_reopen_preserve_profile_and_other_browser(self):
        with tempfile.TemporaryDirectory() as directory:
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0))
                port = sock.getsockname()[1]
            settings = BrowserSettings(debug_port=port, timeout_seconds=5)
            children = []
            def launch_fixture(args, **kwargs):
                # Only replace the dedicated test browser's startup URL. Node
                # and the separate browser instance use the real subprocess module.
                self.assertEqual(args[-1], 'https://x.com/home')
                child = subprocess.Popen([*args[:-1], '--headless=new', '--no-first-run', 'about:blank'], **kwargs)
                children.append(child)
                return child
            launcher = SimpleNamespace(Popen=launch_fixture, DEVNULL=subprocess.DEVNULL)
            other_runtime = await async_playwright().start()
            other = publisher = None
            try:
                other = await other_runtime.chromium.launch(channel='msedge', headless=True, chromium_sandbox=True)
                other_page = await other.new_page()
                await other_page.goto('data:text/html,<title>Unrelated browser</title>')
                endpoints = []
                with patch('manual_browser.subprocess', launcher):
                    for cycle in range(2):
                        await asyncio.to_thread(open_browser, directory, settings)
                        endpoint = saved_endpoint(settings)
                        endpoints.append(endpoint)
                        publisher = BrowserPublisher(directory, settings)
                        publisher.playwright = await async_playwright().start()
                        publisher.attached_browser = await publisher.playwright.chromium.connect_over_cdp(endpoint, no_defaults=True)
                        publisher.context = publisher.attached_browser.contexts[0]
                        await publisher.context.route('**/*', lambda route: route.fulfill(
                            status=200, content_type='text/html', body=FIXTURE))
                        publisher.page = await publisher.select_page()
                        self.assertEqual(len(publisher.context.pages), 1,
                                         f'cycle={cycle}, pages={[page.url for page in publisher.context.pages]}')
                        await publisher.page.goto('http://memebot.test')
                        if cycle == 0:
                            await publisher.page.evaluate("localStorage.setItem('fixture', 'preserved')")
                        else:
                            self.assertEqual(await publisher.page.evaluate("localStorage.getItem('fixture')"), 'preserved')
                        await publisher.close_idle()
                        self.assertTrue(publisher.is_disconnected())
                        self.assertIsNone(publisher.playwright, f'Browser connected: {publisher.attached_browser.is_connected() if publisher.attached_browser else None}; process: {children[-1].poll()}')
                        self.assertEqual(await asyncio.to_thread(children[-1].wait, 10), 0)
                        self.assertTrue(other.is_connected())
                        self.assertEqual(await other_page.title(), 'Unrelated browser')
                self.assertNotEqual(endpoints[0], endpoints[1])
            finally:
                if publisher:
                    await publisher.close()
                if other:
                    await other.close()
                await other_runtime.stop()
                for child in children:
                    if child.poll() is None:
                        child.terminate()
                    await asyncio.to_thread(child.wait, 10)

    async def test_background_window_posts_off_screen_and_closes_with_the_program(self):
        # A real, headed Edge with no window on screen. Reproduced before the
        # fix: a window that is covered or off screen draws no frames, so the
        # Post check timed out until the browser was restarted in front.
        with tempfile.TemporaryDirectory() as directory:
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0))
                port = sock.getsockname()[1]
            settings = BrowserSettings(expected_username='example_user', debug_port=port,
                                       timeout_seconds=10, upload_timeout_seconds=10)
            children = []
            def launch_fixture(args, **kwargs):
                self.assertEqual(args[-1], '--no-startup-window')
                child = subprocess.Popen(args, **kwargs)
                children.append(child)
                return child
            launcher = SimpleNamespace(Popen=launch_fixture, DEVNULL=subprocess.DEVNULL)
            publisher = BrowserPublisher(directory, settings)
            publisher.state_dir.mkdir()
            layout = publisher.ensure_desktop_layout
            async def intercept_then_layout():
                # The tab exists and nothing has been loaded into it yet.
                await publisher.context.route('**/*', lambda route: route.fulfill(
                    status=200, content_type='text/html', body=FIXTURE))
                await layout()
            publisher.ensure_desktop_layout = intercept_then_layout
            try:
                with patch('manual_browser.subprocess', launcher):
                    await publisher.attach_manual(True)
                publisher.ensure_desktop_layout = layout
                self.assertTrue(publisher.background_window)
                self.assertEqual(len(publisher.context.pages), 1)
                await publisher.verify_login()
                left, visibility, focused = await publisher.page.evaluate(
                    '[screenX, document.visibilityState, document.hasFocus()]')
                self.assertLess(left, -10000)
                self.assertEqual((visibility, focused), ('visible', True))
                path = Path(directory) / 'clip.jpg'
                path.write_bytes(b'local fixture')
                await publisher.prepare('中文 🐈\n#猫猫', path)
                self.assertEqual(await publisher.submit(), '123')
                self.assertTrue(await publisher.save_diagnostics('background window'))
                # A replacement tab must not bring the window on screen either.
                await publisher.drop_unsent_page()
                self.assertLess(await publisher.page.evaluate('screenX'), -10000)
                await publisher.prepare('second', path)
                self.assertTrue(publisher.prepared)
                # Stopping with a composer still open: closed, never left behind.
                with self.assertLogs('browser_publisher', 'WARNING'):
                    await publisher.shutdown()
                self.assertIsNone(publisher.playwright)
                self.assertEqual(await asyncio.to_thread(children[-1].wait, 15), 0)
            finally:
                await publisher.close()
                for child in children:
                    if child.poll() is None:
                        child.terminate()
                    await asyncio.to_thread(child.wait, 10)

    async def test_disconnect_preserves_ordinary_browser_and_its_tab(self):
        with tempfile.TemporaryDirectory() as directory:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            child = subprocess.Popen([
                str(browser_executable("msedge")), f"--user-data-dir={directory}",
                f"--remote-debugging-port={port}", "--remote-debugging-address=127.0.0.1",
                "--headless=new", "--no-first-run", "--no-proxy-server", "about:blank"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            runtime = browser = publisher = None
            try:
                endpoint = None
                for _ in range(30):
                    try:
                        endpoint = await asyncio.to_thread(current_endpoint, port)
                        break
                    except Exception:
                        await asyncio.sleep(0.2)
                self.assertIsNotNone(endpoint)
                runtime = await async_playwright().start()
                browser = await runtime.chromium.connect_over_cdp(endpoint, no_defaults=True)
                context = browser.contexts[0]
                original = await context.new_page()
                await original.goto("data:text/html,<title>Keep this tab</title>")
                publisher = BrowserPublisher(directory, BrowserSettings())
                publisher.playwright = runtime
                publisher.context = context
                publisher.attached_browser = browser
                publisher.page = await context.new_page()
                await publisher.close()
                runtime = await async_playwright().start()
                browser = await runtime.chromium.connect_over_cdp(endpoint, no_defaults=True)
                titles = [await page.title() for page in browser.contexts[0].pages]
                self.assertIn("Keep this tab", titles)
            finally:
                if browser and browser.is_connected():
                    await browser.close()
                if runtime:
                    await runtime.stop()
                if child.poll() is None:
                    child.terminate()
                await asyncio.to_thread(child.wait, 10)


if __name__ == "__main__":
    unittest.main()

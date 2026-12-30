import asyncio
from pathlib import Path

import pytest

import search_scrape.fetchers as fetchers
from search_scrape.fetchers import BrowserPageFetcher, FetchPolicy


class FakeResponse:
    status = 200

    async def all_headers(self):
        return {"content-type": "text/html; charset=utf-8"}


class FakePage:
    def __init__(self, *, goto_error=None):
        self._goto_error = goto_error
        self._url = "https://example.com/final"
        self.calls = []
        self.route_handler = None
        self.closed = False

    async def route(self, pattern, handler):
        self.route_handler = handler

    async def goto(self, url, wait_until=None, timeout=None):
        self.calls.append(("goto", url, wait_until, timeout))
        if self._goto_error is not None:
            raise self._goto_error
        return FakeResponse()

    async def wait_for_load_state(self, state, timeout=None):
        self.calls.append(("load_state", state, timeout))

    async def wait_for_selector(self, selector, state=None, timeout=None):
        self.calls.append(("selector", selector, state, timeout))

    async def wait_for_timeout(self, ms):
        self.calls.append(("timeout", ms))

    async def content(self):
        return "<html><body>rendered</body></html>"

    async def close(self):
        self.closed = True

    @property
    def url(self):
        return self._url


class FakeContext:
    def __init__(self, page):
        self.page = page
        self.closed = False
        self.options = None

    async def new_page(self):
        return self.page

    async def storage_state(self, path=None):
        if path is not None:
            Path(path).write_text('{"cookies": [], "origins": []}')

    async def close(self):
        self.closed = True


class FakeBrowser:
    def __init__(self, page):
        self.page = page
        self.contexts = []

    async def new_context(self, **kwargs):
        context = FakeContext(self.page)
        context.options = kwargs
        self.contexts.append(context)
        return context


def _no_safety_check(monkeypatch):
    async def validate(url, policy):
        return None

    monkeypatch.setattr(fetchers, "validate_url_safe", validate)


def test_browser_fetch_uses_policy_and_waits_for_content(monkeypatch):
    _no_safety_check(monkeypatch)
    page = FakePage()
    browser = FakeBrowser(page)
    fetcher = BrowserPageFetcher(
        FetchPolicy(
            timeout_s=5,
            user_agent="test-ua",
            accept_language="en",
            locale="en-US",
            browser_network_idle_timeout_ms=1500,
            browser_wait_selector="article, main",
            browser_wait_selector_timeout_ms=700,
            browser_extra_wait_ms=100,
        )
    )

    async def get_browser():
        return browser

    monkeypatch.setattr(fetcher, "_ensure_browser", get_browser)

    result = asyncio.run(fetcher.fetch("https://example.com/page"))

    assert result.status_code == 200
    assert result.final_url == "https://example.com/final"
    assert result.html == "<html><body>rendered</body></html>"
    assert "rendered" in result.html

    context = browser.contexts[0]
    assert context.closed is False
    assert page.closed is True
    assert context.options["user_agent"] == "test-ua"
    assert context.options["locale"] == "en-US"
    assert context.options["extra_http_headers"] == {"Accept-Language": "en"}

    assert page.calls == [
        ("goto", "https://example.com/page", "domcontentloaded", 5000),
        ("load_state", "networkidle", 1500),
        ("selector", "article, main", "attached", 700),
        ("timeout", 100),
    ]


def test_browser_fetch_closes_page_on_error(monkeypatch):
    _no_safety_check(monkeypatch)
    page = FakePage(goto_error=RuntimeError("navigation failed"))
    browser = FakeBrowser(page)
    fetcher = BrowserPageFetcher(FetchPolicy(timeout_s=5))

    async def get_browser():
        return browser

    monkeypatch.setattr(fetcher, "_ensure_browser", get_browser)

    with pytest.raises(RuntimeError, match="navigation failed"):
        asyncio.run(fetcher.fetch("https://example.com/page"))

    assert page.closed is True
    assert browser.contexts[0].closed is False


def test_browser_context_is_reused(monkeypatch):
    _no_safety_check(monkeypatch)
    page = FakePage()
    browser = FakeBrowser(page)
    fetcher = BrowserPageFetcher(FetchPolicy())

    async def run():
        first = await fetcher._ensure_context(browser)
        second = await fetcher._ensure_context(browser)
        return first, second

    first, second = asyncio.run(run())

    assert first is second
    assert len(browser.contexts) == 1


def test_browser_storage_state_is_loaded_and_saved(monkeypatch, tmp_path):
    _no_safety_check(monkeypatch)
    state_path = tmp_path / "state.json"
    state_path.write_text('{"cookies": [], "origins": []}')
    page = FakePage()
    browser = FakeBrowser(page)
    fetcher = BrowserPageFetcher(
        FetchPolicy(browser_storage_state=str(state_path))
    )

    async def run():
        context = await fetcher._ensure_context(browser)
        await fetcher._save_storage_state(context)

    asyncio.run(run())

    assert browser.contexts[0].options["storage_state"] == str(state_path)
    assert state_path.is_file()


class FakeBrowserHandle:
    def __init__(self):
        self.connected = True
        self.close_count = 0

    def is_connected(self):
        return self.connected

    async def close(self):
        self.connected = False
        self.close_count += 1


class FakeChromium:
    def __init__(self, browser):
        self.browser = browser
        self.launch_count = 0

    async def launch(self, headless=True):
        self.launch_count += 1
        return self.browser


class FakePlaywright:
    def __init__(self, browser):
        self.chromium = FakeChromium(browser)
        self.stop_count = 0

    async def stop(self):
        self.stop_count += 1


class FakePlaywrightStarter:
    def __init__(self, playwright):
        self.playwright = playwright
        self.start_count = 0

    async def start(self):
        self.start_count += 1
        return self.playwright


def test_browser_is_reused_and_closed(monkeypatch):
    browser = FakeBrowserHandle()
    playwright = FakePlaywright(browser)
    starter = FakePlaywrightStarter(playwright)
    monkeypatch.setattr(
        "playwright.async_api.async_playwright", lambda: starter
    )

    async def run():
        fetcher = BrowserPageFetcher()
        first = await fetcher._ensure_browser()
        second = await fetcher._ensure_browser()

        assert first is second is browser
        assert starter.start_count == 1
        assert playwright.chromium.launch_count == 1

        await fetcher.close()

    asyncio.run(run())

    assert browser.close_count == 1
    assert browser.connected is False
    assert playwright.stop_count == 1

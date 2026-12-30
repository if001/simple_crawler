import asyncio

from search_scrape.cache import NegativeCacheConfig
from search_scrape.models import ErrorType, MarkdownDocument, PageFetchResult
from search_scrape.pipeline import PipelineConfig, SearchScrapePipeline


class NoopEngine:
    async def search(self, query):
        return []


class StaticHttpFetcher:
    def __init__(self, page):
        self.page = page

    async def fetch_http(self, url):
        return self.page

    async def fetch_browser(self, url):
        raise RuntimeError("browser is not available")


class EscalatingFetcher:
    def __init__(self, http_page, browser_page=None):
        self.http_page = http_page
        self.browser_page = browser_page
        self.http_calls = 0
        self.browser_calls = 0

    async def fetch_http(self, url):
        self.http_calls += 1
        return self.http_page

    async def fetch_browser(self, url):
        self.browser_calls += 1
        if self.browser_page is None:
            raise RuntimeError("browser is not available")
        return self.browser_page


class IdentityCleaner:
    def clean(self, html):
        return ("title", html)


class IdentityConverter:
    def convert(self, html):
        return html


def _pipeline_with_fetcher(tmp_path, fetcher):
    return SearchScrapePipeline(
        engine=NoopEngine(),
        fetcher=fetcher,
        cleaner=IdentityCleaner(),
        converter=IdentityConverter(),
        config=PipelineConfig(
            negative_cache=NegativeCacheConfig(
                dir_path=str(tmp_path), ttl_seconds=60
            )
        ),
    )


def _pipeline(tmp_path, page):
    return _pipeline_with_fetcher(tmp_path, StaticHttpFetcher(page))


def test_403_reports_access_denied_and_is_negative_cached(tmp_path):
    page = PageFetchResult(
        requested_url="https://www.alphaxiv.org/abs/example",
        final_url="https://www.alphaxiv.org/abs/example",
        status_code=403,
        content_type="text/html; charset=utf-8",
        html="<html><body>Enable JavaScript and cookies to continue</body></html>",
    )
    pipeline = _pipeline(tmp_path, page)

    async def run():
        first = await pipeline.fetch_one(page.requested_url)
        second = await pipeline.fetch_one(page.requested_url)
        return first, second

    first, second = asyncio.run(run())

    assert isinstance(first, ErrorType)
    assert first.status == 403
    assert "access denied" in first.message
    assert "blocked_or_bot_403_signature" in first.message

    assert isinstance(second, ErrorType)
    assert second.status == 403
    assert "recently failed" in second.message


def test_non_html_reports_content_type(tmp_path):
    page = PageFetchResult(
        requested_url="https://example.com/file.pdf",
        final_url="https://example.com/file.pdf",
        status_code=200,
        content_type="application/pdf",
        html="%PDF-1.7",
    )
    pipeline = _pipeline(tmp_path, page)

    result = asyncio.run(pipeline.fetch_one(page.requested_url))

    assert isinstance(result, ErrorType)
    assert result.status == 500
    assert result.message == "unsupported content type: application/pdf"


def test_short_http_page_survives_browser_fallback_failure(tmp_path):
    page = PageFetchResult(
        requested_url="https://example.com/short",
        final_url="https://example.com/short",
        status_code=200,
        content_type="text/html; charset=utf-8",
        html="<main><p>short but useful content</p></main>",
    )
    pipeline = _pipeline(tmp_path, page)

    result = asyncio.run(pipeline.fetch_one(page.requested_url))

    assert isinstance(result, MarkdownDocument)
    assert "short but useful content" in result.markdown

def test_403_escalates_to_browser_and_succeeds(tmp_path):
    http_page = PageFetchResult(
        requested_url="https://example.com/challenge",
        final_url="https://example.com/challenge",
        status_code=403,
        content_type="text/html; charset=utf-8",
        html="<html><body>Enable JavaScript and cookies to continue</body></html>",
    )
    browser_page = PageFetchResult(
        requested_url=http_page.requested_url,
        final_url=http_page.requested_url,
        status_code=200,
        content_type="text/html; charset=utf-8",
        html="<main><p>real article content</p></main>",
    )
    fetcher = EscalatingFetcher(http_page, browser_page)
    pipeline = _pipeline_with_fetcher(tmp_path, fetcher)

    async def run():
        result = await pipeline.fetch_one(http_page.requested_url)
        cached = pipeline._neg_cache.get(http_page.requested_url)
        return result, cached

    result, cached = asyncio.run(run())

    assert isinstance(result, MarkdownDocument)
    assert "real article content" in result.markdown
    assert fetcher.http_calls == 1
    assert fetcher.browser_calls == 1
    assert cached is None


def test_404_does_not_escalate_to_browser(tmp_path):
    http_page = PageFetchResult(
        requested_url="https://example.com/missing",
        final_url="https://example.com/missing",
        status_code=404,
        content_type="text/html; charset=utf-8",
        html="<html><body>not found</body></html>",
    )
    browser_page = PageFetchResult(
        requested_url=http_page.requested_url,
        final_url=http_page.requested_url,
        status_code=200,
        content_type="text/html; charset=utf-8",
        html="<main><p>browser content</p></main>",
    )
    fetcher = EscalatingFetcher(http_page, browser_page)
    pipeline = _pipeline_with_fetcher(tmp_path, fetcher)

    result = asyncio.run(pipeline.fetch_one(http_page.requested_url))

    assert isinstance(result, ErrorType)
    assert result.status == 404
    assert fetcher.browser_calls == 0


def test_js_shell_without_browser_content_returns_error(tmp_path):
    page = PageFetchResult(
        requested_url="https://example.com/js-shell",
        final_url="https://example.com/js-shell",
        status_code=200,
        content_type="text/html; charset=utf-8",
        html=(
            "<html><body>We've detected that JavaScript is disabled in this "
            "browser. Please enable JavaScript to continue.</body></html>"
        ),
    )
    pipeline = _pipeline(tmp_path, page)

    result = asyncio.run(pipeline.fetch_one(page.requested_url))

    assert isinstance(result, ErrorType)
    assert result.status == 502
    assert "JavaScript is required" in result.message

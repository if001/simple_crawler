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


class IdentityCleaner:
    def clean(self, html):
        return ("title", html)


class IdentityConverter:
    def convert(self, html):
        return html


def _pipeline(tmp_path, page):
    return SearchScrapePipeline(
        engine=NoopEngine(),
        fetcher=StaticHttpFetcher(page),
        cleaner=IdentityCleaner(),
        converter=IdentityConverter(),
        config=PipelineConfig(
            negative_cache=NegativeCacheConfig(
                dir_path=str(tmp_path), ttl_seconds=60
            )
        ),
    )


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
import pytest
from search_scrape.cache import NegativeCacheConfig
from search_scrape.pipeline import PipelineConfig, SearchScrapePipeline
from search_scrape.models import (
    SearchQuery,
    SearchResult,
    SearchOptions,
    MarkdownDocument,
)
from search_scrape.interfaces import (
    SearchEngine,
    PageFetcher,
    HtmlCleaner,
    HtmlToMarkdownConverter,
)


class FakeEngine(SearchEngine):
    async def search(self, query: SearchQuery):
        return [
            SearchResult(1, "a", "https://example.com/x?utm_source=1"),
            SearchResult(2, "b", "https://example.com/x"),
        ]


class FakeFetcher(PageFetcher):
    async def fetch_http(self, url: str):
        from search_scrape.models import PageFetchResult

        return PageFetchResult(
            url,
            url,
            200,
            "text/html; charset=utf-8",
            "<html><body><main><p>Hello</p></main></body></html>",
        )

    async def fetch_browser(self, url: str):
        raise RuntimeError("browser is not available")


class FakeCleaner(HtmlCleaner):
    def clean(self, html: str):
        return ("t", "<main><p>Hello</p></main>")


class FakeConv(HtmlToMarkdownConverter):
    def convert(self, html: str):
        return "Hello"


@pytest.mark.asyncio
async def test_dedupe_urls(tmp_path):
    p = SearchScrapePipeline(
        engine=FakeEngine(),
        fetcher=FakeFetcher(),
        cleaner=FakeCleaner(),
        converter=FakeConv(),
        config=PipelineConfig(
            negative_cache=NegativeCacheConfig(dir_path=str(tmp_path))
        ),
    )
    docs, errors = await p.run(SearchQuery("q", 10, SearchOptions()))
    assert len(docs) == 1
    assert errors == []

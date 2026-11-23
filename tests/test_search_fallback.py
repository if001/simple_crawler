import asyncio

import httpx
import server

from search_scrape.ddg_engine import DuckDuckGoHtmlSearchEngine
from search_scrape.models import SearchOptions, SearchQuery, TimeRange
from search_scrape.search_engines import BraveSearchEngine, FallbackSearchEngine, SearchError


def test_ddg_failure_falls_back_to_brave_with_parameters():
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.host == "html.duckduckgo.com":
            return httpx.Response(429, text="rate limited")
        return httpx.Response(200, json={"web": {"results": [
            {"url": "https://example.com/page?utm_source=x", "title": "Example", "description": "Snippet"},
            {"url": "https://example.com/page", "title": "Duplicate"},
        ]}})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            engine = FallbackSearchEngine(DuckDuckGoHtmlSearchEngine(client), BraveSearchEngine(client, "secret"))
            return await engine.search(SearchQuery("test", 50, SearchOptions(region="jp-jp", language="ja", time_range=TimeRange.MONTH)))

    results = asyncio.run(run())
    assert len(requests) == 2
    assert requests[1].url.params["count"] == "20"
    assert requests[1].url.params["country"] == "JP"
    assert requests[1].url.params["search_lang"] == "ja"
    assert requests[1].url.params["freshness"] == "pm"
    assert requests[1].headers["x-subscription-token"] == "secret"
    assert len(results) == 1
    assert results[0].url == "https://example.com/page"


def test_ddg_success_and_no_results_do_not_call_brave():
    for html, expected in [
        ('<div class="result"><h2 class="result__title"><a href="https://example.com">Title</a></h2></div>', 1),
        ('<div class="result--no-result">No results</div>', 0),
    ]:
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(200, text=html)

        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                return await FallbackSearchEngine(DuckDuckGoHtmlSearchEngine(client), BraveSearchEngine(client, "secret")).search(SearchQuery("test", 5))

        assert len(asyncio.run(run())) == expected
        assert len(requests) == 1


def test_missing_key_and_brave_auth_failure_are_structured():
    async def run(status, with_key):
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(status))) as client:
            engine = FallbackSearchEngine(DuckDuckGoHtmlSearchEngine(client), BraveSearchEngine(client, "secret") if with_key else None)
            try:
                await engine.search(SearchQuery("test", 5))
            except SearchError as exc:
                return exc.code
        raise AssertionError("expected SearchError")

    assert asyncio.run(run(403, False)) == "SEARCH_UNAVAILABLE"
    assert asyncio.run(run(403, True)) == "SEARCH_AUTH_ERROR"


def test_endpoints_use_fallback_and_return_structured_errors(monkeypatch):
    async def run():
        requests = []

        def respond(request):
            requests.append(request.url.host)
            if request.url.host == "html.duckduckgo.com":
                return httpx.Response(200, text='<form id="challenge-form"></form>')
            return httpx.Response(401)

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as upstream:
            engine = FallbackSearchEngine(DuckDuckGoHtmlSearchEngine(upstream), BraveSearchEngine(upstream, "secret"))
            monkeypatch.setattr(server, "_search_engine", engine)
            monkeypatch.setattr(server, "_http_client", upstream)

            class Pipeline:
                async def run(self, query):
                    await engine.search(query)

            monkeypatch.setattr(server, "_pipeline", Pipeline())
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as client:
                for path in ("/list", "/search"):
                    response = await client.post(path, json={"q": "test"})
                    assert response.status_code == 502
                    assert response.json()["detail"]["code"] == "SEARCH_AUTH_ERROR"
            assert requests == ["html.duckduckgo.com", "api.search.brave.com"] * 2

    asyncio.run(run())

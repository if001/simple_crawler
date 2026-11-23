import asyncio

import httpx
import server

from search_scrape.models import SearchQuery
from search_scrape.search_engines import (
    FallbackSearchEngine, RateLimitedSearchEngine, SearchError, SearchRateLimiter,
)


def test_concurrent_requests_share_limit_and_expire(monkeypatch):
    now = [100.0]
    monkeypatch.setattr("search_scrape.search_engines.time.monotonic", lambda: now[0])

    async def run():
        limiter = SearchRateLimiter(2)
        outcomes = await asyncio.gather(*(limiter.acquire() for _ in range(3)), return_exceptions=True)
        assert sum(isinstance(outcome, SearchError) for outcome in outcomes) == 1
        error = next(outcome for outcome in outcomes if isinstance(outcome, SearchError))
        assert error.code == "SEARCH_LOCAL_RATE_LIMITED"
        assert error.retry_after == 60
        now[0] += 60
        await limiter.acquire()

    asyncio.run(run())


def test_primary_and_fallback_both_count():
    class Primary:
        async def search(self, query):
            raise SearchError("SEARCH_UNAVAILABLE", "failed")

    class Fallback:
        async def search(self, query):
            return []

    async def run():
        limiter = SearchRateLimiter(1)
        engine = FallbackSearchEngine(RateLimitedSearchEngine(Primary(), limiter), RateLimitedSearchEngine(Fallback(), limiter))
        try:
            await engine.search(SearchQuery("test", 1))
        except SearchError as exc:
            assert exc.code == "SEARCH_LOCAL_RATE_LIMITED"
        else:
            raise AssertionError("fallback should be limited")

    asyncio.run(run())


def test_limit_is_shared_between_endpoints(monkeypatch):
    class Empty:
        async def search(self, query):
            return []

    async def run():
        limiter = SearchRateLimiter(1)
        engine = FallbackSearchEngine(RateLimitedSearchEngine(Empty(), limiter), None)
        monkeypatch.setattr(server, "_search_engine", engine)
        monkeypatch.setattr(server, "_http_client", object())

        class Pipeline:
            async def run(self, query):
                await engine.search(query)
                return [], []

        monkeypatch.setattr(server, "_pipeline", Pipeline())
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as client:
            assert (await client.post("/list", json={"q": "test"})).status_code == 200
            response = await client.post("/search", json={"q": "test"})
            assert response.status_code == 429
            assert response.json()["detail"]["code"] == "SEARCH_LOCAL_RATE_LIMITED"
            assert int(response.headers["retry-after"]) > 0

    asyncio.run(run())

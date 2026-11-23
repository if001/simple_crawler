from __future__ import annotations

import logging
import asyncio
import math
import time
from collections import deque
from typing import Sequence

import httpx

from .interfaces import SearchEngine
from .models import SearchQuery, SearchResult, TimeRange
from .url_utils import normalize_url

logger = logging.getLogger(__name__)


class SearchError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 502, retry_after: int | None = None):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.retry_after = retry_after


class SearchRateLimiter:
    """Limit search provider requests per process over a rolling minute."""

    def __init__(self, requests_per_minute: int):
        if requests_per_minute < 1:
            raise ValueError("SEARCH_REQUESTS_PER_MINUTE must be at least 1")
        self._limit = requests_per_minute
        self._requests: deque[float] = deque()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            now = time.monotonic()
            while self._requests and self._requests[0] <= now - 60:
                self._requests.popleft()
            if len(self._requests) >= self._limit:
                retry_after = max(1, math.ceil(60 - (now - self._requests[0])))
                raise SearchError("SEARCH_LOCAL_RATE_LIMITED", "Search request limit exceeded; retry later.", 429, retry_after)
            self._requests.append(now)


class RateLimitedSearchEngine:
    def __init__(self, engine: SearchEngine, limiter: SearchRateLimiter):
        self._engine = engine
        self._limiter = limiter

    async def search(self, query: SearchQuery) -> Sequence[SearchResult]:
        await self._limiter.acquire()
        return await self._engine.search(query)


class BraveSearchEngine:
    def __init__(self, client: httpx.AsyncClient, api_key: str):
        self._client = client
        self._api_key = api_key

    async def search(self, query: SearchQuery) -> Sequence[SearchResult]:
        params = {"q": query.q, "count": min(query.k, 20)}
        region = query.options.region
        if region and region.lower() != "wt-wt":
            parts = region.split("-")
            if len(parts) == 2 and len(parts[1]) == 2 and parts[1].isalpha():
                params["country"] = parts[1].upper()
        if query.options.language:
            params["search_lang"] = query.options.language
        freshness = {TimeRange.DAY: "pd", TimeRange.WEEK: "pw",
                     TimeRange.MONTH: "pm", TimeRange.YEAR: "py"}
        if query.options.time_range in freshness:
            params["freshness"] = freshness[query.options.time_range]
        try:
            response = await self._client.get(
                "https://api.search.brave.com/res/v1/web/search",
                params=params,
                headers={"X-Subscription-Token": self._api_key, "Accept": "application/json"},
                timeout=15.0,
            )
        except httpx.TimeoutException as exc:
            raise SearchError("SEARCH_TIMEOUT", "Brave search timed out.", 504) from exc
        except httpx.RequestError as exc:
            raise SearchError("SEARCH_UNAVAILABLE", "Brave search is unavailable.") from exc
        if response.status_code in (401, 403):
            raise SearchError("SEARCH_AUTH_ERROR", "Brave search authentication failed.")
        if response.status_code == 429:
            raise SearchError("SEARCH_RATE_LIMITED", "Brave search rate limit exceeded.", 503)
        if response.status_code != 200:
            raise SearchError("SEARCH_UNAVAILABLE", "Brave search returned an error.")
        try:
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("invalid response")
            if "query" not in data and "web" not in data:
                raise ValueError("missing search response")
            web = data.get("web")
            items = [] if web is None else web["results"]
            if not isinstance(items, list):
                raise ValueError("invalid results")
            results = []
            seen = set()
            for item in items:
                if not isinstance(item, dict):
                    raise ValueError("invalid result")
                url, title = item.get("url"), item.get("title")
                if not isinstance(url, str) or not isinstance(title, str) or not title:
                    continue
                url = normalize_url(url)
                if not url.startswith(("http://", "https://")) or url in seen:
                    continue
                seen.add(url)
                results.append(SearchResult(rank=len(results) + 1, title=title, url=url,
                    snippet=item.get("description"), published_date=item.get("page_age")))
            return results[:min(query.k, 20)]
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise SearchError("SEARCH_INVALID_RESPONSE", "Brave search returned an invalid response.") from exc


class FallbackSearchEngine:
    def __init__(self, primary: SearchEngine, fallback: SearchEngine | None):
        self._primary = primary
        self._fallback = fallback

    async def search(self, query: SearchQuery) -> Sequence[SearchResult]:
        try:
            return await self._primary.search(query)
        except SearchError as exc:
            if exc.code == "SEARCH_LOCAL_RATE_LIMITED":
                raise
            logger.warning("Primary search failed: %s", exc.code)
            if self._fallback is None:
                raise SearchError("SEARCH_UNAVAILABLE", "DuckDuckGo search failed and Brave fallback is not configured.") from exc
            return await self._fallback.search(query)

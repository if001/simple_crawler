from __future__ import annotations

import os
from typing import Optional, List

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
from dotenv import load_dotenv

from search_scrape.ddg_engine import DuckDuckGoHtmlSearchEngine
from search_scrape.search_engines import (
    BraveSearchEngine, FallbackSearchEngine, RateLimitedSearchEngine,
    SearchError, SearchRateLimiter,
)
from search_scrape.interfaces import SearchEngine
from search_scrape.fetchers import (
    DEFAULT_ACCEPT_LANGUAGE,
    DEFAULT_USER_AGENT,
    FetchPolicy,
    HttpxPageFetcher,
    BrowserPageFetcher,
    HybridFetcher,
)
from search_scrape.extractor import TrafilaturaHtmlCleaner, MarkdownifyConverter
from search_scrape.pipeline import SearchScrapePipeline, PipelineConfig
from search_scrape.concurrency import ConcurrencyConfig
from search_scrape.cache import NegativeCacheConfig
from search_scrape.models import (
    SearchQuery,
    SearchOptions,
    SearchResult,
    TimeRange,
    MarkdownDocument,
    ErrorType,
)
from logging import getLogger, basicConfig, INFO, WARNING

basicConfig(level=WARNING, format="[%(levelname)s](%(name)s): %(message)s", force=True)
logger = getLogger("search_scrape.main")
getLogger("search_scrape").setLevel(INFO)


# -----------------------
# Request / Response
# -----------------------


class ListRequest(BaseModel):
    q: str = Field(..., min_length=1)
    k: int = Field(5, ge=1, le=50)

    region: Optional[str] = Field(default="jp-jp", description="DuckDuckGo region (kl)")
    language: Optional[str] = Field(
        default=None, description="Language hint (engine-dependent)"
    )
    time_range: TimeRange = Field(default=TimeRange.ANY, description="any/d/w/m/y")


class PageRequest(BaseModel):
    urls: str = Field(..., min_length=1)


class SearchRequest(BaseModel):
    q: str = Field(..., min_length=1)
    k: int = Field(5, ge=1, le=50)

    # optional filters
    region: Optional[str] = Field(default="jp-jp", description="DuckDuckGo region (kl)")
    language: Optional[str] = Field(
        default=None, description="Language hint (engine-dependent)"
    )
    time_range: TimeRange = Field(default=TimeRange.ANY, description="any/d/w/m/y")

    # behavior flags
    enable_browser: bool = Field(
        default=True, description="Allow Playwright escalation for JS-required pages"
    )


class DocOut(BaseModel):
    url: str
    title: str
    markdown: str


class SearchResponse(BaseModel):
    query: str
    k: int
    docs: List[DocOut]


class PageErrorOut(BaseModel):
    url: str
    code: str
    status_code: int
    message: str


class PageResponse(BaseModel):
    docs: List[DocOut]
    errors: List[PageErrorOut] = Field(default_factory=list)


class ListResponse(BaseModel):
    query: str
    k: int
    results: List[SearchResult]


def _page_error_code(status: int) -> str:
    """Return a stable, machine-readable code for a page fetch failure."""
    codes = {
        400: "UPSTREAM_BAD_REQUEST",
        401: "UPSTREAM_AUTH_REQUIRED",
        403: "UPSTREAM_ACCESS_DENIED",
        404: "PAGE_NOT_FOUND",
        408: "UPSTREAM_TIMEOUT",
        429: "UPSTREAM_RATE_LIMITED",
        504: "UPSTREAM_TIMEOUT",
    }
    return codes.get(status, "PAGE_FETCH_FAILED")


def _page_error_status(errors: list[tuple[str, ErrorType]]) -> int:
    """Preserve an unambiguous HTTP status, otherwise use Bad Gateway."""
    statuses = {error.status for _, error in errors}
    if len(statuses) == 1:
        status = statuses.pop()
        if 400 <= status <= 599:
            return status
    return 502


# -----------------------
# App + Lifespan
# -----------------------

app = FastAPI(title="search-scrape-server")

# shared singletons
_http_client: httpx.AsyncClient | None = None
_pipeline: SearchScrapePipeline | None = None
_search_engine: SearchEngine | None = None
_browser_fetcher: BrowserPageFetcher | None = None


def _env_int(name: str, default: int) -> int:
    v = os.getenv(name)
    if v is None:
        return default
    try:
        return int(v)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "on"}


def _env_statuses(name: str, default: str) -> tuple[int, ...]:
    raw = os.getenv(name, default)
    if not raw.strip():
        return ()
    statuses: list[int] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            status = int(part)
        except ValueError:
            logger.warning("Invalid status code in %s: %r", name, part)
            continue
        if not 100 <= status <= 599:
            logger.warning("Out-of-range status code in %s: %r", name, part)
            continue
        statuses.append(status)
    return tuple(statuses)


def _build_fetch_policy() -> FetchPolicy:
    wait_until = os.getenv("BROWSER_WAIT_UNTIL", "domcontentloaded").strip().lower()
    if wait_until not in {"commit", "domcontentloaded", "load", "networkidle"}:
        logger.warning(
            "Invalid BROWSER_WAIT_UNTIL=%r; falling back to domcontentloaded",
            wait_until,
        )
        wait_until = "domcontentloaded"

    wait_selector = os.getenv("BROWSER_WAIT_SELECTOR", "article, main, [role='main']")
    return FetchPolicy(
        timeout_s=float(os.getenv("FETCH_TIMEOUT_S", "20.0")),
        require_html=True,
        min_html_chars=_env_int("MIN_HTML_CHARS", 2000),
        user_agent=os.getenv("USER_AGENT", "").strip() or DEFAULT_USER_AGENT,
        accept_language=os.getenv("ACCEPT_LANGUAGE", "").strip()
        or DEFAULT_ACCEPT_LANGUAGE,
        locale=os.getenv("BROWSER_LOCALE", "ja-JP").strip() or "ja-JP",
        browser_wait_until=wait_until,
        browser_network_idle_timeout_ms=_env_int(
            "BROWSER_NETWORK_IDLE_TIMEOUT_MS", 3000
        ),
        browser_wait_selector=wait_selector.strip() or None,
        browser_wait_selector_timeout_ms=_env_int(
            "BROWSER_WAIT_SELECTOR_TIMEOUT_MS", 2000
        ),
        browser_extra_wait_ms=_env_int("BROWSER_EXTRA_WAIT_MS", 250),
        browser_storage_state=os.getenv(
            "BROWSER_STATE_PATH", ".browser-state.json"
        ).strip()
        or None,
    )


def _build_cleaner() -> TrafilaturaHtmlCleaner:
    return TrafilaturaHtmlCleaner(
        include_links=_env_bool("EXTRACT_INCLUDE_LINKS", True)
    )


@app.on_event("startup")
async def startup() -> None:
    global _http_client, _pipeline, _search_engine, _browser_fetcher

    load_dotenv()

    _http_client = httpx.AsyncClient(max_redirects=5)

    key = os.getenv("BRAVE_SEARCH_API_KEY", "").strip()
    limiter = SearchRateLimiter(_env_int("SEARCH_REQUESTS_PER_MINUTE", 30))
    _search_engine = FallbackSearchEngine(
        RateLimitedSearchEngine(DuckDuckGoHtmlSearchEngine(_http_client), limiter),
        RateLimitedSearchEngine(BraveSearchEngine(_http_client, key), limiter) if key else None,
    )
    engine = _search_engine

    # Fetch policy (safety checks are inside fetchers.py)
    fetch_policy = _build_fetch_policy()
    http_fetcher = HttpxPageFetcher(_http_client, policy=fetch_policy)

    # The browser process is reused across requests; contexts are per fetch.
    _browser_fetcher = BrowserPageFetcher(policy=fetch_policy)
    hybrid_fetcher = HybridFetcher(http_fetcher, _browser_fetcher)

    cfg = PipelineConfig(
        concurrency=ConcurrencyConfig(
            global_concurrency=_env_int("GLOBAL_CONCURRENCY", 8),
            per_domain_concurrency=_env_int("PER_DOMAIN_CONCURRENCY", 2),
        ),
        min_html_chars_for_browser_escalation=_env_int(
            "MIN_HTML_CHARS_FOR_ESCALATION", 2000
        ),
        min_markdown_chars=_env_int("MIN_MARKDOWN_CHARS", 400),
        browser_escalation_statuses=_env_statuses(
            "BROWSER_ESCALATE_STATUSES", "403"
        ),
        negative_cache=NegativeCacheConfig(
            dir_path=os.getenv("NEG_CACHE_DIR", ".negcache"),
            ttl_seconds=_env_int("NEG_CACHE_TTL_S", 1800),
        ),
    )

    _pipeline = SearchScrapePipeline(
        engine=engine,
        fetcher=hybrid_fetcher,
        cleaner=_build_cleaner(),
        converter=MarkdownifyConverter(),
        config=cfg,
        post_processor=None,  # 将来拡張
    )


@app.on_event("shutdown")
async def shutdown() -> None:
    global _http_client, _search_engine, _browser_fetcher
    if _browser_fetcher is not None:
        await _browser_fetcher.close()
        _browser_fetcher = None
    if _http_client is not None:
        await _http_client.aclose()
        _http_client = None
    _search_engine = None


@app.exception_handler(SearchError)
async def search_error_handler(request, exc: SearchError):
    from fastapi.responses import JSONResponse
    headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after is not None else None
    return JSONResponse(status_code=exc.status_code, content={"detail": {"code": exc.code, "message": str(exc)}}, headers=headers)


@app.post("/list", response_model=ListResponse)
async def list(req: ListRequest) -> ListResponse:
    assert _pipeline is not None
    assert _http_client is not None
    assert _search_engine is not None
    engine = _search_engine

    query = SearchQuery(
        q=req.q,
        k=req.k or 5,
        options=SearchOptions(
            region=req.region,
            language=req.language,
            time_range=req.time_range,
        ),
    )
    results = await engine.search(query)
    return ListResponse(k=req.k, query=req.q, results=[v for v in results])


@app.post("/page", response_model=PageResponse)
async def page(req: PageRequest) -> PageResponse:
    assert _pipeline is not None
    assert _http_client is not None

    urls = [req.urls]
    if "," in req.urls:
        urls = req.urls.split(",")

    pipeline = _pipeline
    docs = []
    errors: list[tuple[str, ErrorType]] = []
    for url in urls:
        result = await pipeline.fetch_one(url)
        if isinstance(result, ErrorType):
            errors.append((url, result))
            logger.error("page fetch failed for %s: %s", url, result.message)
        else:
            docs.append(result)

    error_out = [
        PageErrorOut(
            url=url,
            code=_page_error_code(error.status),
            status_code=error.status,
            message=error.message,
        )
        for url, error in errors
    ]

    # 全件失敗のときだけ HTTP エラーにする。一部だけ失敗した場合は
    # 取得成功した docs と失敗した errors を両方返す（部分成功）。
    if errors and not docs:
        failed_count = len(errors)
        requested_count = len(urls)
        raise HTTPException(
            status_code=_page_error_status(errors),
            detail={
                "code": "PAGE_FETCH_FAILED",
                "message": (
                    f"Failed to fetch {failed_count} of {requested_count} requested "
                    "page(s)."
                ),
                "errors": [e.model_dump() for e in error_out],
            },
        )
    return PageResponse(
        docs=[DocOut(url=d.url, title=d.title, markdown=d.markdown) for d in docs],
        errors=error_out,
    )


@app.post("/search", response_model=SearchResponse)
async def search(req: SearchRequest) -> SearchResponse:
    """
    POST /search
    body: { "q": "...", "k": 5, ... }
    response: docs[].markdown
    """
    assert _pipeline is not None
    assert _http_client is not None

    # リクエストごとに Playwright 昇格をON/OFFできるようにする
    if req.enable_browser:
        pipeline = _pipeline
    else:
        # browserなしの HybridFetcher を作る（http clientは使い回し）
        # ※ pipeline内のnegative cache等は pipelineのインスタンスに紐づくので、
        # ここでは “browserを使わないfetcherだけ差し替え” を簡潔に行うため、
        # 既存pipelineの fetcher を直接差し替えず、別pipelineを都度作る（小規模なら十分）。
        assert _search_engine is not None
        engine = _search_engine
        fetch_policy = _build_fetch_policy()
        http_fetcher = HttpxPageFetcher(_http_client, policy=fetch_policy)
        hybrid_fetcher = HybridFetcher(http_fetcher, browser_fetcher=None)

        pipeline = SearchScrapePipeline(
            engine=engine,
            fetcher=hybrid_fetcher,
            cleaner=_build_cleaner(),
            converter=MarkdownifyConverter(),
            config=_pipeline._cfg,  # 既存設定を流用（軽量）
            post_processor=None,
        )

    query = SearchQuery(
        q=req.q,
        k=req.k or 5,
        options=SearchOptions(
            region=req.region,
            language=req.language,
            time_range=req.time_range,
        ),
    )

    result, errors = await pipeline.run(query)
    if not result:
        if not errors:
            return SearchResponse(query=req.q, k=req.k, docs=[])
        msg = "\n".join([v.message for v in errors])
        raise HTTPException(status_code=500, detail=msg)
    docs: List[MarkdownDocument] = result
    return SearchResponse(
        query=req.q,
        k=req.k,
        docs=[DocOut(url=d.url, title=d.title, markdown=d.markdown) for d in docs],
    )

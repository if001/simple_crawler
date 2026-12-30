from __future__ import annotations
import asyncio
from dataclasses import dataclass
from typing import Optional

from .interfaces import (
    SearchEngine,
    HtmlCleaner,
    HtmlToMarkdownConverter,
    MarkdownExtractor,
    DocumentPostProcessor,
)
from .extractor import HtmlMarkdownExtractor
from .models import MarkdownDocument, PageFetchResult, SearchQuery, ErrorType
from .url_utils import normalize_url, dedupe_urls

from .concurrency import ConcurrencyConfig, DomainLimiter
from .cache import NegativeCacheStore, NegativeCacheConfig
from .bot_detector import HttpBotDetector, BotDetectionConfig
from .fetchers import HybridFetcher

from logging import getLogger, basicConfig, INFO

basicConfig(format="%(name)s [%(levelname)s]: %(message)s")
logger = getLogger(__name__)

_JS_SHELL_MARKERS = (
    "javascript is disabled in this browser",
    "javascript is not available",
    "please enable javascript",
    "enable javascript and cookies",
    "enable javascript to continue",
    "you need to enable javascript",
    "this site requires javascript",
    "javascript is required to",
    "javascript must be enabled",
)

_HTTP_ERROR_MESSAGES = {
    400: "bad request",
    401: "authentication required",
    403: "access denied (upstream may be blocking automated access)",
    404: "not found",
    405: "method not allowed",
    408: "request timeout",
    410: "gone",
    429: "rate limited by upstream",
    500: "server error",
    502: "bad gateway",
    503: "service unavailable",
    504: "gateway timeout",
}


def _describe_status(status: int, *, bot_reason: Optional[str] = None) -> str:
    """Translate an upstream HTTP status into a human-readable error message."""
    if 400 <= status < 500:
        message = _HTTP_ERROR_MESSAGES.get(status, f"client error ({status})")
    else:
        message = _HTTP_ERROR_MESSAGES.get(status, f"upstream error ({status})")
    if bot_reason:
        message = f"{message} (bot detection: {bot_reason})"
    return message


@dataclass(frozen=True)
class PipelineConfig:
    concurrency: ConcurrencyConfig = ConcurrencyConfig(
        global_concurrency=6, per_domain_concurrency=2
    )

    # 200でも “中身が薄い” なら browser 昇格の候補
    min_html_chars_for_browser_escalation: int = 2_000

    # 抽出後のMarkdownが短い場合は browser 再取得の候補
    min_markdown_chars: int = 400

    # このステータス（403など）でHTTP取得に失敗した場合、Playwrightで再取得する
    browser_escalation_statuses: tuple[int, ...] = (403,)

    negative_cache: NegativeCacheConfig = NegativeCacheConfig(ttl_seconds=60 * 30)

    bot_detection: BotDetectionConfig = BotDetectionConfig()


class SearchScrapePipeline:
    def __init__(
        self,
        *,
        engine: SearchEngine,
        fetcher: HybridFetcher,  # ← HybridFetcherを前提に（HTTP/Browserを明示的に使う）
        extractor: Optional[MarkdownExtractor] = None,
        cleaner: Optional[HtmlCleaner] = None,
        converter: Optional[HtmlToMarkdownConverter] = None,
        config: PipelineConfig = PipelineConfig(),
        post_processor: Optional[DocumentPostProcessor] = None,
    ) -> None:
        self._engine = engine
        self._fetcher = fetcher
        if extractor is None:
            if cleaner is None or converter is None:
                raise ValueError(
                    "either extractor or both cleaner and converter must be provided"
                )
            extractor = HtmlMarkdownExtractor(cleaner, converter)
        self._extractor = extractor
        self._cfg = config
        self._post = post_processor

        self._limiter = DomainLimiter(config.concurrency)
        self._neg_cache = NegativeCacheStore(config.negative_cache)
        self._bot = HttpBotDetector(config.bot_detection)

    def _extract_content(self, html: str) -> tuple[str, str]:
        title, markdown = self._extractor.extract(html)
        return title, (markdown or "").strip()

    def _looks_like_js_shell(self, markdown: str) -> bool:
        lowered = markdown.lower()
        return any(marker in lowered for marker in _JS_SHELL_MARKERS)

    async def _fetch_by_browser(self, url: str) -> MarkdownDocument | ErrorType:
        logger.info(f"browser fetch: {url}")
        page = await self._fetcher.fetch_browser(url)
        # browserでも200以外ならキャッシュ
        if page.status_code != 200:
            logger.warning(f"browser not 200: {page.status_code}")
            bot_reason = self._bot.detect(page)
            self._neg_cache.put(
                url,
                page.status_code,
                f"browser_non_200:{page.status_code}",
            )
            return ErrorType(
                status=page.status_code if 400 <= page.status_code < 500 else 500,
                message=_describe_status(page.status_code, bot_reason=bot_reason),
            )

        ct2 = (page.content_type or "").lower()
        if ct2 and "text/html" not in ct2:
            logger.warning("browser non html")
            self._neg_cache.put(url, page.status_code, f"browser_non_html:{ct2}")
            return ErrorType(
                status=500, message=f"unsupported content type: {ct2}"
            )

        # browser結果もbot判定（HTTP段階ルールだがHTML本文は見れる）
        bot2 = self._bot.detect(page)
        if bot2 is not None:
            logger.warning(f"browser bot: {bot2}")
            self._neg_cache.put(
                url,
                403 if page.status_code == 200 else page.status_code,
                f"bot:{bot2}",
            )
            return ErrorType(
                status=403 if page.status_code == 200 else page.status_code,
                message=f"bot challenge detected (reason: {bot2})",
            )
        return page

    async def _fetch_browser_or_none(self, url: str) -> PageFetchResult | None:
        try:
            page = await self._fetch_by_browser(url)
        except Exception as e:
            logger.error(f"browser error: {e}")
            return None
        if isinstance(page, ErrorType):
            logger.warning(f"browser fallback failed: {page.message}")
            return None
        return page

    def _should_try_browser_for_status(self, page: PageFetchResult) -> bool:
        if page.status_code not in self._cfg.browser_escalation_statuses:
            return False
        ct = (page.content_type or "").lower()
        return not ct or "text/html" in ct or "application/xhtml" in ct

    async def fetch_one(self, url: str) -> MarkdownDocument | ErrorType:
        # 1) negative cache チェック（再アクセスしない）
        cached = self._neg_cache.get(url)
        if cached is not None:
            logger.warning(f"negative cache: {url} ({cached.reason})")
            return ErrorType(
                status=cached.status_code if 400 <= cached.status_code < 500 else 500,
                message=(
                    f"recently failed ({cached.reason}); "
                    "not retried while the negative cache is valid"
                ),
            )

        await self._limiter.acquire(url)
        try:
            # 2) まずHTTPで取得
            page = await self._fetcher.fetch_http(url)
            page_from_browser = False

            # 3) 403など、ブラウザで再取得すると改善し得るステータスは
            #    先にPlaywrightを試す（negative cacheにはまだ入れない）
            if page.status_code != 200 and self._should_try_browser_for_status(page):
                logger.info(
                    f"browser escalation for HTTP {page.status_code}: {url}"
                )
                browser_page = await self._fetch_browser_or_none(url)
                if browser_page is not None:
                    page = browser_page
                    page_from_browser = True

            # 4) 200以外は negative cache に入れて終了
            if page.status_code != 200:
                logger.warning(f"not200, {page.status_code}: {url}")
                bot_reason = self._bot.detect(page)
                self._neg_cache.put(
                    url, page.status_code, f"non_200:{page.status_code}"
                )
                return ErrorType(
                    status=(
                        page.status_code if 400 <= page.status_code < 500 else 500
                    ),
                    message=_describe_status(
                        page.status_code, bot_reason=bot_reason
                    ),
                )

            # 4) content-typeでHTML以外を除外（テキストのみ）
            ct = (page.content_type or "").lower()
            if "text/html" not in ct:
                logger.warning("content type not text/html")
                self._neg_cache.put(url, page.status_code, f"non_html:{ct}")
                return ErrorType(
                    status=500,
                    message=f"unsupported content type: {ct or 'unknown'}",
                )

            # 5) bot/challenge判定（HTTP段階）
            bot_reason = self._bot.detect(page)
            if bot_reason is not None:
                logger.warning(f"bot detect: {url}, {bot_reason}")
                if bot_reason != "challenge_page_200":
                    # bot扱いで “しばらく触らない”
                    self._neg_cache.put(
                        url,
                        403 if page.status_code == 200 else page.status_code,
                        f"bot:{bot_reason}",
                    )
                    return ErrorType(
                        status=403 if page.status_code == 200 else page.status_code,
                        message=f"bot challenge detected (reason: {bot_reason})",
                    )

            # 6) 本文抽出前の “薄いHTML” なら browser昇格（可能なら）
            if (
                not page_from_browser
                and len(page.html or "")
                < self._cfg.min_html_chars_for_browser_escalation
            ):
                try:
                    browser_page = await self._fetch_by_browser(url)
                except Exception as e:
                    logger.error(f"browser error: {e}")
                    browser_page = None

                if isinstance(browser_page, ErrorType):
                    return browser_page
                if browser_page is not None:
                    page = browser_page
                    page_from_browser = True

            # 7) 抽出 → markdown
            title, md_text = self._extract_content(page.html)
            if not md_text:
                logger.warning("empty markdown")
                return ErrorType(status=500, message="extract markdown error")

            logger.info(f"fetch {url}")
            if (
                not page_from_browser
                and len(md_text) < self._cfg.min_markdown_chars
            ):
                logger.warning(
                    f"md min chars {len(md_text)} < {self._cfg.min_markdown_chars}"
                )
                browser_page = await self._fetch_browser_or_none(url)
                if browser_page is not None:
                    page = browser_page
                    title, md_text = self._extract_content(page.html)
                    if not md_text:
                        logger.warning("empty markdown")
                        return ErrorType(
                            status=500, message="extract markdown error"
                        )

            if (
                len(md_text) < self._cfg.min_markdown_chars
                and self._looks_like_js_shell(md_text)
            ):
                logger.warning(f"javascript shell page: {url}")
                return ErrorType(
                    status=502,
                    message=(
                        "JavaScript is required, but browser rendering did not "
                        "produce usable content"
                    ),
                )

            return MarkdownDocument(
                url=page.final_url,
                title=title or page.final_url,
                markdown=md_text,
            )

        except Exception as e:
            # ネットワーク例外なども “しばらく触らない” に入れる運用が多い（要件の意図に沿う）
            # status_codeは擬似的に 0 とする
            logger.error(e)
            self._neg_cache.put(url, 0, f"exception:{type(e).__name__}")
            return ErrorType(status=500, message="internal server error")
        finally:
            await self._limiter.release(url)

    async def run(
        self, query: SearchQuery
    ) -> tuple[list[MarkdownDocument], list[ErrorType]]:
        results = await self._engine.search(query)

        urls = [normalize_url(r.url) for r in results]
        urls = [u for u in urls if u.startswith("http")]
        urls = dedupe_urls(urls)

        docs = await asyncio.gather(*[self.fetch_one(u) for u in urls])

        ok_list = []
        error_list = []
        for d in docs:
            if isinstance(d, ErrorType):
                error_list.append(d)
            else:
                if self._post:
                    out = await self._post.process(out)
                else:
                    out = d
                ok_list.append(out)
        return ok_list, error_list

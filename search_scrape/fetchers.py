from __future__ import annotations
import asyncio
import ipaddress
import logging
import socket
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import httpx

from .interfaces import HybridPageFetcher, PageFetcher
from .models import PageFetchResult
from .url_utils import (
    UrlSafetyPolicy,
    is_ip_literal,
    is_localhost,
    ip_is_blocked,
    normalize_url,
)
# from .fetchers import validate_url_safe

logger = logging.getLogger(__name__)


class UrlSafetyError(RuntimeError):
    pass


async def _resolve_host_ips(
    host: str,
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    # asyncio.getaddrinfo でDNS解決（テストでモックしやすい）
    infos = await asyncio.get_running_loop().getaddrinfo(
        host, None, type=socket.SOCK_STREAM
    )
    ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for fam, _, _, _, sockaddr in infos:
        if fam == socket.AF_INET:
            ips.append(ipaddress.ip_address(sockaddr[0]))
        elif fam == socket.AF_INET6:
            ips.append(ipaddress.ip_address(sockaddr[0]))
    return ips


async def validate_url_safe(url: str, policy: UrlSafetyPolicy) -> None:
    u = urllib.parse.urlsplit(url)
    scheme = (u.scheme or "").lower()
    if scheme not in policy.allowed_schemes:
        raise UrlSafetyError(f"scheme not allowed: {scheme}")

    host = u.hostname or ""
    if not host:
        raise UrlSafetyError("missing host")

    # localhost / IP直打ち拒否
    if is_localhost(host):
        raise UrlSafetyError("localhost is blocked")

    if is_ip_literal(host):
        raise UrlSafetyError("IP literal is blocked")

    # DNS解決後のIPレンジ拒否
    ips = await _resolve_host_ips(host)
    if not ips:
        raise UrlSafetyError("DNS resolution failed")

    for ip in ips:
        if ip_is_blocked(ip, policy):
            raise UrlSafetyError(f"resolved IP is blocked: {ip}")


DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"
)
DEFAULT_ACCEPT_LANGUAGE = "ja,en-US;q=0.9,en;q=0.8"


@dataclass(frozen=True)
class FetchPolicy:
    safety: UrlSafetyPolicy = UrlSafetyPolicy()
    timeout_s: float = 20.0
    # HTML以外は落とす（PDF等を弾く）
    require_html: bool = True
    # “昇格判定”で使う最低文字数（本文抽出前の粗い指標）
    min_html_chars: int = 2_000

    # Shared between the HTTP and browser fetchers so both see the same client.
    user_agent: str = DEFAULT_USER_AGENT
    accept_language: str = DEFAULT_ACCEPT_LANGUAGE
    locale: str = "ja-JP"

    # Browser rendering controls.  Longer waits improve SPA content quality at
    # the cost of a slower browser fallback.
    browser_wait_until: str = "domcontentloaded"
    browser_network_idle_timeout_ms: int = 3_000
    browser_wait_selector: Optional[str] = "article, main, [role='main']"
    browser_wait_selector_timeout_ms: int = 2_000
    browser_extra_wait_ms: int = 250

    # Optional Playwright storage-state JSON.  When set, cookies and
    # localStorage are loaded at startup and saved after each fetch.
    browser_storage_state: Optional[str] = None


class HttpxPageFetcher(PageFetcher):
    def __init__(
        self, client: httpx.AsyncClient, policy: FetchPolicy = FetchPolicy()
    ) -> None:
        self._client = client
        self._policy = policy

    async def fetch(self, url: str) -> PageFetchResult:
        url = normalize_url(url)
        await validate_url_safe(url, self._policy.safety)

        r = await self._client.get(
            url,
            follow_redirects=True,
            timeout=self._policy.timeout_s,
            headers={
                "User-Agent": self._policy.user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
                "Accept-Language": self._policy.accept_language,
                "Accept-Encoding": "gzip, deflate, br",
                "Connection": "keep-alive",
                "Upgrade-Insecure-Requests": "1",
            },
            # max_redirects=self._policy.safety.max_redirects,
        )

        content_type = r.headers.get("content-type")
        html = r.text if isinstance(r.text, str) else ""

        # HTML以外は扱わない（PDF等）→ status_codeはそのまま返し、content-typeで判断できるように
        # ここで例外にせず返して、pipelineで「非HTMLならネガティブキャッシュしてskip」できるようにする
        return PageFetchResult(
            requested_url=url,
            final_url=str(r.url),
            status_code=r.status_code,
            content_type=content_type,
            html=html,
        )


async def _block_heavy_resources(route, request) -> None:
    if request.resource_type in {"image", "media", "font"}:
        await route.abort()
    else:
        await route.continue_()


class BrowserPageFetcher(PageFetcher):
    """
    Playwrightでレンダリング後HTMLを取得。
    ブラウザとcontextはプロセス内で再利用し、取得ごとにpageだけ作り直す。
    browser_storage_state が指定されている場合はCookie等を永続化する。
    """

    def __init__(self, policy: FetchPolicy = FetchPolicy()) -> None:
        self._policy = policy
        self._playwright = None
        self._browser = None
        self._context = None
        self._lock = asyncio.Lock()
        self._state_lock = asyncio.Lock()
        state_path = self._policy.browser_storage_state
        self._state_path = Path(state_path).expanduser() if state_path else None

    async def _close_browser_locked(self) -> None:
        context, self._context = self._context, None
        browser, self._browser = self._browser, None
        playwright, self._playwright = self._playwright, None
        if context is not None:
            try:
                await context.close()
            except Exception:
                pass
        if browser is not None:
            try:
                await browser.close()
            except Exception:
                pass
        if playwright is not None:
            try:
                await playwright.stop()
            except Exception:
                pass

    async def _ensure_browser(self):
        if self._browser is not None and self._browser.is_connected():
            return self._browser

        async with self._lock:
            if self._browser is not None and self._browser.is_connected():
                return self._browser

            await self._close_browser_locked()
            try:
                from playwright.async_api import async_playwright
            except Exception as e:
                raise RuntimeError(
                    "playwright is not installed or import failed"
                ) from e

            playwright = await async_playwright().start()
            try:
                browser = await playwright.chromium.launch(headless=True)
            except Exception:
                await playwright.stop()
                raise
            self._playwright = playwright
            self._browser = browser
            return browser

    async def _ensure_context(self, browser):
        if self._context is not None:
            return self._context

        async with self._lock:
            if self._context is not None:
                return self._context

            options = {
                "user_agent": self._policy.user_agent,
                "locale": self._policy.locale,
                "viewport": {"width": 1366, "height": 768},
                "extra_http_headers": {
                    "Accept-Language": self._policy.accept_language
                },
            }
            if self._state_path is not None and self._state_path.is_file():
                try:
                    context = await browser.new_context(
                        storage_state=str(self._state_path), **options
                    )
                except Exception as e:
                    logger.warning(
                        "Failed to load browser storage state %s: %s",
                        self._state_path,
                        e,
                    )
                    context = await browser.new_context(**options)
            else:
                context = await browser.new_context(**options)
            self._context = context
            return context

    async def _save_storage_state(self, context=None) -> None:
        if self._state_path is None:
            return
        context = context or self._context
        if context is None:
            return
        async with self._state_lock:
            try:
                self._state_path.parent.mkdir(parents=True, exist_ok=True)
                await context.storage_state(path=str(self._state_path))
            except Exception as e:
                logger.warning(
                    "Failed to save browser storage state %s: %s",
                    self._state_path,
                    e,
                )

    async def close(self) -> None:
        async with self._lock:
            await self._save_storage_state(self._context)
            await self._close_browser_locked()

    async def _wait_for_content(self, page) -> None:
        timeout_ms = int(self._policy.timeout_s * 1000)

        if self._policy.browser_network_idle_timeout_ms > 0:
            try:
                await page.wait_for_load_state(
                    "networkidle",
                    timeout=min(
                        self._policy.browser_network_idle_timeout_ms, timeout_ms
                    ),
                )
            except Exception:
                pass

        if self._policy.browser_wait_selector:
            try:
                await page.wait_for_selector(
                    self._policy.browser_wait_selector,
                    state="attached",
                    timeout=min(
                        self._policy.browser_wait_selector_timeout_ms, timeout_ms
                    ),
                )
            except Exception:
                pass

        if self._policy.browser_extra_wait_ms > 0:
            await page.wait_for_timeout(self._policy.browser_extra_wait_ms)

    async def fetch(self, url: str) -> PageFetchResult:
        url = normalize_url(url)
        await validate_url_safe(url, self._policy.safety)

        browser = await self._ensure_browser()
        context = await self._ensure_context(browser)

        page = None
        try:
            page = await context.new_page()
            await page.route("**/*", _block_heavy_resources)

            resp = await page.goto(
                url,
                wait_until=self._policy.browser_wait_until,
                timeout=int(self._policy.timeout_s * 1000),
            )
            await self._wait_for_content(page)

            html = await page.content()
            final_url = page.url
            status = resp.status if resp else 0
            content_type = None
            if resp:
                try:
                    headers = await resp.all_headers()
                    content_type = headers.get("content-type")
                except Exception:
                    pass
        finally:
            if page is not None:
                try:
                    await page.close()
                except Exception:
                    pass
            await self._save_storage_state(context)

        if (
            self._policy.require_html
            and content_type
            and "text/html" not in content_type
        ):
            raise httpx.HTTPError(f"non-html content-type: {content_type}")

        return PageFetchResult(
            requested_url=url,
            final_url=final_url,
            status_code=status,
            content_type=content_type,
            html=html,
        )


class HybridFetcher(HybridPageFetcher):
    def __init__(
        self,
        http_fetcher: HttpxPageFetcher,
        browser_fetcher: Optional[BrowserPageFetcher] = None,
    ) -> None:
        self._http = http_fetcher
        self._browser = browser_fetcher

    async def fetch_http(self, url: str) -> PageFetchResult:
        return await self._http.fetch(url)

    async def fetch_browser(self, url: str) -> PageFetchResult:
        if not self._browser:
            raise RuntimeError("browser fetcher is not configured")
        return await self._browser.fetch(url)

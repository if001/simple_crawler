from __future__ import annotations

import re
from typing import Iterator, Optional

from bs4 import BeautifulSoup, Tag
from markdownify import markdownify as md

from .interfaces import HtmlCleaner, HtmlToMarkdownConverter, MarkdownExtractor

try:  # trafilatura is optional at import time so tests can still use the fallback
    import trafilatura
except Exception:  # pragma: no cover - exercised only when the dependency is absent
    trafilatura = None


# Tags that never contain useful article text.
_TAG_NOISE = (
    "script",
    "style",
    "noscript",
    "template",
    "svg",
    "canvas",
    "iframe",
    "object",
    "embed",
    "form",
    "button",
    "select",
    "nav",
    "footer",
    "aside",
)

# class / id tokens that usually indicate boilerplate.  Matching is token based
# (e.g. "ad-slot" -> {"ad", "slot"}) so words such as "download" are not
# accidentally removed like they were with the old substring selectors.
_NOISE_TOKENS = {
    "ad",
    "ads",
    "advert",
    "advertisement",
    "advertising",
    "sponsor",
    "sponsored",
    "banner",
    "cookie",
    "cookies",
    "consent",
    "gdpr",
    "comment",
    "comments",
    "disqus",
    "newsletter",
    "subscribe",
    "social",
    "share",
    "sharing",
    "related",
    "recommended",
}

_MEDIA_SELECTOR = "img, picture, video, audio, canvas, iframe, object, embed, svg"


def _class_id_tokens(tag: Tag) -> Iterator[str]:
    for attr in ("class", "id"):
        value = tag.get(attr)
        if not value:
            continue
        if isinstance(value, list):
            value = " ".join(str(v) for v in value)
        for token in re.split(r"[^a-z0-9]+", str(value).lower()):
            if token:
                yield token


def _strip_noise(soup: BeautifulSoup) -> None:
    for selector in _TAG_NOISE:
        for tag in soup.select(selector):
            tag.decompose()

    # Keep a <header> that belongs to an article/main region; site mastheads are noise.
    for tag in soup.select("header"):
        parent = tag.find_parent(["article", "main"]) or tag.find_parent(
            attrs={"role": "main"}
        )
        if parent is None:
            tag.decompose()

    for selector in ("[hidden]", "[aria-hidden='true']"):
        for tag in soup.select(selector):
            tag.decompose()

    for tag in soup.find_all(True):
        if tag.decomposed or tag.name in {"html", "body", "article", "main"}:
            continue
        if set(_class_id_tokens(tag)) & _NOISE_TOKENS:
            tag.decompose()


def _remove_media(soup: BeautifulSoup) -> None:
    for tag in soup.select(_MEDIA_SELECTOR):
        tag.decompose()
    # Keep figcaption text while dropping the figure wrapper and its images.
    for figure in soup.select("figure"):
        figure.unwrap()


def _unwrap_links(soup: BeautifulSoup) -> None:
    for a in soup.select("a"):
        a.unwrap()


def _extract_title(soup: BeautifulSoup) -> str:
    for selector in (
        "meta[property='og:title']",
        "meta[name='og:title']",
        "meta[name='twitter:title']",
    ):
        meta = soup.select_one(selector)
        if meta:
            content = (meta.get("content") or "").strip()
            if content:
                return content
    if soup.title:
        title = soup.title.get_text(strip=True)
        if title:
            return title
    h1 = soup.find("h1")
    if h1:
        return h1.get_text(" ", strip=True)
    return ""


def _content_score(node: Tag) -> float:
    text = node.get_text(" ", strip=True)
    if not text:
        return 0.0
    link_text = " ".join(
        a.get_text(" ", strip=True) for a in node.find_all("a")
    )
    paragraph_chars = sum(
        len(p.get_text(" ", strip=True))
        for p in node.find_all(["p", "pre", "blockquote"])
    )
    # List/table-heavy pages may have no <p>; use the total text as a fallback.
    if paragraph_chars < 40:
        paragraph_chars = len(text)
    return paragraph_chars - len(link_text) * 1.5


def _select_main(soup: BeautifulSoup) -> Optional[Tag]:
    candidates = soup.select("article, main, [role='main']")
    if not candidates:
        candidates = [soup.body] if soup.body else []
    if not candidates:
        return None
    return max(candidates, key=_content_score)


class SimpleHtmlCleaner(HtmlCleaner):
    """Heuristic fallback cleaner used when trafilatura cannot extract content."""

    def __init__(self, *, include_links: bool = True) -> None:
        self._include_links = include_links

    def clean(self, html: str) -> tuple[str, str]:
        soup = BeautifulSoup(html, "html.parser")
        title = _extract_title(soup)

        _strip_noise(soup)
        _remove_media(soup)
        if not self._include_links:
            _unwrap_links(soup)

        main = _select_main(soup)
        if not main:
            return title, ""

        return title, str(main)


class TrafilaturaHtmlCleaner(HtmlCleaner):
    """Main-content extractor backed by trafilatura, with a heuristic fallback."""

    def __init__(
        self,
        *,
        include_links: bool = True,
        include_tables: bool = True,
        fallback: Optional[HtmlCleaner] = None,
    ) -> None:
        self._include_links = include_links
        self._include_tables = include_tables
        self._fallback = fallback or SimpleHtmlCleaner(
            include_links=include_links
        )

    def clean(self, html: str) -> tuple[str, str]:
        title = _extract_title(BeautifulSoup(html, "html.parser"))

        content = None
        if trafilatura is not None:
            try:
                content = trafilatura.extract(
                    html,
                    output_format="html",
                    include_links=self._include_links,
                    include_images=False,
                    include_tables=self._include_tables,
                    include_comments=False,
                )
            except Exception:
                content = None

        if content and content.strip():
            return title, content
        return self._fallback.clean(html)


class HtmlMarkdownExtractor(MarkdownExtractor):
    """Adapter that preserves the legacy cleaner + converter pipeline."""

    def __init__(
        self,
        cleaner: HtmlCleaner,
        converter: HtmlToMarkdownConverter,
    ) -> None:
        self._cleaner = cleaner
        self._converter = converter

    def extract(self, html: str) -> tuple[str, str]:
        title, cleaned_html = self._cleaner.clean(html)
        if not cleaned_html:
            return title, ""
        return title, (self._converter.convert(cleaned_html) or "").strip()


class TrafilaturaMarkdownExtractor(MarkdownExtractor):
    """Return trafilatura's Markdown directly, with a heuristic HTML fallback."""

    def __init__(
        self,
        *,
        include_links: bool = True,
        include_tables: bool = True,
        fallback: Optional[MarkdownExtractor] = None,
    ) -> None:
        self._include_links = include_links
        self._include_tables = include_tables
        self._fallback = fallback or HtmlMarkdownExtractor(
            SimpleHtmlCleaner(include_links=include_links),
            MarkdownifyConverter(),
        )

    def extract(self, html: str) -> tuple[str, str]:
        title = _extract_title(BeautifulSoup(html, "html.parser"))

        markdown = None
        if trafilatura is not None:
            try:
                markdown = trafilatura.extract(
                    html,
                    output_format="markdown",
                    include_links=self._include_links,
                    include_images=False,
                    include_tables=self._include_tables,
                    include_comments=False,
                )
            except Exception:
                markdown = None

        if markdown and markdown.strip():
            return title, normalize_markdown(markdown)
        return self._fallback.extract(html)


class MarkdownifyConverter(HtmlToMarkdownConverter):
    def convert(self, html: str) -> str:
        return normalize_markdown(md(html, heading_style="ATX"))


_FENCE_PATTERN = re.compile(r"^\s*(`{3,}|~{3,})")


def normalize_markdown(text: str) -> str:
    """Normalize spacing outside fenced code blocks without altering code."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    out: list[str] = []
    fence = None
    for line in text.split("\n"):
        match = _FENCE_PATTERN.match(line)
        if match:
            marker = match.group(1)
            if fence is None:
                fence = marker
                out.append(line.rstrip())
                continue
            if marker[0] == fence[0] and len(marker) >= len(fence):
                fence = None
                out.append(line.rstrip())
                continue

        if fence is not None:
            out.append(line)
            continue

        line = line.rstrip()
        if not line:
            if out and out[-1] != "":
                out.append("")
            continue
        out.append(line)

    while out and out[-1] == "":
        out.pop()
    return "\n".join(out).strip()

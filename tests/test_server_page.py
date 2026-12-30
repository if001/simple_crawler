import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server
from search_scrape.models import ErrorType, MarkdownDocument


class FakePipeline:
    def __init__(self, results):
        self._results = iter(results)

    async def fetch_one(self, url: str):
        return next(self._results)


def test_page_returns_structured_error(monkeypatch):
    monkeypatch.setattr(
        server,
        "_pipeline",
        FakePipeline([ErrorType(status=404, message="bad request")]),
    )
    monkeypatch.setattr(server, "_http_client", SimpleNamespace())

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            server.page(server.PageRequest(urls="https://example.com/missing"))
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == {
        "code": "PAGE_FETCH_FAILED",
        "message": "Failed to fetch 1 of 1 requested page(s).",
        "errors": [
            {
                "url": "https://example.com/missing",
                "code": "PAGE_NOT_FOUND",
                "status_code": 404,
                "message": "bad request",
            }
        ],
    }


def test_page_returns_partial_success_with_errors(monkeypatch):
    monkeypatch.setattr(
        server,
        "_pipeline",
        FakePipeline(
            [
                MarkdownDocument(
                    url="https://example.com/ok",
                    title="OK",
                    markdown="content",
                ),
                ErrorType(status=429, message="rate limited by upstream"),
            ]
        ),
    )
    monkeypatch.setattr(server, "_http_client", SimpleNamespace())

    response = asyncio.run(
        server.page(
            server.PageRequest(
                urls="https://example.com/ok,https://example.com/rate-limited"
            )
        )
    )

    assert [doc.url for doc in response.docs] == ["https://example.com/ok"]
    assert len(response.errors) == 1
    error = response.errors[0]
    assert error.url == "https://example.com/rate-limited"
    assert error.code == "UPSTREAM_RATE_LIMITED"
    assert error.status_code == 429
    assert error.message == "rate limited by upstream"

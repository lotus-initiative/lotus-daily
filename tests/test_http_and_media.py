import sys
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
import requests

from daily_lotus import http_client
from daily_lotus.media import MediaItem, fetch_image, fetch_image_with_fallbacks, resolve_media_items
from daily_lotus.validation import MediaFetchError


class _FakeResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        content: bytes = b"",
        headers: dict[str, str] | None = None,
        json_payload: Any = None,
        json_error: Exception | None = None,
    ) -> None:
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}
        self._json_payload = json_payload
        self._json_error = json_error

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(response=cast(requests.Response, self))

    def json(self) -> Any:
        if self._json_error is not None:
            raise self._json_error
        return self._json_payload


def test_parse_retry_after_numeric_http_date_and_invalid() -> None:
    assert http_client.parse_retry_after(None) is None
    assert http_client.parse_retry_after("   ") is None
    assert http_client.parse_retry_after("nan") is None
    assert http_client.parse_retry_after("inf") is None
    assert http_client.parse_retry_after("not-a-date") is None
    assert http_client.parse_retry_after("-5") == 0.0
    assert http_client.parse_retry_after("12.5") == 12.5
    assert http_client.parse_retry_after("999", max_delay=30.0) == 30.0

    future_dt = datetime.now(tz=UTC) + timedelta(seconds=15)
    parsed = http_client.parse_retry_after(format_datetime(future_dt), max_delay=60.0)
    assert parsed is not None
    assert 5.0 <= parsed <= 16.0


def test_request_with_retry_respects_retry_after_and_fails_fast_on_404(monkeypatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(http_client.time, "sleep", sleeps.append)

    session = requests.Session()
    calls = 0

    def fake_request(method: str, url: str, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _FakeResponse(status_code=429, headers={"Retry-After": "4"})
        if calls == 2:
            return _FakeResponse(status_code=503)
        return _FakeResponse(status_code=200, content=b"ok")

    monkeypatch.setattr(session, "request", fake_request)
    resp = http_client.request_with_retry(
        "GET",
        "https://example.org/data",
        session=session,
        max_retries=3,
        retry_delay=1.0,
    )
    assert resp.content == b"ok"
    assert calls == 3
    assert sleeps == [4.0, 2.0]

    fast_fail_calls = 0

    def fail_404(method: str, url: str, **kwargs: Any) -> Any:
        nonlocal fast_fail_calls
        fast_fail_calls += 1
        return _FakeResponse(status_code=404)

    monkeypatch.setattr(session, "request", fail_404)
    with pytest.raises(requests.HTTPError):
        http_client.request_with_retry(
            "GET",
            "https://example.org/missing",
            session=session,
            max_retries=3,
            retry_delay=1.0,
        )
    assert fast_fail_calls == 1


def test_request_json_with_retry_handles_malformed_and_non_dict_json(monkeypatch) -> None:
    session = requests.Session()
    attempts = 0

    def flaky_json(method: str, url: str, **kwargs: Any) -> Any:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return _FakeResponse(status_code=200, json_error=ValueError("bad json"))
        if attempts == 2:
            return _FakeResponse(status_code=200, json_payload=["not", "a", "dict"])
        return _FakeResponse(status_code=200, json_payload={"ok": True})

    monkeypatch.setattr(session, "request", flaky_json)
    payload = http_client.request_json_with_retry(
        "https://example.org/api",
        session=session,
        max_retries=3,
        retry_delay=0.0,
    )
    assert payload == {"ok": True}
    assert attempts == 3

    def always_list(method: str, url: str, **kwargs: Any) -> Any:
        return _FakeResponse(status_code=200, json_payload=[1, 2])

    monkeypatch.setattr(session, "request", always_list)
    with pytest.raises(TypeError):
        http_client.request_json_with_retry("https://example.org/api", session=session, max_retries=2, retry_delay=0.0)


def test_fetch_image_rejects_empty_payload_and_corrupt_svg(monkeypatch) -> None:
    session = requests.Session()
    monkeypatch.setattr(
        session,
        "request",
        lambda *args, **kwargs: _FakeResponse(status_code=200, content=b"", headers={"Content-Type": "image/png"}),
    )
    with pytest.raises(MediaFetchError):
        fetch_image("https://example.org/empty.png", max_retries=1, retry_delay=0.0, session=session)

    monkeypatch.setattr(
        session,
        "request",
        lambda *args, **kwargs: _FakeResponse(
            status_code=200,
            content=b"<svg>corrupt</svg>",
            headers={"Content-Type": "image/svg+xml"},
        ),
    )

    def broken_svg2png(*, bytestring: bytes, write_to: Any) -> None:
        raise ValueError("bad")

    monkeypatch.setitem(sys.modules, "cairosvg", SimpleNamespace(svg2png=broken_svg2png))
    with pytest.raises(MediaFetchError):
        fetch_image("https://example.org/bad.svg", max_retries=1, retry_delay=0.0, session=session)


def test_fetch_image_with_fallbacks_switches_toolkit_and_enforces_limits(monkeypatch) -> None:
    seen_urls: list[str] = []
    session = requests.Session()

    def fake_request(method: str, url: str, **kwargs: Any) -> Any:
        seen_urls.append(url)
        if "toolkit=cdk" in url:
            return _FakeResponse(status_code=500)
        return _FakeResponse(status_code=200, content=b"PNGDATA", headers={"Content-Type": "image/png"})

    monkeypatch.setattr(session, "request", fake_request)
    data, mime = fetch_image_with_fallbacks(
        [
            "https://dev.api.naturalproducts.net/latest/depict/2D?smiles=CC&toolkit=cdk",
            "https://dev.api.naturalproducts.net/latest/depict/2D?smiles=CC&toolkit=rdkit",
        ],
        max_retries=1,
        retry_delay=0.0,
        session=session,
    )
    assert data == b"PNGDATA"
    assert mime == "image/png"
    assert len(seen_urls) == 2

    with pytest.raises(ValueError):
        fetch_image_with_fallbacks([])

    with pytest.raises(ValueError):
        resolve_media_items(
            [MediaItem(url="u1"), MediaItem(url="u2")],
            max_alt_text_length=10,
            max_items=1,
        )

    resolved = resolve_media_items(
        [MediaItem(url="https://example.org/a.png", alt_text="   spaced description   ")],
        max_alt_text_length=6,
        max_items=4,
        fetcher=lambda url, **kw: (b"IMG", "image/png"),
    )
    assert len(resolved) == 1
    assert resolved[0].alt_text == "spaced"

"""Fetcher redirect SSRF tests using a local httpx mock transport."""

from __future__ import annotations

import time
from contextlib import nullcontext
from types import SimpleNamespace

import httpx
import pytest

from app.services import fetcher as fetcher_service
from app.services.fetcher import FetchError, fetch_binary, fetch_url


def test_redirect_to_loopback_is_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure we do not follow redirects into blocked addresses.

    We patch httpx.Client so the first response is a redirect to 127.0.0.1;
    validation on the next hop must raise before any private request.
    """

    class FakeClient:
        def __init__(self, *args, **kwargs):
            self._step = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url: str, **kwargs):
            # First call may be robots.txt — allow miss
            if url.endswith("robots.txt"):
                return httpx.Response(404, request=httpx.Request("GET", url))
            if self._step == 0:
                self._step += 1
                return httpx.Response(
                    302,
                    headers={"Location": "http://127.0.0.1/secret"},
                    request=httpx.Request("GET", url),
                )
            # Should never be called for private IP after SSRF check
            raise AssertionError(f"fetcher attempted private request: {url}")

    monkeypatch.setattr("app.services.fetcher.httpx.Client", FakeClient)

    with pytest.raises(FetchError) as exc:
        # Use a public host that passes initial SSRF; redirect target is blocked
        fetch_url(
            "https://example.com/start",
            timeout_seconds=10,
            max_response_bytes=1_000_000,
        )
    assert exc.value.code == "blocked_address"


@pytest.mark.parametrize("fetcher", [fetch_url, fetch_binary], ids=["text", "binary"])
def test_fetchers_enforce_one_total_body_deadline(monkeypatch: pytest.MonkeyPatch, fetcher) -> None:
    clock = [0.0]
    monkeypatch.setattr(time, "perf_counter", lambda: clock[0])
    monkeypatch.setattr(
        fetcher_service,
        "validate_url_for_fetch",
        lambda raw_url, **kwargs: SimpleNamespace(url=raw_url),
    )

    class SlowBody(httpx.SyncByteStream):
        def __iter__(self):
            yield b"first"
            clock[0] += 1.1
            yield b"second"

    response = httpx.Response(
        200,
        headers={"content-type": "text/plain"},
        stream=SlowBody(),
        request=httpx.Request("GET", "https://example.com"),
    )
    monkeypatch.setattr(
        fetcher_service,
        "_pinned_stream",
        lambda *args, **kwargs: nullcontext(response),
    )

    with pytest.raises(FetchError) as exc:
        fetcher(
            "https://example.com",
            timeout_seconds=1,
            max_response_bytes=1_000_000,
        )

    assert exc.value.code == "read_timeout"


@pytest.mark.parametrize("fetcher", [fetch_url, fetch_binary], ids=["text", "binary"])
def test_fetchers_reject_body_that_finishes_after_deadline(
    monkeypatch: pytest.MonkeyPatch, fetcher
) -> None:
    clock = [0.0]
    monkeypatch.setattr(time, "perf_counter", lambda: clock[0])
    monkeypatch.setattr(
        fetcher_service,
        "validate_url_for_fetch",
        lambda raw_url, **kwargs: SimpleNamespace(url=raw_url),
    )

    class LateEofBody(httpx.SyncByteStream):
        def __iter__(self):
            yield b"first"
            clock[0] += 1.1

    response = httpx.Response(
        200,
        headers={"content-type": "text/plain"},
        stream=LateEofBody(),
        request=httpx.Request("GET", "https://example.com"),
    )
    monkeypatch.setattr(
        fetcher_service,
        "_pinned_stream",
        lambda *args, **kwargs: nullcontext(response),
    )

    with pytest.raises(FetchError) as exc:
        fetcher(
            "https://example.com",
            timeout_seconds=1,
            max_response_bytes=1_000_000,
        )

    assert exc.value.code == "read_timeout"


def test_redirect_validator_blocks_hop_before_it_is_requested(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller policy (e.g. standard ports only) applies to every hop.

    The first response redirects cross-origin to :8443; the validator
    rejects it, so that URL must never be requested.
    """
    monkeypatch.setattr(
        fetcher_service,
        "validate_url_for_fetch",
        lambda raw_url, **kwargs: SimpleNamespace(url=raw_url),
    )
    requested: list[str] = []

    def fake_pinned_stream(url, **kwargs):
        requested.append(url)
        return nullcontext(
            httpx.Response(
                302,
                headers={"Location": "https://cdn.example.net:8443/app.css"},
                request=httpx.Request("GET", url),
            )
        )

    monkeypatch.setattr(fetcher_service, "_pinned_stream", fake_pinned_stream)

    with pytest.raises(FetchError) as exc:
        fetch_binary(
            "https://cdn.example.net/app.css",
            timeout_seconds=10,
            max_response_bytes=1_000_000,
            redirect_validator=lambda hop: ":8443" not in hop,
        )
    assert exc.value.code == "redirect_blocked"
    assert requested == ["https://cdn.example.net/app.css"]


def test_max_redirects(monkeypatch: pytest.MonkeyPatch) -> None:
    class LoopClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url: str, **kwargs):
            if url.endswith("robots.txt"):
                return httpx.Response(404, request=httpx.Request("GET", url))
            return httpx.Response(
                302,
                headers={"Location": "https://example.com/next"},
                request=httpx.Request("GET", url),
            )

    monkeypatch.setattr("app.services.fetcher.httpx.Client", LoopClient)

    with pytest.raises(FetchError) as exc:
        fetch_url(
            "https://example.com/start",
            timeout_seconds=10,
            max_response_bytes=1_000_000,
        )
    assert exc.value.code == "redirect_limit"

"""Comprehensive P2 unit tests: HttpTransport pooling/SSRF/redaction/breaker, connector hardening,
batched SQLite/Firestore state parity, SIGTERM handling, and LLM singleton clients.

All tests are 100% offline using httpx.MockTransport and stubbed OpenAI/Firestore clients.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import signal
import socket
import threading
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from importlib import metadata as importlib_metadata
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest

from regektai import agent_verifier, prep_generator, verifier
from regektai.cli import cmd_run
from regektai.config import LLMVerifierConfig, RegektConfig, save_config
from regektai.crawler import BoardTarget, MAX_DETAIL_FETCH_ERRORS, fetch_board_jobs
from regektai.firestore_store import FIRESTORE_BATCH_LIMIT, FirestoreStateStore
from regektai.form_extractor import ExtractedForm, FormField, extract_application_form
from regektai.google_jobs import _robots_allows, search_google_jobs
from regektai.http_transport import (
    DEFAULT_BREAKER_COOLDOWN_SECONDS,
    DEFAULT_BREAKER_FAILURE_THRESHOLD,
    MAX_RESPONSE_BYTES,
    CircuitBreakerOpenError,
    HttpStatusError,
    HttpTransport,
    HttpTransportError,
    ResponseTooLargeError,
    SSRFBlockedError,
    UnexpectedContentTypeError,
    build_user_agent,
    get_package_version,
    is_public_ip,
    redact_url_secrets,
    validate_outbound_url,
)
from regektai.models import JobCandidate, RawATSJob
from regektai.profile import CandidateProfile
from regektai.self_hosted import fetch_netflix_jobs
from regektai.sitemap_careers import fetch_sitemap_careers_jobs, is_same_or_subdomain_url
from regektai.store import SQLiteStateStore, is_company_in_applied_set, make_job_fingerprint
from regektai.web_search import search_direct_company_jobs


def _public_dns_resolver(host: str, port: int) -> list[Any]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


def _make_mock_transport(
    handler: Any,
    *,
    resolver: Any = _public_dns_resolver,
    **kwargs: Any,
) -> HttpTransport:
    return HttpTransport(
        transport=httpx.MockTransport(handler),
        resolver=resolver,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# 1. pyproject.toml promotion, dynamic USER_AGENT, and pooling defaults
# ---------------------------------------------------------------------------


def test_pyproject_promotes_httpx_and_bumps_version_and_dynamic_user_agent(monkeypatch) -> None:
    pyproject = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject["project"]
    assert project["version"] == "0.3.0"
    assert any(dep.startswith("httpx") for dep in project["dependencies"])

    monkeypatch.setattr(importlib_metadata, "version", lambda _name: "0.3.0")
    assert get_package_version() == "0.3.0"
    assert build_user_agent() == "RegektAI/0.3.0 (+https://github.com/RegektAI)"

    def _not_found(_name: str) -> str:
        raise importlib_metadata.PackageNotFoundError("regektai")

    monkeypatch.setattr(importlib_metadata, "version", _not_found)
    assert get_package_version() == "0.3.0"


def test_http_transport_default_pooling_limits_timeout_tls_and_host_semaphores() -> None:
    with HttpTransport() as transport:
        assert transport.limits.max_connections == 96
        assert transport.limits.max_keepalive_connections == 64
        assert transport.timeout.connect == 5.0
        assert transport.timeout.read == 12.0
        assert transport.timeout.write == 10.0
        assert transport.timeout.pool == 15.0
        assert transport._client.follow_redirects is False
        # Verify production httpx transport actually receives the 96 / 64 pool limits
        pool = transport._client._transport._pool  # type: ignore[attr-defined]
        assert pool._max_connections == 96
        assert pool._max_keepalive_connections == 64
        # Host concurrency defaults & overrides
        assert transport.default_host_concurrency == 16
        assert transport.host_concurrency_overrides["apply.workable.com"] == 4
        assert transport.host_concurrency_overrides["api.smartrecruiters.com"] == 12


def test_host_concurrency_semaphore_enforces_override_limit() -> None:
    lock = threading.Lock()
    in_flight = 0
    max_observed = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal in_flight, max_observed
        with lock:
            in_flight += 1
            max_observed = max(max_observed, in_flight)
        time.sleep(0.02)
        with lock:
            in_flight -= 1
        return httpx.Response(200, json={"ok": True})

    with _make_mock_transport(
        handler,
        host_concurrency_overrides={"apply.workable.com": 2},
    ) as transport:
        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = [
                pool.submit(transport.get_json, f"https://apply.workable.com/api/v2/accounts/x/jobs/{i}")
                for i in range(8)
            ]
            for f in futs:
                assert f.result() == {"ok": True}

    assert max_observed <= 2


# ---------------------------------------------------------------------------
# 2. Retry-After backoff, half-open circuit breaker, and HTML interstitials
# ---------------------------------------------------------------------------


def test_retry_after_and_exponential_jittered_backoff() -> None:
    sleeps: list[float] = []
    calls = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "3"}, text="rate limited")
        if calls == 2:
            return httpx.Response(503, text="service unavailable")
        return httpx.Response(200, json={"status": "recovered"})

    with _make_mock_transport(
        handler,
        max_retries=2,
        base_retry_delay=0.5,
        max_retry_delay=15.0,
        sleep_fn=sleeps.append,
        rng=random.Random(42),
    ) as transport:
        data = transport.get_json("https://api.ashbyhq.com/posting-api/job-board/acme")

    assert data == {"status": "recovered"}
    assert calls == 3
    assert transport.retry_count == 2
    assert sleeps[0] == 3.0
    # Attempt index 1 -> base = 0.5 * 2^1 = 1.0 -> jittered in [0.5, 1.0]
    assert 0.5 <= sleeps[1] <= 1.0

    # Oversized Retry-After is clamped to max_retry_delay
    clamped_sleeps: list[float] = []
    c2 = 0

    def huge_retry_after(_req: httpx.Request) -> httpx.Response:
        nonlocal c2
        c2 += 1
        if c2 == 1:
            return httpx.Response(429, headers={"Retry-After": "86400"}, text="too many")
        return httpx.Response(200, json={"ok": True})

    with _make_mock_transport(
        huge_retry_after,
        max_retries=1,
        max_retry_delay=15.0,
        sleep_fn=clamped_sleeps.append,
    ) as transport2:
        assert transport2.get_json("https://api.ashbyhq.com/posting-api/job-board/acme") == {"ok": True}
    assert clamped_sleeps == [15.0]


def test_half_open_circuit_breaker_trips_at_12_and_recovers_after_45s() -> None:
    now = [1000.0]
    mode = ["fail"]
    transport_calls = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal transport_calls
        transport_calls += 1
        if mode[0] == "not_found":
            return httpx.Response(404, text="not found")
        if mode[0] == "fail":
            return httpx.Response(503, text="overloaded")
        return httpx.Response(200, json={"ok": True})

    with _make_mock_transport(
        handler,
        max_retries=1,
        breaker_failure_threshold=DEFAULT_BREAKER_FAILURE_THRESHOLD,
        breaker_cooldown_seconds=DEFAULT_BREAKER_COOLDOWN_SECONDS,
        sleep_fn=lambda _s: None,
        monotonic_fn=lambda: now[0],
    ) as transport:
        # 404 responses on individual boards must NEVER trip the shared-host breaker
        mode[0] = "not_found"
        for i in range(15):
            with pytest.raises(HttpStatusError) as exc_info:
                transport.get_json(f"https://api.ashbyhq.com/posting-api/job-board/missing-{i}")
            assert exc_info.value.status_code == 404

        # 12 consecutive post-retry 503 failures trip the breaker
        mode[0] = "fail"
        for i in range(12):
            with pytest.raises(HttpStatusError):
                transport.get_json(f"https://api.ashbyhq.com/posting-api/job-board/b-{i}")

        calls_when_tripped = transport_calls
        # Within 45s cooldown -> CircuitBreakerOpenError without touching underlying transport
        now[0] += 20.0
        with pytest.raises(CircuitBreakerOpenError):
            transport.get_json("https://api.ashbyhq.com/posting-api/job-board/blocked")
        assert transport_calls == calls_when_tripped

        # After 45s cooldown -> half-open probe fails -> re-opens for another 45s
        now[0] += 30.0
        with pytest.raises(HttpStatusError):
            transport.get_json("https://api.ashbyhq.com/posting-api/job-board/probe-fail")
        assert transport_calls == calls_when_tripped + 1

        now[0] += 10.0
        with pytest.raises(CircuitBreakerOpenError):
            transport.get_json("https://api.ashbyhq.com/posting-api/job-board/reopened")

        # After another 45s cooldown -> half-open probe succeeds -> breaker closes
        now[0] += 46.0
        mode[0] = "ok"
        assert transport.get_json("https://api.ashbyhq.com/posting-api/job-board/probe-ok") == {"ok": True}
        assert transport.get_json("https://api.ashbyhq.com/posting-api/job-board/normal") == {"ok": True}


def test_html_interstitial_rejected_for_json_and_xml_while_non_strict_content_types_pass() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path == "/cf-html-json":
            return httpx.Response(200, headers={"Content-Type": "text/html; charset=utf-8"}, text="<html>Cloudflare</html>")
        if path == "/cf-plain-html":
            return httpx.Response(200, headers={"Content-Type": "text/plain"}, text="<!DOCTYPE html><html>WAF</html>")
        if path == "/plain-json":
            return httpx.Response(200, headers={"Content-Type": "text/plain; charset=utf-8"}, text='{"jobs": []}')
        if path == "/cf-html-xml":
            return httpx.Response(200, headers={"Content-Type": "text/html"}, text="<html>Bot check</html>")
        if path == "/plain-xml":
            return httpx.Response(200, headers={"Content-Type": "text/plain"}, text="<rss><channel></channel></rss>")
        return httpx.Response(404)

    with _make_mock_transport(handler) as transport:
        with pytest.raises(UnexpectedContentTypeError):
            transport.get_json("https://boards-api.greenhouse.io/cf-html-json")
        with pytest.raises(UnexpectedContentTypeError):
            transport.get_json("https://boards-api.greenhouse.io/cf-plain-html")
        assert transport.get_json("https://boards-api.greenhouse.io/plain-json") == {"jobs": []}

        with pytest.raises(UnexpectedContentTypeError):
            transport.get_text("https://acme.teamtailor.com/cf-html-xml", expected_kind="xml")
        assert "<rss>" in transport.get_text("https://acme.teamtailor.com/plain-xml", expected_kind="xml")


# ---------------------------------------------------------------------------
# 3. SSRF blocking, manual redirects, header stripping, 5 MiB cap, redaction
# ---------------------------------------------------------------------------


def test_ssrf_blocks_schemes_private_ips_metadata_ipv6_mapped_and_mixed_dns() -> None:
    assert is_public_ip("93.184.216.34") is True
    assert is_public_ip("2606:2800:220:1:248:1893:25c8:1946") is True
    for blocked_ip in (
        "127.0.0.1",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.10",
        "169.254.169.254",
        "224.0.0.1",
        "0.0.0.0",
        "::1",
        "fe80::1",
        "fc00::1",
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
        "::ffff:10.0.0.5",
    ):
        assert is_public_ip(blocked_ip) is False, f"Expected {blocked_ip} to be blocked"

    called = False

    def should_never_run(_req: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, text="should not reach")

    with _make_mock_transport(should_never_run) as transport:
        for bad_url in (
            "http://api.ashbyhq.com/jobs",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "https://127.0.0.1/admin",
            "https://10.0.0.5/internal",
            "https://172.16.0.1/internal",
            "https://192.168.1.1/router",
            "https://169.254.169.254/latest/meta-data/",
            "https://[::1]/local",
            "https://[::ffff:127.0.0.1]/mapped-loopback",
            "https://[::ffff:169.254.169.254]/mapped-metadata",
        ):
            with pytest.raises(SSRFBlockedError):
                transport.get(bad_url)

    assert called is False

    # Mixed DNS result (1 public IP + 1 IPv6-mapped metadata IP) MUST be blocked
    def mixed_resolver(_host: str, port: int) -> list[Any]:
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:169.254.169.254", port, 0, 0)),
        ]

    with _make_mock_transport(should_never_run, resolver=mixed_resolver) as transport_mixed:
        with pytest.raises(SSRFBlockedError):
            transport_mixed.get("https://rebind.example.com/jobs")
    assert called is False


def test_manual_redirects_enforce_ssrf_hop_cap_and_strip_cross_origin_auth_headers() -> None:
    seen_headers: dict[str, dict[str, str]] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        seen_headers[url] = {k.lower(): v for k, v in req.headers.items()}
        if url == "https://origin-a.example/start-cross":
            return httpx.Response(302, headers={"Location": "https://origin-b.example/dest"})
        if url == "https://origin-b.example/dest":
            return httpx.Response(200, text="cross-origin-ok")
        if url == "https://origin-a.example/start-same":
            return httpx.Response(302, headers={"Location": "/same-dest"})
        if url == "https://origin-a.example/same-dest":
            return httpx.Response(200, text="same-origin-ok")
        if url == "https://origin-a.example/to-metadata":
            return httpx.Response(302, headers={"Location": "https://169.254.169.254/latest/meta-data/"})
        if url == "https://origin-a.example/to-http":
            return httpx.Response(301, headers={"Location": "http://origin-b.example/insecure"})
        if url.startswith("https://origin-a.example/hop/"):
            idx = int(url.rsplit("/", 1)[-1])
            return httpx.Response(302, headers={"Location": f"https://origin-a.example/hop/{idx + 1}"})
        return httpx.Response(404)

    sensitive = {
        "Authorization": "Bearer secret-token",
        "X-API-KEY": "serper-secret",
        "X-Subscription-Token": "brave-secret",
        "X-Safe-Header": "keep-me",
    }

    with _make_mock_transport(handler) as transport:
        # Cross-origin redirect strips Authorization, X-API-KEY, X-Subscription-Token
        resp = transport.get("https://origin-a.example/start-cross", headers=sensitive)
        assert resp.text == "cross-origin-ok"
        dest_hdrs = seen_headers["https://origin-b.example/dest"]
        assert "authorization" not in dest_hdrs
        assert "x-api-key" not in dest_hdrs
        assert "x-subscription-token" not in dest_hdrs
        assert dest_hdrs.get("x-safe-header") == "keep-me"

        # Same-origin redirect retains auth headers
        resp_same = transport.get("https://origin-a.example/start-same", headers=sensitive)
        assert resp_same.text == "same-origin-ok"
        same_hdrs = seen_headers["https://origin-a.example/same-dest"]
        assert same_hdrs.get("authorization") == "Bearer secret-token"
        assert same_hdrs.get("x-api-key") == "serper-secret"

        # Redirect to GCP metadata or HTTP downgrade blocked
        with pytest.raises(SSRFBlockedError):
            transport.get("https://origin-a.example/to-metadata")
        with pytest.raises(SSRFBlockedError):
            transport.get("https://origin-a.example/to-http")

        # Redirect loop (>5 hops) rejected
        with pytest.raises(HttpTransportError, match="Too many redirects"):
            transport.get("https://origin-a.example/hop/0")


def test_malformed_urls_and_redirect_locations_raise_ssrf_without_wedging_half_open_probe() -> None:
    # 1. Malformed IPv6 / invalid port URLs must raise SSRFBlockedError (never raw ValueError) and scrub secrets
    for bad_url in (
        "https://[::invalid]/foo",
        "https://example.com:99999/foo",
        "https://example.com:abc/foo",
        "https://example.com:0/foo",
        "https://[::invalid]/foo?api_key=TOPSECRET_VAL",
    ):
        with pytest.raises(SSRFBlockedError) as exc_info:
            validate_outbound_url(bad_url, resolver=_public_dns_resolver)
        assert "TOPSECRET_VAL" not in str(exc_info.value)

    # 2. crawler.py:fetch_board_jobs handles malformed slug URLs gracefully without crashing crawl_boards
    bad_board = BoardTarget(company="BadSlugCo", ats="pinpoint", slug="[::invalid]", vertical="ai_startup")
    with _make_mock_transport(lambda _r: httpx.Response(200, json={"data": []})) as t_bad:
        jobs, err = fetch_board_jobs(bad_board, transport=t_bad)
    assert jobs == []
    assert err is not None
    assert "BadSlugCo" in err

    # 3. Malformed redirect Location headers and unexpected exceptions during a half-open probe
    #    must NEVER wedge state.half_open_in_flight = True.
    now = [2000.0]
    mode = ["fail"]

    def handler(req: httpx.Request) -> httpx.Response:
        if mode[0] == "fail":
            return httpx.Response(503, text="overloaded")
        if mode[0] == "bad_ipv6_redirect":
            return httpx.Response(302, headers={"Location": "https://[::invalid]/evil?api_key=REDIRECT_SECRET"})
        if mode[0] == "bad_port_redirect":
            return httpx.Response(302, headers={"Location": "https://example.com:99999/badport"})
        if mode[0] == "unexpected_exc":
            raise RuntimeError("unexpected transport crash")
        return httpx.Response(200, json={"recovered": True})

    with _make_mock_transport(
        handler,
        max_retries=0,
        breaker_failure_threshold=2,
        breaker_cooldown_seconds=45.0,
        sleep_fn=lambda _s: None,
        monotonic_fn=lambda: now[0],
    ) as transport:
        # Trip the breaker with 2 transient 503 failures
        for _ in range(2):
            with pytest.raises(HttpStatusError):
                transport.get_json("https://probe-host.example/jobs")

        # Advance past 45s cooldown -> next request runs as a half-open probe (is_probe=True)
        now[0] += 50.0
        mode[0] = "bad_ipv6_redirect"
        with pytest.raises(SSRFBlockedError) as exc_redir:
            transport.get_json("https://probe-host.example/jobs")
        assert "REDIRECT_SECRET" not in str(exc_redir.value)
        assert transport._host_breakers["probe-host.example"].half_open_in_flight is False

        # Another probe hitting an invalid port Location also raises SSRFBlockedError and releases probe lock
        mode[0] = "bad_port_redirect"
        with pytest.raises(SSRFBlockedError):
            transport.get_json("https://probe-host.example/jobs")
        assert transport._host_breakers["probe-host.example"].half_open_in_flight is False

        # Another probe raising an arbitrary unexpected exception still releases half_open_in_flight via finally
        mode[0] = "unexpected_exc"
        with pytest.raises(RuntimeError, match="unexpected transport crash"):
            transport.get_json("https://probe-host.example/jobs")
        assert transport._host_breakers["probe-host.example"].half_open_in_flight is False

        # Immediately following healthy probe succeeds and closes the breaker
        mode[0] = "ok"
        assert transport.get_json("https://probe-host.example/jobs") == {"recovered": True}
        assert transport._host_breakers["probe-host.example"].opened_at is None
        assert transport._host_breakers["probe-host.example"].half_open_in_flight is False


def test_retry_backoff_interrupted_immediately_by_shutdown_event() -> None:
    shutdown_event = threading.Event()
    calls = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, headers={"Retry-After": "15"}, text="slow down")

    timer = threading.Timer(0.05, shutdown_event.set)
    timer.start()
    started = time.monotonic()
    try:
        # Uses default sleep_fn (time.sleep) + real shutdown_event -> waits via shutdown_event.wait(delay)
        with _make_mock_transport(
            handler,
            max_retries=2,
            max_retry_delay=15.0,
            shutdown_event=shutdown_event,
        ) as transport:
            with pytest.raises(HttpTransportError, match="cancelled due to shutdown"):
                transport.get("https://api.ashbyhq.com/posting-api/job-board/slow")
    finally:
        timer.cancel()

    elapsed = time.monotonic() - started
    assert elapsed < 1.0, f"Retry backoff was not interrupted by shutdown_event (took {elapsed:.2f}s)"
    assert calls == 1


def test_5mib_response_body_cap_blocks_content_length_and_streamed_oversize() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/huge-header":
            return httpx.Response(
                200,
                headers={"Content-Length": str(MAX_RESPONSE_BYTES + 1)},
                content=b"small",
            )
        if req.url.path == "/huge-stream":
            # Stream >5 MiB without Content-Length header
            class _OverCapStream(httpx.SyncByteStream):
                def __iter__(self):
                    chunk = b"x" * (1024 * 1024)
                    for _ in range(6):
                        yield chunk

            return httpx.Response(200, stream=_OverCapStream())
        if req.url.path == "/exact-cap":
            return httpx.Response(200, content=b"a" * MAX_RESPONSE_BYTES)
        return httpx.Response(404)

    with _make_mock_transport(handler) as transport:
        with pytest.raises(ResponseTooLargeError):
            transport.get("https://cdn.example.com/huge-header")
        with pytest.raises(ResponseTooLargeError):
            transport.get("https://cdn.example.com/huge-stream")
        ok = transport.get("https://cdn.example.com/exact-cap")
        assert len(ok.content) == MAX_RESPONSE_BYTES


def test_query_secret_redaction_and_serpapi_error_scrubbing(monkeypatch) -> None:
    secret = "serp_live_super_secret_999"
    raw_url = f"https://serpapi.com/search.json?engine=google_jobs&q=python&api_key={secret}&token=tok123&key=k456&monkey=keep"
    redacted = redact_url_secrets(raw_url)
    assert secret not in redacted
    assert "tok123" not in redacted
    assert "k456" not in redacted
    assert "api_key=REDACTED" in redacted
    assert "token=REDACTED" in redacted
    assert "key=REDACTED" in redacted
    assert "monkey=keep" in redacted

    monkeypatch.setenv("SERPAPI_API_KEY", secret)

    def fail_serpapi(req: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text=f"Forbidden for {req.url}")

    with _make_mock_transport(fail_serpapi, max_retries=0) as transport:
        jobs, err = search_google_jobs(queries=(("AI Engineer", "London, UK"),), transport=transport)

    assert jobs == []
    assert err is not None
    assert secret not in err
    assert "api_key=REDACTED" in err

    # _robots_allows routes through HttpTransport and fails closed on SSRFBlockedError
    with _make_mock_transport(lambda _r: httpx.Response(200, text="User-agent: *\nAllow: /")) as t_ok:
        assert _robots_allows("https://169.254.169.254/jobs/1", transport=t_ok) is False


# ---------------------------------------------------------------------------
# 4. Connector hardening: SmartRecruiters canonical URL, 3-error abort,
#    sitemap .co.uk lock, form_extractor/self_hosted/web_search via HttpTransport
# ---------------------------------------------------------------------------


def test_smartrecruiters_uses_canonical_detail_url_and_aborts_after_3_detail_errors() -> None:
    requested_urls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        requested_urls.append(url)
        if "postings?limit=100&offset=0" in url:
            return httpx.Response(
                200,
                json={
                    "totalFound": 6,
                    "content": [
                        {
                            "id": f"job-{i}",
                            "name": f"AI Engineer {i}",
                            "location": {"city": "London", "country": "gb"},
                            # Malicious untrusted ref MUST be completely ignored!
                            "ref": "https://169.254.169.254/latest/meta-data/iam/security-credentials/",
                        }
                        for i in range(6)
                    ],
                },
            )
        if url.endswith("/postings/job-0"):
            return httpx.Response(
                200,
                json={
                    "postingUrl": "https://jobs.smartrecruiters.com/Wise/job-0",
                    "jobAd": {"sections": {"jobDescription": {"text": "<p>Python and LLMs</p>"}}},
                },
            )
        # Subsequent detail calls fail with 404 -> should abort after MAX_DETAIL_FETCH_ERRORS (3)
        return httpx.Response(404, text="missing")

    board = BoardTarget(company="Wise", ats="smartrecruiters", slug="Wise", vertical="ai_startup")
    with _make_mock_transport(handler, max_retries=0) as transport:
        jobs, err = fetch_board_jobs(board, transport=transport)

    assert err is None
    assert len(jobs) == 6
    assert "Python and LLMs" in jobs[0].jd_text
    # Zero requests sent to untrusted ref URL
    assert not any("169.254.169.254" in u for u in requested_urls)
    detail_urls = [u for u in requested_urls if "/postings/job-" in u]
    # 1 successful detail fetch (job-0) + 3 failed detail fetches (job-1, job-2, job-3), then aborted!
    assert len(detail_urls) == 1 + MAX_DETAIL_FETCH_ERRORS
    assert detail_urls == [
        f"https://api.smartrecruiters.com/v1/companies/Wise/postings/job-{i}"
        for i in range(4)
    ]


@pytest.mark.parametrize("ats_kind", ["workable", "rippling", "bamboohr"])
def test_paginated_detail_connectors_abort_after_3_detail_errors(ats_kind: str) -> None:
    detail_calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal detail_calls
        url = str(req.url)
        if ats_kind == "workable":
            if "/api/v3/accounts/" in url:
                return httpx.Response(
                    200,
                    json={
                        "results": [
                            {
                                "title": f"Software Engineer {i}",
                                "shortcode": f"SC{i}",
                                "locations": [{"city": "London", "country": "United Kingdom"}],
                            }
                            for i in range(8)
                        ]
                    },
                )
            detail_calls += 1
            return httpx.Response(404, text="gone")

        if ats_kind == "rippling":
            if url.endswith("/jobs"):
                return httpx.Response(
                    200,
                    json=[
                        {
                            "uuid": f"u-{i}",
                            "name": f"Software Engineer {i}",
                            "workLocation": {"label": "London, UK"},
                        }
                        for i in range(8)
                    ],
                )
            detail_calls += 1
            return httpx.Response(404, text="gone")

        if url.endswith("/careers/list"):
            return httpx.Response(
                200,
                json={
                    "result": [
                        {
                            "id": str(i),
                            "jobOpeningName": f"Software Engineer {i}",
                            "location": {"city": "London", "country": "United Kingdom"},
                        }
                        for i in range(8)
                    ]
                },
            )
        detail_calls += 1
        return httpx.Response(404, text="gone")

    board = BoardTarget(company="TestCo", ats=ats_kind, slug="testco", vertical="ai_startup")  # type: ignore[arg-type]
    with _make_mock_transport(handler, max_retries=0) as transport:
        jobs, err = fetch_board_jobs(board, transport=transport)

    assert err is None
    assert len(jobs) == 8
    assert detail_calls == MAX_DETAIL_FETCH_ERRORS


def test_sitemap_careers_locks_to_exact_host_or_subdomain_blocking_co_uk_bypass() -> None:
    assert is_same_or_subdomain_url("https://acme.co.uk/careers/ai-eng", "acme.co.uk") is True
    assert is_same_or_subdomain_url("https://www.acme.co.uk/careers/ai-eng", "acme.co.uk") is True
    assert is_same_or_subdomain_url("https://careers.acme.co.uk/jobs/ai-eng", "www.acme.co.uk") is True
    # Cross-domain .co.uk PSL siblings, suffix spoof, HTTP, and schemeless URLs MUST be rejected
    assert is_same_or_subdomain_url("https://evil.co.uk/careers/ai-eng", "acme.co.uk") is False
    assert is_same_or_subdomain_url("https://notacme.co.uk/careers/ai-eng", "acme.co.uk") is False
    assert is_same_or_subdomain_url("http://acme.co.uk/careers/ai-eng", "acme.co.uk") is False
    assert is_same_or_subdomain_url("acme.co.uk/careers/ai-eng", "acme.co.uk") is False

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    fetched: list[str] = []

    root_sitemap = f"""<?xml version="1.0" encoding="UTF-8"?>
    <sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <sitemap><loc>https://evil.co.uk/sitemap-careers.xml</loc></sitemap>
      <sitemap><loc>evil.co.uk/sitemap-schemeless.xml</loc></sitemap>
      <sitemap><loc>https://careers.acme.co.uk/sitemap-careers.xml</loc></sitemap>
    </sitemapindex>"""

    child_sitemap = f"""<?xml version="1.0" encoding="UTF-8"?>
    <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <url><loc>https://evil.co.uk/careers/spoofed-role</loc><lastmod>{today}</lastmod></url>
      <url><loc>acme.co.uk/careers/missing-scheme</loc><lastmod>{today}</lastmod></url>
      <url><loc>http://acme.co.uk/careers/insecure-http</loc><lastmod>{today}</lastmod></url>
      <url><loc>https://www.acme.co.uk/careers/ai-engineer</loc><lastmod>{today}</lastmod></url>
    </urlset>"""

    valid_html = (
        "<html><body><h1>AI Engineer</h1><p>"
        + ("London hybrid engineering role building Python, TypeScript, React, and LLM workflows. " * 6)
        + "</p></body></html>"
    )

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        fetched.append(url)
        if url == "https://acme.co.uk/sitemap.xml":
            return httpx.Response(200, headers={"Content-Type": "application/xml"}, text=root_sitemap)
        if url == "https://careers.acme.co.uk/sitemap-careers.xml":
            return httpx.Response(200, headers={"Content-Type": "application/xml"}, text=child_sitemap)
        if url == "https://www.acme.co.uk/careers/ai-engineer":
            return httpx.Response(200, headers={"Content-Type": "text/html"}, text=valid_html)
        return httpx.Response(404)

    with _make_mock_transport(handler) as transport:
        jobs, err = fetch_sitemap_careers_jobs(
            company="Acme UK",
            domain="acme.co.uk",
            vertical="ai_startup",
            transport=transport,
        )

    assert err is None
    assert [j.url for j in jobs] == ["https://www.acme.co.uk/careers/ai-engineer"]
    assert not any("evil.co.uk" in u for u in fetched)
    assert not any("missing-scheme" in u for u in fetched)
    assert not any("insecure-http" in u for u in fetched)


def test_form_extractor_self_hosted_and_web_search_route_through_http_transport(monkeypatch) -> None:
    seen_hosts: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_hosts.append(req.url.host)
        url = str(req.url)
        if url == "https://startup.example.com/careers/ai":
            return httpx.Response(
                200,
                text='<html><body><iframe src="https://boards.greenhouse.io/startup/jobs/42"></iframe></body></html>',
            )
        if url == "https://boards-api.greenhouse.io/v1/boards/startup/jobs/42?questions=true":
            return httpx.Response(
                200,
                json={"questions": [{"label": "Why Startup?", "required": True, "fields": [{"type": "textarea"}]}]},
            )
        if "explore.jobs.netflix.net/api/apply/v2/jobs" in url:
            return httpx.Response(
                200,
                json={
                    "positions": [
                        {
                            "id": "101",
                            "name": "Software Engineer",
                            "locations": ["London, United Kingdom"],
                            "canonicalPositionUrl": "https://explore.jobs.netflix.net/careers/job/101",
                            "job_description": "<p>Python</p>",
                        }
                    ]
                },
            )
        if "api.search.brave.com" in url:
            return httpx.Response(
                200,
                json={
                    "web": {
                        "results": [
                            {
                                "title": "AI Engineer",
                                "url": "https://tinyai.co.uk/careers/ai-engineer",
                                "description": "London Python role",
                            }
                        ]
                    }
                },
            )
        if url == "https://tinyai.co.uk/careers/ai-engineer":
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            return httpx.Response(
                200,
                text=(
                    f'<html><head><script type="application/ld+json">'
                    f'{{"@type":"JobPosting","title":"AI Engineer","datePosted":"{today}",'
                    f'"hiringOrganization":{{"name":"TinyAI"}},'
                    f'"jobLocation":{{"address":{{"addressLocality":"London","addressCountry":"UK"}}}},'
                    f'"description":"Build Python, TypeScript, FastAPI, React, PostgreSQL, and LLM workflows in London."}}'
                    f"</script></head><body><form><input name='email'/></form></body></html>"
                ),
            )
        return httpx.Response(404)

    with _make_mock_transport(handler) as transport:
        # 1. form_extractor (including recursive iframe delegation + SSRF protection)
        form = extract_application_form("https://startup.example.com/careers/ai", transport=transport)
        assert form.platform == "greenhouse"
        assert [f.label for f in form.screening_fields] == ["Why Startup?"]

        blocked_form = extract_application_form("https://169.254.169.254/latest/meta-data/", transport=transport)
        assert blocked_form.status == "error"
        assert "Blocked non-global IP" in blocked_form.note

        # 2. self_hosted
        nflx, nflx_err = fetch_netflix_jobs(transport=transport)
        assert nflx_err is None
        assert len(nflx) == 1

        # 3. web_search
        monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "fake-brave-key")
        monkeypatch.delenv("SERPER_API_KEY", raising=False)
        ws_jobs, ws_err = search_direct_company_jobs(
            queries=("q1",),
            pages_per_query=1,
            request_delay_s=0.0,
            transport=transport,
        )
        assert ws_err is None
        assert len(ws_jobs) == 1
        assert ws_jobs[0].company == "TinyAI"

    assert "startup.example.com" in seen_hosts
    assert "boards-api.greenhouse.io" in seen_hosts
    assert "explore.jobs.netflix.net" in seen_hosts
    assert "api.search.brave.com" in seen_hosts


# ---------------------------------------------------------------------------
# 5. Batched Firestore/SQLite parity and N+1 read storm elimination
# ---------------------------------------------------------------------------


class _InstrumentedFirestore:
    """In-memory Firestore fake implementing stream(), get_all(), and batch() with RPC counters."""

    def __init__(self) -> None:
        self._cols: dict[str, _InstrumentedFirestore._Col] = {}
        self.counts: dict[str, int] = {
            "single_get": 0,
            "single_set": 0,
            "stream": 0,
            "get_all_calls": 0,
            "get_all_refs": 0,
            "batch_commits": 0,
            "batch_ops": 0,
        }

    class _Snap:
        def __init__(self, doc_id: str, data: dict[str, Any] | None) -> None:
            self.id = doc_id
            self._data = data
            self.exists = data is not None

        def to_dict(self) -> dict[str, Any] | None:
            return dict(self._data) if self._data is not None else None

    class _Query:
        def __init__(self, root: "_InstrumentedFirestore", docs: dict[str, dict[str, Any]], filters: list[tuple[str, Any]]) -> None:
            self._root = root
            self._docs = docs
            self._filters = filters

        def where(self, field: str | None = None, _op: str | None = None, value: Any = None, *, filter: Any = None) -> "_InstrumentedFirestore._Query":  # noqa: A002
            if filter is not None:
                return _InstrumentedFirestore._Query(self._root, self._docs, [*self._filters, (filter.field_path, filter.value)])
            return _InstrumentedFirestore._Query(self._root, self._docs, [*self._filters, (str(field), value)])

        def limit(self, _n: int) -> "_InstrumentedFirestore._Query":
            return self

        def stream(self):
            self._root.counts["stream"] += 1
            for doc_id, data in list(self._docs.items()):
                if all(data.get(f) == v for f, v in self._filters):
                    yield _InstrumentedFirestore._Snap(doc_id, data)

    class _DocRef:
        def __init__(self, root: "_InstrumentedFirestore", docs: dict[str, dict[str, Any]], doc_id: str) -> None:
            self._root = root
            self._docs = docs
            self._doc_id = doc_id

        def get(self) -> "_InstrumentedFirestore._Snap":
            self._root.counts["single_get"] += 1
            return _InstrumentedFirestore._Snap(self._doc_id, self._docs.get(self._doc_id))

        def set(self, data: dict[str, Any], merge: bool = False) -> None:
            self._root.counts["single_set"] += 1
            self._apply_set(data, merge=merge)

        def _apply_set(self, data: dict[str, Any], merge: bool = False) -> None:
            if merge and self._doc_id in self._docs:
                self._docs[self._doc_id].update(data)
            else:
                self._docs[self._doc_id] = dict(data)

        def delete(self) -> None:
            self._docs.pop(self._doc_id, None)

    class _Col:
        def __init__(self, root: "_InstrumentedFirestore") -> None:
            self._root = root
            self._docs: dict[str, dict[str, Any]] = {}

        def document(self, doc_id: str) -> "_InstrumentedFirestore._DocRef":
            return _InstrumentedFirestore._DocRef(self._root, self._docs, doc_id)

        def where(self, field: str | None = None, op: str | None = None, value: Any = None, *, filter: Any = None) -> "_InstrumentedFirestore._Query":  # noqa: A002
            return _InstrumentedFirestore._Query(self._root, self._docs, []).where(field, op, value, filter=filter)

        def stream(self):
            self._root.counts["stream"] += 1
            for doc_id, data in list(self._docs.items()):
                yield _InstrumentedFirestore._Snap(doc_id, data)

    class _Batch:
        def __init__(self, root: "_InstrumentedFirestore") -> None:
            self._root = root
            self._ops: list[tuple[str, _InstrumentedFirestore._DocRef, dict[str, Any] | None, bool]] = []

        def set(self, doc_ref: "_InstrumentedFirestore._DocRef", data: dict[str, Any], merge: bool = False) -> None:
            self._ops.append(("set", doc_ref, data, merge))

        def delete(self, doc_ref: "_InstrumentedFirestore._DocRef") -> None:
            self._ops.append(("delete", doc_ref, None, False))

        def commit(self) -> None:
            assert len(self._ops) <= FIRESTORE_BATCH_LIMIT, f"Firestore batch exceeded 500 ops: {len(self._ops)}"
            self._root.counts["batch_commits"] += 1
            self._root.counts["batch_ops"] += len(self._ops)
            for kind, ref, data, merge in self._ops:
                if kind == "set" and data is not None:
                    ref._apply_set(data, merge=merge)
                elif kind == "delete":
                    ref.delete()
            self._ops.clear()

    def collection(self, name: str) -> "_InstrumentedFirestore._Col":
        return self._cols.setdefault(name, _InstrumentedFirestore._Col(self))

    def get_all(self, doc_refs: list["_InstrumentedFirestore._DocRef"]) -> list["_InstrumentedFirestore._Snap"]:
        assert len(doc_refs) <= FIRESTORE_BATCH_LIMIT, f"get_all chunk exceeded 500: {len(doc_refs)}"
        self.counts["get_all_calls"] += 1
        self.counts["get_all_refs"] += len(doc_refs)
        return [_InstrumentedFirestore._Snap(r._doc_id, r._docs.get(r._doc_id)) for r in doc_refs]

    def batch(self) -> "_InstrumentedFirestore._Batch":
        return _InstrumentedFirestore._Batch(self)


def test_batched_store_methods_parity_and_500_op_chunking(tmp_path: Path) -> None:
    sql_store = SQLiteStateStore(tmp_path / "parity.db")
    fake_db = _InstrumentedFirestore()
    fs_store = FirestoreStateStore(client=fake_db, collection_prefix="regektai")

    # 1. Applied companies prefetch & unified in-memory substring matching
    for st in (sql_store, fs_store):
        st.mark_company_applied("Sierra Technologies Ltd", source="gmail")
        st.mark_company_applied("Granola AI", source="gmail")

    sql_applied = sql_store.get_applied_companies()
    fs_applied = fs_store.get_applied_companies()
    assert sql_applied == fs_applied == {"sierra", "granola ai"}
    assert is_company_in_applied_set("Sierra AI UK", fs_applied) is True
    assert is_company_in_applied_set("Granola", fs_applied) is True
    assert is_company_in_applied_set("Completely New Startup", fs_applied) is False

    # 2. record_seen_jobs_batch & get_seen_fingerprints chunking (>500 items -> 2 batches)
    seen_items = [
        {
            "fingerprint": f"fp-{i:04d}",
            "url": f"https://jobs.ashbyhq.com/co-{i}/role-{i}",
            "company": f"Co {i}",
            "title": "AI Engineer",
            "adjusted_score": 80.0,
            "verdict": "APPLY_PRIORITY",
            "sent_in_email": i < 10,
            "sent_day_uk": "2026-12-12",
        }
        for i in range(550)
    ]
    fake_db.counts["single_set"] = 0
    fake_db.counts["single_get"] = 0
    sql_store.record_seen_jobs_batch(seen_items)
    fs_store.record_seen_jobs_batch(seen_items)

    assert fake_db.counts["single_set"] == 0
    assert fake_db.counts["batch_commits"] == 2
    assert fake_db.counts["batch_ops"] == 550

    query_fps = [f"fp-{i:04d}" for i in range(0, 620)]
    sql_found = sql_store.get_seen_fingerprints(query_fps)
    fs_found = fs_store.get_seen_fingerprints(query_fps)
    assert sql_found == fs_found == {f"fp-{i:04d}" for i in range(550)}
    assert fake_db.counts["single_get"] == 0
    assert fake_db.counts["get_all_calls"] == 2

    # 3. enqueue_overflow_jobs_batch preserves insert-if-absent semantics
    sql_store.enqueue_overflow_job("fp-existing", {"company": "Original", "title": "Eng", "url": "https://a/1", "adjusted_score": 90.0})
    fs_store.enqueue_overflow_job("fp-existing", {"company": "Original", "title": "Eng", "url": "https://a/1", "adjusted_score": 90.0})

    batch_overflow = [
        ("fp-existing", {"company": "OverwriteAttempt", "title": "Eng", "url": "https://a/1", "adjusted_score": 50.0}),
        ("fp-new-1", {"company": "NewCo 1", "title": "AI Eng", "url": "https://a/2", "adjusted_score": 85.0}),
        ("fp-new-2", {"company": "NewCo 2", "title": "AI Eng", "url": "https://a/3", "adjusted_score": 84.0}),
    ]
    batch_commits_before = fake_db.counts["batch_commits"]
    sql_store.enqueue_overflow_jobs_batch(batch_overflow)
    fs_store.enqueue_overflow_jobs_batch(batch_overflow)

    assert fake_db.counts["batch_commits"] == batch_commits_before + 1
    sql_pending = {r["fingerprint"]: r["company"] for r in sql_store.list_pending_overflow(limit=10)}
    fs_pending = {r["fingerprint"]: r["company"] for r in fs_store.list_pending_overflow(limit=10)}
    assert sql_pending == fs_pending == {
        "fp-existing": "Original",
        "fp-new-1": "NewCo 1",
        "fp-new-2": "NewCo 2",
    }


@pytest.mark.parametrize("order_mode", ["reversed", "shuffled", "shuffled_empty_snap_id"])
def test_firestore_out_of_order_get_all_preserves_seen_and_overflow_semantics(order_mode: str) -> None:
    """Firestore Client.get_all() does not guarantee order; verify no data loss or status overwrite."""

    class _OutOfOrderFirestore(_InstrumentedFirestore):
        def get_all(self, doc_refs: list["_InstrumentedFirestore._DocRef"]) -> list["_InstrumentedFirestore._Snap"]:
            snaps = super().get_all(doc_refs)
            if order_mode == "reversed":
                snaps = list(reversed(snaps))
            else:
                rng = random.Random(1337)
                snaps = list(snaps)
                rng.shuffle(snaps)
            if order_mode == "shuffled_empty_snap_id":
                # Simulate a snapshot whose .id is empty, exercising the snap.to_dict()['fingerprint'] fallback
                snaps = [_InstrumentedFirestore._Snap("", s._data) for s in snaps]
            return snaps

    fake_db = _OutOfOrderFirestore()
    fs_store = FirestoreStateStore(client=fake_db, collection_prefix="regektai")

    # 1. get_seen_fingerprints must return exact matches even when get_all() returns snapshots out of order
    seen_existing = ["fp-seen-0", "fp-seen-2", "fp-seen-4", "fp-seen-7"]
    fs_store.record_seen_jobs_batch(
        [
            {
                "fingerprint": fp,
                "url": f"https://jobs.ashbyhq.com/co/{fp}",
                "company": f"Co {fp}",
                "title": "AI Engineer",
                "adjusted_score": 82.0,
                "verdict": "APPLY_PRIORITY",
                "sent_in_email": True,
                "sent_day_uk": "2026-12-12",
            }
            for fp in seen_existing
        ]
    )
    query_fps = [f"fp-seen-{i}" for i in range(10)]
    assert fs_store.get_seen_fingerprints(query_fps) == set(seen_existing)

    # 2. enqueue_overflow_jobs_batch must NOT drop brand-new jobs or overwrite sent/poison/pending docs
    fs_store.enqueue_overflow_job(
        "fp-sent",
        {"company": "SentCo", "title": "AI Eng", "url": "https://a/sent", "adjusted_score": 91.0},
    )
    fs_store.mark_overflow_sent(["fp-sent"], day_uk="2026-12-11")

    fs_store.enqueue_overflow_job(
        "fp-poison",
        {"company": "BadCo", "title": "Bad", "url": "https://a/bad", "adjusted_score": 88.0},
    )
    fs_store.mark_overflow_status(["fp-poison"], status="poison", day_uk="2026-12-11")

    fs_store.enqueue_overflow_job(
        "fp-pending",
        {"company": "OriginalPending", "title": "AI Eng", "url": "https://a/pend", "adjusted_score": 87.0},
    )

    incoming = [
        ("fp-sent", {"company": "OverwriteSent", "title": "AI Eng", "url": "https://a/sent", "adjusted_score": 70.0}),
        ("fp-new-a", {"company": "BrandNew A", "title": "AI Eng", "url": "https://a/new-a", "adjusted_score": 86.0}),
        ("fp-poison", {"company": "OverwritePoison", "title": "AI Eng", "url": "https://a/bad", "adjusted_score": 70.0}),
        ("fp-new-b", {"company": "BrandNew B", "title": "AI Eng", "url": "https://a/new-b", "adjusted_score": 85.0}),
        ("fp-pending", {"company": "OverwritePending", "title": "AI Eng", "url": "https://a/pend", "adjusted_score": 70.0}),
        ("fp-new-c", {"company": "BrandNew C", "title": "AI Eng", "url": "https://a/new-c", "adjusted_score": 84.0}),
    ]
    fs_store.enqueue_overflow_jobs_batch(incoming)

    overflow_docs = fake_db.collection("regektai_overflow_queue")._docs
    # Existing non-pending statuses MUST NOT be reset to pending
    assert overflow_docs["fp-sent"]["status"] == "sent"
    assert overflow_docs["fp-sent"]["company"] == "SentCo"
    assert overflow_docs["fp-poison"]["status"] == "poison"
    assert overflow_docs["fp-poison"]["company"] == "BadCo"
    # Existing pending row MUST NOT be overwritten
    assert overflow_docs["fp-pending"]["status"] == "pending"
    assert overflow_docs["fp-pending"]["company"] == "OriginalPending"
    # ALL brand-new rows MUST be inserted (none silently dropped!)
    for fp, expected_co in (("fp-new-a", "BrandNew A"), ("fp-new-b", "BrandNew B"), ("fp-new-c", "BrandNew C")):
        assert fp in overflow_docs, f"Brand-new overflow job {fp} was dropped under {order_mode} get_all()"
        assert overflow_docs[fp]["status"] == "pending"
        assert overflow_docs[fp]["company"] == expected_co

    pending_fps = {r["fingerprint"] for r in fs_store.list_pending_overflow(limit=20)}
    assert pending_fps == {"fp-pending", "fp-new-a", "fp-new-b", "fp-new-c"}


def test_cmd_run_eliminates_n_plus_1_firestore_reads_and_scores_before_seen_lookup(tmp_path: Path) -> None:
    cfg_path = tmp_path / "cfg.yaml"
    cfg = RegektConfig(recipient_name="Aaron", recipient_email="test@example.com")
    cfg.storage.backend = "sqlite"
    cfg.storage.sqlite_path = str(tmp_path / "unused.db")
    cfg.filtering.max_per_email = 10
    cfg.filtering.enable_overflow_queue = True
    cfg.filtering.min_score_threshold = 70.0
    cfg.llm_verifier.provider = "offline"
    cfg.llm_verifier.enable_agent_audit = False
    cfg.application_prep.enabled = False
    cfg.gmail_triage.enabled = False
    save_config(cfg, cfg_path)

    fake_db = _InstrumentedFirestore()
    fs_store = FirestoreStateStore(client=fake_db, collection_prefix="regektai")
    fs_store.mark_company_applied("AlreadyApplied Ltd", source="gmail")

    # Pre-seed 1 seen job
    seen_fp = make_job_fingerprint("PreviouslySeen AI", "AI & Automation Engineer", "https://jobs.ashbyhq.com/prev/1")
    fs_store.record_seen_job(
        seen_fp,
        "https://jobs.ashbyhq.com/prev/1",
        "PreviouslySeen AI",
        "AI & Automation Engineer",
        85.0,
        "APPLY_PRIORITY",
        True,
        "2026-12-11",
    )

    # Reset RPC counters before cmd_run
    for k in fake_db.counts:
        fake_db.counts[k] = 0

    strong_jd = (
        "Build Python FastAPI APIs, React TypeScript frontends, n8n workflows, "
        "PostgreSQL pgvector RAG pipelines, AWS Lambdas, and LLM agents. No minimum years required."
    )
    weak_jd = "Office administration and reception duties only."

    raw_jobs = [
        # 3 applied company jobs (substring match in memory -> 0 Firestore reads!)
        RawATSJob(company="AlreadyApplied AI", title="AI & Automation Engineer", location="London", url="https://jobs.ashbyhq.com/aa/1", vertical="ai_startup", ats_source="ashby", jd_text=strong_jd),
        # 5 low-score jobs (< min_raw_score_for_llm -> dropped BEFORE get_seen_fingerprints!)
        *[
            RawATSJob(company=f"LowScore {i}", title="Coordinator", location="London", url=f"https://jobs.ashbyhq.com/low/{i}", vertical="ai_startup", ats_source="ashby", jd_text=weak_jd)
            for i in range(5)
        ],
        # 1 previously seen strong job (filtered by single get_seen_fingerprints batch!)
        RawATSJob(company="PreviouslySeen AI", title="AI & Automation Engineer", location="London", url="https://jobs.ashbyhq.com/prev/1", vertical="ai_startup", ats_source="ashby", jd_text=strong_jd),
        # 12 fresh strong jobs (10 in Email #1 + 2 queued in overflow via batch)
        *[
            RawATSJob(company=f"FreshStartup {i}", title="AI & Automation Engineer", location="London", url=f"https://jobs.ashbyhq.com/fresh-{i}/role", vertical="ai_startup", ats_source="ashby", jd_text=strong_jd)
            for i in range(12)
        ],
    ]

    args = argparse.Namespace(
        config=str(cfg_path),
        slot="morning",
        dry_run=False,
        offline=True,
        provider="offline",
        model=None,
        reasoning_effort=None,
        no_agent_audit=True,
        live_crawl=True,
        boards="config/boards.yaml",
        profile="config/candidate_profile.example.yaml",
        log_run=False,
        log_path=str(tmp_path / "runs.jsonl"),
        empty=False,
        force=True,
        send_test=False,
        send_live=True,
        with_prep=False,
        create_prep_doc=False,
        prep_preview_out=str(tmp_path / "prep.md"),
        preview_out=str(tmp_path / "digest.html"),
    )

    mock_gmail = MagicMock()
    mock_gmail.send_digest.return_value = "msg-batched"
    t_run = datetime(2026, 12, 12, 7, 30, 0, tzinfo=timezone.utc)

    with (
        patch("regektai.cli._open_state_store", return_value=fs_store),
        patch("regektai.cli.load_board_registry", return_value=[]),
        patch("regektai.cli.crawl_boards", return_value=(raw_jobs, [])),
        patch("regektai.cli.GmailClient", return_value=mock_gmail),
        patch("regektai.cli._utc_now", return_value=t_run),
        patch.object(fs_store, "is_job_seen", side_effect=AssertionError("N+1 is_job_seen must not be called")),
        patch.object(fs_store, "is_company_applied", side_effect=AssertionError("N+1 is_company_applied must not be called")),
    ):
        rc = cmd_run(args)

    assert rc == 0
    assert mock_gmail.send_digest.call_count == 1
    # get_seen_fingerprints checked ONLY the 13 post-scoring candidates (12 fresh + 1 previously seen), NOT the 5 weak jobs!
    assert fake_db.counts["get_all_calls"] == 2  # 1 for get_seen_fingerprints + 1 for enqueue_overflow_jobs_batch
    assert fake_db.counts["get_all_refs"] == 13 + 2  # 13 seen_jobs lookup + 2 overflow existence checks
    assert fake_db.counts["batch_commits"] == 2  # 1 for record_seen_jobs_batch + 1 for enqueue_overflow_jobs_batch
    assert len(fs_store.list_pending_overflow(limit=10)) == 2


# ---------------------------------------------------------------------------
# 6. SIGTERM graceful shutdown & run-scoped LLM singleton clients
# ---------------------------------------------------------------------------


def test_sigterm_handler_aborts_gracefully_closes_transport_and_flushes_summary(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    cfg_path = tmp_path / "cfg.yaml"
    cfg = RegektConfig(recipient_name="Aaron", recipient_email="test@example.com")
    cfg.storage.backend = "sqlite"
    cfg.storage.sqlite_path = str(tmp_path / "sigterm.db")
    cfg.llm_verifier.provider = "offline"
    cfg.application_prep.enabled = False
    cfg.gmail_triage.enabled = False
    save_config(cfg, cfg_path)
    monkeypatch.setenv("REGEKTAI_JSON_LOGS", "true")

    prev_sigterm = signal.getsignal(signal.SIGTERM)
    transport_closed = False

    def _fake_crawl(_boards, *, shutdown_event=None, transport=None, **_kwargs):
        assert shutdown_event is not None
        assert transport is not None
        orig_close = transport.close

        def _tracked_close() -> None:
            nonlocal transport_closed
            transport_closed = True
            orig_close()

        transport.close = _tracked_close  # type: ignore[method-assign]
        # Deliver real SIGTERM to current process to verify signal handler wiring
        os.kill(os.getpid(), signal.SIGTERM)
        assert shutdown_event.is_set()
        return [], []

    args = argparse.Namespace(
        config=str(cfg_path),
        slot="morning",
        dry_run=False,
        offline=True,
        provider="offline",
        model=None,
        reasoning_effort=None,
        no_agent_audit=True,
        live_crawl=True,
        boards="config/boards.yaml",
        profile="config/candidate_profile.example.yaml",
        log_run=False,
        log_path=str(tmp_path / "runs.jsonl"),
        empty=False,
        force=True,
        send_test=False,
        send_live=True,
        with_prep=False,
        create_prep_doc=False,
        prep_preview_out=str(tmp_path / "prep.md"),
        preview_out=str(tmp_path / "digest.html"),
    )

    mock_gmail = MagicMock()
    with (
        patch("regektai.cli.load_board_registry", return_value=[]),
        patch("regektai.cli.crawl_boards", side_effect=_fake_crawl),
        patch("regektai.cli.GmailClient", return_value=mock_gmail),
    ):
        rc = cmd_run(args)

    assert rc == 143
    assert transport_closed is True
    assert mock_gmail.send_digest.call_count == 0
    # Signal handler restored cleanly after cmd_run exits
    assert signal.getsignal(signal.SIGTERM) is prev_sigterm

    events = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines() if line.strip()]
    assert any(e.get("stage") == "sigterm_received" for e in events)
    complete = [e for e in events if e.get("stage") == "run_complete"]
    assert len(complete) == 1
    assert complete[0]["interrupted"] is True
    assert complete[0]["severity"] == "WARNING"


def test_run_scoped_llm_singleton_clients_and_prep_kv_cache_prefix(monkeypatch) -> None:
    verifier.reset_llm_clients()
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-singleton")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-singleton")

    created: list[dict[str, Any]] = []
    closed: list[int] = []

    class _FakeOpenAI:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.idx = len(created)
            created.append(kwargs)
            self.responses = MagicMock()
            self.chat = MagicMock()

        def close(self) -> None:
            closed.append(self.idx)

    fake_openai_mod = MagicMock(OpenAI=_FakeOpenAI)
    with patch.dict("sys.modules", {"openai": fake_openai_mod}):
        # Multi-threaded calls return the exact same OpenAI singleton configured with timeout=45.0, max_retries=1
        with ThreadPoolExecutor(max_workers=6) as pool:
            clients = list(pool.map(lambda _: verifier.get_openai_client(), range(12)))
        assert len({id(c) for c in clients}) == 1
        assert clients[0].kwargs["timeout"] == 45.0
        assert clients[0].kwargs["max_retries"] == 1

        # agent_verifier and prep_generator share the exact same singleton factory
        assert agent_verifier.get_openai_client() is clients[0]
        assert prep_generator.get_openai_client() is clients[0]

        # OpenRouter singleton is separate from OpenAI singleton, also reused across verifier and prep_generator
        or1 = verifier.get_openrouter_client()
        or2 = prep_generator.get_openrouter_client()
        assert or1 is or2
        assert or1 is not clients[0]
        assert or1.kwargs["base_url"] == verifier.OPENROUTER_BASE_URL
        assert or1.kwargs["timeout"] == 45.0
        assert or1.kwargs["max_retries"] == 1
        assert len(created) == 2

        # Verify reset_llm_clients closes and clears cached clients cleanly
        verifier.reset_llm_clients()
        assert sorted(closed) == [0, 1]
        c_new = verifier.get_openai_client()
        assert c_new is not clients[0]
        verifier.reset_llm_clients()

    # Verify static profile + prep context sit at the prompt prefix before job-specific fields (KV-cache friendly)
    profile = CandidateProfile(summary="Test Engineer Profile")
    extracted = ExtractedForm(
        url="https://jobs.ashbyhq.com/acme/1",
        platform="ashby",
        tier="tier1_api",
        status="ok",
        fields=[FormField(label="Why Acme?", field_type="textarea", required=True, is_boilerplate=False)],
    )
    prep_prompt = prep_generator._build_prep_prompt(
        company="Acme",
        title="AI Engineer",
        location="London",
        extracted=extracted,
        profile=profile,
        prep_context="Shipped RAG + FastAPI systems.",
    )
    assert prep_prompt.index("CANDIDATE PROFILE:") < prep_prompt.index("Company: Acme")
    assert prep_prompt.index("PRIVATE PREP CONTEXT:") < prep_prompt.index("Company: Acme")

    ver_prompt = verifier._build_user_prompt(
        JobCandidate(
            company="Acme",
            title="AI Engineer",
            location="London",
            url="https://jobs.ashbyhq.com/acme/1",
            vertical="ai_startup",
            jd_text="Python and FastAPI",
            raw_score=80.0,
            effective_score=80.0,
        ),
        profile,
    )
    assert ver_prompt.index("Test Engineer Profile") < ver_prompt.index("Company: Acme")

"""Pooled, SSRF-hardened outbound HTTP transport shared across all RegektAI connectors.

Provides:
- Single shared thread-safe httpx.Client with keep-alive pooling (max_connections=96,
  max_keepalive_connections=64), explicit split timeouts, and strict TLS verification.
- Manual redirect loop (follow_redirects=False, max 5 hops) enforcing https://-only URLs,
  validating ALL resolved DNS IPs on every hop (unwrapping IPv6 ipv4_mapped addresses,
  requiring is_global and not is_multicast), and stripping sensitive auth headers across origins.
- 5 MiB streaming response body cap to bound Cloud Run memory usage.
- Query-parameter secret redaction (api_key, key, token) in all formatted URLs and error strings.
- Host-keyed BoundedSemaphore concurrency limits (default=16, workable=4, smartrecruiters=12).
- Bounded jittered exponential backoff honoring Retry-After on transient 429/5xx responses.
- Half-open per-host circuit breaker (trips after 12 consecutive post-retry transient failures,
  45s cooldown before half-open probe).
- Rejection of text/html anti-bot interstitials when expecting JSON or XML payloads.
"""

from __future__ import annotations

import http.cookiejar
import ipaddress
import json
import random
import re
import socket
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from importlib import metadata as importlib_metadata
from typing import Any, Callable, Literal
from urllib.parse import urljoin, urlsplit

import httpcore
import httpx

from regektai import __version__ as _FALLBACK_VERSION

MAX_RESPONSE_BYTES: int = 5 * 1024 * 1024  # 5 MiB
MAX_REDIRECTS: int = 5
DEFAULT_HOST_CONCURRENCY: int = 16
DEFAULT_HOST_CONCURRENCY_OVERRIDES: dict[str, int] = {
    "apply.workable.com": 4,
    "api.smartrecruiters.com": 12,
}
DEFAULT_BREAKER_FAILURE_THRESHOLD: int = 12
DEFAULT_BREAKER_COOLDOWN_SECONDS: float = 45.0
DEFAULT_MAX_RETRIES: int = 2
DEFAULT_BASE_RETRY_DELAY: float = 0.5
DEFAULT_MAX_RETRY_DELAY: float = 15.0

DEFAULT_LIMITS = httpx.Limits(
    max_connections=96,
    max_keepalive_connections=64,
)
DEFAULT_TIMEOUT = httpx.Timeout(
    connect=5.0,
    read=12.0,
    write=10.0,
    pool=15.0,
)

REDIRECT_STATUS_CODES: frozenset[int] = frozenset({301, 302, 303, 307, 308})
TRANSIENT_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})
CROSS_ORIGIN_STRIP_HEADERS: frozenset[str] = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "x-api-key",
        "x-subscription-token",
        "cookie",
    }
)
HTML_MEDIA_TYPES: frozenset[str] = frozenset({"text/html", "application/xhtml+xml"})

_SECRET_QUERY_PARAM_RE = re.compile(
    r"(?i)([?&](?:api_key|apikey|key|token|access_token|secret)=)([^&\s'\"<>#;)\]]+)"
)
_SECRET_ENCODED_QUERY_PARAM_RE = re.compile(
    r"(?i)((?:%3F|%26)(?:api_key|apikey|key|token|access_token|secret)%3D)((?:(?!%26|%23|%20|%0[ad]|%3[ce])[^&\s'\"<>#;)\]])+)"
)
_SECRET_BEARER_RE = re.compile(
    r"(?i)(\bauthorization['\"]?\s*[:=]\s*['\"]?bearer\s+)([^\s'\"<>#;,}\]]+)"
)
_SECRET_API_HEADER_RE = re.compile(
    r"(?i)(\b(?:x-api-key|x-subscription-token)['\"]?\s*[:=]\s*['\"]?)([^\s'\"<>#;,}\]]+)"
)
_HTML_SNIFF_RE = re.compile(r"^\s*(?:<!doctype\s+html|<html\b)", re.IGNORECASE)

ResolverFn = Callable[[str, int], list[Any]]
RedirectValidatorFn = Callable[[str], bool]
ExpectedKind = Literal["json", "xml", "html", "text"]


def get_package_version() -> str:
    """Resolve installed regektai package version dynamically via importlib.metadata with safe fallback."""
    try:
        resolved = importlib_metadata.version("regektai").strip()
        if resolved:
            return resolved
    except importlib_metadata.PackageNotFoundError:
        pass
    return _FALLBACK_VERSION


def build_user_agent() -> str:
    """Build the default RegektAI User-Agent string dynamically from package metadata."""
    return f"RegektAI/{get_package_version()} (+https://github.com/RegektAI)"


USER_AGENT: str = build_user_agent()


def redact_url_secrets(text: str) -> str:
    """Redact sensitive query params (raw/encoded) and auth header values in URLs or error strings."""
    if not text:
        return text
    cleaned = str(text)
    cleaned = _SECRET_QUERY_PARAM_RE.sub(r"\1REDACTED", cleaned)
    cleaned = _SECRET_ENCODED_QUERY_PARAM_RE.sub(r"\1REDACTED", cleaned)
    cleaned = _SECRET_BEARER_RE.sub(r"\1REDACTED", cleaned)
    cleaned = _SECRET_API_HEADER_RE.sub(r"\1REDACTED", cleaned)
    return cleaned


class HttpTransportError(OSError):
    """Base error for outbound HTTP transport failures (always secret-redacted)."""

    def __init__(self, message: str) -> None:
        super().__init__(redact_url_secrets(message))


class SSRFBlockedError(HttpTransportError):
    """Raised when an outbound URL or redirect target violates scheme or public-IP SSRF rules."""


class ResponseTooLargeError(HttpTransportError):
    """Raised when an HTTP response body exceeds the configured byte limit."""


class CircuitBreakerOpenError(HttpTransportError):
    """Raised when the per-host circuit breaker is open during its cooldown window."""


class UnexpectedContentTypeError(HttpTransportError):
    """Raised when an endpoint expected to return JSON or XML responds with an HTML interstitial."""


class HttpStatusError(HttpTransportError):
    """Raised when a response has a non-2xx HTTP status code and raise_for_status=True."""

    def __init__(
        self,
        status_code: int,
        url: str,
        *,
        body: str = "",
        headers: httpx.Headers | None = None,
    ) -> None:
        self.status_code = int(status_code)
        self.url = redact_url_secrets(url)
        self.body = redact_url_secrets(body)
        self.headers = headers or httpx.Headers()
        super().__init__(f"HTTP {self.status_code} for {self.url}")


@dataclass(frozen=True)
class HttpResponse:
    """Bounded, decoded-on-demand HTTP response returned by HttpTransport."""

    status_code: int
    url: str
    headers: httpx.Headers
    content: bytes
    encoding: str = "utf-8"

    @property
    def text(self) -> str:
        enc = self.encoding or "utf-8"
        try:
            return self.content.decode(enc, errors="replace")
        except LookupError:
            return self.content.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return json.loads(self.text)


def is_public_ip(raw_ip: str) -> bool:
    """Return True only if raw_ip parses as a globally routable, non-multicast public IP address."""
    cleaned = raw_ip.split("%", 1)[0].strip().strip("[]")
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return False

    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        elif addr.sixtofour is not None:
            addr = addr.sixtofour
        elif addr.teredo is not None:
            server_ip, client_ip = addr.teredo
            return is_public_ip(str(server_ip)) and is_public_ip(str(client_ip))

    return bool(
        addr.is_global
        and not addr.is_multicast
        and not addr.is_private
        and not addr.is_loopback
        and not addr.is_link_local
        and not addr.is_reserved
        and not addr.is_unspecified
        and not getattr(addr, "is_site_local", False)
    )


def _origin_of(url: str) -> tuple[str, str, int]:
    try:
        parsed = urlsplit(url)
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
    except ValueError as exc:
        raise SSRFBlockedError(f"Malformed URL {redact_url_secrets(url)}: {exc}") from exc
    resolved_port = (443 if scheme == "https" else 80) if port is None else port
    return (scheme, host, resolved_port)


def _strip_cross_origin_headers(headers: dict[str, str]) -> dict[str, str]:
    return {
        k: v
        for k, v in headers.items()
        if k.lower() not in CROSS_ORIGIN_STRIP_HEADERS
    }


def _default_dns_resolver(host: str, port: int) -> list[Any]:
    return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)


def validate_outbound_url(
    url: str,
    *,
    allow_http: bool = False,
    resolver: ResolverFn | None = None,
) -> tuple[str, str]:
    """Validate URL scheme and verify ALL resolved IPs are globally routable public addresses.

    Returns (cleaned_url, lowercased_hostname).
    """
    if not isinstance(url, str):
        raise SSRFBlockedError("Outbound URL must be a string")
    cleaned = url.strip()
    if not cleaned:
        raise SSRFBlockedError("Outbound URL must not be empty")
    if any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise SSRFBlockedError(f"Outbound URL contains invalid whitespace or control chars: {redact_url_secrets(cleaned)}")

    try:
        parsed = urlsplit(cleaned)
        scheme = parsed.scheme.lower()
        allowed_schemes = ("https", "http") if allow_http else ("https",)
        if scheme not in allowed_schemes:
            raise SSRFBlockedError(f"Disallowed URL scheme {scheme!r} for {redact_url_secrets(cleaned)}")

        hostname = (parsed.hostname or "").strip().lower().rstrip(".")
        if not hostname:
            raise SSRFBlockedError(f"Missing hostname in URL: {redact_url_secrets(cleaned)}")

        parsed_port = parsed.port
    except SSRFBlockedError:
        raise
    except ValueError as exc:
        raise SSRFBlockedError(f"Malformed outbound URL {redact_url_secrets(cleaned)}: {exc}") from exc

    if parsed_port is None:
        port = 443 if scheme == "https" else 80
    elif not (1 <= parsed_port <= 65535):
        raise SSRFBlockedError(f"Invalid port {parsed_port} in URL: {redact_url_secrets(cleaned)}")
    else:
        port = parsed_port

    # Check direct IP literals immediately without touching DNS
    literal_candidate = hostname.strip("[]")
    try:
        ipaddress.ip_address(literal_candidate)
        is_literal = True
    except ValueError:
        is_literal = False

    if is_literal:
        if not is_public_ip(literal_candidate):
            raise SSRFBlockedError(
                f"Blocked non-global IP literal {literal_candidate!r} for {redact_url_secrets(cleaned)}"
            )
        return cleaned, hostname

    resolve_fn = resolver if resolver is not None else _default_dns_resolver
    try:
        addrinfos = resolve_fn(hostname, port)
    except UnicodeError as exc:
        raise SSRFBlockedError(
            f"Invalid hostname {hostname!r} in URL {redact_url_secrets(cleaned)}: {exc}"
        ) from exc
    except OSError as exc:
        raise HttpTransportError(f"DNS lookup failed for {hostname}: {exc}") from exc

    if not addrinfos:
        raise HttpTransportError(f"DNS lookup returned no addresses for {hostname}")

    for entry in addrinfos:
        sockaddr = entry[4] if isinstance(entry, (tuple, list)) and len(entry) >= 5 else None
        ip_str = str(sockaddr[0]) if isinstance(sockaddr, (tuple, list)) and sockaddr else str(entry)
        if not is_public_ip(ip_str):
            raise SSRFBlockedError(
                f"Blocked non-global resolved IP {ip_str!r} for host {hostname!r} ({redact_url_secrets(cleaned)})"
            )

    return cleaned, hostname


def _parse_retry_after(header_value: str | None, *, max_delay: float) -> float | None:
    if not header_value:
        return None
    raw = header_value.strip()
    if not raw:
        return None
    try:
        secs = float(raw)
        if secs >= 0.0:
            return min(max_delay, secs)
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if dt is None:
        return None
    dt_utc = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    delta = (dt_utc - datetime.now(timezone.utc)).total_seconds()
    return min(max_delay, max(0.0, delta))


@dataclass
class _HostBreakerState:
    consecutive_failures: int = 0
    opened_at: float | None = None
    half_open_in_flight: bool = False
    generation: int = 0
    probe_token: int | None = None


class _RejectAllCookiePolicy(http.cookiejar.DefaultCookiePolicy):
    """Cookie policy blocking all Set-Cookie storage and Cookie replay on shared clients."""

    def set_ok(self, cookie: Any, request: Any) -> bool:
        return False

    def return_ok(self, cookie: Any, request: Any) -> bool:
        return False


class _SSRFValidatingSyncBackend(httpcore.SyncBackend):
    """SyncBackend resolving DNS at TCP connect time, blocking non-public IPs, and pinning connect IP.

    TLS SNI and certificate hostname verification stay bound to the original hostname because
    httpcore calls start_tls(..., server_hostname=origin_host) after connect_tcp().
    """

    def __init__(self, *, resolver: ResolverFn | None = None) -> None:
        self._resolver = resolver

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        clean_host = host.strip().lower().rstrip(".")
        literal_candidate = clean_host.strip("[]")
        try:
            ipaddress.ip_address(literal_candidate)
            is_literal = True
        except ValueError:
            is_literal = False

        if is_literal:
            if not is_public_ip(literal_candidate):
                raise SSRFBlockedError(f"Blocked non-global IP literal {literal_candidate!r}")
            target_ips = [literal_candidate]
        else:
            resolve_fn = self._resolver if self._resolver is not None else _default_dns_resolver
            try:
                addrinfos = resolve_fn(clean_host, port)
            except UnicodeError as exc:
                raise SSRFBlockedError(f"Invalid hostname {clean_host!r}: {exc}") from exc
            except OSError as exc:
                raise httpcore.ConnectError(f"DNS lookup failed for {clean_host}: {exc}") from exc
            if not addrinfos:
                raise httpcore.ConnectError(f"DNS lookup returned no addresses for {clean_host}")
            target_ips = []
            for entry in addrinfos:
                sockaddr = entry[4] if isinstance(entry, (tuple, list)) and len(entry) >= 5 else None
                raw_ip = str(sockaddr[0]) if isinstance(sockaddr, (tuple, list)) and sockaddr else str(entry)
                if not is_public_ip(raw_ip):
                    raise SSRFBlockedError(f"Blocked non-global resolved IP {raw_ip!r} for host {clean_host!r}")
                ip_str = raw_ip.split("%", 1)[0].strip().strip("[]")
                if ip_str not in target_ips:
                    target_ips.append(ip_str)

        last_exc: Exception | None = None
        for ip_str in target_ips:
            try:
                return super().connect_tcp(
                    ip_str,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_exc = exc
                continue
        if last_exc is not None:
            raise last_exc
        raise httpcore.ConnectError(f"Unable to connect to {clean_host}:{port}")


class HttpTransport:
    """Thread-safe, context-managed outbound HTTP client with SSRF, pooling, backoff, and breaker controls."""

    def __init__(
        self,
        *,
        limits: httpx.Limits | None = None,
        timeout: httpx.Timeout | None = None,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
        max_redirects: int = MAX_REDIRECTS,
        default_host_concurrency: int = DEFAULT_HOST_CONCURRENCY,
        host_concurrency_overrides: dict[str, int] | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        base_retry_delay: float = DEFAULT_BASE_RETRY_DELAY,
        max_retry_delay: float = DEFAULT_MAX_RETRY_DELAY,
        breaker_failure_threshold: int = DEFAULT_BREAKER_FAILURE_THRESHOLD,
        breaker_cooldown_seconds: float = DEFAULT_BREAKER_COOLDOWN_SECONDS,
        allow_http: bool = False,
        transport: httpx.BaseTransport | None = None,
        resolver: ResolverFn | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
        rng: random.Random | None = None,
        shutdown_event: threading.Event | None = None,
    ) -> None:
        self.limits = limits or DEFAULT_LIMITS
        self.timeout = timeout or DEFAULT_TIMEOUT
        self.max_response_bytes = int(max_response_bytes)
        self.max_redirects = int(max_redirects)
        self.default_host_concurrency = max(1, int(default_host_concurrency))
        self.host_concurrency_overrides = {
            k.lower(): max(1, int(v))
            for k, v in (
                DEFAULT_HOST_CONCURRENCY_OVERRIDES
                if host_concurrency_overrides is None
                else host_concurrency_overrides
            ).items()
        }
        self.max_retries = max(0, int(max_retries))
        self.base_retry_delay = max(0.0, float(base_retry_delay))
        self.max_retry_delay = max(0.0, float(max_retry_delay))
        self.breaker_failure_threshold = max(1, int(breaker_failure_threshold))
        self.breaker_cooldown_seconds = max(0.0, float(breaker_cooldown_seconds))
        self.allow_http = bool(allow_http)
        self._resolver = resolver
        self._sleep = sleep_fn
        self._monotonic = monotonic_fn
        self._rng = rng or random.Random()
        self._shutdown_event = shutdown_event

        self._sem_lock = threading.Lock()
        self._host_semaphores: dict[str, threading.BoundedSemaphore] = {}

        self._breaker_lock = threading.Lock()
        self._host_breakers: dict[str, _HostBreakerState] = {}
        self._next_probe_token: int = 0

        self._stats_lock = threading.Lock()
        self.retry_count: int = 0
        self.breaker_open_count: int = 0
        self.status_counts: dict[str, int] = {}

        cookie_jar = http.cookiejar.CookieJar(policy=_RejectAllCookiePolicy())
        client_kwargs: dict[str, Any] = {
            "timeout": self.timeout,
            "verify": True,
            "trust_env": False,
            "follow_redirects": False,
            "cookies": cookie_jar,
        }
        if transport is not None:
            client_kwargs["transport"] = transport
        else:
            default_transport = httpx.HTTPTransport(
                verify=True,
                trust_env=False,
                limits=self.limits,
            )
            default_transport._pool = httpcore.ConnectionPool(
                ssl_context=default_transport._pool._ssl_context,
                max_connections=self.limits.max_connections,
                max_keepalive_connections=self.limits.max_keepalive_connections,
                keepalive_expiry=self.limits.keepalive_expiry,
                http1=True,
                http2=False,
                network_backend=_SSRFValidatingSyncBackend(resolver=self._resolver),
            )
            client_kwargs["transport"] = default_transport

        self._client = httpx.Client(**client_kwargs)

    def __enter__(self) -> "HttpTransport":
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def stats_snapshot(self) -> tuple[dict[str, int], int, int]:
        """Return a thread-safe snapshot of (status_counts, retry_count, breaker_open_count)."""
        with self._stats_lock:
            return dict(self.status_counts), self.retry_count, self.breaker_open_count

    def _get_host_semaphore(self, host: str) -> threading.BoundedSemaphore:
        key = host.lower()
        with self._sem_lock:
            sem = self._host_semaphores.get(key)
            if sem is None:
                cap = self.host_concurrency_overrides.get(key, self.default_host_concurrency)
                sem = threading.BoundedSemaphore(cap)
                self._host_semaphores[key] = sem
            return sem

    def _breaker_before_request(self, host: str) -> tuple[bool, int, int | None]:
        """Check per-host circuit breaker. Returns (is_probe, generation, probe_token)."""
        key = host.lower()
        with self._breaker_lock:
            now = self._monotonic()
            state = self._host_breakers.get(key)
            if state is None:
                return False, 0, None
            if state.opened_at is None:
                return False, state.generation, None
            elapsed = now - state.opened_at
            if elapsed < self.breaker_cooldown_seconds:
                with self._stats_lock:
                    self.breaker_open_count += 1
                raise CircuitBreakerOpenError(
                    f"Circuit breaker open for host {key} ({elapsed:.1f}s/{self.breaker_cooldown_seconds:.1f}s cooldown)"
                )
            if state.half_open_in_flight:
                with self._stats_lock:
                    self.breaker_open_count += 1
                raise CircuitBreakerOpenError(f"Circuit breaker half-open probe already in flight for host {key}")
            state.half_open_in_flight = True
            self._next_probe_token += 1
            token = self._next_probe_token
            state.probe_token = token
            return True, state.generation, token

    def _breaker_record_success(
        self,
        host: str,
        *,
        is_probe: bool = False,
        request_gen: int | None = None,
        probe_token: int | None = None,
    ) -> None:
        key = host.lower()
        with self._breaker_lock:
            state = self._host_breakers.get(key)
            if state is None:
                return
            if is_probe:
                if probe_token is not None and state.probe_token != probe_token:
                    return
                state.consecutive_failures = 0
                state.opened_at = None
                state.half_open_in_flight = False
                state.probe_token = None
                state.generation += 1
                return
            if state.opened_at is not None:
                return
            if request_gen is not None and request_gen != state.generation:
                return
            state.consecutive_failures = 0

    def _breaker_record_transient_failure(
        self,
        host: str,
        *,
        is_probe: bool,
        request_gen: int | None = None,
        probe_token: int | None = None,
    ) -> None:
        key = host.lower()
        with self._breaker_lock:
            now = self._monotonic()
            state = self._host_breakers.setdefault(key, _HostBreakerState())
            if is_probe:
                if probe_token is not None and state.probe_token != probe_token:
                    return
                state.opened_at = now
                state.half_open_in_flight = False
                state.probe_token = None
                state.generation += 1
                return
            if state.opened_at is not None:
                return
            if request_gen is not None and request_gen != state.generation:
                return
            state.consecutive_failures += 1
            if state.consecutive_failures >= self.breaker_failure_threshold:
                state.opened_at = now
                state.generation += 1

    def _breaker_release_probe(self, host: str, probe_token: int | None = None) -> None:
        """Release half-open probe lock when aborted by non-host error (e.g. SSRF or shutdown)."""
        key = host.lower()
        with self._breaker_lock:
            state = self._host_breakers.get(key)
            if state is not None and state.half_open_in_flight:
                if probe_token is None or state.probe_token == probe_token:
                    state.half_open_in_flight = False
                    state.probe_token = None

    def _resolve_timeout(self, timeout: float | httpx.Timeout | None) -> httpx.Timeout:
        if timeout is None:
            return self.timeout
        if isinstance(timeout, httpx.Timeout):
            return timeout
        val = max(0.1, float(timeout))
        return httpx.Timeout(
            connect=min(self.timeout.connect or 5.0, val),
            read=val,
            write=min(self.timeout.write or 10.0, val),
            pool=self.timeout.pool or 15.0,
        )

    def _compute_retry_delay(self, attempt: int, retry_after_header: str | None) -> float:
        parsed = _parse_retry_after(retry_after_header, max_delay=self.max_retry_delay)
        if parsed is not None:
            return parsed
        base = min(self.max_retry_delay, self.base_retry_delay * (2**attempt))
        return base * (0.5 + 0.5 * self._rng.random())

    def _record_status(self, status_code: int) -> None:
        bucket = f"{status_code // 100}xx"
        with self._stats_lock:
            self.status_counts[bucket] = self.status_counts.get(bucket, 0) + 1

    def _check_expected_kind(
        self,
        resp: HttpResponse,
        expected_kind: ExpectedKind | None,
    ) -> None:
        if expected_kind not in ("json", "xml"):
            return
        raw_ct = resp.headers.get("content-type", "")
        media_type = raw_ct.split(";", 1)[0].strip().lower()
        if media_type in HTML_MEDIA_TYPES:
            raise UnexpectedContentTypeError(
                f"Expected {expected_kind} from {redact_url_secrets(resp.url)}, got {media_type!r} interstitial"
            )
        sample = resp.content[:512].decode("utf-8", errors="ignore")
        if _HTML_SNIFF_RE.match(sample):
            raise UnexpectedContentTypeError(
                f"Expected {expected_kind} from {redact_url_secrets(resp.url)}, got HTML interstitial payload"
            )

    def _wait_retry_delay(self, delay: float) -> bool:
        """Sleep for retry backoff delay. Returns True if interrupted by shutdown_event."""
        if delay <= 0.0:
            return bool(self._shutdown_event is not None and self._shutdown_event.is_set())
        if self._sleep is time.sleep and self._shutdown_event is not None:
            return bool(self._shutdown_event.wait(delay))
        self._sleep(delay)
        return bool(self._shutdown_event is not None and self._shutdown_event.is_set())

    def _send_with_redirects(
        self,
        method: str,
        url: str,
        initial_host: str,
        *,
        headers: dict[str, str],
        content: bytes | None,
        timeout: httpx.Timeout,
        redirect_validator: RedirectValidatorFn | None = None,
    ) -> HttpResponse:
        current_method = method.upper()
        current_url = url
        current_host = initial_host
        current_headers = dict(headers)
        current_content = content

        for hop in range(self.max_redirects + 1):
            if self._shutdown_event is not None and self._shutdown_event.is_set():
                raise HttpTransportError(f"Request cancelled due to shutdown: {redact_url_secrets(current_url)}")

            sem = self._get_host_semaphore(current_host)
            with sem:
                try:
                    with self._client.stream(
                        current_method,
                        current_url,
                        headers=current_headers,
                        content=current_content,
                        timeout=timeout,
                    ) as resp:
                        status = int(resp.status_code)
                        resp_headers = httpx.Headers(resp.headers)
                        if status in REDIRECT_STATUS_CODES and "location" in resp_headers:
                            if hop >= self.max_redirects:
                                raise HttpTransportError(
                                    f"Too many redirects (>{self.max_redirects}) for {redact_url_secrets(url)}"
                                )
                            location = resp_headers["location"].strip()
                            try:
                                next_raw = urljoin(current_url, location)
                            except ValueError as exc:
                                raise SSRFBlockedError(
                                    f"Malformed redirect Location {redact_url_secrets(location)!r} "
                                    f"from {redact_url_secrets(current_url)}: {exc}"
                                ) from exc
                            prev_origin = _origin_of(current_url)
                            next_url, next_host = validate_outbound_url(
                                next_raw, allow_http=self.allow_http, resolver=self._resolver
                            )
                            if redirect_validator is not None and not redirect_validator(next_url):
                                raise SSRFBlockedError(
                                    f"Redirect target blocked by policy: {redact_url_secrets(next_url)}"
                                )
                            next_origin = _origin_of(next_url)
                            if next_origin != prev_origin:
                                current_headers = _strip_cross_origin_headers(current_headers)
                            if status == 303 or (status in (301, 302) and current_method == "POST"):
                                current_method = "GET"
                                current_content = None
                                current_headers = {
                                    k: v
                                    for k, v in current_headers.items()
                                    if k.lower() not in ("content-length", "content-type")
                                }
                            current_url = next_url
                            current_host = next_host
                            continue

                        cl_header = resp_headers.get("content-length")
                        if cl_header:
                            try:
                                if int(cl_header.strip()) > self.max_response_bytes:
                                    raise ResponseTooLargeError(
                                        f"Response Content-Length {cl_header} exceeds {self.max_response_bytes} bytes "
                                        f"for {redact_url_secrets(current_url)}"
                                    )
                            except ValueError:
                                pass

                        buf = bytearray()
                        for chunk in resp.iter_bytes(chunk_size=65536):
                            if self._shutdown_event is not None and self._shutdown_event.is_set():
                                raise HttpTransportError(
                                    f"Request cancelled due to shutdown: {redact_url_secrets(current_url)}"
                                )
                            if not chunk:
                                continue
                            if len(buf) + len(chunk) > self.max_response_bytes:
                                raise ResponseTooLargeError(
                                    f"Response body exceeded {self.max_response_bytes} bytes "
                                    f"for {redact_url_secrets(current_url)}"
                                )
                            buf.extend(chunk)

                        encoding = resp.encoding or "utf-8"
                        return HttpResponse(
                            status_code=status,
                            url=current_url,
                            headers=resp_headers,
                            content=bytes(buf),
                            encoding=encoding,
                        )
                except httpx.InvalidURL as exc:
                    raise SSRFBlockedError(
                        f"Malformed outbound URL {redact_url_secrets(current_url)}: {exc}"
                    ) from exc
                except httpx.RemoteProtocolError as exc:
                    if "invalid url in location header" in str(exc).lower():
                        raise SSRFBlockedError(
                            f"Malformed redirect Location from {redact_url_secrets(current_url)}: {exc}"
                        ) from exc
                    raise

        raise HttpTransportError(f"Too many redirects (>{self.max_redirects}) for {redact_url_secrets(url)}")

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
        json_body: Any | None = None,
        timeout: float | httpx.Timeout | None = None,
        expected_kind: ExpectedKind | None = None,
        raise_for_status: bool = True,
        redirect_validator: RedirectValidatorFn | None = None,
    ) -> HttpResponse:
        """Execute an outbound HTTP request with SSRF validation, retries, breaker, and 5 MiB body cap."""
        req_headers: dict[str, str] = {"User-Agent": USER_AGENT}
        if headers:
            for k, v in headers.items():
                if k.lower() == "user-agent":
                    req_headers.pop("User-Agent", None)
                req_headers[k] = v

        body_bytes = content
        if json_body is not None:
            body_bytes = json.dumps(json_body).encode("utf-8")
            if not any(k.lower() == "content-type" for k in req_headers):
                req_headers["Content-Type"] = "application/json"

        validated_url, initial_host = validate_outbound_url(
            url, allow_http=self.allow_http, resolver=self._resolver
        )
        is_probe, request_gen, probe_token = self._breaker_before_request(initial_host)
        probe_settled = False
        try:
            resolved_timeout = self._resolve_timeout(timeout)
            attempts = 1 if is_probe else (self.max_retries + 1)

            last_exc: Exception | None = None
            last_resp: HttpResponse | None = None

            for attempt in range(attempts):
                try:
                    if attempt > 0:
                        validated_url, _ = validate_outbound_url(
                            url, allow_http=self.allow_http, resolver=self._resolver
                        )
                    resp = self._send_with_redirects(
                        method,
                        validated_url,
                        initial_host,
                        headers=req_headers,
                        content=body_bytes,
                        timeout=resolved_timeout,
                        redirect_validator=redirect_validator,
                    )
                except (SSRFBlockedError, ResponseTooLargeError, HttpTransportError):
                    raise
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    last_exc = exc
                    if attempt + 1 < attempts:
                        if self._shutdown_event is not None and self._shutdown_event.is_set():
                            raise HttpTransportError(
                                f"Request cancelled due to shutdown: {redact_url_secrets(validated_url)}"
                            ) from None
                        with self._stats_lock:
                            self.retry_count += 1
                        if self._wait_retry_delay(self._compute_retry_delay(attempt, None)):
                            raise HttpTransportError(
                                f"Request cancelled due to shutdown: {redact_url_secrets(validated_url)}"
                            ) from None
                        continue
                    self._breaker_record_transient_failure(
                        initial_host,
                        is_probe=is_probe,
                        request_gen=request_gen,
                        probe_token=probe_token,
                    )
                    probe_settled = True
                    raise HttpTransportError(
                        f"HTTP transport error for {redact_url_secrets(validated_url)}: {redact_url_secrets(str(exc))}"
                    ) from None
                except (httpx.HTTPError, httpx.StreamError) as exc:
                    raise HttpTransportError(
                        f"HTTP protocol error for {redact_url_secrets(validated_url)}: "
                        f"{type(exc).__name__}: {redact_url_secrets(str(exc))}"
                    ) from None

                self._record_status(resp.status_code)
                last_resp = resp

                if resp.status_code in TRANSIENT_STATUS_CODES:
                    if attempt + 1 < attempts:
                        if self._shutdown_event is not None and self._shutdown_event.is_set():
                            raise HttpTransportError(
                                f"Request cancelled due to shutdown: {redact_url_secrets(validated_url)}"
                            )
                        with self._stats_lock:
                            self.retry_count += 1
                        delay = self._compute_retry_delay(attempt, resp.headers.get("retry-after"))
                        if self._wait_retry_delay(delay):
                            raise HttpTransportError(
                                f"Request cancelled due to shutdown: {redact_url_secrets(validated_url)}"
                            )
                        continue
                    self._breaker_record_transient_failure(
                        initial_host,
                        is_probe=is_probe,
                        request_gen=request_gen,
                        probe_token=probe_token,
                    )
                    probe_settled = True
                    if raise_for_status:
                        raise HttpStatusError(
                            resp.status_code,
                            resp.url,
                            body=resp.text[:2000],
                            headers=resp.headers,
                        )
                    return resp

                # Non-transient response (2xx or non-429 4xx): host is reachable and healthy
                self._breaker_record_success(
                    initial_host,
                    is_probe=is_probe,
                    request_gen=request_gen,
                    probe_token=probe_token,
                )
                probe_settled = True
                if raise_for_status and resp.status_code >= 400:
                    raise HttpStatusError(
                        resp.status_code,
                        resp.url,
                        body=resp.text[:2000],
                        headers=resp.headers,
                    )
                if resp.status_code < 400:
                    self._check_expected_kind(resp, expected_kind)
                return resp

            if last_resp is not None:
                self._breaker_record_transient_failure(
                    initial_host,
                    is_probe=is_probe,
                    request_gen=request_gen,
                    probe_token=probe_token,
                )
                probe_settled = True
                if raise_for_status and last_resp.status_code >= 400:
                    raise HttpStatusError(
                        last_resp.status_code,
                        last_resp.url,
                        body=last_resp.text[:2000],
                        headers=last_resp.headers,
                    )
                return last_resp

            self._breaker_record_transient_failure(
                initial_host,
                is_probe=is_probe,
                request_gen=request_gen,
                probe_token=probe_token,
            )
            probe_settled = True
            raise HttpTransportError(
                f"HTTP request failed for {redact_url_secrets(validated_url)}: {redact_url_secrets(str(last_exc))}"
            )
        finally:
            if is_probe and not probe_settled:
                self._breaker_release_probe(initial_host, probe_token)

    def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: float | httpx.Timeout | None = None,
        expected_kind: ExpectedKind | None = None,
        raise_for_status: bool = True,
        redirect_validator: RedirectValidatorFn | None = None,
    ) -> HttpResponse:
        return self.request(
            "GET",
            url,
            headers=headers,
            timeout=timeout,
            expected_kind=expected_kind,
            raise_for_status=raise_for_status,
            redirect_validator=redirect_validator,
        )

    def post(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
        json_body: Any | None = None,
        timeout: float | httpx.Timeout | None = None,
        expected_kind: ExpectedKind | None = None,
        raise_for_status: bool = True,
        redirect_validator: RedirectValidatorFn | None = None,
    ) -> HttpResponse:
        return self.request(
            "POST",
            url,
            headers=headers,
            content=content,
            json_body=json_body,
            timeout=timeout,
            expected_kind=expected_kind,
            raise_for_status=raise_for_status,
            redirect_validator=redirect_validator,
        )

    def get_text(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: float | httpx.Timeout | None = None,
        expected_kind: ExpectedKind | None = None,
        redirect_validator: RedirectValidatorFn | None = None,
    ) -> str:
        return self.get(
            url,
            headers=headers,
            timeout=timeout,
            expected_kind=expected_kind,
            raise_for_status=True,
            redirect_validator=redirect_validator,
        ).text

    def get_json(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: float | httpx.Timeout | None = None,
        redirect_validator: RedirectValidatorFn | None = None,
    ) -> Any:
        req_headers = {"Accept": "application/json"}
        if headers:
            req_headers.update(headers)
        return self.get(
            url,
            headers=req_headers,
            timeout=timeout,
            expected_kind="json",
            raise_for_status=True,
            redirect_validator=redirect_validator,
        ).json()

    def post_json(
        self,
        url: str,
        payload: Any,
        *,
        headers: dict[str, str] | None = None,
        timeout: float | httpx.Timeout | None = None,
        redirect_validator: RedirectValidatorFn | None = None,
    ) -> Any:
        req_headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if headers:
            req_headers.update(headers)
        return self.post(
            url,
            headers=req_headers,
            json_body=payload,
            timeout=timeout,
            expected_kind="json",
            raise_for_status=True,
            redirect_validator=redirect_validator,
        ).json()

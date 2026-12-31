"""Outbound SSRF protection, streaming fetch/upload size limits, CORS, and Basic Auth CSRF guards."""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

DEFAULT_MAX_FETCH_BYTES = 15 * 1024 * 1024  # 15 MiB
DEFAULT_MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MiB
DEFAULT_MAX_REDIRECTS = 5

CSRF_CLIENT_HEADER = "x-oih-client"
SAFE_HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})

BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "metadata",
        "metadata.goog",
        "metadata.google.internal",
        "instance-data",
        "instance-data.ec2.internal",
    }
)
BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".localdomain")

DNSResolver = Callable[[str], list[str]]


class OutboundURLBlockedError(ValueError):
    """Raised when an outbound URL violates SSRF / scheme / IP / hostname security rules."""

    def __init__(self, url: str, reason: str, *, resolved_ip: str | None = None) -> None:
        self.url = url
        self.reason = reason
        self.resolved_ip = resolved_ip
        detail = f"Blocked outbound URL ({reason})"
        if resolved_ip:
            detail = f"{detail} [ip={resolved_ip}]"
        super().__init__(detail)


class PayloadTooLargeError(ValueError):
    """Raised when a fetched response body or uploaded file exceeds its configured byte limit."""

    def __init__(self, limit_bytes: int, received_bytes: int, *, context: str = "payload") -> None:
        self.limit_bytes = int(limit_bytes)
        self.received_bytes = int(received_bytes)
        self.context = context
        super().__init__(f"{context} exceeded maximum size limit ({self.received_bytes} > {self.limit_bytes} bytes)")


@dataclass(frozen=True)
class SafeFetchResponse:
    """Result returned by safe_http_fetch after SSRF, redirect, and byte-limit enforcement."""

    url: str
    status_code: int
    headers: dict[str, str]
    content: bytes
    truncated: bool = False

    @property
    def text(self) -> str:
        ct = self.headers.get("content-type", "")
        encoding = "utf-8"
        if "charset=" in ct.lower():
            part = ct.lower().split("charset=", 1)[1].split(";", 1)[0].strip().strip('"').strip("'")
            if part:
                encoding = part
        try:
            return self.content.decode(encoding, errors="replace")
        except LookupError:
            return self.content.decode("utf-8", errors="replace")


def _check_ip_disallowed(ip_str: str) -> str | None:
    """Return a human-readable block reason if the IP address is non-public/unsafe, else None."""
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return f"invalid IP address '{ip_str}'"

    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        mapped_reason = _check_ip_disallowed(str(ip_obj.ipv4_mapped))
        if mapped_reason:
            return f"IPv4-mapped IPv6 address ({mapped_reason})"

    if ip_obj.is_loopback:
        return "loopback address is forbidden"
    if ip_obj.is_link_local:
        return "link-local / cloud metadata address is forbidden"
    if ip_obj.is_private:
        return "private network address is forbidden"
    if ip_obj.is_multicast:
        return "multicast address is forbidden"
    if ip_obj.is_reserved:
        return "reserved address is forbidden"
    if ip_obj.is_unspecified:
        return "unspecified address is forbidden"
    if not ip_obj.is_global:
        return "non-global address is forbidden"
    return None


def _default_dns_resolver(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    seen: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if sockaddr and isinstance(sockaddr[0], str) and sockaddr[0] not in seen:
            seen.append(sockaddr[0])
    return seen


def validate_safe_outbound_url(
    url: str,
    *,
    allow_http: bool = True,
    resolver: DNSResolver | None = None,
) -> str:
    """Validate that an outbound URL uses http(s) and resolves exclusively to public global IPs."""
    raw = str(url or "").strip()
    if not raw:
        raise OutboundURLBlockedError(raw, "URL is empty")
    if any(ch in raw for ch in ("\r", "\n", "\x00")):
        raise OutboundURLBlockedError(raw, "URL contains illegal control characters")

    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    allowed_schemes = ("https", "http") if allow_http else ("https",)
    if scheme not in allowed_schemes:
        raise OutboundURLBlockedError(raw, f"disallowed URL scheme '{scheme or '<empty>'}'")
    if parsed.username is not None or parsed.password is not None:
        raise OutboundURLBlockedError(raw, "URL userinfo credentials are not permitted")

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise OutboundURLBlockedError(raw, "URL hostname is empty")
    if host in BLOCKED_HOSTNAMES or any(host.endswith(sfx) for sfx in BLOCKED_HOST_SUFFIXES):
        raise OutboundURLBlockedError(raw, f"blocked hostname '{host}'")

    # Direct IP literal check (IPv4 or IPv6)
    try:
        ip_literal = ipaddress.ip_address(host)
    except ValueError:
        ip_literal = None

    if ip_literal is not None:
        reason = _check_ip_disallowed(str(ip_literal))
        if reason:
            raise OutboundURLBlockedError(raw, reason, resolved_ip=str(ip_literal))
        return raw

    resolve_fn = resolver or _default_dns_resolver
    try:
        resolved_ips = list(resolve_fn(host))
    except OSError as exc:
        raise OutboundURLBlockedError(raw, f"DNS resolution failed for '{host}': {exc}") from exc

    if not resolved_ips:
        raise OutboundURLBlockedError(raw, f"DNS returned no IP addresses for '{host}'")

    for ip_str in resolved_ips:
        reason = _check_ip_disallowed(ip_str)
        if reason:
            raise OutboundURLBlockedError(raw, f"host '{host}' resolved to {reason}", resolved_ip=ip_str)

    return raw


def safe_http_fetch(
    url: str,
    *,
    method: str = "GET",
    headers: Mapping[str, str] | None = None,
    json_body: Any = None,
    timeout: float = 12.0,
    connect_timeout: float = 8.0,
    max_bytes: int = DEFAULT_MAX_FETCH_BYTES,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    truncate_on_limit: bool = False,
    client: httpx.Client | None = None,
    resolver: DNSResolver | None = None,
) -> SafeFetchResponse:
    """Perform an SSRF-safe streaming HTTP request validating every redirect hop and enforcing max_bytes."""
    limit = max(1, int(max_bytes))
    current_url = str(url or "").strip()
    current_method = method.upper()
    current_json = json_body
    req_headers = dict(headers) if headers else {}

    owns_client = client is None
    active_client = client or httpx.Client(
        timeout=httpx.Timeout(timeout, connect=connect_timeout),
        follow_redirects=False,
    )

    try:
        for hop in range(max_redirects + 1):
            validate_safe_outbound_url(current_url, resolver=resolver)
            stream_kwargs: dict[str, Any] = {
                "headers": req_headers,
                "follow_redirects": False,
            }
            if current_json is not None and current_method not in ("GET", "HEAD"):
                stream_kwargs["json"] = current_json

            with active_client.stream(current_method, current_url, **stream_kwargs) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location")
                    if not location:
                        return SafeFetchResponse(
                            url=str(resp.url),
                            status_code=resp.status_code,
                            headers={k.lower(): v for k, v in resp.headers.items()},
                            content=b"",
                        )
                    if hop >= max_redirects:
                        raise OutboundURLBlockedError(current_url, f"exceeded max redirects ({max_redirects})")
                    current_url = urljoin(current_url, location.strip())
                    if resp.status_code == 303 or (resp.status_code in (301, 302) and current_method == "POST"):
                        current_method = "GET"
                        current_json = None
                    continue

                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                cl_raw = resp_headers.get("content-length", "").strip()
                if cl_raw.isdigit() and int(cl_raw) > limit and not truncate_on_limit:
                    raise PayloadTooLargeError(limit, int(cl_raw), context=f"outbound response ({current_url})")

                buf = bytearray()
                truncated = False
                for chunk in resp.iter_bytes(chunk_size=65536):
                    if not chunk:
                        continue
                    next_len = len(buf) + len(chunk)
                    if next_len > limit:
                        if truncate_on_limit:
                            remaining = limit - len(buf)
                            if remaining > 0:
                                buf.extend(chunk[:remaining])
                            truncated = True
                            break
                        raise PayloadTooLargeError(limit, next_len, context=f"outbound response ({current_url})")
                    buf.extend(chunk)

                return SafeFetchResponse(
                    url=str(resp.url),
                    status_code=resp.status_code,
                    headers=resp_headers,
                    content=bytes(buf),
                    truncated=truncated,
                )

        raise OutboundURLBlockedError(current_url, f"exceeded max redirects ({max_redirects})")
    finally:
        if owns_client:
            active_client.close()


async def read_upload_with_limit(
    upload_file: Any,
    *,
    max_bytes: int = DEFAULT_MAX_UPLOAD_BYTES,
    chunk_size: int = 65536,
) -> bytes:
    """Read an async FastAPI/Starlette UploadFile in bounded chunks, raising PayloadTooLargeError on overflow."""
    limit = max(1, int(max_bytes))
    buf = bytearray()
    while True:
        try:
            chunk = await upload_file.read(chunk_size)
        except TypeError:
            # Fallback for minimal test stubs whose read() takes no size argument
            chunk = await upload_file.read()
            if chunk:
                if len(buf) + len(chunk) > limit:
                    raise PayloadTooLargeError(limit, len(buf) + len(chunk), context="uploaded file") from None
                buf.extend(chunk)
            break
        if not chunk:
            break
        if len(buf) + len(chunk) > limit:
            raise PayloadTooLargeError(limit, len(buf) + len(chunk), context="uploaded file")
        buf.extend(chunk)
    return bytes(buf)


def parse_cors_origins(raw: str | None) -> tuple[list[str], bool]:
    """Parse comma-separated CORS allowlist; disable allow_credentials when wildcard '*' is used."""
    text = str(raw or "").strip()
    if not text:
        return [], False
    origins = [item.strip().rstrip("/") for item in text.split(",") if item.strip()]
    if not origins:
        return [], False
    if "*" in origins:
        return ["*"], False
    return origins, True


def verify_basic_auth_csrf(
    *,
    method: str,
    headers: Mapping[str, str],
    request_host: str,
) -> tuple[bool, str]:
    """Enforce same-origin Origin/Referer or explicit X-OIH-Client header for mutating Basic-Auth requests."""
    if method.upper() in SAFE_HTTP_METHODS:
        return True, "safe_method"

    normalized = {k.lower(): v for k, v in headers.items()}
    if normalized.get(CSRF_CLIENT_HEADER, "").strip() == "1":
        return True, "custom_header"

    fetch_site = (normalized.get("sec-fetch-site") or "").strip().lower()
    if fetch_site and fetch_site not in ("same-origin", "none"):
        return False, f"Cross-site write blocked (Sec-Fetch-Site={fetch_site})"

    host = (request_host or "").strip().lower()
    origin = (normalized.get("origin") or "").strip()
    if origin:
        parsed_origin = urlparse(origin)
        if parsed_origin.scheme in ("http", "https") and parsed_origin.netloc.lower() == host:
            return True, "same_origin"
        return False, f"Cross-origin write blocked (Origin={origin}, Host={host})"

    referer = (normalized.get("referer") or "").strip()
    if referer:
        parsed_ref = urlparse(referer)
        if parsed_ref.scheme in ("http", "https") and parsed_ref.netloc.lower() == host:
            return True, "same_referer"
        return False, f"Cross-origin write blocked (Referer={referer}, Host={host})"

    return False, "Missing same-origin Origin header or X-OIH-Client: 1 for mutating Basic Auth request"

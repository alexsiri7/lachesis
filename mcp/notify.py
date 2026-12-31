"""Best-effort ntfy delivery for account-configured push notifications.

Nothing in Lachesis depends on a notification having been sent: the delivery
entry points (``send`` and ``notify_requirement``) log and drop on failure
rather than raising into their caller, so a missing config, refused
destination, or unreachable ntfy server never blocks a status transition. The
configuration validators (``validate_topic``, ``validate_destination``, and
``validate_config``) raise ``ValueError`` so configuration tools can reject
invalid inputs before storing them.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
import time
from collections.abc import Iterable, Sequence
from email.header import Header
from typing import Any, Literal

import httpcore
import httpx

import db
from tools.repos import normalize_repo

logger = logging.getLogger(__name__)

DEFAULT_SERVER = "https://ntfy.sh"
DELIVERY_TIMEOUT = 10.0
TOPIC_PATTERN = r"[A-Za-z0-9_-]{1,64}"
TOPIC_RE = re.compile(TOPIC_PATTERN)

Priority = Literal["min", "low", "default", "high", "urgent"]

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


def validate_topic(topic: str) -> str:
    """Validate an ntfy topic against ``TOPIC_PATTERN`` (or empty to clear)."""
    cleaned = topic.strip()
    if not cleaned:
        return ""
    if not TOPIC_RE.fullmatch(cleaned):
        raise ValueError(f"notification topic must match {TOPIC_PATTERN}")
    return cleaned


def _is_public_ip(ip: IPAddress) -> bool:
    """Return whether *ip* is a globally routable unicast address."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv6Address) and ip.is_site_local:
        return False
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def _parse_server_url(server: str) -> tuple[str, str, int]:
    """Validate *server* as an ``https://`` URL without credentials, query or fragment.

    Uses ``httpx.URL`` so validation and ``httpx`` request dialing share one URL
    and IDNA2008 parser. Returns ``(cleaned_url, ascii_host, port)``.
    """
    cleaned = server.strip()
    if not cleaned:
        raise ValueError("notification server URL must not be empty")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise ValueError(
            "notification server URL must not contain whitespace or control characters"
        )
    if "?" in cleaned or "#" in cleaned or "\\" in cleaned:
        raise ValueError(
            "notification server URL must not contain a query string, fragment or backslash"
        )
    if cleaned[:8].lower() != "https://":
        raise ValueError("notification server URL must use https://")

    try:
        parsed = httpx.URL(cleaned)
        ascii_host = parsed.raw_host.decode("ascii")
    except (httpx.InvalidURL, UnicodeDecodeError) as exc:
        raise ValueError(f"invalid notification server URL {cleaned!r}") from exc

    if parsed.scheme != "https":
        raise ValueError("notification server URL must use https://")
    authority = cleaned[8:].split("/", 1)[0]
    if parsed.userinfo or "@" in authority:
        raise ValueError("notification server URL must not contain credentials")
    if not ascii_host:
        raise ValueError("notification server URL must include a host")

    port = parsed.port
    resolved_port = 443 if port is None else port
    if not (1 <= resolved_port <= 65535):
        raise ValueError(f"notification server port out of range: {resolved_port}")

    return cleaned, ascii_host, resolved_port


async def _getaddrinfo(host: str, port: int) -> list[tuple[Any, ...]]:
    return await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)


async def _resolve_public_ips(
    hostname: str,
    port: int,
    *,
    deadline: float | None = None,
) -> list[str]:
    """Resolve *hostname* and verify every address is public.

    Refuses the host if any returned record is private, loopback, link-local,
    multicast, unspecified, reserved, or unparseable, so Happy Eyeballs or
    fallback connections cannot reach an internal target.
    """
    try:
        literal = ipaddress.ip_address(hostname)
    except ValueError:
        literal = None

    if literal is not None:
        if not _is_public_ip(literal):
            raise ValueError(f"notification server address {literal} is not public")
        return [literal.compressed]

    remaining = DELIVERY_TIMEOUT if deadline is None else deadline - time.monotonic()
    if remaining <= 0:
        raise ValueError(f"could not resolve notification server host {hostname!r}")

    try:
        infos = await asyncio.wait_for(_getaddrinfo(hostname, port), timeout=remaining)
    except (OSError, TimeoutError) as exc:
        raise ValueError(f"could not resolve notification server host {hostname!r}") from exc

    ips: list[str] = []
    seen: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        raw_ip = str(sockaddr[0])
        if "%" in raw_ip:
            raise ValueError(f"notification server host {hostname!r} resolved to scoped address")
        try:
            ip = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise ValueError(
                f"notification server host {hostname!r} resolved to invalid address {raw_ip!r}"
            ) from exc
        if not _is_public_ip(ip):
            raise ValueError(
                f"notification server host {hostname!r} resolved to non-public address {ip}"
            )
        ip_text = ip.compressed
        if ip_text not in seen:
            seen.add(ip_text)
            ips.append(ip_text)

    if not ips:
        raise ValueError(f"notification server host {hostname!r} resolved to no addresses")
    return ips


async def validate_destination(
    server: str,
    *,
    deadline: float | None = None,
) -> tuple[str, str, list[str]]:
    """Validate *server* as a public ``https://`` destination and return pinned IPs."""
    cleaned, ascii_host, port = _parse_server_url(server)
    ips = await _resolve_public_ips(ascii_host, port, deadline=deadline)
    return cleaned, ascii_host, ips


async def validate_config(server: str, topic: str) -> tuple[str, str]:
    """Validate a server URL and topic for storage, returning normalized values."""
    clean_topic = validate_topic(topic)
    if not clean_topic:
        # Clearing must succeed without DNS and must never persist an unsafe server.
        return DEFAULT_SERVER, ""
    effective_server = server.strip() or DEFAULT_SERVER
    clean_server, _, _ = await validate_destination(effective_server)
    return clean_server, clean_topic


class _PinnedIPBackend(httpcore.AsyncNetworkBackend):
    """Network backend that connects only to pre-validated public IP addresses.

    Pinning at connect time closes the TOCTOU window between destination
    validation and TCP connection (DNS rebinding), while ``httpcore`` still
    verifies the TLS certificate against the original hostname.
    """

    def __init__(
        self,
        expected_host: str,
        pinned_ips: list[str],
        *,
        deadline: float | None = None,
    ) -> None:
        self._expected_host = expected_host.lower()
        self._pinned_ips = pinned_ips
        self._deadline = deadline
        self._inner = httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109 — httpcore interface parameter
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        if host.lower() != self._expected_host:
            raise httpcore.ConnectError(f"unexpected destination host {host!r}")

        deadline = self._deadline
        if deadline is None and timeout is not None:
            deadline = time.monotonic() + timeout

        last_exc: Exception | None = None
        remaining_ips = len(self._pinned_ips)
        for idx, ip in enumerate(self._pinned_ips):
            attempt_timeout = timeout
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    last_exc = last_exc or httpcore.ConnectTimeout(
                        f"timed out connecting to {host!r}"
                    )
                    break
                budget = min(remaining, timeout) if timeout is not None else remaining
                attempt_timeout = budget / (remaining_ips - idx)
            try:
                return await self._inner.connect_tcp(
                    ip,
                    port,
                    timeout=attempt_timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_exc = exc
        raise last_exc or httpcore.ConnectError(f"no reachable public IP for {host!r}")

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,  # noqa: ASYNC109 — httpcore interface parameter
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise httpcore.ConnectError("unix sockets are not permitted for notifications")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def _make_client(
    expected_host: str,
    pinned_ips: list[str],
    *,
    deadline: float | None = None,
) -> httpx.AsyncClient:
    transport = httpx.AsyncHTTPTransport(trust_env=False)
    transport._pool = httpcore.AsyncConnectionPool(
        ssl_context=httpx.create_ssl_context(trust_env=False),
        max_connections=10,
        keepalive_expiry=5.0,
        network_backend=_PinnedIPBackend(expected_host, pinned_ips, deadline=deadline),
    )
    return httpx.AsyncClient(
        timeout=DELIVERY_TIMEOUT,
        follow_redirects=False,
        trust_env=False,
        transport=transport,
    )


def _header_value(value: str) -> str:
    """Encode *value* for an HTTP header, as RFC 2047 when it is not ASCII.

    ntfy carries the title and tags as headers, which are latin-1 at best — an
    em dash in a requirement title would otherwise fail inside httpx before the
    request leaves the process. ``maxlinelen`` defeats the header folding that
    would otherwise split a long title across lines: a newline mid-header is no
    more deliverable than the em dash was.
    """
    if value.isascii():
        return value
    return Header(value, "utf-8").encode(maxlinelen=998)


async def send(
    user_id: str,
    *,
    title: str,
    body: str,
    click: str | None = None,
    tags: Sequence[str] = (),
    priority: Priority | None = None,
) -> bool:
    """POST a notification to the account's ntfy topic. Returns whether it was delivered.

    Never raises. Returns False when no topic is configured — the inert state —
    which is indistinguishable to the caller from a delivery that failed,
    because no caller is allowed to care.
    """
    try:
        config = db.get_ntfy_config(user_id)
    except Exception:
        logger.warning("notify: could not read ntfy config for user=%s", user_id, exc_info=True)
        return False

    if config is None or not str(config["topic"] or "").strip():
        return False

    raw_server = str(config["server"] or DEFAULT_SERVER)
    raw_topic = str(config["topic"])
    deadline = time.monotonic() + DELIVERY_TIMEOUT
    try:
        topic = validate_topic(raw_topic)
        clean_server, expected_host, pinned_ips = await validate_destination(
            raw_server,
            deadline=deadline,
        )
    except ValueError as exc:
        logger.warning("notify: refusing unsafe destination for user=%s: %s", user_id, exc)
        return False

    server = clean_server.rstrip("/")

    headers = {"Title": _header_value(title)}
    if click:
        headers["Click"] = click
    if tags:
        headers["Tags"] = _header_value(",".join(tags))
    if priority:
        headers["Priority"] = priority
    if config["token"]:
        headers["Authorization"] = f"Bearer {config['token']}"

    try:
        async with _make_client(expected_host, pinned_ips, deadline=deadline) as http:
            resp = await http.post(
                f"{server}/{topic}", headers=headers, content=body.encode("utf-8")
            )
        resp.raise_for_status()
    except Exception:
        logger.warning("notify: delivery to %s/%s failed", server, topic, exc_info=True)
        return False

    logger.info("notify: delivered to %s/%s", server, topic)
    return True


async def notify_requirement(
    user_id: str,
    *,
    repo: str,
    requirement_id: str,
    title: str,
    body: str,
    click: str | None = None,
    tags: Sequence[str] = (),
    priority: Priority | None = None,
) -> bool:
    """Notify once for a unit of work. Returns whether this call delivered it.

    The claim is taken before delivery is attempted, so a requirement whose
    notification could not be delivered is dropped rather than retried on the
    next evaluation. That is what lets the landing trigger run repeatedly
    without the author receiving the same notification twice.
    """
    try:
        repo_name = normalize_repo(repo)
    except ValueError:
        logger.warning("notify: cannot notify for unparseable repo %r", repo)
        return False

    try:
        claimed = db.claim_notification(user_id, repo_name, requirement_id)
    except Exception:
        logger.warning(
            "notify: could not claim notification for %s %s",
            repo_name,
            requirement_id,
            exc_info=True,
        )
        return False

    if not claimed:
        logger.info("notify: %s %s already notified, suppressed", repo_name, requirement_id)
        return False

    return await send(user_id, title=title, body=body, click=click, tags=tags, priority=priority)

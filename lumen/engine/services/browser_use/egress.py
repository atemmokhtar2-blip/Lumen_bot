"""Egress policy for agent-driven browsing (SSRF denylist + pinned-IP proxy).

Replaces the old blanket "no browser in production" block with an enforced
network boundary:

* Chromium is launched with a per-context proxy that points at a loopback
  proxy owned by this process (``EgressProxy``). The proxy is the only way the
  browser reaches the network, including for loopback / private literals
  (``proxy server = per-context`` makes Chromium stop bypassing the proxy for
  localhost).
* The proxy accepts HTTPS ``CONNECT`` only (no cleartext HTTP, no other
  ports), resolves the host itself, refuses the request if *any* resolved
  address is not globally routable, and connects to the already-validated IP.
  Because the browser never resolves the name itself, DNS rebinding between
  "check" and "use" is not possible.
* ``check_url`` is a cheap pre-flight (scheme/host/port) used by the browser
  actions and the Playwright route handler as defence in depth.
"""
from __future__ import annotations

import asyncio
import base64
import hmac
import ipaddress
import logging
import secrets
import socket
from typing import Awaitable, Callable
from urllib.parse import urlsplit

logger = logging.getLogger("lumen.browser.egress")

ALLOWED_PORTS = frozenset({443})
_BLOCKED_SUFFIXES = (
    ".localhost", ".local", ".internal", ".localdomain", ".lan", ".home",
    ".corp", ".railway.internal",
)
_BLOCKED_NAMES = frozenset({
    "localhost", "metadata", "metadata.google.internal", "instance-data",
})
# Extra ranges that ``is_global`` alone does not make obvious / differs across
# Python minor versions.
_EXTRA_BLOCKED_V6 = tuple(ipaddress.ip_network(n) for n in (
    "2002::/16",      # 6to4 (embeds arbitrary IPv4)
    "2001::/32",      # Teredo
    "64:ff9b::/96",   # NAT64 well-known prefix (embeds IPv4)
    "fc00::/7",       # unique local
    "fe80::/10",      # link local
))
_EXTRA_BLOCKED_V4 = tuple(ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8",
    "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24", "192.168.0.0/16",
    "198.18.0.0/15", "224.0.0.0/4", "240.0.0.0/4",
))

Resolver = Callable[[str, int], Awaitable[list[str]]]


def ip_is_blocked(value: str) -> bool:
    """True when ``value`` is not a plain, globally routable unicast address."""
    try:
        ip = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return ip_is_blocked(str(ip.ipv4_mapped))
        if any(ip in n for n in _EXTRA_BLOCKED_V6):
            return True
    else:
        if any(ip in n for n in _EXTRA_BLOCKED_V4):
            return True
    return (
        not ip.is_global
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_private
        or ip.is_reserved
    )


def host_name_blocked(host: str) -> bool:
    h = (host or "").strip().rstrip(".").lower()
    if not h:
        return True
    if h in _BLOCKED_NAMES or h.endswith(_BLOCKED_SUFFIXES):
        return True
    try:  # literal IP: check immediately
        ipaddress.ip_address(h.strip("[]"))
        return ip_is_blocked(h.strip("[]"))
    except ValueError:
        pass
    # Chromium canonicalises numeric hosts (0x7f.1, 2130706433); refuse any
    # all-numeric / hex-looking label sets that are not a real dotted quad.
    labels = h.split(".")
    if all(l.isdigit() or l.lower().startswith("0x") for l in labels):
        return True
    return False


def check_url(url: str) -> tuple[bool, str]:
    """Static pre-flight. Returns (allowed, reason)."""
    raw = (url or "").strip()
    if not raw or len(raw) > 4096:
        return False, "bad_url"
    if raw == "about:blank":
        return True, "ok"
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        return False, "bad_url"
    if parts.scheme.lower() != "https":
        return False, "scheme_not_allowed"
    if parts.username or parts.password:
        return False, "credentials_in_url"
    host = parts.hostname or ""
    if host_name_blocked(host):
        return False, "host_blocked"
    if (port or 443) not in ALLOWED_PORTS:
        return False, "port_not_allowed"
    return True, "ok"


async def _default_resolver(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    seen: list[str] = []
    for fam, _t, _p, _c, sa in infos:
        if fam in (socket.AF_INET, socket.AF_INET6) and sa[0] not in seen:
            seen.append(sa[0])
    return seen


class EgressProxy:
    """Loopback CONNECT-only proxy that validates and pins destination IPs."""

    def __init__(
        self,
        *,
        resolver: Resolver | None = None,
        allow_private_for_tests: bool = False,
        allowed_ports: frozenset[int] = ALLOWED_PORTS,
        idle_timeout: float = 60.0,
    ) -> None:
        self._resolver = resolver or _default_resolver
        self._allow_private = allow_private_for_tests
        self._ports = allowed_ports
        self._idle = idle_timeout
        self._server: asyncio.AbstractServer | None = None
        self.port = 0
        self.username = "lumen"
        self.password = secrets.token_urlsafe(24)
        self.denied: list[tuple[str, str]] = []  # (host, reason), bounded

    @property
    def server_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def start(self) -> None:
        if self._server is not None:
            return
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            try:
                await self._server.wait_closed()
            except Exception:
                pass
            self._server = None

    def _deny(self, host: str, reason: str) -> None:
        self.denied.append((host[:200], reason))
        del self.denied[:-200]
        logger.warning("egress denied host=%s reason=%s", host[:120], reason)

    def _auth_ok(self, headers: dict[str, str]) -> bool:
        got = headers.get("proxy-authorization", "")
        want = "Basic " + base64.b64encode(
            f"{self.username}:{self.password}".encode()
        ).decode()
        return hmac.compare_digest(got, want)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        up_w: asyncio.StreamWriter | None = None
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            lines = head.decode("latin-1").split("\r\n")
            method, _, rest = lines[0].partition(" ")
            target = rest.rsplit(" ", 1)[0]
            headers = {}
            for ln in lines[1:]:
                if ":" in ln:
                    k, _, v = ln.partition(":")
                    headers[k.strip().lower()] = v.strip()
            if not self._auth_ok(headers):
                await self._reply(writer, 407, "Proxy Authentication Required")
                return
            if method.upper() != "CONNECT":
                self._deny(target, "method_not_allowed")
                await self._reply(writer, 405, "HTTPS only")
                return
            host, _, port_s = target.rpartition(":")
            host = host.strip("[]")
            try:
                port = int(port_s)
            except ValueError:
                await self._reply(writer, 400, "bad target")
                return
            if port not in self._ports:
                self._deny(host, "port_not_allowed")
                await self._reply(writer, 403, "port")
                return
            if not self._allow_private and host_name_blocked(host):
                self._deny(host, "host_blocked")
                await self._reply(writer, 403, "host")
                return
            try:
                addrs = await asyncio.wait_for(self._resolver(host, port), 8)
            except Exception:
                self._deny(host, "dns_failed")
                await self._reply(writer, 502, "dns")
                return
            if not addrs or (
                not self._allow_private and any(ip_is_blocked(a) for a in addrs)
            ):
                self._deny(host, "resolved_to_blocked_ip")
                await self._reply(writer, 403, "ip")
                return
            up_r = None
            for a in addrs:  # connect to the validated literal, never re-resolve
                try:
                    up_r, up_w = await asyncio.wait_for(asyncio.open_connection(a, port), 10)
                    break
                except Exception:
                    continue
            if up_r is None or up_w is None:
                await self._reply(writer, 502, "connect")
                return
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            await asyncio.gather(
                self._pipe(reader, up_w), self._pipe(up_r, writer), return_exceptions=True
            )
        except Exception:
            pass
        finally:
            for w in (writer, up_w):
                if w is not None:
                    try:
                        w.close()
                    except Exception:
                        pass

    async def _pipe(self, src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
        try:
            while True:
                chunk = await asyncio.wait_for(src.read(65536), self._idle)
                if not chunk:
                    break
                dst.write(chunk)
                await dst.drain()
        except Exception:
            pass
        finally:
            try:
                dst.close()
            except Exception:
                pass

    @staticmethod
    async def _reply(writer: asyncio.StreamWriter, code: int, msg: str) -> None:
        body = msg.encode()
        writer.write((
            f"HTTP/1.1 {code} {msg}\r\nContent-Length: {len(body)}\r\n"
            + ('Proxy-Authenticate: Basic realm="lumen"\r\n' if code == 407 else "")
            + "Connection: close\r\n\r\n"
            ).encode() + body
        )
        try:
            await writer.drain()
        except Exception:
            pass

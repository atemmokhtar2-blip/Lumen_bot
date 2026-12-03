"""Sealed site-login storage.

Each record is sealed with ``crypto_tokens.seal_token`` (AES-256-GCM) using
AAD ``sitevault|<user_id>|<host>`` so a ciphertext cannot be moved to another
user or another site. Backends: Postgres (durable, production) and in-memory
(tests / single-process dev). Only sealed blobs reach the backend.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urlsplit

from lumen.engine.services.crypto_tokens import seal_token, unseal_token

logger = logging.getLogger("lumen.site_vault")

_AUDIT: list[dict[str, Any]] = []
_AUDIT_LOCK = threading.Lock()


def _audit(event: str, **fields: Any) -> None:
    """Audit row. Never contains a username/password value."""
    row = {"event": event, "at": time.time(), **fields}
    with _AUDIT_LOCK:
        _AUDIT.append(row)
        del _AUDIT[:-500]
    logger.info("site_vault %s %s", event, fields)


def audit_log(limit: int = 50) -> list[dict[str, Any]]:
    with _AUDIT_LOCK:
        return list(_AUDIT[-limit:])


@dataclass(frozen=True)
class SiteLogin:
    host: str
    username: str = field(repr=False)
    password: str = field(repr=False)

    def __repr__(self) -> str:  # never leak into logs / tracebacks
        return f"SiteLogin(host={self.host!r}, username=***, password=***)"

    __str__ = __repr__


def normalize_host(url_or_host: str) -> str:
    raw = (url_or_host or "").strip().lower()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "https://" + raw
    try:
        host = urlsplit(raw).hostname or ""
    except ValueError:
        return ""
    host = host.rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    return host


def _aad(user_id: int, host: str) -> bytes:
    return f"sitevault|{int(user_id)}|{host}".encode()


class VaultBackend(Protocol):
    def put(self, user_id: int, host: str, sealed: str) -> None: ...
    def get(self, user_id: int, host: str) -> str | None: ...
    def delete(self, user_id: int, host: str) -> bool: ...
    def hosts(self, user_id: int) -> list[str]: ...
    def put_grant(self, user_id: int, host: str) -> None: ...
    def has_grant(self, user_id: int, host: str) -> bool: ...
    def delete_grants(self, user_id: int, host: str) -> None: ...


class MemoryBackend:
    def __init__(self) -> None:
        self._d: dict[tuple[int, str], str] = {}
        self._g: set[tuple[int, str]] = set()

    def put(self, user_id, host, sealed): self._d[(user_id, host)] = sealed
    def get(self, user_id, host): return self._d.get((user_id, host))
    def delete(self, user_id, host): return self._d.pop((user_id, host), None) is not None
    def hosts(self, user_id): return sorted(h for (u, h) in self._d if u == user_id)
    def put_grant(self, user_id, host): self._g.add((user_id, host))
    def has_grant(self, user_id, host): return (user_id, host) in self._g
    def delete_grants(self, user_id, host): self._g.discard((user_id, host))


class PostgresBackend:
    """Durable store. Schema mirrors alembic revision 20260903_0004."""

    _SCHEMA = """
    CREATE TABLE IF NOT EXISTS site_vault (
        user_id BIGINT NOT NULL, host TEXT NOT NULL, sealed_blob TEXT NOT NULL,
        created_at DOUBLE PRECISION NOT NULL, updated_at DOUBLE PRECISION NOT NULL,
        last_used_at DOUBLE PRECISION NOT NULL DEFAULT 0, PRIMARY KEY (user_id, host));
    CREATE TABLE IF NOT EXISTS site_grant (
        user_id BIGINT NOT NULL, host TEXT NOT NULL, granted_at DOUBLE PRECISION NOT NULL,
        PRIMARY KEY (user_id, host));
    """

    def __init__(self) -> None:
        self._ready = False

    def _pool(self):
        from lumen.platform.postgres_pool import get_postgres_pool
        pool = get_postgres_pool()
        if not self._ready:
            with pool.connection() as c:
                c.execute(self._SCHEMA)
            self._ready = True
        return pool

    def put(self, user_id, host, sealed):
        now = time.time()
        with self._pool().connection() as c:
            c.execute(
                "INSERT INTO site_vault(user_id,host,sealed_blob,created_at,updated_at) "
                "VALUES(%s,%s,%s,%s,%s) ON CONFLICT (user_id,host) DO UPDATE "
                "SET sealed_blob=EXCLUDED.sealed_blob, updated_at=EXCLUDED.updated_at",
                (user_id, host, sealed, now, now))

    def get(self, user_id, host):
        with self._pool().connection() as c:
            row = c.execute("SELECT sealed_blob FROM site_vault WHERE user_id=%s AND host=%s",
                            (user_id, host)).fetchone()
            if row:
                c.execute("UPDATE site_vault SET last_used_at=%s WHERE user_id=%s AND host=%s",
                          (time.time(), user_id, host))
        return row["sealed_blob"] if row else None

    def delete(self, user_id, host):
        with self._pool().connection() as c:
            return c.execute("DELETE FROM site_vault WHERE user_id=%s AND host=%s",
                             (user_id, host)).rowcount > 0

    def hosts(self, user_id):
        with self._pool().connection() as c:
            return [r["host"] for r in c.execute(
                "SELECT host FROM site_vault WHERE user_id=%s ORDER BY host", (user_id,)).fetchall()]

    def put_grant(self, user_id, host):
        with self._pool().connection() as c:
            c.execute("INSERT INTO site_grant(user_id,host,granted_at) VALUES(%s,%s,%s) "
                      "ON CONFLICT DO NOTHING", (user_id, host, time.time()))

    def has_grant(self, user_id, host):
        with self._pool().connection() as c:
            return c.execute("SELECT 1 FROM site_grant WHERE user_id=%s AND host=%s",
                             (user_id, host)).fetchone() is not None

    def delete_grants(self, user_id, host):
        with self._pool().connection() as c:
            c.execute("DELETE FROM site_grant WHERE user_id=%s AND host=%s", (user_id, host))


_backend: VaultBackend | None = None


def get_backend() -> VaultBackend:
    global _backend
    if _backend is None:
        import os
        from lumen.platform.runtime_config import database_url
        if (database_url() or "").strip():
            _backend = PostgresBackend()
        else:
            from lumen.platform.prod_security_gate import is_production_runtime
            if is_production_runtime():
                raise RuntimeError("site_vault requires DATABASE_URL in production")
            logger.warning("site_vault using in-memory backend (dev only)")
            _backend = MemoryBackend()
    return _backend


def set_backend(b: VaultBackend | None) -> None:
    global _backend
    _backend = b


def _uid(user_id: int) -> int:
    uid = int(user_id or 0)
    if uid <= 0:
        raise ValueError("invalid_user_id")
    return uid


def save_login(user_id: int, url_or_host: str, username: str, password: str) -> str:
    """Seal and store. Returns the normalized host. Raises on bad input."""
    uid = _uid(user_id)
    host = normalize_host(url_or_host)
    if not host or "." not in host or not username or not password:
        raise ValueError("invalid_login")
    if len(username) > 320 or len(password) > 1024:
        raise ValueError("login_too_long")
    sealed = seal_token(json.dumps({"u": username, "p": password}), aad=_aad(uid, host))
    if not sealed:
        raise RuntimeError("seal_failed")
    get_backend().put(uid, host, sealed)
    _audit("save", user_id=uid, host=host)
    return host


def _candidate_hosts(host: str) -> list[str]:
    import ipaddress
    try:  # IP literals never match by parent "domain"
        ipaddress.ip_address(host.strip("[]"))
        return [host]
    except ValueError:
        pass
    parts = host.split(".")
    # exact host first, then parents down to (but not including) the bare TLD
    return [".".join(parts[i:]) for i in range(len(parts) - 1)]


def resolve_site_login(user_id: int, url_or_host: str, *, purpose: str = "fill") -> SiteLogin | None:
    """The only reader. Matches the page's host exactly or via a stored parent domain."""
    uid = _uid(user_id)
    host = normalize_host(url_or_host)
    if not host:
        return None
    be = get_backend()
    for cand in _candidate_hosts(host):
        sealed = be.get(uid, cand)
        if not sealed:
            continue
        plain = unseal_token(sealed, aad=_aad(uid, cand))
        if not plain:
            _audit("unseal_failed", user_id=uid, host=cand)
            return None
        try:
            d = json.loads(plain)
            login = SiteLogin(host=cand, username=str(d["u"]), password=str(d["p"]))
        except (ValueError, KeyError):
            return None
        _audit("read", user_id=uid, host=cand, page_host=host, purpose=purpose)
        return login
    return None


def list_sites(user_id: int) -> list[str]:
    return get_backend().hosts(_uid(user_id))


def grant_site(user_id: int, url_or_host: str) -> str:
    uid, host = _uid(user_id), normalize_host(url_or_host)
    if not host:
        raise ValueError("invalid_host")
    get_backend().put_grant(uid, host)
    _audit("grant", user_id=uid, host=host)
    return host


def has_grant(user_id: int, url_or_host: str) -> bool:
    uid, host = _uid(user_id), normalize_host(url_or_host)
    be = get_backend()
    return any(be.has_grant(uid, c) for c in _candidate_hosts(host)) if host else False


def forget_site(user_id: int, url_or_host: str) -> bool:
    """Delete login + grant and the browser cookies for the host."""
    uid, host = _uid(user_id), normalize_host(url_or_host)
    if not host:
        return False
    be = get_backend()
    gone = be.delete(uid, host)
    be.delete_grants(uid, host)
    try:
        from lumen.engine.services.browser_use import profiles
        profiles.forget_host(uid, host)
    except Exception:  # noqa: BLE001
        logger.debug("profile forget failed", exc_info=True)
    _audit("forget", user_id=uid, host=host, existed=gone)
    return gone

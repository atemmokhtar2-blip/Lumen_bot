"""One-time link lane for collecting a site login outside the chat.

Token: 32 random bytes (urlsafe). Only sha256(token) is stored, bound to
(user_id, host), with a short TTL. ``consume`` is atomic and single-use
(Postgres ``DELETE ... RETURNING``). The API process (aiohttp) and the bot
process are separate, so the store is shared through Postgres in production.
"""
from __future__ import annotations

import hashlib
import logging
import secrets
import threading
import time
from dataclasses import dataclass

from .store import normalize_host

logger = logging.getLogger("lumen_api.site_login")

TTL_SEC = 15 * 60


@dataclass(frozen=True)
class LinkRecord:
    user_id: int
    host: str
    expires_at: float


def _h(token: str) -> str:
    return hashlib.sha256((token or "").encode()).hexdigest()


class MemoryLinks:
    def __init__(self) -> None:
        self._d: dict[str, LinkRecord] = {}
        self._lock = threading.Lock()

    def put(self, th, rec): 
        with self._lock: self._d[th] = rec
    def peek(self, th):
        with self._lock: return self._d.get(th)
    def take(self, th):
        with self._lock: return self._d.pop(th, None)


class PostgresLinks:
    _SCHEMA = """CREATE TABLE IF NOT EXISTS site_login_link (
        token_hash TEXT PRIMARY KEY, user_id BIGINT NOT NULL, host TEXT NOT NULL,
        expires_at DOUBLE PRECISION NOT NULL)"""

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

    def put(self, th, rec):
        with self._pool().connection() as c:
            c.execute("DELETE FROM site_login_link WHERE expires_at < %s", (time.time(),))
            c.execute("INSERT INTO site_login_link VALUES (%s,%s,%s,%s)", (th, rec.user_id, rec.host, rec.expires_at))

    def peek(self, th):
        with self._pool().connection() as c:
            r = c.execute("SELECT user_id,host,expires_at FROM site_login_link WHERE token_hash=%s", (th,)).fetchone()
        return LinkRecord(int(r["user_id"]), r["host"], float(r["expires_at"])) if r else None

    def take(self, th):
        with self._pool().connection() as c:
            r = c.execute("DELETE FROM site_login_link WHERE token_hash=%s RETURNING user_id,host,expires_at", (th,)).fetchone()
        return LinkRecord(int(r["user_id"]), r["host"], float(r["expires_at"])) if r else None


_store = None


def get_store():
    global _store
    if _store is None:
        from lumen.platform.runtime_config import database_url
        if (database_url() or "").strip():
            _store = PostgresLinks()
        else:
            from lumen.platform.prod_security_gate import is_production_runtime
            if is_production_runtime():
                raise RuntimeError("site login links require DATABASE_URL in production")
            _store = MemoryLinks()
    return _store


def set_store(s) -> None:
    global _store
    _store = s


def create_link(user_id: int, url_or_host: str, *, ttl: int = TTL_SEC) -> str:
    """Returns the opaque token (caller builds the URL from the public base)."""
    host = normalize_host(url_or_host)
    if int(user_id or 0) <= 0 or not host or "." not in host:
        raise ValueError("invalid_link_request")
    token = secrets.token_urlsafe(32)
    get_store().put(_h(token), LinkRecord(int(user_id), host, time.time() + ttl))
    logger.info("site_login: link minted user=%s host=%s token_hash_prefix=%s", int(user_id), host, _h(token)[:8])
    return token


def peek_link(token: str) -> LinkRecord | None:
    rec = get_store().peek(_h(token)) if token and len(token) < 128 else None
    return rec if rec and rec.expires_at > time.time() else None


def consume_link(token: str) -> LinkRecord | None:
    """Atomic single use. Expired links are consumed (deleted) and refused."""
    rec = get_store().take(_h(token)) if token and len(token) < 128 else None
    return rec if rec and rec.expires_at > time.time() else None


def build_url(token: str) -> str:
    from lumen.platform.runtime_config import public_base_url
    base = public_base_url()
    if not base.startswith("https://"):
        raise RuntimeError("public_base_url_not_https")
    return f"{base}/v1/site-login/{token}"

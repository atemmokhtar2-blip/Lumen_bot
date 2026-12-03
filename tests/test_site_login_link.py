"""M1.2 link lane: single-use, user+host bound, TTL, sealed on POST, no echo."""
from __future__ import annotations

import asyncio
import re

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from lumen.api.routes import site_login
from lumen.platform import site_vault as sv
from lumen.platform.site_vault import links

PW, USER = "Lnk-pass-4455", "carol@example.com"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("TBE_TOKEN_SECRET", "unit-test-secret-" + "x" * 32)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")
    sv.set_backend(sv.MemoryBackend())
    links.set_store(links.MemoryLinks())
    yield
    sv.set_backend(None)
    links.set_store(None)


def _app():
    app = web.Application()
    app.router.add_get("/v1/site-login/{token}", site_login.show_form)
    app.router.add_post("/v1/site-login/{token}", site_login.submit_form)
    return app


def _run(coro):
    return asyncio.run(coro)


def test_happy_path_single_use_and_sealed():
    token = links.create_link(7, "https://www.Shop.example/login")

    async def go():
        async with TestClient(TestServer(_app())) as c:
            r = await c.get(f"/v1/site-login/{token}")
            body = await r.text()
            assert r.status == 200 and "shop.example" in body and "no-store" in r.headers["Cache-Control"]
            assert "default-src 'none'" in r.headers["Content-Security-Policy"]
            # the form cannot pick user or host: extra fields are ignored
            r = await c.post(f"/v1/site-login/{token}", data={
                "username": USER, "password": PW, "host": "evil.example", "user_id": "999"})
            text = await r.text()
            assert r.status == 200 and PW not in text and USER not in text
            r2 = await c.post(f"/v1/site-login/{token}", data={"username": "x", "password": "y"})
            assert r2.status == 404                      # single use
            assert (await c.get(f"/v1/site-login/{token}")).status == 404
    _run(go())
    got = sv.resolve_site_login(7, "shop.example")
    assert (got.username, got.password) == (USER, PW)
    assert sv.has_grant(7, "shop.example")
    assert sv.resolve_site_login(999, "evil.example") is None and sv.list_sites(999) == []


def test_expired_unknown_and_incomplete():
    expired = links.create_link(7, "shop.example", ttl=-1)
    ok = links.create_link(7, "shop.example")

    async def go():
        async with TestClient(TestServer(_app())) as c:
            assert (await c.get(f"/v1/site-login/{expired}")).status == 404
            assert (await c.post(f"/v1/site-login/{expired}", data={"username": USER, "password": PW})).status == 404
            assert (await c.get("/v1/site-login/not-a-token")).status == 404
            # incomplete post does NOT burn the link
            assert (await c.post(f"/v1/site-login/{ok}", data={"username": USER})).status == 400
            assert (await c.post(f"/v1/site-login/{ok}", data={"username": USER, "password": PW})).status == 200
    _run(go())
    assert sv.resolve_site_login(7, "shop.example") is not None


def test_token_is_hashed_at_rest_and_validated():
    token = links.create_link(3, "shop.example")
    store = links.get_store()
    assert token not in store._d and links._h(token) in store._d
    for bad in [(0, "shop.example"), (3, ""), (3, "localhost")]:
        with pytest.raises(ValueError):
            links.create_link(*bad)


def test_build_url_requires_https_base(monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "http://insecure.example")
    with pytest.raises(RuntimeError):
        links.build_url("t")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://bot.example/")
    assert links.build_url("t") == "https://bot.example/v1/site-login/t"


def test_through_real_app_middleware(monkeypatch):
    """The real create_app() middleware chain must let the urlencoded form through."""
    import lumen.platform.rate_limit as rl

    class _L:
        def allow(self, *a, **k): return True
        def seconds_until_allow(self, *a, **k): return 0
    monkeypatch.setattr(rl, "get_rate_limiter", lambda: _L())
    from lumen.api.app import create_app
    token = links.create_link(11, "bank.example")

    async def go():
        async with TestClient(TestServer(create_app())) as c:
            assert (await c.get(f"/v1/site-login/{token}")).status == 200
            r = await c.post(f"/v1/site-login/{token}", data={"username": USER, "password": PW})
            assert r.status == 200 and PW not in await r.text()
    _run(go())
    assert sv.resolve_site_login(11, "bank.example").password == PW


def test_login_events_are_logged_without_secrets(caplog):
    import asyncio, logging
    from aiohttp.test_utils import TestClient, TestServer
    from lumen.api.login_server import create_login_app
    from lumen.platform.site_vault import links, store
    links.set_store(links.MemoryLinks())
    store.set_backend(store.MemoryBackend()) if hasattr(store, "MemoryBackend") else None
    caplog.set_level(logging.INFO)
    tok = links.create_link(7, "shop.example.com")

    async def go():
        async with TestClient(TestServer(create_login_app(), access_log=None)) as c:
            assert (await c.get(f"/v1/site-login/{tok}")).status == 200
            r = await c.post(f"/v1/site-login/{tok}", data={"username": "me@x.com", "password": "SuperSecret99"})
            assert r.status == 200
            assert (await c.post(f"/v1/site-login/{tok}", data={"username": "a", "password": "b"})).status == 404
    asyncio.run(go())
    # The test client's own aiohttp.access logger is a harness artifact; production runs the
    # login server with access_log=None (asserted below) and uses only our redacting middleware.
    import inspect
    from lumen.api import login_server
    assert "access_log=None" in inspect.getsource(login_server.serve_forever)
    caplog.records[:] = [r for r in caplog.records if r.name != "aiohttp.access"]
    log = "\n".join(r.getMessage() for r in caplog.records)
    assert "link minted user=7 host=shop.example.com token_hash_prefix=" in log
    assert "form submitted user=7 host=shop.example.com consumed=true" in log
    assert "token rejected" in log
    assert "access GET /v1/site-login/" + tok[:6] + "... 200" in log
    assert "access POST /v1/site-login/" + tok[:6] + "... 404" in log
    leaks = [(r.name, r.getMessage()[:90]) for r in caplog.records if tok in r.getMessage()]
    assert not leaks, leaks
    assert tok not in log and "SuperSecret99" not in log and "me@x.com" not in log

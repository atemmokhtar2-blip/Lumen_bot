"""M1.2: sealed site-login vault + browser-side fill (model never sees secrets)."""
from __future__ import annotations

import asyncio
import json

import pytest

from lumen.platform import site_vault as sv
from tests.test_browser_core import (  # reuse the local HTTPS server + manager helpers
    _test_manager, https_server, needs_browser, profile_root,
)

PW, USER = "S3cr3t-P@ss-xyz", "alice@example.com"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("TBE_TOKEN_SECRET", "unit-test-secret-" + "x" * 32)
    be = sv.MemoryBackend()
    sv.set_backend(be)
    yield be
    sv.set_backend(None)


def test_roundtrip_only_ciphertext_in_backend(_env):
    host = sv.save_login(1, "https://www.Shop.example/login", USER, PW)
    assert host == "shop.example"
    sealed = _env.get(1, "shop.example")
    assert sealed.startswith("enc3:") and PW not in sealed and USER not in sealed
    got = sv.resolve_site_login(1, "https://shop.example/cart")
    assert (got.username, got.password) == (USER, PW)
    assert PW not in repr(got) and PW not in str(got) and USER not in repr(got)


def test_subdomain_matches_parent_but_not_lookalike(_env):
    sv.save_login(1, "shop.example", USER, PW)
    assert sv.resolve_site_login(1, "https://accounts.shop.example/")
    assert sv.resolve_site_login(1, "https://evilshop.example/") is None
    assert sv.resolve_site_login(1, "https://shop.example.evil.com/") is None
    assert sv.resolve_site_login(1, "https://other.example/") is None


def test_aad_binds_user_and_host(_env):
    sv.save_login(1, "a.example", USER, PW)
    sv.save_login(1, "b.example", USER, "other-pass-1")
    # move user 1's ciphertext to user 2 / to another host: must not decrypt
    _env.put(2, "a.example", _env.get(1, "a.example"))
    assert sv.resolve_site_login(2, "a.example") is None
    _env.put(1, "b.example", _env.get(1, "a.example"))
    assert sv.resolve_site_login(1, "b.example") is None


def test_isolation_between_users(_env):
    sv.save_login(1, "shop.example", USER, PW)
    assert sv.resolve_site_login(2, "shop.example") is None
    assert sv.list_sites(2) == []


def test_bad_input_and_forget(_env):
    for args in [(1, "", USER, PW), (1, "localhost", USER, PW), (1, "a.example", "", PW), (0, "a.example", USER, PW)]:
        with pytest.raises(ValueError):
            sv.save_login(*args)
    sv.save_login(1, "a.example", USER, PW)
    sv.grant_site(1, "a.example")
    assert sv.has_grant(1, "https://a.example/x") and not sv.has_grant(2, "a.example")
    assert sv.forget_site(1, "a.example") is True
    assert sv.resolve_site_login(1, "a.example") is None and not sv.has_grant(1, "a.example")


def test_audit_never_contains_secrets(_env):
    sv.save_login(1, "a.example", USER, PW)
    sv.resolve_site_login(1, "a.example")
    blob = json.dumps(sv.audit_log(100))
    assert PW not in blob and USER not in blob and "read" in blob


@needs_browser
def test_vault_fill_browser_side_only(https_server, profile_root, _env):
    from lumen.engine.services.browser_use.secure_fill import vault_fill
    page_host = "127.0.0.1"

    async def run():
        m = _test_manager()
        try:
            s = await m.open_session(1)
            await m.navigate(s.session_id, https_server.replace("localhost", "127.0.0.1"))
            snap = await m.snapshot(s.session_id)
            u = next(e for e in snap["elements"] if e["tag"] == "input" and not e.get("sensitive"))
            p = next(e for e in snap["elements"] if e.get("type") == "password")
            # no login saved yet
            r = await vault_fill(m, s.session_id, 1, u["ref"], p["ref"])
            assert r["error"] == "no_saved_login"
            sv.save_login(1, "localhost.test", USER, PW)  # different host: must not match
            assert (await vault_fill(m, s.session_id, 1, u["ref"], p["ref"]))["error"] == "no_saved_login"
            sv.save_login(1, page_host, USER, PW)
            # grant required first
            assert (await vault_fill(m, s.session_id, 1, u["ref"], p["ref"]))["error"] == "grant_required"
            sv.grant_site(1, page_host)
            # wrong user cannot use another user's session
            assert (await vault_fill(m, s.session_id, 2, u["ref"], p["ref"]))["error"] == "session_user_mismatch"
            # ref type checks
            assert (await vault_fill(m, s.session_id, 1, p["ref"], ""))["error"] == "username_ref_is_password_field"
            assert (await vault_fill(m, s.session_id, 1, "", u["ref"]))["error"] == "password_ref_not_password_field"
            res = await vault_fill(m, s.session_id, 1, u["ref"], p["ref"])
            assert res == {"ok": True, "filled": ["username", "password"], "host": page_host}
            # value really landed in the page, but the model-visible views never show it
            assert await s.page.locator(f'[data-lref="{p["ref"]}"]').input_value() == PW
            text = await m.snapshot_text(s.session_id)
            assert PW not in text and PW not in json.dumps(res)
            assert PW not in json.dumps(await m.snapshot(s.session_id))
        finally:
            await m.shutdown()
    asyncio.run(run())


def test_ip_literal_hosts_match_exactly_only(_env):
    sv.save_login(1, "10.0.0.1", USER, PW)
    assert sv.resolve_site_login(1, "https://10.0.0.1/") is not None
    assert sv.resolve_site_login(1, "https://99.0.0.1/") is None
    assert sv.resolve_site_login(1, "https://0.0.1/") is None

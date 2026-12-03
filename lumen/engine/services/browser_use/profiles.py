"""Per-user browser state, sealed at rest.

Cookies / localStorage are Playwright ``storage_state`` JSON, sealed with the
repo's AES-256-GCM helper (``crypto_tokens.seal_token``) using an AAD bound to
the user id, so a state file cannot be loaded for another user. Files live in a
per-user directory (mode 0700) and are written atomically (0600).
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

from lumen.engine.services.crypto_tokens import seal_token, unseal_token


def profile_root() -> Path:
    raw = (os.getenv("BROWSER_PROFILE_ROOT") or "").strip()
    root = Path(raw) if raw else Path(tempfile.gettempdir()) / "lumen_browser"
    root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    return root


def _uid(user_id: int) -> int:
    uid = int(user_id)
    if uid < 0:
        raise ValueError("invalid_user_id")
    return uid


def user_dir(user_id: int) -> Path:
    d = profile_root() / "users" / str(_uid(user_id))
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _aad(user_id: int) -> bytes:
    return f"browser_state|{_uid(user_id)}".encode()


def state_path(user_id: int) -> Path:
    return user_dir(user_id) / "browser_state.enc"


def save_state(user_id: int, storage_state: dict) -> None:
    sealed = seal_token(json.dumps(storage_state, separators=(",", ":")), aad=_aad(user_id))
    if not sealed:
        return
    path = state_path(user_id)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".st-")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(sealed)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def load_state(user_id: int) -> dict | None:
    path = state_path(user_id)
    if not path.is_file():
        return None
    plain = unseal_token(path.read_text(), aad=_aad(user_id))
    if not plain:
        return None
    try:
        data = json.loads(plain)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def host_of(domain: str) -> str:
    return re.sub(r"^\.", "", (domain or "").strip().lower())


def forget_host(user_id: int, host: str) -> int:
    """Drop cookies/localStorage for ``host`` (and subdomains). Returns removed count."""
    st = load_state(user_id)
    if not st:
        return 0
    h = host_of(host)
    if not h:
        return 0

    def _match(d: str) -> bool:
        d = host_of(d)
        return d == h or d.endswith("." + h) or h.endswith("." + d)

    cookies = list(st.get("cookies") or [])
    kept = [c for c in cookies if not _match(str(c.get("domain") or ""))]
    origins = list(st.get("origins") or [])
    kept_o = [o for o in origins if not _match(re.sub(r"^https?://", "", str(o.get("origin") or "")).split("/")[0].split(":")[0])]
    removed = (len(cookies) - len(kept)) + (len(origins) - len(kept_o))
    st["cookies"], st["origins"] = kept, kept_o
    save_state(user_id, st)
    return removed


def delete_user(user_id: int) -> None:
    p = state_path(user_id)
    if p.exists():
        p.unlink()

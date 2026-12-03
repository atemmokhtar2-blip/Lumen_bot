"""Site-login vault v1: per-user, per-site logins sealed at rest.

Product code must use ``resolve_site_login`` / ``save_login``; the model never
receives a ``SiteLogin`` (``vault_fill`` hands it to the browser only).
"""
from .store import (  # noqa: F401
    SiteLogin, VaultBackend, MemoryBackend, PostgresBackend, audit_log,
    forget_site, get_backend, grant_site, has_grant, list_sites,
    normalize_host, resolve_site_login, save_login, set_backend,
)

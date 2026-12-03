# Assistant layer M1: status (branch assistant/m1-browser-core)

Done and tested (tests/test_browser_core.py, tests/test_site_vault.py, 51 tests):
- M1.1 `lumen/engine/services/browser_use/`: egress proxy (HTTPS CONNECT only, :443, public IPs only, pinned resolution),
  sealed per-user storage state, sessions with context cap, DOM snapshot with refs and password masking.
- M1.2 `lumen/platform/site_vault/` + alembic 20260903_0004 + `browser_use/vault_fill.py`.

Not done yet: M1.3 assistant loop (needs ContextVar tool set in agent_brain, assistant_runtime, router capability,
Telegram vault collection + screenshot send), M1.4 pay gate (guard.py + HITL, amount in raw params, avoid keys containing
key/token/secret/password), M1.5 Dockerfile + ASSISTANT_ENABLED flag.

Baseline (untouched Lumen branch) test failures are recorded per file; only compare against those.
Existing browser block in cline_runtime/agent_fs is intentionally left in place (coding loop); the assistant uses its own dispatcher.

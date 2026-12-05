# Assistant layer: status (branch Lumen)

The assistant vertical slice is built, merged and running in production. This file
used to say M1.3-M1.5 were "not done yet"; that stopped being true when the
`assistant/*` pull requests (#76-#83) landed on `Lumen`.

## Shipped

- **M1.1 browser core** — `lumen/engine/services/browser_use/`: egress proxy (HTTPS
  CONNECT only, :443, globally routable IPs only, pinned resolution), sealed per-user
  storage state, sessions with a context cap, DOM snapshot with stable refs and
  password masking.
- **M1.2 site vault** — `lumen/platform/site_vault/` + alembic `20260903_0004` +
  `browser_use/secure_fill.py`: AES-GCM sealed per (user, host), grant required before
  the first fill, the model passes refs only and never receives a value.
- **Login link lane** — `site_vault/links.py` (32-byte token, sha256 at rest, bound to
  user+host, 15 min TTL, single use) and `/v1/site-login/{token}` (form shows the host
  only, CSP `default-src 'none'`, `no-store`). `main.py` serves it from the minimal
  login server when `ASSISTANT_ENABLED=1` and the B2B API is off. A password typed in
  chat is never recorded: the wall stops the task and mints the link instead.
- **M1.3 assistant loop** — `lumen/engine/services/assistant_runtime/`: `run_task`
  (goal -> decide -> tool -> observation), the tool menu (`browser_open`,
  `browser_snapshot`, `browser_click`, `browser_type`, `browser_press`,
  `browser_scroll`, `browser_screenshot`, `vault_fill`, `ask_user`, `finish`),
  page-wall detection on the server side (login / verify), and the bot hooks
  (`/do`, `نفذ:`, `/forget`, screenshot sends, resume on «تم»).
- **M1.4 pay / irreversible gate** — `browser_use/guard.py` runs before every click
  and Enter; a match raises `ApprovalRequired`, the runtime parks the task, and
  `assistant_bridge` binds it to HITL with the amount on screen. The grant is bound
  to the live params digest, so a changed total or page needs a fresh approval.
- **M1.5 deployment** — Dockerfile with the Chromium headless shell, `ASSISTANT_ENABLED`
  gate, `ASSISTANT_USER_IDS` allowlist.

## Tests

- `tests/test_browser_core.py` — browser core, egress denylist, sealed profiles.
- `tests/test_site_vault.py` — sealing, grants, host binding.
- `tests/test_assistant_runtime.py` — scripted-model loop against a local HTTPS server
  (login without the password reaching the model, pay click stopped and not executed).
- `tests/test_assistant_bridge.py` — triggers, replies, screenshots, resume.
- `tests/test_assistant_pay_gate.py` — park, confirm, reject, changed amount.
- `tests/test_assistant_llm_failover.py` — provider order and failover.
- `tests/test_assistant_gate_labels.py` — the order-completing label family and the
  amount quoted in the approval.

## Known gaps

- Captcha / OTP / checkpoint pages are detected and stop the task with
  `needs_user_verification`; they are not solved.
- The step budget (`ASSISTANT_MAX_STEPS`, default 14) is tight for a multi-page
  checkout, and a snapshot taken immediately after a click can still show the previous
  page's DOM, which costs steps on `stale_ref`.
- `PUBLIC_BASE_URL` must be set on the service or the login wall cannot mint a link.
- Provider pool caps (`ASSISTANT_MAX_LLM_CALLS`) and per-task time budget end a task
  with a plain explanation rather than a retry.

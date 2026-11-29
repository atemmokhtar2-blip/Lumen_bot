"""Managed bot hosting API — sandbox-scoped paths only."""
from __future__ import annotations

from pathlib import Path

import asyncio
import logging

from aiohttp import web

from lumen.api.auth import require_tenant
from lumen.api.ownership import reject_identity_spoof
from lumen.api.security import (
    safe_json_body,
    stable_tenant_uid,
    validate_tenant_project_path,
)
from lumen.platform.billing import get_billing
from lumen.platform.metering import get_metering
from lumen.engine.services.hosting import get_hosting_service

logger = logging.getLogger("api.hosts")


def _tenant_user_id(tenant_id: str) -> int:
    return stable_tenant_uid(tenant_id)


async def host_start(request: web.Request) -> web.Response:
    tenant = require_tenant(request)
    body = await safe_json_body(request, max_bytes=65536)
    reject_identity_spoof(body, tenant_id=tenant.tenant_id)
    # Balance lifecycle gate — fail-closed in production
    import os as _os
    _dev = (_os.getenv("ENVIRONMENT") or _os.getenv("TBE_ENV") or "").strip().lower() in {
        "dev", "development", "local", "test",
    }
    try:
        from lumen.platform.balance_lifecycle import get_balance_lifecycle
        from lumen.platform.rating_engine import reserve_for_hosting
        from lumen.platform.credits import get_credit_service
        import time as _time
        ok_h, reason_h = get_balance_lifecycle().is_hosting_allowed(tenant.tenant_id)
        if not ok_h:
            return web.json_response({"ok": False, "error": reason_h}, status=402)
        res = reserve_for_hosting(
            get_credit_service(),
            tenant.tenant_id,
            hours=1,
            ram_mb=256,
            reference_id="host_start",
            idempotency_key=f"reserve-host-{tenant.tenant_id}-{int(_time.time()) // 3600}",
        )
        if not res.ok and "insufficient" in (res.reason or ""):
            return web.json_response(
                {"ok": False, "error": res.reason, "hint": "top up credits before hosting"},
                status=402,
            )
    except Exception as _bal_exc:
        logger.exception("balance gate error")
        if not _dev:
            return web.json_response(
                {"ok": False, "error": "balance_gate_unavailable"},
                status=503,
            )
    project_path = str(body.get("project_path") or "").strip()
    bot_token = str(body.get("bot_token") or body.get("token") or "").strip()
    host_mode = str(body.get("host_mode") or "").strip().lower()
    project_kind = str(body.get("project_kind") or body.get("kind") or "").strip().lower()
    slug = str(body.get("slug") or "").strip()

    # Phase 3: HTTP public hosting — no bot token
    if host_mode in {"http_public", "http", "web"} or project_kind in {
        "web_site", "web_api", "cli_app", "library", "general_app",
    }:
        try:
            safe_path = validate_tenant_project_path(tenant.tenant_id, project_path)
        except ValueError as exc:
            logger.warning("host_start http path rejected tenant=%s reason=%s", tenant.tenant_id, exc)
            raise web.HTTPBadRequest(
                text='{"error":"project_path_outside_sandbox"}',
                content_type="application/json",
            )
        svc = get_hosting_service()
        uid = _tenant_user_id(tenant.tenant_id)
        result = await asyncio.to_thread(
            lambda: svc.start_http_public(
                user_id=uid,
                project_path=str(safe_path),
                project_kind=project_kind or "web_api",
                language=str(body.get("language") or body.get("runtime_language") or "python").strip().lower() or "python",
                slug=slug or Path(str(safe_path)).name,
                tenant_id=tenant.tenant_id,
                start_command=str(body.get("start_command") or body.get("entry_point") or ""),
            )
        )
        try:
            get_metering().record(tenant.tenant_id, host_starts=1, event="host_start_http")
        except Exception:
            pass
        return web.json_response(
            {
                "ok": result.ok,
                "message": result.message,
                "host_mode": "http_public",
                "instance": {
                    "id": getattr(result.instance, "instance_id", None) if result.instance else None,
                    "public_url": getattr(result.instance, "public_url", "") if result.instance else "",
                    "slug": getattr(result.instance, "slug", "") if result.instance else "",
                    "health_url": getattr(result.instance, "health_url", "") if result.instance else "",
                    "status": getattr(result.instance, "status", "") if result.instance else "",
                    "internal_port": getattr(result.instance, "internal_port", 0) if result.instance else 0,
                },
            },
            status=200 if result.ok else 422,
        )

    try:
        safe_path = validate_tenant_project_path(tenant.tenant_id, project_path)
    except ValueError as exc:
        logger.warning(
            "host_start path rejected tenant=%s reason=%s",
            tenant.tenant_id,
            exc,
        )
        raise web.HTTPBadRequest(
            text='{"error":"project_path_outside_sandbox"}',
            content_type="application/json",
        )

    if not bot_token or ":" not in bot_token or len(bot_token) < 30:
        raise web.HTTPBadRequest(
            text='{"error":"bot_token_required"}',
            content_type="application/json",
        )

    svc = get_hosting_service()
    uid = _tenant_user_id(tenant.tenant_id)
    current = len(svc.list_for_user(uid, tenant_id=tenant.tenant_id))
    ok, reason = get_billing().enforce_hosting(tenant.tenant_id, current)
    if not ok:
        raise web.HTTPPaymentRequired(
            text=f'{{"error":"{reason}"}}',
            content_type="application/json",
        )

    result = await asyncio.to_thread(
        lambda: svc.start(
            user_id=uid,
            project_path=str(safe_path),
            bot_token=bot_token,
            bot_username=str(body.get("bot_username") or ""),
            tenant_id=tenant.tenant_id,
        )
    )
    if result.ok:
        get_metering().record(tenant.tenant_id, host_starts=1, event="host_start")
    inst = result.instance
    return web.json_response(
        {
            "ok": result.ok,
            "message": result.message,
            "instance": None
            if not inst
            else {
                "instance_id": inst.instance_id,
                "status": inst.status,
                "project_path": inst.project_path,
                "bot_username": inst.bot_username,
                "pid": inst.pid,
                "sandbox_backend": getattr(inst, "sandbox_backend", "") or "",
                "public_base_url": getattr(inst, "public_base_url", "") or "",
                "version_ref": getattr(inst, "version_ref", "") or "",
                "last_health_at": getattr(inst, "last_health_at", 0) or 0,
                "entry_point": getattr(inst, "entry_point", "") or "",
            },
        },
        status=200 if result.ok else 422,
    )


async def host_stop(request: web.Request) -> web.Response:
    tenant = require_tenant(request)
    body = await safe_json_body(request, max_bytes=65536)
    reject_identity_spoof(body, tenant_id=tenant.tenant_id)
    instance_id = str(body.get("instance_id") or "").strip()
    if not instance_id or len(instance_id) > 128:
        raise web.HTTPNotFound(
            text='{"error":"instance_not_found"}',
            content_type="application/json",
        )
    uid = _tenant_user_id(tenant.tenant_id)
    # Explicit ownership probe before stop (uniform 404)
    svc = get_hosting_service()
    inst = svc.get(instance_id, user_id=uid, tenant_id=tenant.tenant_id)
    if inst is None:
        raise web.HTTPNotFound(
            text='{"error":"instance_not_found"}',
            content_type="application/json",
        )
    result = await asyncio.to_thread(
        lambda: svc.stop(instance_id=instance_id, user_id=uid, tenant_id=tenant.tenant_id)
    )
    try:
        from lumen.platform.sanitize import sanitize_error
        msg = sanitize_error(str(result.message or ""), max_len=300)
    except Exception:
        msg = "host_operation_completed" if result.ok else "host_operation_failed"
    return web.json_response({"ok": result.ok, "message": msg})


async def host_status(request: web.Request) -> web.Response:
    tenant = require_tenant(request)
    uid = _tenant_user_id(tenant.tenant_id)
    instances = get_hosting_service().list_for_user(uid, tenant_id=tenant.tenant_id)
    return web.json_response(
        {
            "ok": True,
            "instances": [
                {
                    "instance_id": i.instance_id,
                    "status": i.status,
                    "project_path": i.project_path,
                    "bot_username": i.bot_username,
                    "pid": i.pid,
                    "last_error": i.last_error,
                    "sandbox_backend": getattr(i, "sandbox_backend", "") or "",
                    "public_base_url": getattr(i, "public_base_url", "") or "",
                    "version_ref": getattr(i, "version_ref", "") or "",
                    "last_health_at": getattr(i, "last_health_at", 0) or 0,
                }
                for i in instances
            ],
        }
    )


async def host_diagnose(request: web.Request) -> web.Response:
    tenant = require_tenant(request)
    body = await safe_json_body(request, required=False, max_bytes=65536)
    reject_identity_spoof(body, tenant_id=tenant.tenant_id)
    instance_id = str(
        body.get("instance_id") or request.rel_url.query.get("instance_id") or ""
    ).strip()
    uid = _tenant_user_id(tenant.tenant_id)
    result = await asyncio.to_thread(
        lambda: get_hosting_service().diagnose(
            user_id=uid, instance_id=instance_id or None, tenant_id=tenant.tenant_id
        )
    )
    return web.json_response(
        {"ok": result.ok, "message": result.message, "details": result.details}
    )


async def host_list_versions(request: web.Request) -> web.Response:
    tenant = require_tenant(request)
    body = await safe_json_body(request, max_bytes=65536)
    reject_identity_spoof(body, tenant_id=tenant.tenant_id)
    project_path = str(body.get("project_path") or "").strip()
    try:
        safe_path = validate_tenant_project_path(tenant.tenant_id, project_path)
    except ValueError:
        raise web.HTTPBadRequest(
            text='{"error":"project_path_outside_sandbox"}',
            content_type="application/json",
        )
    from lumen.engine.services.hosting.versions import list_versions

    return web.json_response({"ok": True, "versions": list_versions(safe_path)})


async def host_restore_version(request: web.Request) -> web.Response:
    tenant = require_tenant(request)
    body = await safe_json_body(request, max_bytes=65536)
    reject_identity_spoof(body, tenant_id=tenant.tenant_id)
    project_path = str(body.get("project_path") or "").strip()
    version_ref = str(body.get("version_ref") or "").strip()
    if not version_ref:
        raise web.HTTPBadRequest(
            text='{"error":"version_ref_required"}',
            content_type="application/json",
        )
    try:
        safe_path = validate_tenant_project_path(tenant.tenant_id, project_path)
    except ValueError:
        raise web.HTTPBadRequest(
            text='{"error":"project_path_outside_sandbox"}',
            content_type="application/json",
        )
    from lumen.engine.services.hosting.versions import restore_version

    try:
        result = await asyncio.to_thread(lambda: restore_version(safe_path, version_ref))
    except FileNotFoundError:
        raise web.HTTPNotFound(
            text='{"error":"version_not_found"}',
            content_type="application/json",
        )
    return web.json_response({"ok": True, **result})


async def host_logs(request: web.Request) -> web.Response:
    tenant = require_tenant(request)
    body = await safe_json_body(request, max_bytes=65536)
    reject_identity_spoof(body, tenant_id=tenant.tenant_id)
    instance_id = str(body.get("instance_id") or "").strip()
    limit = int(body.get("limit") or 100)
    if not instance_id:
        raise web.HTTPBadRequest(text='{"error":"instance_id_required"}', content_type="application/json")
    uid = _tenant_user_id(tenant.tenant_id)
    result = await asyncio.to_thread(
        lambda: get_hosting_service().logs(user_id=uid, instance_id=instance_id, limit=limit, tenant_id=tenant.tenant_id)
    )
    return web.json_response(
        {
            "ok": result.ok,
            "message": result.message,
            "details": result.details,
            "instance_id": instance_id,
        },
        status=200 if result.ok else 422,
    )


async def host_redeploy(request: web.Request) -> web.Response:
    """Stop then start again — requires bot_token in body (not stored plaintext)."""
    tenant = require_tenant(request)
    body = await safe_json_body(request, max_bytes=65536)
    reject_identity_spoof(body, tenant_id=tenant.tenant_id)
    instance_id = str(body.get("instance_id") or "").strip()
    bot_token = str(body.get("bot_token") or body.get("token") or "").strip()
    if not instance_id or not bot_token:
        raise web.HTTPBadRequest(
            text='{"error":"instance_id_and_bot_token_required"}',
            content_type="application/json",
        )
    uid = _tenant_user_id(tenant.tenant_id)
    svc = get_hosting_service()
    inst = svc.get(instance_id, user_id=uid, tenant_id=tenant.tenant_id)
    if inst is None:
        raise web.HTTPNotFound(text='{"error":"instance_not_found"}', content_type="application/json")
    await asyncio.to_thread(lambda: svc.stop(instance_id=instance_id, user_id=uid, tenant_id=tenant.tenant_id))
    result = await asyncio.to_thread(
        lambda: svc.start(
            user_id=uid,
            project_path=inst.project_path,
            bot_token=bot_token,
            bot_username=inst.bot_username or "",
            entry_point=getattr(inst, "entry_point", "") or "",
            tenant_id=tenant.tenant_id,
        )
    )
    return web.json_response(
        {
            "ok": result.ok,
            "message": result.message,
            "instance": None
            if not result.instance
            else {
                "instance_id": result.instance.instance_id,
                "status": result.instance.status,
                "public_base_url": getattr(result.instance, "public_base_url", "") or "",
                "version_ref": getattr(result.instance, "version_ref", "") or "",
            },
        },
        status=200 if result.ok else 422,
    )


async def host_delete(request: web.Request) -> web.Response:
    """Stop instance and remove from registry (project files retained)."""
    tenant = require_tenant(request)
    body = await safe_json_body(request, max_bytes=65536)
    reject_identity_spoof(body, tenant_id=tenant.tenant_id)
    instance_id = str(body.get("instance_id") or "").strip()
    if not instance_id:
        raise web.HTTPBadRequest(text='{"error":"instance_id_required"}', content_type="application/json")
    uid = _tenant_user_id(tenant.tenant_id)
    svc = get_hosting_service()
    inst = svc.get(instance_id, user_id=uid, tenant_id=tenant.tenant_id)
    if inst is None:
        raise web.HTTPNotFound(text='{"error":"instance_not_found"}', content_type="application/json")
    stopped = await asyncio.to_thread(
        lambda: svc.stop(instance_id=instance_id, user_id=uid, tenant_id=tenant.tenant_id)
    )
    if not stopped.ok:
        return web.json_response(
            {"ok": False, "error": "instance_stop_failed", "message": stopped.message},
            status=409,
        )
    deleted = await asyncio.to_thread(
        lambda: svc.delete(instance_id=instance_id, user_id=uid, tenant_id=tenant.tenant_id)
    )
    if not deleted.ok:
        raise web.HTTPNotFound(text='{"error":"instance_not_found"}', content_type="application/json")
    return web.json_response({"ok": True, "message": "instance_deleted", "instance_id": instance_id})

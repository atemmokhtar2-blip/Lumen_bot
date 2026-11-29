"""
HostingService — PERMANENT_HOST plane only (long-running / commercial).

NOT the chat trial path. Trial is LiveRunner (TRIAL_CHAT).

Manages long-running bot processes for the owner:
  start / stop / status / diagnose (via Error Intelligence)

Isolation: Firecracker in production (see sandbox_runtime.select + market_gate).
State persisted under OUTPUT_DIR/hosting_state.json.
"""

from __future__ import annotations

from lumen.platform.paths import default_output_dir as _cm_default_output_dir

import hashlib
import json
import logging
import os
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ...schemas.error_contract import ErrorContract
from .state_lock import atomic_write_text, exclusive_state_lock
from .state_store import HostingStateStore, get_host_state_store
from .models import HostInstance, HostResult

logger = logging.getLogger("tbe.hosting")


class HostingService:
    """Owner-scoped hosting manager."""

    def __init__(self, state_dir: str | Path | None = None) -> None:
        base = Path(state_dir or os.getenv("OUTPUT_DIR") or _cm_default_output_dir()).resolve()
        self.output_root = base
        self.state_dir = base / "hosting"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.state_file = self.state_dir / "instances.json"  # legacy JSON (migrated once)
        self._store = get_host_state_store(self.state_dir / "instances.sqlite3")
        self._instances: dict[str, HostInstance] = {}
        self._load()

    def _lock_path(self) -> Path:
        return self.state_dir / "instances.lock"

    def _inst_from_row(self, row: dict) -> HostInstance:
        """Load instance via Pydantic trust-boundary contract (HostInstanceRecord)."""
        from lumen.engine.schemas.hosting_contract import HostInstanceRecord

        return HostInstanceRecord.from_row(dict(row or {})).to_host_instance()

    def _load_unlocked(self) -> None:
        """Reload registry from SQLite (source of truth); migrate legacy JSON once."""
        try:
            rows = self._store.list_all()
            if not rows and self.state_file.exists():
                # one-time migration from legacy JSON
                try:
                    data = json.loads(self.state_file.read_text(encoding="utf-8"))
                    for row in data.get("instances", []):
                        legacy_row = dict(row or {})
                        # Old JSON records without an explicit tenant field have
                        # ambiguous ownership. Never silently expose them as Telegram.
                        if "tenant_id" not in legacy_row:
                            legacy_row["tenant_id"] = "legacy:unscoped"
                        inst = self._inst_from_row(legacy_row)
                        from lumen.engine.schemas.hosting_contract import HostInstanceRecord

                        self._store.upsert(
                            HostInstanceRecord.from_host_instance(inst).to_persist_dict()
                        )
                    rows = self._store.list_all()
                    # archive legacy file
                    try:
                        self.state_file.rename(self.state_file.with_suffix(".json.migrated"))
                    except Exception:
                        pass
                except Exception:
                    rows = []
            self._instances = {
                r["instance_id"]: self._inst_from_row(r) for r in rows
            }
            # Redis hydrate: merge instances visible to other workers
            try:
                from lumen.engine.services.hosting import redis_state as host_redis
                # Best-effort: any Redis keys we can list via user scans is limited;
                # refresh known ids from store already loaded, and accept Redis as
                # newer status if present.
                for iid, inst in list(self._instances.items()):
                    remote = host_redis.get_instance(iid)
                    if not remote:
                        continue
                    if float(remote.get("last_health_at") or 0) >= float(inst.last_health_at or 0):
                        self._instances[iid] = self._inst_from_row(remote)
            except Exception:
                pass
        except Exception:
            self._instances = {}

    def _load(self) -> None:
        try:
            with exclusive_state_lock(self._lock_path()):
                self._load_unlocked()
        except Exception:
            self._instances = {}

    def _save_unlocked(self) -> None:
        """Persist each instance after Pydantic contract validation (trust boundary)."""
        from lumen.engine.schemas.hosting_contract import HostInstanceRecord
        from lumen.engine.services.hosting import redis_state as host_redis

        for inst in self._instances.values():
            record = HostInstanceRecord.from_host_instance(inst)
            payload = record.to_persist_dict()
            # Durable truth = Postgres/SQLite via self._store (already written above).
            # Redis is a hot multi-worker cache only — never abort a successful
            # host start because the cache write failed (missing REDIS_URL,
            # TLS flake, brief outage). Health/ingress rehydrate from DB.
            self._store.upsert(payload)
            try:
                ok_r = host_redis.put_instance(payload)
                if ok_r is False:
                    logger.warning(
                        "host redis cache miss on put instance_id=%s — durable store ok",
                        payload.get("instance_id"),
                    )
            except Exception as exc:
                logger.warning(
                    "host redis cache error on put: %s — durable store ok",
                    type(exc).__name__,
                )

    def _save(self) -> None:
        with exclusive_state_lock(self._lock_path()):
            self._save_unlocked()

    def iter_running_instances(self) -> list[HostInstance]:
        """All running instances visible to this worker (memory + durable store).

        Health monitor must not depend on in-memory map alone.
        """
        by_id: dict[str, HostInstance] = {}
        for inst in list(self._instances.values()):
            if str(getattr(inst, "status", "") or "") == "running":
                by_id[str(inst.instance_id)] = inst
        try:
            store = getattr(self, "_store", None) or get_host_state_store()
            rows = store.list_all() if store is not None and hasattr(store, "list_all") else []
            for row in rows or []:
                if not isinstance(row, dict):
                    continue
                if str(row.get("status") or "") != "running":
                    continue
                inst = self._inst_from_row(row) if hasattr(self, "_inst_from_row") else None
                if inst is None:
                    continue
                by_id[str(inst.instance_id)] = inst
                self._instances[str(inst.instance_id)] = inst
        except Exception:
            pass
        return list(by_id.values())

    def list_for_user(self, user_id: int, *, tenant_id: str = "") -> list[HostInstance]:
        from lumen.platform.tenant_isolation import assert_instance_owner

        out: dict[str, HostInstance] = {}
        for inst in self._instances.values():
            if assert_instance_owner(inst, user_id=user_id, tenant_id=tenant_id):
                out[inst.instance_id] = inst
        try:
            from lumen.engine.services.hosting import redis_state as host_redis
            for remote in host_redis.list_for_user(int(user_id), tenant_id=tenant_id):
                inst = self._inst_from_row(remote)
                if not assert_instance_owner(inst, user_id=user_id, tenant_id=tenant_id):
                    continue
                out[inst.instance_id] = inst
                self._instances[inst.instance_id] = inst
        except Exception:
            logger.exception("tenant-scoped host list failed")
        return list(out.values())

    def get(
        self,
        instance_id: str,
        user_id: int | None = None,
        *,
        tenant_id: str = "",
    ) -> HostInstance | None:
        inst = self._instances.get(instance_id)
        if inst is None:
            try:
                from lumen.engine.services.hosting import redis_state as host_redis
                remote = host_redis.get_instance(str(instance_id), tenant_id=tenant_id or "")
                if remote:
                    inst = self._inst_from_row(remote)
                    self._instances[str(instance_id)] = inst
            except Exception:
                inst = None
        if inst is None:
            return None
        from lumen.platform.tenant_isolation import assert_instance_owner
        if not assert_instance_owner(inst, user_id=user_id, tenant_id=tenant_id or ""):
            return None
        return inst

    def get_internal(self, instance_id: str) -> HostInstance | None:
        """Resolve an instance by opaque ID for authenticated internal services only.

        Unlike get(), this deliberately does not infer an end-user owner. Callers
        must first authenticate an instance-specific secret or equivalent
        control-plane credential. The durable registry is authoritative.
        """
        iid = str(instance_id or "").strip()
        if not iid or len(iid) > 128:
            return None
        try:
            with exclusive_state_lock(self._lock_path()):
                rows = self._store.list_all()
            row = next(
                (item for item in rows if str(item.get("instance_id") or "") == iid),
                None,
            )
            if row is None:
                self._instances.pop(iid, None)
                return None
            inst = self._inst_from_row(row)
            self._instances[iid] = inst
            return inst
        except Exception:
            logger.exception("internal host instance lookup failed")
            return None

    def delete(
        self,
        *,
        instance_id: str,
        user_id: int,
        tenant_id: str = "",
    ) -> HostResult:
        """Delete an instance only after re-checking exact ownership in durable state."""
        iid = str(instance_id or "").strip()
        if not iid or len(iid) > 128:
            return HostResult(ok=False, message="instance_not_found")
        from lumen.platform.tenant_isolation import assert_instance_owner
        try:
            with exclusive_state_lock(self._lock_path()):
                rows = self._store.list_all()
                row = next(
                    (item for item in rows if str(item.get("instance_id") or "") == iid),
                    None,
                )
                if row is None:
                    self._instances.pop(iid, None)
                    return HostResult(ok=False, message="instance_not_found")
                inst = self._inst_from_row(row)
                if not assert_instance_owner(
                    inst, user_id=int(user_id), tenant_id=tenant_id or ""
                ):
                    return HostResult(ok=False, message="instance_not_found")
                self._store.delete(iid)
                self._instances.pop(iid, None)
            try:
                from lumen.engine.services.hosting.redis_state import delete_instance
                delete_instance(iid, user_id=int(user_id), tenant_id=tenant_id or "")
            except Exception:
                logger.warning("host redis cache delete failed instance_id=%s", iid)
            return HostResult(ok=True, message="instance_deleted", instance=inst)
        except Exception as exc:
            logger.exception("host instance delete failed")
            return HostResult(
                ok=False,
                message=f"instance_delete_failed:{type(exc).__name__}",
            )

    def start(
        self,
        *,
        user_id: int,
        project_path: str | Path,
        bot_token: str,
        bot_username: str = "",
        entry_point: str = "",
        tenant_id: str = "",
    ) -> HostResult:
        # Phase D: multi-tenant production requires tenant binding on permanent host
        try:
            from lumen.platform.prod_security_gate import is_production_runtime
            multi = (os.environ.get("TBE_MULTI_TENANT") or "1").strip().lower() in {
                "1", "true", "yes", "on",
            }
            if is_production_runtime() and multi and not (tenant_id or "").strip():
                return HostResult(
                    ok=False,
                    message="tenant_id_required: الاستضافة الدائمة في الإنتاج تتطلب ربط المستأجر",
                )
        except Exception as _tid_exc:
            logger.exception("host tenant binding check failed")
            return HostResult(
                ok=False,
                message=f"تعذر التحقق من هوية المستأجر: {type(_tid_exc).__name__}",
            )
        # Phase D isolation: verify path under owner sandbox (openat2 when available)
        try:
            from lumen.platform.tenant_isolation import verify_project_under_owner
            path = verify_project_under_owner(
                user_id=int(user_id),
                project_path=project_path,
                tenant_id=tenant_id or "",
                base_dir=self.output_root,
            )
        except ValueError as ve:
            return HostResult(ok=False, message=f"عزل المسار: {ve}")
        except Exception as exc:
            logger.exception("host project containment verification failed")
            return HostResult(ok=False, message=f"تعذر التحقق من عزل المسار: {type(exc).__name__}")
        if not path.is_dir():
            return HostResult(ok=False, message="مسار المشروع غير موجود")

        # Production: refuse lab-only escapes (no net, no seccomp, docker backend, etc.)
        try:
            from lumen.engine.services.sandbox_runtime.strict import (
                assert_no_unsafe_sandbox_flags,
                assert_firecracker_only_for_hosting,
            )
            assert_no_unsafe_sandbox_flags()
            assert_firecracker_only_for_hosting()
        except Exception as _st:
            return HostResult(
                ok=False,
                message=f"سياسة العزل الصارمة: {type(_st).__name__}: {_st}",
            )

        # Cost guard: only explicit suspension blocks hosting.
        # Free-tier seats (max_bots) are enforced later; try welcome grant first
        # so metering has a wallet when available.
        try:
            from lumen.platform.credits.guards import (
                GenerationBlockedError,
                assert_hosting_allowed,
                resolve_tenant_id,
            )
            try:
                _tid_w = resolve_tenant_id(tenant_id=tenant_id or "", user_id=int(user_id or 0))
                if _tid_w:
                    from lumen.platform.credits.onboarding import grant_welcome_credits

                    grant_welcome_credits(str(_tid_w))
            except Exception:
                pass
            assert_hosting_allowed(tenant_id=tenant_id or "", user_id=int(user_id or 0))
        except Exception as _hg:
            if type(_hg).__name__ == "GenerationBlockedError" or "generation_blocked" in str(_hg) or "hosting" in str(_hg).lower():
                reason = str(_hg)[:120]
                if "suspended" in reason.lower():
                    msg = "الحساب موقوف للاستضافة. تواصل مع الدعم أو اشحن الرصيد."
                else:
                    msg = (
                        "تعذر التحقق من صلاحية الاستضافة حالياً. "
                        "أعد المحاولة أو اشحن الرصيد إن لزم."
                    )
                return HostResult(ok=False, message=msg)
            raise

        # Containment: must live under THIS user's sandbox (IDOR root fix).
        # API layer already checks tenant sandbox; HostService enforces the same
        # invariant so internal callers cannot host another tenant's tree.
        try:
            from lumen.engine.services.user_sandbox import get_tenant_sandbox, get_user_sandbox
            sandbox = (
                get_tenant_sandbox(tenant_id, self.output_root)
                if (tenant_id or "").strip()
                else get_user_sandbox(int(user_id), self.output_root)
            )
            if not sandbox.is_under_sandbox(path):
                return HostResult(ok=False, message="مسار المشروع خارج مساحة عزل المستخدم")
            try:
                from lumen.engine.services.disk_quota import enforce_user_quota
                enforce_user_quota(
                    sandbox.root,
                    user_id=int(getattr(sandbox, "user_id", user_id) or user_id),
                )
            except RuntimeError as exc:
                return HostResult(ok=False, message=f"حصة التخزين ممتلئة: {exc}")
        except Exception:
            return HostResult(ok=False, message="مسار المشروع خارج مساحة العزل")


        # ── Production / scale foundation gates ──────────────────────────
        # Serverless (platform Vercel token) is not a microVM path — skip FC demand.
        try:
            from lumen.hosting.orchestration import resolve_backend_name as _rb_iso

            _iso_backend = _rb_iso(project_path=str(path), requested="")
        except Exception:
            _iso_backend = (os.environ.get("TBE_HOST_BACKEND") or "").strip().lower()
        _is_serverless_host = _iso_backend in {"lumen_serverless", "serverless", "vercel"}
        try:
            from lumen.engine.services.isolation_policy import (
                decide_isolation,
                is_dev_environment,
                strong_sandbox_available,
            )
            decision = decide_isolation()
            if decision.require_strong_isolation and not _is_serverless_host:
                ok_sbx, sbx_reason = strong_sandbox_available()
                if not ok_sbx:
                    return HostResult(
                        ok=False,
                        message=(
                            "الاستضافة تتطلب عزل Firecracker (microVM). "
                            f"غير متاح: {sbx_reason[:240]}"
                        ),
                    )
            if not is_dev_environment():
                db = (os.environ.get("TBE_DATABASE_URL") or os.environ.get("DATABASE_URL") or "").strip()
                require_db = (os.environ.get("TBE_REQUIRE_DATABASE_URL") or "1").strip().lower() in {
                    "1", "true", "yes", "on",
                }
                if require_db and not db:
                    return HostResult(
                        ok=False,
                        message=(
                            "في الإنتاج يجب ضبط TBE_DATABASE_URL (PostgreSQL) "
                            "لحالة الاستضافة القابلة للتوسع. "
                            "أو اضبط TBE_REQUIRE_DATABASE_URL=0 للتطوير فقط."
                        ),
                    )
                # Egress network required for container backends; Firecracker uses TAP/netns + iptables
                backend_pref = (os.environ.get("TBE_SANDBOX_BACKEND") or "auto").strip().lower()
                if backend_pref not in {"firecracker"} and not (
                    os.environ.get("TBE_DOCKER_NETWORK") or ""
                ).strip():
                    if backend_pref in {"docker", "dind", "gvisor"}:
                        return HostResult(
                            ok=False,
                            message="TBE_DOCKER_NETWORK مطلوب في الإنتاج (شبكة محدودة الخروج).",
                        )
                # ROOT FIX: apply host firewall allowlist (Telegram-only by default)
                # so bots cannot open arbitrary internet even if docker network exists.
                if backend_pref in {"docker", "dind", "gvisor", "auto"}:
                    try:
                        from lumen.engine.services.sandbox_runtime.egress import harden_network
                        net_report = harden_network(
                            (os.environ.get("TBE_DOCKER_NETWORK") or "").strip()
                        )
                        if not net_report.get("ok"):
                            strict = (os.environ.get("TBE_EGRESS_STRICT") or "1").strip().lower() in {
                                "1", "true", "yes", "on",
                            }
                            if strict and backend_pref in {"docker", "dind", "gvisor"}:
                                return HostResult(
                                    ok=False,
                                    message=(
                                        "فشل تفعيل عزل الشبكة (egress allowlist). "
                                        "الاستضافة مرفوضة حتى تُضبط قواعد iptables."
                                    ),
                                )
                    except Exception as net_exc:
                        strict = (os.environ.get("TBE_EGRESS_STRICT") or "1").strip().lower() in {
                            "1", "true", "yes", "on",
                        }
                        if strict and backend_pref in {"docker", "dind", "gvisor"}:
                            return HostResult(
                                ok=False,
                                message=f"فشل عزل الشبكة: {type(net_exc).__name__}",
                            )
        except Exception as gate_exc:
            return HostResult(ok=False, message=f"فشل بوابة الاستضافة: {gate_exc}")


        # Commercial market gate — refuse to sell weak hosting
        try:
            from lumen.engine.services.hosting.market_gate import evaluate_market_gate
            gate = evaluate_market_gate()
            if not gate.ok:
                return HostResult(ok=False, message=gate.message_ar())
        except Exception as gate_exc:
            return HostResult(ok=False, message=f"فشل بوابة السوق: {gate_exc}")

        # Phase D — permanent host: Firecracker (default) or isolated Docker (+ACK)
        # Serverless (Vercel-backed lumen_serverless) skips microVM select.
        try:
            from lumen.engine.services.sandbox_runtime.select import (
                is_production_sandbox_path,
                select_sandbox_backend,
            )
            from lumen.hosting.orchestration import resolve_backend_name as _resolve_hb_early
            from lumen.platform.prod_security_gate import assert_production_sandbox_backend

            try:
                _hb = _resolve_hb_early(project_path=str(path), requested="")
            except Exception:
                _hb = (os.environ.get("TBE_HOST_BACKEND") or "").strip().lower()
            if _hb not in {"lumen_serverless", "serverless", "vercel"}:
                assert_production_sandbox_backend()
            if is_production_sandbox_path() and _hb not in {"lumen_serverless", "serverless", "vercel"}:
                backend, probe = select_sandbox_backend(require_available=True)
                if backend.name not in {"firecracker", "docker"}:
                    return HostResult(
                        ok=False,
                        message=(
                            "الاستضافة الدائمة: Firecracker أو Docker المعزول فقط. "
                            f"backend={backend.name} مرفوض."
                        ),
                        details={"backend": backend.name, "probe": getattr(probe, "reason", "")},
                    )
        except RuntimeError as fc_exc:
            return HostResult(ok=False, message=str(fc_exc)[:400])
        except Exception as fc_exc:
            return HostResult(
                ok=False,
                message=f"فشل التحقق من مسار Firecracker: {type(fc_exc).__name__}",
            )

        from lumen.engine.services.hosting.contract import token_fingerprint

        token_norm = (bot_token or "").strip()
        token_fp = token_fingerprint(token_norm)

        # Part 1 — prepare: serverless webhook adapter OR permanent host deps
        from lumen.engine.services.hosting.prepare_runtime import (
            prepare_project_for_host,
            prepare_project_for_serverless,
        )
        try:
            from lumen.hosting.orchestration import resolve_backend_name as _resolve_hb

            _hb = _resolve_hb(project_path=str(path), requested="")
        except Exception:
            _hb = (os.environ.get("TBE_HOST_BACKEND") or "").strip().lower()
        if _hb in {"lumen_serverless", "serverless", "vercel"}:
            prepared = prepare_project_for_serverless(path, entry_point=entry_point or "")
        else:
            prepared = prepare_project_for_host(path, entry_point=entry_point or "")
        if not prepared.ok:
            return HostResult(
                ok=False,
                message=prepared.message or "فشل تجهيز المشروع للتشغيل على السيرفر",
                details=dict(prepared.details or {}),
            )
        entry_resolved = prepared.entry_point
        version_ref = str((prepared.details or {}).get("version_ref") or "")
        try:
            if version_ref:
                from lumen.engine.services.hosting.versions import publish_version
                publish_version(path, version_ref)
        except Exception:
            pass

        # ── Scale mode (20k path): Firecracker workers only — NEVER for Vercel serverless.
        # Railway often has TBE_SCALE_MODE=1; queue path used invalid HostResult(instance_id=...)
        # and blocked the real lumen_serverless deploy.
        _serverless_track = _hb in {"lumen_serverless", "serverless", "vercel"}
        scale = (os.environ.get("TBE_SCALE_MODE") or "").strip().lower() in {"1", "true", "yes", "on"}
        multi = (os.environ.get("TBE_MULTI_TENANT") or "1").strip().lower() in {"1", "true", "yes", "on"}
        if (
            not _serverless_track
            and not (tenant_id or "").strip()
            and (
                scale
                or (os.environ.get("TBE_FORCE_QUEUE") or "0").strip().lower() in {"1", "true", "yes", "on"}
            )
        ):
            try:
                from lumen.engine.services.hosting.deploy_queue import get_deploy_queue
                from lumen.engine.services.hosting.capacity import estimate_nodes_for, local_node_capacity
                q = get_deploy_queue()
                # Pro plan bot limit (resolved from entitlement, FAIL-CLOSED)
                # If the entitlement resolver throws we block the enqueue instead
                # of falling back to a high env default (50) that would let a Pro
                # user exceed their 3-bot limit.
                try:
                    from lumen.platform.entitlement import resolve_plan_limits
                    max_bots = resolve_plan_limits(int(user_id)).max_bots
                except Exception:
                    logger.warning("pro plan bot-limit resolve FAILED (fail-closed) uid=%s", user_id, exc_info=True)
                    return HostResult(
                        ok=False,
                        message="تعذر التحقق من حدود الاشتراك حالياً. حاول مرة أخرى بعد لحظات.",
                    )
                running_u = 0
                if hasattr(q, "count_running_for_user"):
                    running_u = int(q.count_running_for_user(int(user_id)))
                else:
                    running_u = sum(1 for i in self.list_for_user(int(user_id)) if i.status == "running")
                if running_u >= max_bots:
                    return HostResult(ok=False, message=f"وصلت للحد الأقصى ({max_bots}) بوت مستضاف لحسابك.")
                # Portable artifact so ANY worker node can build (not only this host's disk)
                from lumen.engine.services.hosting.artifacts import package_project, publish_artifact
                import uuid as _uuid
                pre_id = f"job_{_uuid.uuid4().hex}"
                zip_path, digest = package_project(path, pre_id)
                artifact_uri = publish_artifact(zip_path, pre_id)
                job = q.enqueue(
                    user_id=int(user_id),
                    project_path=str(path),
                    bot_token=token_norm,
                    meta={
                        "bot_username": bot_username or "",
                        "entry_point": entry_resolved,
                        "artifact_uri": artifact_uri,
                        "artifact_sha256": digest,
                        "artifact_job_key": pre_id,
                        "prepare": dict(prepared.details or {}),
                    },
                )
                plan = estimate_nodes_for(20_000)
                return HostResult(
                    ok=True,
                    message=(
                        f"تمت إضافة مهمة الاستضافة للطابور.\n"
                        f"job_id: `{job.job_id}`\n"
                        f"الحالة: queued — العمال (workers) سيلتقطونها.\n"
                        f"لتشغيل عامل على هذه العقدة:\n"
                        f"`python -m lumen.engine.services.hosting.worker`\n"
                        f"تخطيط 20k: ~{plan['nodes_required']} عقدة × {plan['bots_per_node']} بوت "
                        f"(حد العقدة {local_node_capacity().max_bots})."
                    ),
                    details={"job_id": job.job_id, "queued": True, "backend": "firecracker_queue"},
                )
            except Exception as qexc:
                return HostResult(ok=False, message=f"فشل إدخال الطابور: {type(qexc).__name__}: {qexc}")

        # Stop existing instance for same path+user OR same token under exclusive lock
        # (closes TOCTOU race between concurrent start requests).
        to_stop: list[str] = []
        with exclusive_state_lock(self._lock_path()):
            self._load_unlocked()
            for inst in list(self._instances.values()):
                if inst.user_id != user_id or str(inst.tenant_id or "") != str(tenant_id or ""):
                    continue
                same_path = Path(inst.project_path).resolve() == path and inst.status == "running"
                same_token = (
                    inst.status == "running"
                    and token_fp
                    and (getattr(inst, "token_fp", "") or "") == token_fp
                )
                if same_path or same_token:
                    to_stop.append(inst.instance_id)
        for iid in to_stop:
            self.stop(instance_id=iid, user_id=user_id, tenant_id=tenant_id or "")

        # Host rate limits (concurrent + starts/hour)
        try:
            from lumen.hosting.rate_limiter import check_can_start, record_start
            running_n = sum(
                1 for i in self.list_for_user(int(user_id), tenant_id=tenant_id or "")
                if i.status == "running"
            )

            # ── Pro plan bot limit enforcement (FAIL-CLOSED) ──
            # If the entitlement resolver throws (Redis down, import error, etc.)
            # we must NOT fall through to check_can_start (which uses a higher
            # env default).  Instead we block the start so a Pro user can never
            # exceed their plan limit due to an infrastructure hiccup.
            try:
                from lumen.platform.entitlement import resolve_plan_limits
                _limits = resolve_plan_limits(int(user_id))
                if running_n >= _limits.max_bots:
                    return HostResult(
                        ok=False,
                        message=(
                            f"وصلت إلى الحد الأقصى ({_limits.max_bots}) بوت مستضاف لحسابك."
                            + (" — اشترك في Lumen Pro لاستضافة حتى 10 بوتات مجاناً." if not _limits.is_pro else "")
                        ),
                    )
            except Exception:
                logger.warning("pro plan bot-limit check FAILED (fail-closed) uid=%s", user_id, exc_info=True)
                return HostResult(
                    ok=False,
                    message="تعذر التحقق من حدود الاشتراك حالياً. حاول مرة أخرى بعد لحظات.",
                )

            ok_rl, reason_rl = check_can_start(
                user_id=int(user_id),
                running_count=running_n,
                tenant_id=tenant_id or None,
            )
            if not ok_rl:
                return HostResult(ok=False, message=f"حد الاستضافة: {reason_rl}")
        except Exception as rl_exc:
            env = (os.environ.get("ENVIRONMENT") or "").lower()
            if env not in {"dev", "development", "local", "test"}:
                return HostResult(ok=False, message=f"rate_limit_unavailable:{type(rl_exc).__name__}")

        # Webhook vs polling: clear only when forced to polling
        try:
            from lumen.bot.singleton import clear_telegram_webhook
            mode = (os.environ.get("TBE_HOST_WEBHOOK_MODE") or "auto").strip().lower()
            if mode in {"0", "false", "no", "off", "polling"}:
                clear_telegram_webhook(token_norm)
        except Exception:
            pass

        # Never host with the platform's own token (would kill the SaaS bot)
        platform_tok = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
        if platform_tok and token_norm and token_norm == platform_tok:
            return HostResult(
                ok=False,
                message=(
                    "لا يمكن استضافة بوت بنفس توكن المنصة. "
                    "أنشئ بوت جديد من @BotFather واستخدم التوكن الخاص به."
                ),
            )

        # Phase 4 — serverless plan quota (strict free/pro)
        try:
            from lumen.hosting.serverless_policy import (
                assert_serverless_quota,
                count_serverless_running,
                is_serverless_backend_request,
            )
            if is_serverless_backend_request():
                running_sl = count_serverless_running(list(self._instances.values()), user_id=int(user_id))
                ok_q, reason_q = assert_serverless_quota(user_id=int(user_id), running_serverless=running_sl)
                if not ok_q:
                    return HostResult(ok=False, message=reason_q)
        except Exception as q_exc:
            env = (os.environ.get("ENVIRONMENT") or "").lower()
            if env not in {"dev", "development", "local", "test"}:
                return HostResult(ok=False, message=f"serverless_quota_unavailable:{type(q_exc).__name__}")

        # Isolation: sandbox_runtime ONLY — no LocalProcess fallback
        try:
            from lumen.engine.services.live_deployment.token_validator import (
                TokenValidator,
            )
        except Exception as e:
            return HostResult(ok=False, message=f"تعذر تحميل محرك الاستضافة: {e}")

        tv = TokenValidator().validate(bot_token)
        if not getattr(tv, "valid", False):
            msg = getattr(tv, "error", None) or "توكن غير صالح"
            return HostResult(ok=False, message=f"التوكن غير صالح: {msg}")

        username = bot_username or getattr(tv, "bot_username", "") or ""
        env = {
            "TELEGRAM_BOT_TOKEN": bot_token,
            "BOT_TOKEN": bot_token,
        }
        env.update({k: str(v) for k, v in (prepared.env_vars or {}).items() if k and v is not None})
        try:
            from lumen.templates.owner_env import merge_owner_into_env
            env = merge_owner_into_env(env, project_path=path, user_id=int(user_id or 0))
        except Exception:
            pass
        try:
            from lumen.hosting.orchestration import start_host as _orch_start
            from lumen.hosting.secrets_env import inject_secrets_env, seal_project_secrets
            try:
                seal_project_secrets(path, {"BOT_TOKEN": token_norm, "TELEGRAM_BOT_TOKEN": token_norm})
            except Exception:
                pass
            _env = inject_secrets_env(path, env)
            # Platform-owned identity always overrides project/env-file values.
            _env["TBE_USER_ID"] = str(int(user_id or 0))
            _env["LUMEN_PRINCIPAL_ID"] = (
                f"tenant:{tenant_id}" if (tenant_id or "").strip()
                else f"telegram:{int(user_id or 0)}"
            )
            if (tenant_id or "").strip():
                _env["LUMEN_TENANT_ID"] = str(tenant_id)
            else:
                _env.pop("LUMEN_TENANT_ID", None)
            tenant_ref = (
                hashlib.sha256(tenant_id.encode("utf-8")).hexdigest()[:12]
                if (tenant_id or "").strip()
                else "telegram"
            )
            _backend, handle = _orch_start(
                project_path=str(path),
                bot_token=token_norm,
                user_id=int(user_id),
                tenant_id=tenant_id or "",
                service_name=f"host-{tenant_ref}-u{user_id}",
                env_vars=_env,
            )
        except Exception as sbx_exc:
            return HostResult(
                ok=False,
                message=f"عزل الاستضافة مرفوض (sandbox_runtime): {type(sbx_exc).__name__}: {sbx_exc}"[:500],
            )
        dep_id = handle.deployment_id or ""
        st = handle.status or ""
        message = handle.message or ""
        backend_name = getattr(_backend, "name", "") or str((handle.meta or {}).get("backend") or "")
        if not handle.ok:
            return HostResult(
                ok=False,
                message=f"فشل تشغيل الصندوق المعزول ({backend_name}): {message[:300]}",
                details={"backend": backend_name, "meta": dict(handle.meta or {})},
            )
        # Production / multi-tenant: Firecracker only — never accept weak backends
        try:
            from lumen.engine.services.sandbox_runtime.select import is_production_sandbox_path
            if is_production_sandbox_path() and backend_name not in {"firecracker", "docker", "lumen_serverless"}:
                return HostResult(
                    ok=False,
                    message=(
                        f"مسار الإنتاج يرفض backend={backend_name}. "
                        "المسموح: Firecracker أو Docker المعزول أو استضافة Lumen."
                    ),
                    details={"backend": backend_name},
                )
            if is_production_sandbox_path() and backend_name == "docker":
                ack = (os.environ.get("TBE_DOCKER_ISOLATION_ACK") or "").strip()
                if ack != "I_ACCEPT_ISOLATED_DOCKER_NOT_FIRECRACKER":
                    return HostResult(
                        ok=False,
                        message="Docker في الإنتاج يتطلب TBE_DOCKER_ISOLATION_ACK",
                        details={"backend": backend_name},
                    )
        except Exception:
            pass
        # Refuse hollow "running" without real health signals
        meta = dict(handle.meta or {})
        if backend_name == "lumen_serverless":
            # Phase-3 contract: verify_ok + lifecycle RUNNING required (not URL alone)
            verify_ok = bool(meta.get("verify_ok"))
            life = str(meta.get("lifecycle_state") or "").upper()
            pub = str(meta.get("url") or "").strip()
            if st == "running" and (not verify_ok or life not in {"RUNNING", ""}):
                # empty lifecycle tolerated only when verify_ok explicitly True from older handles
                if not verify_ok:
                    return HostResult(
                        ok=False,
                        message=(
                            "الاستضافة السريعة رُفضت: لم يكتمل التحقق "
                            f"(lifecycle={life or '—'}, verify={verify_ok})."
                        ),
                        details={"backend": backend_name, "meta": meta},
                    )
            if st == "running" and not pub.startswith("https://"):
                return HostResult(
                    ok=False,
                    message="الاستضافة السريعة رُفضت: لا يوجد رابط عام صالح بعد النشر.",
                    details={"backend": backend_name, "meta": meta},
                )
        if backend_name == "firecracker" and meta.get("bot_healthy") is False and meta.get("claim", "").endswith("failed"):
            return HostResult(
                ok=False,
                message=f"الاستضافة الدائمة رُفضت: صحة البوت داخل الضيف غير مؤكدة ({message[:200]})",
                details={"backend": backend_name, "meta": meta},
            )
        import re as _re
        import uuid
        pid = None
        m_pid = _re.search(r"pid=(\d+)", message)
        if m_pid:
            pid = int(m_pid.group(1))
        elif isinstance(handle.meta, dict) and handle.meta.get("pid"):
            try:
                pid = int(handle.meta.get("pid"))
            except (TypeError, ValueError):
                pid = None

        instance_id = f"host-{uuid.uuid4().hex[:10]}"
        running_like = st in ("running", "deploy_running") or (
            "running" in st.lower() and "fail" not in st.lower()
        )
        if backend_name == "lumen_serverless":
            # Never mark running without verify_ok
            running_like = running_like and bool(meta.get("verify_ok")) and st == "running"
        failed_like = "fail" in st.lower() or (
            backend_name == "lumen_serverless" and st == "running" and not bool(meta.get("verify_ok"))
        )
        from lumen.engine.services.hosting.ingress import (
            public_url_for_instance,
            write_traefik_route,
        )
        public_url = ""
        serverless_diag = {}
        if backend_name == "lumen_serverless" and isinstance(handle.meta, dict):
            public_url = str(handle.meta.get("url") or "")
            serverless_diag = {
                "webhook_path": str(handle.meta.get("webhook_path") or "/api"),
                "webhook_url": str(handle.meta.get("webhook_url") or ""),
                "provider": "lumen_serverless",
                "webhook_secret": str(handle.meta.get("webhook_secret") or ""),
                "lifecycle_state": str(handle.meta.get("lifecycle_state") or ""),
                "webhook_registered": bool(handle.meta.get("verify_ok")),
                "webhook_verified": bool(handle.meta.get("verify_ok")),
                "verify_ok": bool(handle.meta.get("verify_ok")),
            }
        if not public_url:
            public_url = public_url_for_instance(instance_id)
        try:
            write_traefik_route(instance_id=instance_id, enabled=running_like)
            from lumen.engine.services.hosting.ingress import write_caddy_route
            write_caddy_route(instance_id=instance_id, enabled=running_like)
        except Exception:
            pass
        version_ref = str((prepared.details or {}).get("version_ref") or "")
        inst = HostInstance(
            instance_id=instance_id,
            user_id=user_id,
            tenant_id=str(tenant_id or ""),
            project_path=str(path),
            entry_point=entry_resolved or "",
            bot_username=username,
            status="running" if running_like else ("failed" if failed_like else (st or "unknown")),
            deployment_id=str(dep_id),
            sandbox_backend=str(backend_name or ""),
            pid=pid,
            started_at=time.time(),
            last_error="" if not failed_like else message,
            token_fp=token_fp,
            public_base_url=public_url,
            webhook_public_url="",  # filled below
            internal_port=0,
            version_ref=version_ref,
            last_health_at=time.time() if running_like else 0.0,
        )
        # Stable logical port for reverse-proxy backends (deterministic, not random host map)
        try:
            import hashlib
            h = int(hashlib.sha256(instance_id.encode()).hexdigest()[:6], 16)
            inst.internal_port = 8000 + (h % 1000)  # 8000–8999
        except Exception:
            inst.internal_port = 8080
        # Resources from capacity defaults — Pro plan aware
        try:
            from lumen.hosting.project_manifest import default_resources_for_user
            _res = default_resources_for_user(int(user_id or 0))
            try:
                from lumen.engine.services.sandbox_runtime.policy import clamp_bot_resources
                _mm, _cc = clamp_bot_resources(memory_mb=_res.memory_mb, cpus=_res.cpu)
                inst.cpu_quota = float(_cc)
                inst.memory_mb = int(_mm)
            except Exception:
                inst.cpu_quota = float(_res.cpu)
                inst.memory_mb = int(_res.memory_mb)
        except Exception:
            inst.cpu_quota = 0.25
            inst.memory_mb = 128
        inst.platform = "telegram"
        inst.host_mode = "telegram_webhook"
        inst.project_kind = "telegram_bot"
        if not getattr(inst, "slug", ""):
            inst.slug = str(instance_id)[:48]
        # public_url for telegram = webhook public base when available
        if not getattr(inst, "public_url", ""):
            inst.public_url = str(inst.public_base_url or inst.webhook_public_url or "")

        # Normalize status using known constants
        try:
            from lumen.engine.services.live_deployment.report_data import (
                DEPLOY_RUNNING,
                DEPLOY_FAILED,
            )
            if st == DEPLOY_RUNNING:
                inst.status = "running"
            elif st == DEPLOY_FAILED:
                inst.status = "failed"
        except Exception:
            pass

        if inst.status == "failed":
            # Diagnose logs if available (never reference undefined names)
            run_log = ""
            if isinstance(handle.meta, dict):
                run_log = str(handle.meta.get("run_log") or handle.meta.get("logs") or "")
            install_log = message or ""
            contract = None
            try:
                from ..error_intelligence import analyze_logs
                contract = analyze_logs(
                    run_log=run_log,
                    install_log=install_log,
                    phase="run",
                    extra_errors=[message] if message else None,
                )
                if contract.primary:
                    inst.last_diagnosis = {
                        "category": contract.primary.category,
                        "action": contract.primary.suggested_action,
                        "summary_ar": contract.primary.summary_ar,
                        "package": contract.primary.suggested_package,
                    }
                    inst.last_error = contract.primary.summary_ar or message
            except Exception:
                contract = None
            self._instances[instance_id] = inst
            self._save()
            return HostResult(
                ok=False,
                message=message or "فشل بدء الاستضافة",
                instance=inst,
                error_contract=contract,
            )

        if serverless_diag:
            inst.last_diagnosis = {**(inst.last_diagnosis or {}), **serverless_diag}
            if serverless_diag.get("webhook_url"):
                inst.webhook_public_url = str(serverless_diag["webhook_url"])
            if serverless_diag.get("webhook_url") or inst.public_base_url:
                # public_base_url already set from meta url
                pass
        # Fail closed: serverless without verify_ok cannot be "running"
        if str(inst.sandbox_backend or "") == "lumen_serverless":
            if not (inst.last_diagnosis or {}).get("verify_ok") and inst.status == "running":
                inst.status = "failed"
                inst.last_error = "النشر بدون تحقق Webhook مرفوض"
                self._instances[instance_id] = inst
                self._save()
                return HostResult(
                    ok=False,
                    message=inst.last_error,
                    instance=inst,
                    details={"backend": "lumen_serverless", "meta": dict(handle.meta or {})},
                )
        self._instances[instance_id] = inst
        self._save()
        try:
            from lumen.hosting.rate_limiter import record_start
            record_start(int(user_id), tenant_id=tenant_id or None)
        except Exception:
            pass
        try:
            from lumen.hosting.secrets_env import seal_project_secrets
            seal_project_secrets(path, {"BOT_TOKEN": token_norm, "TELEGRAM_BOT_TOKEN": token_norm})
        except Exception:
            pass
        try:
            from lumen.hosting.project_space import ensure_project_space, register_space_index
            sp = ensure_project_space(path, user_id=int(user_id))
            register_space_index(sp)
        except Exception:
            pass

        # Webhook manager + gateway routes + project manifest (architecture plane)
        try:
            from lumen.hosting.webhook_manager import apply_to_instance
            from lumen.hosting.gateway import write_routes_for_instance
            from lumen.hosting.project_manifest import write_manifest_for_instance
            apply_to_instance(instance_id=instance_id, bot_token=token_norm, inst=inst)
            write_routes_for_instance(instance_id, enabled=(inst.status == "running"))
            write_manifest_for_instance(inst)
            self._save()
        except Exception:
            logger.exception("architecture plane (webhook/gateway/manifest) failed")
        try:
            from lumen.hosting.serverless_policy import status_message_ar
            if str(inst.sandbox_backend or "") == "lumen_serverless":
                diag = dict(inst.last_diagnosis or {})
                msg = status_message_ar(
                    str(diag.get("lifecycle_state") or ""),
                    verify_ok=bool(diag.get("verify_ok")),
                    raw="",
                )
            else:
                msg = f"البوت شغال كخدمة استضافة ({inst.status})"
        except Exception:
            msg = f"البوت شغال كخدمة استضافة ({inst.status})"
        return HostResult(
            ok=True,
            message=msg,
            instance=inst,
        )



    def start_http_public(
        self,
        *,
        user_id: int,
        project_path: str | Path,
        project_kind: str = "web_api",
        language: str = "python",
        slug: str = "",
        entry_point: str = "",
        tenant_id: str = "",
        start_command: str = "",
    ) -> HostResult:
        """PERMANENT_HOST host_mode=http_public (Phase 3).

        Control plane:
          1) registry (slug, kind, public_url, host_mode)
          2) internal_port allocation
          3) reverse-proxy route write (/p/<slug>/ → upstream)
          4) optional local process in ENVIRONMENT=dev

        Without LUMEN_PUBLIC_BASE: still registers; public_url empty (honest).
        """
        # Multi-tenant production must not fall back to numeric user sandboxes.
        try:
            from lumen.platform.prod_security_gate import is_production_runtime
            multi = (os.environ.get("TBE_MULTI_TENANT") or "1").strip().lower() in {
                "1", "true", "yes", "on",
            }
            if is_production_runtime() and multi and not (tenant_id or "").strip():
                return HostResult(
                    ok=False,
                    message="tenant_id_required: استضافة HTTP في الإنتاج تتطلب ربط المستأجر",
                )
        except Exception as exc:
            logger.exception("HTTP host tenant binding check failed")
            return HostResult(ok=False, message=f"تعذر التحقق من هوية المستأجر: {type(exc).__name__}")

        from pathlib import Path as _Path
        import hashlib
        from lumen.engine.services.hosting.host_mode import (
            HostMode,
            host_mode_for_kind,
            normalize_slug,
            registry_fields,
        )

        try:
            from lumen.platform.tenant_isolation import verify_project_under_owner
            path = verify_project_under_owner(
                user_id=int(user_id),
                project_path=project_path,
                tenant_id=tenant_id or "",
                base_dir=self.output_root,
            )
        except Exception as exc:
            return HostResult(ok=False, message=f"عزل المسار: {type(exc).__name__}")
        if not path.is_dir():
            return HostResult(ok=False, message="مسار المشروع غير موجود")

        kind = (project_kind or "web_api").strip().lower() or "web_api"
        mode = host_mode_for_kind(kind)

        # Phase 5: hosting credits gate
        try:
            from lumen.platform.credits.guards import assert_hosting_allowed
            assert_hosting_allowed(tenant_id=tenant_id or "", user_id=int(user_id))
        except Exception as cred_exc:
            from lumen.platform.credits.guards import GenerationBlockedError
            if isinstance(cred_exc, GenerationBlockedError) or "hosting" in str(cred_exc).lower() or "blocked" in str(cred_exc).lower() or "insufficient" in str(cred_exc).lower():
                return HostResult(ok=False, message=f"رصيد الاستضافة: {cred_exc}")
        try:
            from lumen.platform.credits import get_credit_service
            from lumen.engine.security.phase5_bounds import hourly_hosting_credit_cost
            from lumen.platform.rating_engine import reserve_for_hosting
            tid = (tenant_id or "").strip() or f"tg:{int(user_id)}"
            tenant_ref = hashlib.sha256(tid.encode("utf-8")).hexdigest()[:24]
            host_cost = hourly_hosting_credit_cost(kind)
            if host_cost > 0:
                res = reserve_for_hosting(
                    get_credit_service(),
                    tid,
                    hours=1,
                    ram_mb=128,
                    reference_id=f"http-host-{tenant_ref}",
                    idempotency_key=f"reserve-http-{tenant_ref}-{int(time.time()) // 3600}",
                )
                if not res.ok and "insufficient" in (getattr(res, "reason", "") or ""):
                    return HostResult(ok=False, message=f"رصيد غير كافٍ للاستضافة ({host_cost} كريدت/ساعة)")
        except Exception as _rc:
            logger.debug("http host reserve soft: %s", _rc)

        iid = f"http-{user_id}-{int(time.time())}-{uuid.uuid4().hex[:8]}"
        slug_n = normalize_slug(slug or path.name or iid)
        fields = registry_fields(
            host_mode=mode,
            project_kind=kind,
            language=(language or "python"),
            slug=slug_n,
            instance_id=iid,
            tenant_id=tenant_id or "",
        )
        # LanguageRuntime (same path as project_kind)
        lang_n = (language or "python").strip().lower() or "python"
        try:
            from lumen.engine.core.language_runtime import parse_language, recipe_for
            _lr = parse_language(language) or parse_language("python")
            lang_n = _lr.value if _lr else "python"
            fields["language"] = lang_n
            _rec = recipe_for(_lr)
        except Exception:
            fields["language"] = lang_n
            _rec = None

        # Deterministic internal port 8000–8999
        try:
            h = int(hashlib.sha256(iid.encode()).hexdigest()[:6], 16)
            internal_port = 8000 + (h % 1000)
        except Exception:
            internal_port = 8080

        if start_command:
            entry_point = start_command
        if not entry_point and _rec is not None:
            entry_point = str(_rec.default_start or "")
        if not entry_point:
            try:
                from lumen.engine.core.project_kind import parse_kind, runtime_contract
                pk = parse_kind(kind)
                if pk is not None:
                    entry_point = str(runtime_contract(pk).get("start_command") or "")
            except Exception:
                entry_point = ""
        if not entry_point:
            entry_point = f"uvicorn main:app --host 0.0.0.0 --port {internal_port}"
        # Expand ${PORT} for local spawn
        entry_resolved = entry_point.replace("${PORT:-8000}", str(internal_port)).replace("$PORT", str(internal_port))

        from lumen.engine.security.phase5_bounds import (
            force_loopback_bind,
            resource_spec_for_kind,
        )
        res_spec = resource_spec_for_kind(kind)
        entry_resolved = force_loopback_bind(entry_resolved, internal_port)

        inst = HostInstance(
            instance_id=iid,
            user_id=int(user_id),
            project_path=str(path),
            tenant_id=tenant_id or "",
            entry_point=entry_resolved,
            status="starting",
            platform="http",
            host_mode=fields["host_mode"],
            project_kind=fields["project_kind"],
            language=str(fields.get("language") or language or "python"),
            slug=fields["slug"],
            public_url=fields["public_url"],
            public_base_url=fields["public_url"] or "",
            health_path=fields.get("health_path") or "/health",
            health_url=fields.get("health_url") or "",
            started_at=float(time.time()),
            internal_port=int(internal_port),
            cpu_quota=float(res_spec["cpu_quota"]),
            memory_mb=int(res_spec["memory_mb"]),
        )
        inst.last_diagnosis = {
            "phase5_resources": res_spec,
            "bind_host": res_spec["bind_host"],
            "max_host_seconds": res_spec["max_host_seconds"],
        }

        # Reverse-proxy route (Caddy/Traefik dynamic when configured)
        route_meta: dict = {}
        try:
            from lumen.engine.services.hosting.ingress import write_http_path_route
            route_meta = write_http_path_route(
                instance_id=iid,
                slug=slug_n,
                upstream_host="127.0.0.1",
                upstream_port=internal_port,
                enabled=True,
            )
            inst.last_diagnosis = {"ingress": route_meta}
        except Exception as exc:
            logger.warning("http ingress write failed: %s", exc)

        # Dev: optional local process (uvicorn) so criterion can be verified without VPS
        pid = None
        env_name = (os.environ.get("ENVIRONMENT") or "").strip().lower()
        spawn = (os.environ.get("LUMEN_HTTP_SPAWN_LOCAL") or "").strip().lower() in {
            "1", "true", "yes", "on",
        } or env_name in {"dev", "development", "test"}
        if spawn and (path / "main.py").is_file():
            try:
                import subprocess
                import sys
                env = dict(os.environ)
                env["PORT"] = str(internal_port)
                # Prefer uvicorn module if available
                cmd = [
                    sys.executable, "-m", "uvicorn",
                    "main:app",
                    "--host", "127.0.0.1",
                    "--port", str(internal_port),
                ]
                log_path = path / ".lumen_http.log"
                logf = open(log_path, "a", encoding="utf-8")
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(path),
                    env=env,
                    stdout=logf,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
                pid = int(proc.pid)
                inst.pid = pid
                inst.status = "running"
                inst.last_diagnosis = {
                    **(inst.last_diagnosis or {}),
                    "spawn": "local_uvicorn",
                    "pid": pid,
                    "port": internal_port,
                }
            except Exception as exc:
                logger.warning("local http spawn failed: %s", exc)
                inst.last_error = f"spawn:{type(exc).__name__}:{exc}"[:300]
                # Still registered — VPS worker can start later
                inst.status = "starting" if fields.get("base_configured") else "starting"
        else:
            # Production VPS: registry ready; worker/orchestrator starts container
            inst.status = "running" if fields.get("base_configured") else "starting"

        self._instances[iid] = inst
        try:
            self._save()
        except Exception as exc:
            logger.exception("start_http_public save failed")
            return HostResult(
                ok=False,
                message=f"تعذر حفظ سجل الاستضافة: {type(exc).__name__}",
                instance=inst,
            )

        # Gateway product surface
        try:
            from lumen.hosting.gateway import write_routes_for_instance
            write_routes_for_instance(iid, enabled=True)
        except Exception:
            pass

        public = inst.public_url or ""
        if public:
            msg = (
                f"تم النشر.\n"
                f"الرابط: {public}\n"
                f"فحص الصحة: {inst.health_url or inst.health_path}\n"
                f"المنفذ الداخلي: {internal_port}\n"
                f"الأمر: {inst.entry_point}"
            )
            if pid:
                msg += f"\nPID: {pid}"
            if route_meta.get("written"):
                msg += "\nتم كتابة مسار البروكسي."
            return HostResult(ok=True, message=msg, instance=inst, details={**fields, "ingress": route_meta})

        return HostResult(
            ok=True,
            message=(
                "تم تسجيل المشروع للاستضافة HTTP. "
                "اضبط LUMEN_PUBLIC_BASE على الـ VPS ثم أعد النشر للحصول على رابط عام."
            ),
            instance=inst,
            details={**fields, "ingress": route_meta},
        )


    def stop(self, *, instance_id: str, user_id: int, tenant_id: str = "") -> HostResult:
        inst = self.get(instance_id, user_id=user_id, tenant_id=tenant_id or "")
        if inst is None:
            return HostResult(ok=False, message="المثيل غير موجود أو غير مسموح")

        try:
            stopped = False
            dep = (inst.deployment_id or "").strip()
            # Permanent host plane: stop via Firecracker only (no Docker fallback)
            if dep:
                try:
                    from lumen.hosting.orchestration import stop_host as _orch_stop
                    _orch_stop(
                        dep,
                        backend=str(inst.sandbox_backend or "firecracker"),
                        user_id=int(inst.user_id or 0),
                        tenant_id=str(inst.tenant_id or ""),
                    )
                    stopped = True
                except Exception as fc_exc:
                    inst.last_error = f"fc_stop:{type(fc_exc).__name__}:{fc_exc}"[:300]
        except Exception as e:
            inst.status = "stopped"
            inst.last_error = str(e)
            self._save()
            return HostResult(ok=False, message=f"تعذر الإيقاف النظيف: {e}", instance=inst)

        inst.status = "stopped"
        inst.pid = None
        # Phase 4: drop Telegram webhook so updates stop hitting deleted deployment
        try:
            if str(getattr(inst, "sandbox_backend", "") or "") == "lumen_serverless":
                from lumen.hosting.webhook_manager import clear_webhook
                # Token from sealed project secrets when possible
                tok = ""
                try:
                    from lumen.hosting.secrets_env import load_project_secrets
                    sealed = load_project_secrets(inst.project_path)
                    tok = (sealed.get("BOT_TOKEN") or sealed.get("TELEGRAM_BOT_TOKEN") or "").strip()
                except Exception:
                    tok = ""
                if tok:
                    clear_webhook(tok)
        except Exception:
            pass
        try:
            from lumen.hosting.usage_billing import settle_instance
            uid = int(getattr(inst, "user_id", 0) or 0)
            owner_tenant = str(getattr(inst, "tenant_id", "") or "").strip()
            settle_instance(
                inst,
                tenant_id=owner_tenant or (f"tg:{uid}" if uid else None),
            )
        except Exception:
            pass
        # Phase 3: stop local HTTP process if we spawned it
        try:
            if str(getattr(inst, "host_mode", "") or "") == "http_public" and inst.pid:
                import signal
                import os as _os
                try:
                    _os.kill(int(inst.pid), signal.SIGTERM)
                except ProcessLookupError:
                    pass
                except Exception as kill_exc:
                    logger.warning("http pid stop failed: %s", kill_exc)
        except Exception:
            pass
        try:
            from lumen.hosting.gateway import remove_routes_for_instance
            remove_routes_for_instance(inst.instance_id)
        except Exception:
            pass
        try:
            if str(getattr(inst, "host_mode", "") or "") == "http_public":
                from lumen.engine.services.hosting.ingress import remove_http_path_route
                remove_http_path_route(inst.instance_id, slug=getattr(inst, "slug", "") or "")
        except Exception:
            pass
        try:
            from lumen.hosting.backup_manager import backup_project
            backup_project(inst.project_path, instance_id=inst.instance_id)
        except Exception:
            pass
        self._save()
        return HostResult(ok=True, message="تم إيقاف الاستضافة", instance=inst)

    def restart(
        self,
        *,
        instance_id: str,
        user_id: int,
        bot_token: str = "",
        tenant_id: str = "",
    ) -> HostResult:
        """Stop then start. Token optional if sealed secrets exist on project."""
        inst = self.get(instance_id, user_id=user_id, tenant_id=tenant_id or "")
        if inst is None:
            return HostResult(ok=False, message="المثيل غير موجود أو غير مسموح")
        path = inst.project_path
        entry = getattr(inst, "entry_point", "") or ""
        username = inst.bot_username or ""
        token = (bot_token or "").strip()
        if not token:
            try:
                from lumen.hosting.secrets_env import load_project_secrets
                sealed = load_project_secrets(path)
                token = (sealed.get("BOT_TOKEN") or sealed.get("TELEGRAM_BOT_TOKEN") or "").strip()
            except Exception:
                token = ""
        if not token or ":" not in token:
            return HostResult(
                ok=False,
                message="إعادة التشغيل تحتاج توكن — أرسل التوكن أو تأكد من وجود أسرار مشفّرة للمشروع",
                instance=inst,
            )
        # Phase 4: serverless repair = force adapt + deploy + verify
        if str(getattr(inst, "sandbox_backend", "") or "") == "lumen_serverless":
            self.stop(instance_id=instance_id, user_id=user_id, tenant_id=tenant_id or "")
            try:
                from lumen.hosting.serverless_repair import repair_serverless_project
                rep = repair_serverless_project(
                    path,
                    bot_token=token,
                    user_id=int(user_id),
                    service_name=f"lumen-u{int(user_id)}-repair",
                )
            except Exception as rep_exc:
                return HostResult(ok=False, message=f"فشل الإصلاح: {type(rep_exc).__name__}", instance=inst)
            if not rep.ok:
                inst.status = "failed"
                inst.last_error = rep.message[:400]
                inst.last_diagnosis = {**(inst.last_diagnosis or {}), **(rep.meta or {}), "repair_ok": False}
                self._instances[instance_id] = inst
                self._save()
                return HostResult(ok=False, message=rep.message, instance=inst)
            inst.status = "running"
            inst.deployment_id = rep.deployment_id or inst.deployment_id
            inst.public_base_url = rep.url or inst.public_base_url
            inst.webhook_public_url = str((rep.meta or {}).get("webhook_url") or inst.webhook_public_url or "")
            inst.last_error = ""
            inst.last_diagnosis = {
                **(inst.last_diagnosis or {}),
                **(rep.meta or {}),
                "repair_ok": True,
                "verify_ok": bool((rep.meta or {}).get("verify_ok", True)),
                "lifecycle_state": str((rep.meta or {}).get("lifecycle_state") or "RUNNING"),
            }
            self._instances[instance_id] = inst
            self._save()
            return HostResult(ok=True, message=rep.message, instance=inst)

        self.stop(instance_id=instance_id, user_id=user_id, tenant_id=tenant_id or "")
        result = self.start(
            user_id=user_id,
            project_path=path,
            bot_token=token,
            bot_username=username,
            entry_point=entry,
            tenant_id=tenant_id or "",
        )
        # Lifecycle: keep stable instance_id for the user-facing project identity
        if result.ok and result.instance is not None:
            new_inst = result.instance
            old_id = instance_id
            if new_inst.instance_id != old_id:
                self._instances.pop(new_inst.instance_id, None)
                new_inst.instance_id = old_id
                self._instances[old_id] = new_inst
                try:
                    self._save()
                except Exception:
                    pass
                result.instance = new_inst
        return result

    def redeploy(
        self,
        *,
        instance_id: str,
        user_id: int,
        bot_token: str = "",
        tenant_id: str = "",
    ) -> HostResult:
        """One-shot: re-prepare project (deps/version) then restart same instance_id."""
        inst = self.get(instance_id, user_id=user_id, tenant_id=tenant_id or "")
        if inst is None:
            return HostResult(ok=False, message="المثيل غير موجود أو غير مسموح")
        try:
            from lumen.engine.services.hosting.prepare_runtime import prepare_project_for_host
            prep = prepare_project_for_host(
                inst.project_path,
                entry_point=getattr(inst, "entry_point", "") or "",
            )
            if not prep.ok:
                return HostResult(ok=False, message=f"فشل تجهيز إعادة النشر: {prep.message}", instance=inst)
            if prep.entry_point:
                inst.entry_point = prep.entry_point
            if prep.details.get("version_ref"):
                inst.version_ref = str(prep.details.get("version_ref") or "")
        except Exception as exc:
            return HostResult(
                ok=False,
                message=f"redeploy_prepare:{type(exc).__name__}",
                instance=inst,
            )
        return self.restart(
            instance_id=instance_id, user_id=user_id, bot_token=bot_token,
            tenant_id=tenant_id,
        )

    def status(self, *, user_id: int, instance_id: str | None = None, tenant_id: str = "") -> HostResult:
        items = self.list_for_user(user_id, tenant_id=tenant_id)
        if instance_id:
            inst = self.get(instance_id, user_id=user_id, tenant_id=tenant_id or "")
            if not inst:
                return HostResult(ok=False, message="المثيل غير موجود")
            # live probe + diagnose
            contract = self._diagnose_instance(inst)
            alive = self._is_alive(inst)
            if inst.status == "running" and not alive:
                inst.status = "failed"
                inst.last_error = "الاستضافة توقفت أو البوت داخل الضيف غير مؤكد"
                self._save()
            health = "bot_ok" if alive else "bot_down_or_unconfirmed"
            msg = f"الحالة الحالية: {inst.status} | صحة: {health}"
            return HostResult(ok=inst.status == "running" and alive, message=msg, instance=inst, error_contract=contract)

        if not items:
            return HostResult(ok=True, message="لا توجد مثيلات استضافة حالياً")
        lines = [f"عدد المثيلات: {len(items)}"]
        for i in items:
            lines.append(f"- `{i.instance_id}` | {i.status} | @{i.bot_username or '—'} | {i.project_path}")
        return HostResult(ok=True, message="\n".join(lines), details={"count": len(items)})


    def logs(self, *, user_id: int, instance_id: str, limit: int = 80, tenant_id: str = "") -> HostResult:
        """Return recent sandbox/run logs for an instance (sanitized)."""
        inst = self.get(instance_id, user_id=user_id, tenant_id=tenant_id or "")
        if inst is None:
            return HostResult(ok=False, message="المثيل غير موجود أو غير مسموح")
        lines: list[str] = []
        dep = (inst.deployment_id or "").strip()
        backend = (getattr(inst, "sandbox_backend", None) or "").strip().lower()
        if backend in {"lumen_serverless", "serverless", "vercel"}:
            try:
                from lumen.hosting.serverless_health import collect_serverless_logs
                from lumen.platform.sanitize import sanitize_log_text
                raw = collect_serverless_logs(inst, limit=max(10, min(200, int(limit))))
                lines = [sanitize_log_text(str(x)) for x in (raw or [])]
            except Exception as exc:
                return HostResult(
                    ok=False,
                    message=f"تعذّر قراءة سجلات الاستضافة السريعة: {type(exc).__name__}",
                    instance=inst,
                )
            if not lines:
                return HostResult(
                    ok=True,
                    message="لا سجلات متاحة بعد لهذا المثيل (سريعة).",
                    instance=inst,
                    details={"log_lines": [], "backend": "lumen_serverless"},
                )
            body = chr(10).join(lines[-int(limit):])
            return HostResult(
                ok=True,
                message=body[:3500],
                instance=inst,
                details={"log_lines": lines[-int(limit):], "line_count": len(lines), "backend": "lumen_serverless"},
            )
        try:
            from lumen.platform.sanitize import sanitize_log_text
            if backend == "firecracker" or dep.startswith("fc-") or dep:
                from lumen.hosting.log_aggregator import (
                    collect_instance_logs,
                    ship_to_loki,
                )
                raw = collect_instance_logs(inst.instance_id, dep, limit=max(10, min(200, int(limit))), project_path=str(inst.project_path or ""))
                lines = [sanitize_log_text(str(x)) for x in (raw or [])]
                try:
                    ship_to_loki(inst.instance_id, lines)
                except Exception:
                    pass
            elif dep:
                from lumen.engine.services.sandbox_runtime.firecracker_backend import FirecrackerSandboxBackend
                b = FirecrackerSandboxBackend(
                    user_id=int(inst.user_id or 0), tenant_id=str(inst.tenant_id or "")
                )
                raw = b.logs(dep, limit=max(10, min(200, int(limit))))
                lines = [sanitize_log_text(str(x)) for x in (raw or [])]
        except Exception as exc:
            return HostResult(
                ok=False,
                message=f"تعذّر قراءة السجلات: {type(exc).__name__}",
                instance=inst,
            )
        # Fallback: project deploy log files
        if not lines:
            try:
                from lumen.platform.sanitize import sanitize_log_text as _slog
                root = Path(inst.project_path)
                for pth in sorted(root.glob(".deploy_*.run.log"), key=lambda x: x.stat().st_mtime, reverse=True)[:1]:
                    chunk = _slog(pth.read_text(encoding="utf-8", errors="ignore")[-6000:])
                    lines = chunk.splitlines()[-int(limit):]
            except Exception:
                pass
        if not lines:
            return HostResult(
                ok=True,
                message="لا سجلات متاحة بعد لهذا المثيل.",
                instance=inst,
                details={"log_lines": []},
            )
        body = "\n".join(lines[-int(limit):])
        return HostResult(
            ok=True,
            message=body[:3500],
            instance=inst,
            details={"log_lines": lines[-int(limit):], "line_count": len(lines)},
        )

    def diagnose(self, *, user_id: int, instance_id: str, tenant_id: str = "") -> HostResult:
        inst = self.get(instance_id, user_id=user_id, tenant_id=tenant_id or "")
        if not inst:
            return HostResult(ok=False, message="المثيل غير موجود")
        healthy = True
        reason = "probe_skipped"
        try:
            from lumen.engine.services.hosting.health_monitor import check_instance
            healthy, reason = check_instance(inst)
            diag = dict(inst.last_diagnosis or {})
            diag["last_health_ok"] = bool(healthy)
            diag["last_health_reason"] = str(reason)
            if healthy:
                inst.last_health_at = time.time()
            else:
                diag["lifecycle_state"] = diag.get("lifecycle_state") or "FAILED"
            inst.last_diagnosis = diag
            self._save()
        except Exception:
            pass
        contract = self._diagnose_instance(inst)
        backend = str(inst.sandbox_backend or "")
        kind = "سريعة" if backend == "lumen_serverless" else ("دائمة" if backend == "firecracker" else "استضافة")
        health_ar = "سليمة" if healthy else "متدهورة"
        lines = [
            f"تشخيص [{kind}] `{inst.instance_id}`",
            f"• الحالة: {inst.status}",
            f"• الصحة: {health_ar} ({reason})",
            f"• التحقق: {(inst.last_diagnosis or {}).get('verify_ok')}",
            f"• lifecycle: {(inst.last_diagnosis or {}).get('lifecycle_state') or '—'}",
        ]
        if contract and getattr(contract, "primary", None):
            lines.append(
                f"• تحليل: {contract.primary.summary_ar or contract.primary.category}"
            )
        ok = bool(healthy) if inst.status == "running" else True
        return HostResult(
            ok=ok,
            message=chr(10).join(lines),
            instance=inst,
            error_contract=contract,
            details={"healthy": healthy, "reason": reason},
        )

    def _is_alive(self, inst: HostInstance) -> bool:
        """Liveness via sandbox backend or serverless HTTP probe."""
        backend = (getattr(inst, "sandbox_backend", None) or "").strip().lower()
        if backend in {"lumen_serverless", "serverless", "vercel"}:
            try:
                from lumen.engine.services.hosting.health_monitor import check_instance
                ok, _ = check_instance(inst)
                return bool(ok)
            except Exception:
                return False
        dep = (inst.deployment_id or "").strip()
        if not dep:
            return False
        if backend == "firecracker" or dep.startswith("fc-"):
            try:
                from lumen.engine.services.sandbox_runtime.firecracker_backend import (
                    FirecrackerSandboxBackend,
                )
                st = FirecrackerSandboxBackend(
                    user_id=int(inst.user_id or 0), tenant_id=str(inst.tenant_id or "")
                ).status(dep)
                if str(st.status).lower() != "running":
                    return False
                meta = dict(getattr(st, "meta", None) or {})
                return bool(meta.get("bot_marker") or meta.get("bot_healthy"))
            except Exception:
                return False
        return False


    def _diagnose_instance(self, inst: HostInstance) -> ErrorContract | None:
        try:
            from ..error_intelligence import analyze_logs
        except Exception:
            return None
        run_log = ""
        install_log = ""
        # Firecracker / sandbox backend logs first
        dep = (inst.deployment_id or "").strip()
        backend = (getattr(inst, "sandbox_backend", None) or "").strip().lower()
        try:
            from lumen.platform.sanitize import sanitize_log_text
            if backend == "firecracker" or dep.startswith("fc-"):
                from lumen.engine.services.sandbox_runtime.firecracker_backend import (
                    FirecrackerSandboxBackend,
                )
                lines = FirecrackerSandboxBackend(
                    user_id=int(inst.user_id or 0), tenant_id=str(inst.tenant_id or "")
                ).logs(dep, limit=200)
                run_log = sanitize_log_text("\n".join(lines)[-8000:])
            elif dep:
                from lumen.engine.services.sandbox_runtime.firecracker_backend import (
                    FirecrackerSandboxBackend,
                )
                lines = FirecrackerSandboxBackend(
                    user_id=int(inst.user_id or 0), tenant_id=str(inst.tenant_id or "")
                ).logs(dep, limit=200)
                if lines:
                    run_log = sanitize_log_text("\n".join(lines)[-8000:])
        except Exception:
            pass
        # Prefer deployment log files beside project
        root = Path(inst.project_path)
        try:
            if not run_log:
                for p in sorted(root.glob(".deploy_*.run.log"), key=lambda x: x.stat().st_mtime, reverse=True)[:1]:
                    from lumen.platform.sanitize import sanitize_log_text
                    run_log = sanitize_log_text(p.read_text(encoding="utf-8", errors="ignore")[-8000:])
            for p in sorted(root.glob(".deploy_*.install.log"), key=lambda x: x.stat().st_mtime, reverse=True)[:1]:
                from lumen.platform.sanitize import sanitize_log_text as _slog
                install_log = _slog(p.read_text(encoding="utf-8", errors="ignore")[-5000:])
        except Exception:
            pass
        contract = analyze_logs(
            run_log=run_log,
            install_log=install_log,
            phase="run",
            extra_errors=[inst.last_error] if inst.last_error else None,
        )
        if contract.primary:
            inst.last_diagnosis = {
                "category": contract.primary.category,
                "action": contract.primary.suggested_action,
                "summary_ar": contract.primary.summary_ar,
                "package": contract.primary.suggested_package,
            }
            self._save()
        return contract


_SERVICE: HostingService | None = None


def get_hosting_service(state_dir: str | Path | None = None) -> HostingService:
    global _SERVICE
    if _SERVICE is None:
        _SERVICE = HostingService(state_dir=state_dir)
        try:
            from lumen.engine.services.hosting.health_monitor import start_background
            start_background(lambda: _SERVICE)
        except Exception:
            pass
        try:
            from lumen.hosting.ops_scheduler import start_ops_scheduler
            start_ops_scheduler(lambda: _SERVICE)
        except Exception:
            pass
    return _SERVICE

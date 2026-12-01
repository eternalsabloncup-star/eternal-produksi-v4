"""M9.4C1 — bounded Accurate SO missing reconciliation (review-only).

Disabled by default (``V4_PO_MISSING_RECON_ENABLED``).

Never cancels, freezes, archives, or mutates operational PO/tasks/SJ/payment.
Never claims SOURCE_DELETED_VERIFIED while NOT_FOUND dictionary is unlocked.
Independent lock/checkpoint from PO auto-sync; does not touch sync date floor.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Final

from pymongo.database import Database

from app.config import get_settings
from app.integrations.accurate.client import AccurateReadClient
from app.integrations.accurate.fields import as_text
from app.repositories import po_cancel_review_repository as cancel_reviews
from app.repositories import po_missing_recon_repository as missing_recon
from app.repositories.po_repository import get_by_accurate_id, po_collection
from app.services.accurate_auto_sync.locks import (
    AutoSyncLockError,
    acquire_job_lock,
    release_job_lock,
    require_owns_job_lock,
)
from app.services.accurate_so_detail_lookup import (
    OUTCOME_DETAIL_UNAVAILABLE,
    OUTCOME_PRESENT,
    OUTCOME_SOURCE_DELETED_VERIFIED,
    SOURCE_NOT_FOUND_DICTIONARY_LOCKED,
    is_missing_candidate_signal,
)
from app.services.audit_log import append_audit_event
from app.services.branch_identity import normalize_branch_identity
from app.services.object_auth import bypasses_branch, user_branch_ids
from app.services.po_acceptance import is_po_accepted
from app.services.po_cancel_review_service import (
    OUTCOME_NEEDS_REVIEW,
    can_read_cancel_reviews,
    require_read_permission,
)
from app.services.po_cancel_signal_classifier import compute_source_fingerprint
from app.services.po_lifecycle_stage_classifier import classify_lifecycle_stage

JOB: Final = missing_recon.JOB_NAME
OBSERVATION_KIND: Final = "SOURCE_MISSING_CANDIDATE"
SIGNAL_SOURCE_MISSING_CANDIDATE: Final = "SOURCE_MISSING_CANDIDATE"

# LIVE settings_roles role_key values (2026-12-01 RO evidence).
NOTICE_ROLE_KP: Final = "kepala_produksi"
NOTICE_ROLE_DIRECTOR: Final = "director"  # principal absent on LIVE — provisioning prerequisite
NOTICE_ROLE_HOLDING: Final = "holding_eternal"
# Env set exclusively by scripts/vps_accurate_po_missing_recon_flock.sh
FLOCK_HELD_ENV: Final = "ETERNAL_V4_ACCURATE_FLOCK_HELD"


class PoMissingReconDisabledError(PermissionError):
    code = "PO_MISSING_RECON_DISABLED"


class PoMissingReconFlockRequiredError(PermissionError):
    code = "PO_MISSING_RECON_FLOCK_REQUIRED"


def is_po_missing_recon_enabled() -> bool:
    return bool(get_settings().po_missing_recon_enabled)


def require_po_missing_recon_enabled() -> None:
    if not is_po_missing_recon_enabled():
        raise PoMissingReconDisabledError(
            "Missing-SO reconciliation nonaktif (V4_PO_MISSING_RECON_ENABLED). "
            "Zero Accurate request / zero write."
        )


def require_accurate_flock_held(*, allow_without_flock: bool = False) -> None:
    """Production worker must run under shared Accurate flock wrapper."""
    import os

    if allow_without_flock:
        return
    if os.environ.get(FLOCK_HELD_ENV) == "1":
        return
    raise PoMissingReconFlockRequiredError(
        "Missing-SO reconciliation must run via "
        "scripts/vps_accurate_po_missing_recon_flock.sh "
        f"(set {FLOCK_HELD_ENV}=1). Fail-closed — no Accurate bypass."
    )


def missing_notice_recipient_roles(*, escalate_director: bool) -> list[str]:
    """Advisory recipient role_keys — matches LIVE catalog, no auto-grants."""
    roles = [NOTICE_ROLE_KP]
    if escalate_director:
        roles.extend([NOTICE_ROLE_DIRECTOR, NOTICE_ROLE_HOLDING])
    return roles


def _observed_from_po(po_doc: dict[str, Any]) -> dict[str, Any]:
    header = po_doc.get("header") if isinstance(po_doc.get("header"), dict) else {}
    meta = (
        header.get("raw_sync_meta")
        if isinstance(header.get("raw_sync_meta"), dict)
        else {}
    )
    signals = (
        meta.get("lifecycle_signals")
        if isinstance(meta.get("lifecycle_signals"), dict)
        else {}
    )
    observed = (
        dict(signals.get("observed"))
        if isinstance(signals.get("observed"), dict)
        else {}
    )
    observed.setdefault("id", po_doc.get("accurate_id"))
    observed.setdefault("number", po_doc.get("po_no"))
    return observed


def open_or_refresh_missing_candidate(
    db: Database,
    po_doc: dict[str, Any],
    *,
    lookup: dict[str, Any],
    consecutive_unavailable: int,
) -> dict[str, Any]:
    """Create/refresh SOURCE_MISSING_CANDIDATE review — no operational mutation."""
    cancel_reviews.require_po_cancel_review_indexes(db)
    accurate_po_id = as_text(po_doc.get("accurate_id"))
    if not accurate_po_id:
        raise ValueError("accurate_po_id wajib")

    lifecycle = classify_lifecycle_stage(db, po_doc)
    fingerprint = compute_source_fingerprint(_observed_from_po(po_doc))
    prior = cancel_reviews.get_state(db, accurate_po_id)
    now = datetime.now(timezone.utc)

    evidence = {
        "observation_kind": OBSERVATION_KIND,
        "lookup_outcome": lookup.get("lookup_outcome"),
        "classification_reason": lookup.get("classification_reason"),
        "notices": list(lookup.get("notices") or [])[:5],
        "consecutive_unavailable": int(consecutive_unavailable),
        "source_not_found_dictionary_locked": SOURCE_NOT_FOUND_DICTIONARY_LOCKED,
        "source_deleted_verified": False,
        "checked_at": lookup.get("checked_at") or now,
    }

    if prior is None:
        new_state = {
            "po_no": as_text(po_doc.get("po_no")),
            "branch_id": normalize_branch_identity(po_doc.get("branch_id")),
            "source_signal_type": SIGNAL_SOURCE_MISSING_CANDIDATE,
            "observation_kind": OBSERVATION_KIND,
            "source_fingerprint": fingerprint,
            "lifecycle_risk_class": lifecycle.get("lifecycle_risk_class"),
            "lifecycle_evidence": lifecycle.get("lifecycle_evidence"),
            "review_status": OUTCOME_NEEDS_REVIEW,
            "reason": "SOURCE_MISSING_CANDIDATE — Accurate detail unavailable (UNKNOWN; not verified deletion)",
            "evidence_ref": None,
            "actor_email": "system:po_missing_recon",
            "detected_at": now,
            "missing_lookup_evidence": evidence,
            "accepted_at_detection": is_po_accepted(po_doc),
            "kp_approval": None,
            "director_approval": None,
            "operational_enforcement_active": False,
            "source_deleted_verified": False,
        }
        state = cancel_reviews.cas_upsert_state(
            db,
            accurate_po_id=accurate_po_id,
            expected_version=0,
            new_state=new_state,
        )
        if state is None:
            state = cancel_reviews.get_state(db, accurate_po_id)
        # Append observation event once (idempotent key).
        event_key = f"missing-open:{accurate_po_id}:{fingerprint[:16]}"
        if cancel_reviews.find_event_by_idempotency(db, event_key) is None:
            from pymongo.errors import DuplicateKeyError

            try:
                cancel_reviews.insert_event(
                    db,
                    {
                        "idempotency_key": event_key,
                        "accurate_po_id": accurate_po_id,
                        "po_no": as_text(po_doc.get("po_no")),
                        "branch_id": normalize_branch_identity(po_doc.get("branch_id")),
                        "source_fingerprint": fingerprint,
                        "source_signal_type": SIGNAL_SOURCE_MISSING_CANDIDATE,
                        "observation_kind": OBSERVATION_KIND,
                        "lifecycle_risk_class": lifecycle.get("lifecycle_risk_class"),
                        "actor_email": "system:po_missing_recon",
                        "review_status": OUTCOME_NEEDS_REVIEW,
                        "previous_review_status": None,
                        "reason": new_state["reason"],
                        "evidence_ref": None,
                        "missing_lookup_evidence": evidence,
                        "operational_enforcement_active": False,
                        "source_deleted_verified": False,
                        "created_at": now,
                    },
                )
                append_audit_event(
                    db,
                    action="po.missing_recon.candidate_opened",
                    actor_email="system:po_missing_recon",
                    target_email=None,
                    detail={
                        "accurate_po_id": accurate_po_id,
                        "observation_kind": OBSERVATION_KIND,
                        "lookup_outcome": lookup.get("lookup_outcome"),
                        "source_deleted_verified": False,
                        "enforcement_active": False,
                    },
                )
            except DuplicateKeyError:
                pass
        return state or new_state

    # Refresh evidence only — do not spam events / change review_status.
    cancel_reviews.state_collection(db).update_one(
        {"accurate_po_id": accurate_po_id},
        {
            "$set": {
                "missing_lookup_evidence": evidence,
                "observation_kind": OBSERVATION_KIND,
                "source_signal_type": SIGNAL_SOURCE_MISSING_CANDIDATE,
                "lifecycle_risk_class": lifecycle.get("lifecycle_risk_class"),
                "updated_at": now,
                "operational_enforcement_active": False,
                "source_deleted_verified": False,
            }
        },
    )
    return cancel_reviews.get_state(db, accurate_po_id) or prior


def _emit_in_app_notice(
    db: Database,
    po_doc: dict[str, Any],
    *,
    lifecycle_risk_class: str,
) -> dict[str, Any] | None:
    """Minimal in-app notice (not email/push). Deduped; never customer-visible."""
    accurate_po_id = as_text(po_doc.get("accurate_id"))
    branch_id = normalize_branch_identity(po_doc.get("branch_id"))
    dedupe_key = f"missing-candidate:{accurate_po_id}"
    escalate = lifecycle_risk_class in {
        "D_PRODUCTION_IN_PROGRESS",
        "E_PRODUCTION_COMPLETED",
        "F_SJ_LOADING_EXISTS",
        "G_PARTIALLY_DELIVERED",
        "H_FULLY_DELIVERED",
    }
    recipient_roles = missing_notice_recipient_roles(escalate_director=escalate)
    notice = {
        "accurate_po_id": accurate_po_id,
        "po_no": as_text(po_doc.get("po_no")),
        "branch_id": branch_id,
        "observation_kind": OBSERVATION_KIND,
        "lifecycle_risk_class": lifecycle_risk_class,
        "title": "PO sumber Accurate mungkin tidak tersedia",
        "body": (
            "Detail Accurate mengembalikan unavailable/UNKNOWN. "
            "Ini BUKAN pembatalan terverifikasi. Tinjau antrian cancel review."
        ),
        "recipient_roles": recipient_roles,
        "escalate_director": escalate,
        "director_recipient_provisioned": False,  # LIVE has no director principal
        "customer_visible": False,
        "source_deleted_verified": False,
        "advisory_only": True,
    }
    doc, created = missing_recon.upsert_notice_once(
        db, dedupe_key=dedupe_key, notice=notice
    )
    if created:
        append_audit_event(
            db,
            action="po.missing_recon.in_app_notice",
            actor_email="system:po_missing_recon",
            target_email=None,
            detail={
                "accurate_po_id": accurate_po_id,
                "dedupe_key": dedupe_key,
                "escalate_director": escalate,
                "customer_visible": False,
            },
        )
    return doc


def _process_one(
    db: Database,
    po_doc: dict[str, Any],
    *,
    client: AccurateReadClient,
    min_unavailable: int,
) -> dict[str, Any]:
    accurate_po_id = as_text(po_doc.get("accurate_id"))
    lookup = client.probe_sales_order_detail(accurate_po_id)
    outcome = as_text(lookup.get("lookup_outcome"))

    prior = missing_recon.get_attempts(db, accurate_po_id) or {}
    consecutive = int(prior.get("consecutive_unavailable") or 0)
    if outcome == OUTCOME_DETAIL_UNAVAILABLE:
        consecutive += 1
    elif outcome == OUTCOME_PRESENT:
        consecutive = 0
    else:
        # Auth/timeout/transport/unknown — do not accumulate toward missing.
        consecutive = 0

    missing_recon.record_attempt(
        db,
        accurate_po_id=accurate_po_id,
        lookup=lookup,
        consecutive_unavailable=consecutive,
    )

    opened = False
    noticed = False
    if (
        is_missing_candidate_signal(outcome)
        and consecutive >= min_unavailable
        and outcome != OUTCOME_SOURCE_DELETED_VERIFIED
    ):
        lifecycle = classify_lifecycle_stage(db, po_doc)
        open_or_refresh_missing_candidate(
            db,
            po_doc,
            lookup=lookup,
            consecutive_unavailable=consecutive,
        )
        opened = True
        notice = _emit_in_app_notice(
            db,
            po_doc,
            lifecycle_risk_class=as_text(lifecycle.get("lifecycle_risk_class"))
            or "UNKNOWN",
        )
        noticed = notice is not None

    return {
        "accurate_po_id": accurate_po_id,
        "lookup_outcome": outcome,
        "consecutive_unavailable": consecutive,
        "candidate_opened_or_refreshed": opened,
        "in_app_notice": noticed,
        "source_deleted_verified": False,
        "enforcement_active": False,
    }


def run_po_missing_recon_cycle(
    db: Database,
    *,
    client: AccurateReadClient | None = None,
    batch_size: int | None = None,
    min_unavailable: int | None = None,
    sleep_seconds: float | None = None,
    allow_without_flock: bool = False,
) -> dict[str, Any]:
    """One bounded reconciliation cycle over known Eternal PO ids.

    Fail-closed when required indexes are missing (no createIndex here).
    Production path must hold shared Accurate flock unless allow_without_flock
    (tests only).
    """
    require_po_missing_recon_enabled()
    require_accurate_flock_held(allow_without_flock=allow_without_flock)
    # Refuse — never ensure/create indexes on the runtime path.
    missing_recon.require_po_missing_recon_indexes(db)
    cancel_reviews.require_po_cancel_review_indexes(db)

    settings = get_settings()
    batch = int(batch_size if batch_size is not None else settings.po_missing_recon_batch_size)
    batch = max(1, min(batch, 10))
    min_unavail = int(
        min_unavailable
        if min_unavailable is not None
        else settings.po_missing_recon_min_unavailable
    )
    min_unavail = max(3, min(min_unavail, 10))
    delay = float(
        sleep_seconds
        if sleep_seconds is not None
        else settings.po_missing_recon_sleep_seconds
    )
    delay = max(0.0, min(delay, 5.0))

    owner_token = acquire_job_lock(db, job=JOB, ttl_seconds=600)
    started = datetime.now(timezone.utc)
    results: list[dict[str, Any]] = []
    try:
        require_owns_job_lock(db, job=JOB, owner_token=owner_token)
        cp = missing_recon.load_checkpoint(db)
        cursor = as_text(cp.get("cursor_accurate_id"))
        query: dict[str, Any] = {"origin": "accurate"}
        if cursor:
            query["accurate_id"] = {"$gt": cursor}

        rows = list(
            po_collection(db)
            .find(query, {"_id": 0})
            .sort("accurate_id", 1)
            .limit(batch)
        )
        active_client = client or AccurateReadClient.from_settings()
        last_id = cursor
        for po_doc in rows:
            require_owns_job_lock(db, job=JOB, owner_token=owner_token)
            one = _process_one(
                db,
                po_doc,
                client=active_client,
                min_unavailable=min_unavail,
            )
            results.append(one)
            last_id = as_text(po_doc.get("accurate_id")) or last_id
            if delay > 0:
                time.sleep(delay)

        cycles = int(cp.get("cycles_completed") or 0)
        if len(rows) < batch:
            # Wrap cursor for next full pass.
            next_cursor = ""
            cycles += 1
        else:
            next_cursor = last_id

        missing_recon.save_checkpoint(
            db,
            {
                "cursor_accurate_id": next_cursor,
                "cycles_completed": cycles,
                "last_batch_count": len(rows),
            },
        )
        return {
            "ok": True,
            "job": JOB,
            "processed": len(results),
            "results": results,
            "cursor_accurate_id": next_cursor,
            "cycles_completed": cycles,
            "started_at": started,
            "finished_at": datetime.now(timezone.utc),
            "enforcement_active": False,
            "source_deleted_verified": False,
            "source_not_found_dictionary_locked": SOURCE_NOT_FOUND_DICTIONARY_LOCKED,
            "po_sync_checkpoint_untouched": True,
            "date_floor_untouched": True,
            "batch_size": batch,
            "min_unavailable": min_unavail,
            "sleep_seconds": delay,
            "indexes_auto_created": False,
        }
    except AutoSyncLockError:
        raise
    finally:
        release_job_lock(db, job=JOB, owner_token=owner_token)


def list_missing_notices_for_user(
    db: Database,
    user: dict[str, Any],
    *,
    limit: int = 50,
    skip: int = 0,
) -> dict[str, Any]:
    require_read_permission(user)
    missing_recon.require_po_missing_recon_indexes(db)
    branch_scope = not bypasses_branch(user)
    branch_ids = None if not branch_scope else user_branch_ids(user)
    items = missing_recon.list_notices(
        db,
        branch_ids=branch_ids,
        branch_scope=branch_scope,
        limit=limit,
        skip=skip,
    )
    # Defense: never expose customer-visible flag as true from this API.
    for item in items:
        item["customer_visible"] = False
        item["source_deleted_verified"] = False
    return {
        "items": items,
        "count": len(items),
        "source": "po_missing_in_app_notices",
        "customer_visible": False,
        "enforcement_active": False,
        "readable": can_read_cancel_reviews(user),
    }

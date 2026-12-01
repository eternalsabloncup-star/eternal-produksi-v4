"""M9.4B — administrative PO cancel/void signal review (review-only).

Does NOT:
- freeze Accepted PO
- release schedules
- archive tasks
- mutate SJ/Loading/Delivery
- reverse stock/Paint/COGS
- change Invoice/Receipt or Payment Gate
- set operational CANCELLED

Dual-approval for D–G is recorded as advisory approval stamps only —
enforcement belongs to later milestones.
"""

from __future__ import annotations

import random
import time
from datetime import datetime, timezone
from typing import Any, Final

from pymongo.database import Database
from pymongo.errors import ConnectionFailure, OperationFailure

from app.auth.permissions import (
    PERM_OPERATIONS_FULL,
    PERM_PO_CANCEL_REVIEW,
    PERM_VIEW_REPORTS,
    has_permission,
)
from app.integrations.accurate.fields import as_text
from app.repositories import po_cancel_review_repository as cancel_reviews
from app.repositories.po_repository import get_by_accurate_id, list_sales_orders
from app.services.audit_log import append_audit_event
from app.services.branch_identity import normalize_branch_identity
from app.services.object_auth import ObjectAuthError, assert_branch_access, bypasses_branch
from app.services.po_acceptance import is_po_accepted
from app.services.po_cancel_signal_classifier import (
    SIGNAL_ACTIVE_OBSERVED,
    SIGNAL_CANDIDATE_UNVERIFIED,
    SIGNAL_CONFLICTING_SOURCE,
    SIGNAL_MANUAL_CLOSED_OBSERVED,
    SIGNAL_UNKNOWN,
    classify_accurate_so_cancel_signal,
)
from app.services.po_lifecycle_stage_classifier import classify_lifecycle_stage

OUTCOME_NEEDS_REVIEW: Final = "NEEDS_REVIEW"
OUTCOME_SOURCE_UNVERIFIED: Final = "SOURCE_UNVERIFIED"
OUTCOME_CONFIRMED_FOR_FUTURE_ACTION: Final = "CONFIRMED_FOR_FUTURE_ACTION"
OUTCOME_REJECTED_SIGNAL: Final = "REJECTED_SIGNAL"
OUTCOME_ESCALATED: Final = "ESCALATED"
OUTCOME_CLOSED_NO_ACTION: Final = "CLOSED_NO_ACTION"

ALLOWED_OUTCOMES: Final[frozenset[str]] = frozenset(
    {
        OUTCOME_NEEDS_REVIEW,
        OUTCOME_SOURCE_UNVERIFIED,
        OUTCOME_CONFIRMED_FOR_FUTURE_ACTION,
        OUTCOME_REJECTED_SIGNAL,
        OUTCOME_ESCALATED,
        OUTCOME_CLOSED_NO_ACTION,
    }
)

_FINAL_OUTCOMES: Final[frozenset[str]] = frozenset(
    {
        OUTCOME_SOURCE_UNVERIFIED,
        OUTCOME_CONFIRMED_FOR_FUTURE_ACTION,
        OUTCOME_REJECTED_SIGNAL,
        OUTCOME_ESCALATED,
        OUTCOME_CLOSED_NO_ACTION,
    }
)

_REVIEWABLE_SIGNALS: Final[frozenset[str]] = frozenset(
    {
        SIGNAL_CANDIDATE_UNVERIFIED,
        SIGNAL_CONFLICTING_SOURCE,
        SIGNAL_MANUAL_CLOSED_OBSERVED,
        SIGNAL_UNKNOWN,
    }
)


class CancelReviewValidationError(ValueError):
    """Invalid administrative cancel-review request."""


class CancelReviewConflictError(Exception):
    """Stale source fingerprint or concurrent review version conflict."""


class CancelReviewPermissionError(PermissionError):
    """Actor lacks cancel-review permission or branch scope."""


def can_read_cancel_reviews(user: dict[str, Any]) -> bool:
    return (
        has_permission(user, PERM_PO_CANCEL_REVIEW)
        or has_permission(user, PERM_VIEW_REPORTS)
        or has_permission(user, PERM_OPERATIONS_FULL)
    )


def can_write_cancel_reviews(user: dict[str, Any]) -> bool:
    """Write requires explicit cancel-review permission (or Super Admin bypass)."""
    return has_permission(user, PERM_PO_CANCEL_REVIEW)


def require_read_permission(user: dict[str, Any]) -> None:
    if not can_read_cancel_reviews(user):
        raise CancelReviewPermissionError(
            "Akses ditolak: butuh po.cancel_review.manage, reports.view, "
            "atau operations.full untuk membaca antrian cancel review."
        )


def require_write_permission(user: dict[str, Any]) -> None:
    if not can_write_cancel_reviews(user):
        raise CancelReviewPermissionError(
            "Akses ditolak: po.cancel_review.manage wajib untuk menulis "
            "keputusan administratif cancel/void (reports.view tidak cukup)."
        )


def _run_transaction(db: Database, operation, *, attempts: int = 5):
    last_error: Exception | None = None
    total = max(1, attempts)
    for attempt in range(total):
        try:
            with db.client.start_session() as session:
                with session.start_transaction():
                    return operation(session)
        except (ConnectionFailure, OperationFailure) as exc:
            if exc.has_error_label("TransientTransactionError"):
                last_error = exc
                if attempt + 1 < total:
                    time.sleep(0.005 + random.random() * 0.02 * (attempt + 1))
                continue
            raise
    raise last_error if last_error else RuntimeError("Transaksi cancel review gagal.")


def _assert_po_branch(user: dict[str, Any], po_doc: dict[str, Any]) -> None:
    if bypasses_branch(user):
        return
    if not normalize_branch_identity(po_doc.get("branch_id")):
        raise CancelReviewPermissionError(
            "Identitas cabang PO tidak terverifikasi — akses ditolak."
        )
    try:
        assert_branch_access(user, scope_object=po_doc)
    except ObjectAuthError as exc:
        raise CancelReviewPermissionError(str(exc)) from exc


def _observed_payload_from_po(po_doc: dict[str, Any]) -> dict[str, Any]:
    header = po_doc.get("header") if isinstance(po_doc.get("header"), dict) else {}
    meta = header.get("raw_sync_meta") if isinstance(header.get("raw_sync_meta"), dict) else {}
    signals = meta.get("lifecycle_signals") if isinstance(meta.get("lifecycle_signals"), dict) else {}
    observed = signals.get("observed") if isinstance(signals.get("observed"), dict) else {}
    # Enrich with identity for fingerprint stability.
    payload = dict(observed)
    if po_doc.get("accurate_id") is not None:
        payload.setdefault("id", po_doc.get("accurate_id"))
    if po_doc.get("po_no"):
        payload.setdefault("number", po_doc.get("po_no"))
    return payload


def classify_po_source_signal(po_doc: dict[str, Any]) -> dict[str, Any]:
    return classify_accurate_so_cancel_signal(_observed_payload_from_po(po_doc))


def build_review_detail(db: Database, po_doc: dict[str, Any]) -> dict[str, Any]:
    accurate_po_id = as_text(po_doc.get("accurate_id"))
    signal = classify_po_source_signal(po_doc)
    lifecycle = classify_lifecycle_stage(db, po_doc)
    state = cancel_reviews.get_state(db, accurate_po_id)
    review_status = (state or {}).get("review_status") or OUTCOME_NEEDS_REVIEW
    fingerprint_at_decision = (state or {}).get("source_fingerprint")
    current_fp = signal.get("source_fingerprint") or ""
    stale = bool(
        state
        and fingerprint_at_decision
        and current_fp
        and fingerprint_at_decision != current_fp
    )
    customer = ""
    header = po_doc.get("header") if isinstance(po_doc.get("header"), dict) else {}
    if isinstance(header.get("customer"), dict):
        customer = as_text(
            header["customer"].get("name") or header["customer"].get("customer_name")
        )
    elif isinstance(po_doc.get("customer"), dict):
        customer = as_text(po_doc["customer"].get("name"))
    elif po_doc.get("customer"):
        customer = as_text(po_doc.get("customer"))

    return {
        "accurate_po_id": accurate_po_id,
        "po_no": as_text(po_doc.get("po_no") or header.get("po_no")),
        "branch_id": normalize_branch_identity(po_doc.get("branch_id")),
        "customer_name": customer,
        "accepted": is_po_accepted(po_doc),
        "source_signal_type": signal.get("source_signal_type"),
        "observation_kind": (state or {}).get("observation_kind"),
        "missing_lookup_evidence": (state or {}).get("missing_lookup_evidence"),
        "source_fingerprint": current_fp,
        "source_classification": signal,
        "lifecycle_risk_class": lifecycle.get("lifecycle_risk_class"),
        "matched_stages": lifecycle.get("matched_stages"),
        "lifecycle_evidence": lifecycle.get("lifecycle_evidence"),
        "lifecycle_classification_reason": lifecycle.get("classification_reason"),
        "review_status": review_status,
        "source_deleted_verified": False,
        "review_version": int((state or {}).get("review_version") or 0),
        "review_reason": (state or {}).get("reason"),
        "evidence_ref": (state or {}).get("evidence_ref"),
        "reviewed_by": (state or {}).get("actor_email"),
        "reviewed_at": (state or {}).get("updated_at"),
        "kp_approval": (state or {}).get("kp_approval"),
        "director_approval": (state or {}).get("director_approval"),
        "current_source_stale": stale,
        "stale_reason": (
            "source fingerprint changed since last administrative decision"
            if stale
            else None
        ),
        "advisory_only": True,
        "operational_enforcement_active": False,
        "operational_cancelled": False,
        "accepted_state_unchanged": True,
        "payment_gate_touched": False,
        "dimensions": {
            "source_signal": signal.get("source_signal_type"),
            "admin_review_status": review_status,
            "lifecycle_risk_class": lifecycle.get("lifecycle_risk_class"),
            "operational_cancel_status": "NOT_APPLICABLE_M94B",
        },
    }


def ensure_observation_case(
    db: Database,
    po_doc: dict[str, Any],
    *,
    actor_email: str = "system:observation",
) -> dict[str, Any] | None:
    """Create/refresh NEEDS_REVIEW case for reviewable signals — no ops mutation.

    Idempotent on accurate_po_id. Active-only signals do not open a case.
    """
    cancel_reviews.require_po_cancel_review_indexes(db)
    signal = classify_po_source_signal(po_doc)
    signal_type = signal.get("source_signal_type")
    if signal_type == SIGNAL_ACTIVE_OBSERVED:
        return None
    if signal_type not in _REVIEWABLE_SIGNALS:
        return None

    accurate_po_id = as_text(po_doc.get("accurate_id"))
    if not accurate_po_id:
        return None
    lifecycle = classify_lifecycle_stage(db, po_doc)
    prior = cancel_reviews.get_state(db, accurate_po_id)
    if prior is not None:
        # Refresh fingerprint/lifecycle evidence without appending event.
        # Stale is computed on read; avoid silent status changes.
        return prior

    now = datetime.now(timezone.utc)
    new_state = {
        "po_no": as_text(po_doc.get("po_no")),
        "branch_id": normalize_branch_identity(po_doc.get("branch_id")),
        "customer_id": as_text(
            (po_doc.get("header") or {}).get("customer_id")
            if isinstance(po_doc.get("header"), dict)
            else po_doc.get("customer_id")
        )
        or None,
        "source_signal_type": signal_type,
        "source_fingerprint": signal.get("source_fingerprint"),
        "lifecycle_risk_class": lifecycle.get("lifecycle_risk_class"),
        "lifecycle_evidence": lifecycle.get("lifecycle_evidence"),
        "review_status": OUTCOME_NEEDS_REVIEW,
        "reason": "Auto-opened from Accurate signal observation (advisory)",
        "evidence_ref": None,
        "actor_email": actor_email,
        "detected_at": signal.get("detected_at") or now,
        "kp_approval": None,
        "director_approval": None,
        "operational_enforcement_active": False,
    }
    return cancel_reviews.cas_upsert_state(
        db,
        accurate_po_id=accurate_po_id,
        expected_version=0,
        new_state=new_state,
    )


def list_cancel_review_queue(
    db: Database,
    user: dict[str, Any],
    *,
    branch_ids: list[str] | set[str] | None,
    branch_scope: bool,
    limit: int = 50,
    skip: int = 0,
    review_status: str | None = None,
    lifecycle_risk_class: str | None = None,
) -> dict[str, Any]:
    require_read_permission(user)
    cancel_reviews.require_po_cancel_review_indexes(db)

    states = cancel_reviews.list_states(
        db,
        branch_ids=branch_ids,
        branch_scope=branch_scope,
        review_status=review_status,
        limit=max(limit * 2, 50),
        skip=0,
    )
    items: list[dict[str, Any]] = []
    for state in states:
        po_id = as_text(state.get("accurate_po_id"))
        po_doc = get_by_accurate_id(db, po_id)
        if po_doc is None:
            continue
        try:
            _assert_po_branch(user, po_doc)
        except CancelReviewPermissionError:
            continue
        detail = build_review_detail(db, po_doc)
        if lifecycle_risk_class and detail.get("lifecycle_risk_class") != lifecycle_risk_class:
            continue
        items.append(detail)
        if len(items) >= skip + limit:
            break
    window = items[skip : skip + limit]
    return {
        "items": window,
        "count": len(window),
        "source": "po_cancel_review_queue",
        "advisory_only": True,
        "operational_enforcement_active": False,
        "payment_gate_unchanged": True,
    }


def get_cancel_review_detail(
    db: Database, user: dict[str, Any], accurate_po_id: str
) -> dict[str, Any]:
    require_read_permission(user)
    po_doc = get_by_accurate_id(db, accurate_po_id)
    if po_doc is None:
        raise LookupError("PO tidak ditemukan")
    _assert_po_branch(user, po_doc)
    detail = build_review_detail(db, po_doc)
    detail["history"] = cancel_reviews.list_events(db, accurate_po_id)
    return detail


def observe_po_for_review(
    db: Database, user: dict[str, Any], accurate_po_id: str
) -> dict[str, Any]:
    """On-demand observation — opens advisory case when signal is reviewable."""
    require_write_permission(user)
    po_doc = get_by_accurate_id(db, accurate_po_id)
    if po_doc is None:
        raise LookupError("PO tidak ditemukan")
    _assert_po_branch(user, po_doc)
    actor = as_text(user.get("email_normalized") or user.get("email")).strip()
    ensure_observation_case(db, po_doc, actor_email=actor or "system:observation")
    return get_cancel_review_detail(db, user, accurate_po_id)


def submit_cancel_review(
    db: Database,
    user: dict[str, Any],
    *,
    accurate_po_id: str,
    outcome: str,
    reason: str,
    evidence_ref: str | None,
    expected_source_fingerprint: str,
    expected_review_version: int,
    idempotency_key: str,
    kp_approval_note: str | None = None,
    director_approval_note: str | None = None,
) -> dict[str, Any]:
    """Submit administrative decision — never mutates operational PO state."""
    require_write_permission(user)
    cancel_reviews.require_po_cancel_review_indexes(db)

    key = as_text(idempotency_key).strip()
    if len(key) < 8:
        raise CancelReviewValidationError("idempotency_key wajib (min 8 karakter).")
    existing = cancel_reviews.find_event_by_idempotency(db, key)
    if existing is not None:
        return {
            "idempotent_replay": True,
            "event": existing,
            "state": cancel_reviews.get_state(db, accurate_po_id),
            "detail": get_cancel_review_detail(db, user, accurate_po_id),
        }

    outcome_n = as_text(outcome).strip().upper()
    if outcome_n not in ALLOWED_OUTCOMES:
        raise CancelReviewValidationError(f"outcome tidak dikenal: {outcome}")
    cleaned_reason = as_text(reason).strip()
    if outcome_n in _FINAL_OUTCOMES and len(cleaned_reason) < 3:
        raise CancelReviewValidationError(
            "Alasan wajib diisi untuk keputusan administratif final (min 3 karakter)."
        )
    if len(cleaned_reason) > 2000:
        raise CancelReviewValidationError("Alasan maksimal 2000 karakter.")
    evidence = as_text(evidence_ref).strip() if evidence_ref is not None else ""
    if len(evidence) > 500:
        raise CancelReviewValidationError("evidence_ref maksimal 500 karakter.")
    for banned in ("<script", "javascript:", "data:text/html"):
        if banned in cleaned_reason.lower() or banned in evidence.lower():
            raise CancelReviewValidationError(
                "Catatan/evidence mengandung konten tidak diizinkan."
            )

    po_doc = get_by_accurate_id(db, accurate_po_id)
    if po_doc is None:
        raise LookupError("PO tidak ditemukan")
    _assert_po_branch(user, po_doc)

    # Snapshot Accepted + qty evidence before review write (safety assert after).
    accepted_before = is_po_accepted(po_doc)
    signal = classify_po_source_signal(po_doc)
    lifecycle = classify_lifecycle_stage(db, po_doc)
    current_fp = as_text(signal.get("source_fingerprint"))
    if as_text(expected_source_fingerprint).strip() != current_fp:
        raise CancelReviewConflictError(
            "Source fingerprint berubah — muat ulang sebelum menyimpan keputusan."
        )

    # H: operational cancel forbidden — block CONFIRMED_FOR_FUTURE_ACTION.
    if (
        lifecycle.get("lifecycle_risk_class") == "H_FULLY_DELIVERED"
        and outcome_n == OUTCOME_CONFIRMED_FOR_FUTURE_ACTION
    ):
        raise CancelReviewValidationError(
            "PO fully delivered (H): operational cancellation rejected. "
            "Gunakan CLOSED_NO_ACTION / administrative close saja."
        )

    prior = cancel_reviews.get_state(db, accurate_po_id)
    prior_version = int((prior or {}).get("review_version") or 0)
    if int(expected_review_version) != prior_version:
        raise CancelReviewConflictError(
            "Versi cancel review bentrok — muat ulang sebelum menyimpan."
        )

    actor = as_text(user.get("email_normalized") or user.get("email")).strip()
    if not actor:
        raise CancelReviewValidationError("Identitas reviewer tidak valid.")
    now = datetime.now(timezone.utc)
    previous_status = (prior or {}).get("review_status") or OUTCOME_NEEDS_REVIEW

    # Advisory approval stamps only — not dual-control enforcement.
    kp_approval = (prior or {}).get("kp_approval")
    director_approval = (prior or {}).get("director_approval")
    if kp_approval_note:
        kp_approval = {
            "note": as_text(kp_approval_note).strip()[:500],
            "actor_email": actor,
            "at": now,
            "advisory_only": True,
        }
    if director_approval_note:
        director_approval = {
            "note": as_text(director_approval_note).strip()[:500],
            "actor_email": actor,
            "at": now,
            "advisory_only": True,
        }

    event = {
        "idempotency_key": key,
        "accurate_po_id": str(accurate_po_id),
        "po_no": as_text(po_doc.get("po_no")),
        "branch_id": normalize_branch_identity(po_doc.get("branch_id")),
        "source_fingerprint": current_fp,
        "source_signal_type": signal.get("source_signal_type"),
        "lifecycle_risk_class": lifecycle.get("lifecycle_risk_class"),
        "actor_email": actor,
        "review_status": outcome_n,
        "previous_review_status": previous_status,
        "reason": cleaned_reason,
        "evidence_ref": evidence or None,
        "review_version_before": prior_version,
        "review_version_after": prior_version + 1,
        "operational_enforcement_active": False,
        "accepted_before": accepted_before,
        "payment_gate_touched": False,
        "created_at": now,
    }
    new_state = {
        "po_no": as_text(po_doc.get("po_no")),
        "branch_id": normalize_branch_identity(po_doc.get("branch_id")),
        "source_signal_type": signal.get("source_signal_type"),
        "source_fingerprint": current_fp,
        "lifecycle_risk_class": lifecycle.get("lifecycle_risk_class"),
        "lifecycle_evidence": lifecycle.get("lifecycle_evidence"),
        "review_status": outcome_n,
        "reason": cleaned_reason,
        "evidence_ref": evidence or None,
        "actor_email": actor,
        "previous_review_status": previous_status,
        "last_event_idempotency_key": key,
        "kp_approval": kp_approval,
        "director_approval": director_approval,
        "detected_at": (prior or {}).get("detected_at") or signal.get("detected_at") or now,
        "operational_enforcement_active": False,
    }

    def _txn(session):
        from pymongo.errors import DuplicateKeyError

        try:
            stored_event = cancel_reviews.insert_event(db, event, session=session)
        except DuplicateKeyError as exc:
            raise CancelReviewConflictError(
                "idempotency_key conflict during insert"
            ) from exc
        state = cancel_reviews.cas_upsert_state(
            db,
            accurate_po_id=str(accurate_po_id),
            expected_version=prior_version,
            new_state=new_state,
            session=session,
        )
        if state is None:
            raise CancelReviewConflictError(
                "Versi cancel review bentrok selama transaksi."
            )
        append_audit_event(
            db,
            action="po.cancel_review.decision",
            actor_email=actor,
            target_email=None,
            detail={
                "accurate_po_id": str(accurate_po_id),
                "review_status": outcome_n,
                "previous_review_status": previous_status,
                "source_fingerprint": current_fp,
                "lifecycle_risk_class": lifecycle.get("lifecycle_risk_class"),
                "idempotency_key": key,
                "operational_enforcement_active": False,
                "payment_gate_touched": False,
            },
            session=session,
        )
        return stored_event, state

    try:
        stored_event, state = _run_transaction(db, _txn)
    except CancelReviewConflictError:
        replay = cancel_reviews.find_event_by_idempotency(db, key)
        if replay is not None:
            return {
                "idempotent_replay": True,
                "event": replay,
                "state": cancel_reviews.get_state(db, accurate_po_id),
                "detail": get_cancel_review_detail(db, user, accurate_po_id),
            }
        raise

    after_po = get_by_accurate_id(db, accurate_po_id)
    if after_po is None or is_po_accepted(after_po) != accepted_before:
        # Soft guard — review path must never flip Accepted.
        raise RuntimeError(
            "Safety violation: cancel review mutated Accepted state"
        )

    return {
        "idempotent_replay": False,
        "event": stored_event,
        "state": state,
        "detail": build_review_detail(db, after_po),
        "advisory_only": True,
        "operational_enforcement_active": False,
        "payment_gate_touched": False,
        "accepted_unchanged": True,
    }


def scan_open_cases_from_recent_pos(
    db: Database,
    user: dict[str, Any],
    *,
    limit: int = 50,
) -> dict[str, Any]:
    """Optional bounded scan to open observation cases — not a sync worker hook."""
    require_write_permission(user)
    branch_ids = None
    branch_scope = False
    if not bypasses_branch(user):
        from app.services.object_auth import user_branch_ids

        branch_ids = user_branch_ids(user)
        branch_scope = True
    rows, _total = list_sales_orders(
        db,
        limit=max(1, min(int(limit), 100)),
        skip=0,
        branch_ids=branch_ids,
        branch_scope=branch_scope,
    )
    opened = 0
    skipped = 0
    actor = as_text(user.get("email_normalized") or user.get("email")) or "system"
    for po_doc in rows:
        try:
            _assert_po_branch(user, po_doc)
        except CancelReviewPermissionError:
            skipped += 1
            continue
        before = cancel_reviews.get_state(db, as_text(po_doc.get("accurate_id")))
        ensure_observation_case(db, po_doc, actor_email=actor)
        after = cancel_reviews.get_state(db, as_text(po_doc.get("accurate_id")))
        if before is None and after is not None:
            opened += 1
        else:
            skipped += 1
    return {
        "opened": opened,
        "skipped": skipped,
        "advisory_only": True,
        "operational_enforcement_active": False,
    }

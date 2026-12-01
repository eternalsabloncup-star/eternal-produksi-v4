"""M9.4B — PO cancel/void administrative review API (advisory only)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from app.auth.deps import AuthContext, require_csrf, require_session
from app.db import get_db

router = APIRouter(prefix="/api/po-cancellation-reviews", tags=["po-cancellation-reviews"])


def _branch_scope(auth: AuthContext) -> tuple[list[str] | None, bool]:
    from app.services.object_auth import bypasses_branch, user_branch_ids

    elevated = bypasses_branch(auth.user)
    scope_ids = None if elevated else user_branch_ids(auth.user)
    return scope_ids, not elevated


class CancelReviewDecisionRequest(BaseModel):
    outcome: str = Field(min_length=3, max_length=64)
    reason: str = Field(default="", max_length=2000)
    evidence_ref: str | None = Field(default=None, max_length=500)
    expected_source_fingerprint: str = Field(min_length=8, max_length=128)
    expected_review_version: int = Field(ge=0)
    idempotency_key: str = Field(min_length=8, max_length=200)
    kp_approval_note: str | None = Field(default=None, max_length=500)
    director_approval_note: str | None = Field(default=None, max_length=500)


@router.get("")
def list_po_cancellation_reviews(
    limit: int = Query(default=50, ge=1, le=200),
    skip: int = Query(default=0, ge=0),
    review_status: str | None = Query(default=None),
    lifecycle_risk_class: str | None = Query(default=None),
    observation_kind: str | None = Query(default=None),
    auth: AuthContext = Depends(require_session),
) -> dict[str, Any]:
    from app.services.po_cancel_review_service import (
        CancelReviewPermissionError,
        list_cancel_review_queue,
    )

    branch_ids, branch_scope = _branch_scope(auth)
    try:
        result = list_cancel_review_queue(
            get_db(),
            auth.user,
            branch_ids=branch_ids,
            branch_scope=branch_scope,
            limit=limit,
            skip=skip,
            review_status=review_status,
            lifecycle_risk_class=lifecycle_risk_class,
        )
    except CancelReviewPermissionError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    if observation_kind:
        kind = str(observation_kind).strip().upper()
        filtered = [
            item
            for item in (result.get("items") or [])
            if str(item.get("observation_kind") or item.get("source_signal_type") or "")
            .upper()
            == kind
            or (
                kind == "SOURCE_MISSING_CANDIDATE"
                and str(item.get("source_signal_type") or "").upper()
                == "SOURCE_MISSING_CANDIDATE"
            )
        ]
        result = {
            **result,
            "items": filtered,
            "count": len(filtered),
            "observation_kind_filter": kind,
        }
    return result


@router.get("/notices/missing-source")
def list_missing_source_notices(
    limit: int = Query(default=50, ge=1, le=200),
    skip: int = Query(default=0, ge=0),
    auth: AuthContext = Depends(require_session),
) -> dict[str, Any]:
    """In-app SOURCE_MISSING_CANDIDATE notices (not customer-visible)."""
    from app.services.po_cancel_review_service import CancelReviewPermissionError
    from app.services.po_missing_recon_service import list_missing_notices_for_user

    try:
        return list_missing_notices_for_user(
            get_db(), auth.user, limit=limit, skip=skip
        )
    except CancelReviewPermissionError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc


@router.get("/{accurate_po_id}")
def get_po_cancellation_review(
    accurate_po_id: str,
    auth: AuthContext = Depends(require_session),
) -> dict[str, Any]:
    from app.services.po_cancel_review_service import (
        CancelReviewPermissionError,
        get_cancel_review_detail,
    )

    try:
        return get_cancel_review_detail(get_db(), auth.user, accurate_po_id)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except CancelReviewPermissionError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "PO tidak ditemukan") from exc


@router.get("/{accurate_po_id}/history")
def get_po_cancellation_review_history(
    accurate_po_id: str,
    auth: AuthContext = Depends(require_session),
) -> dict[str, Any]:
    from app.repositories import po_cancel_review_repository as cancel_reviews
    from app.services.po_cancel_review_service import (
        CancelReviewPermissionError,
        get_cancel_review_detail,
    )

    try:
        detail = get_cancel_review_detail(get_db(), auth.user, accurate_po_id)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except CancelReviewPermissionError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "PO tidak ditemukan") from exc
    events = cancel_reviews.list_events(get_db(), accurate_po_id)
    return {
        "accurate_po_id": accurate_po_id,
        "events": events,
        "count": len(events),
        "review_status": detail.get("review_status"),
        "current_source_stale": detail.get("current_source_stale"),
        "advisory_only": True,
        "operational_enforcement_active": False,
    }


@router.get("/{accurate_po_id}/source-evidence")
def get_po_cancellation_source_evidence(
    accurate_po_id: str,
    auth: AuthContext = Depends(require_session),
) -> dict[str, Any]:
    from app.services.po_cancel_review_service import (
        CancelReviewPermissionError,
        get_cancel_review_detail,
    )

    try:
        detail = get_cancel_review_detail(get_db(), auth.user, accurate_po_id)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except CancelReviewPermissionError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "PO tidak ditemukan") from exc
    return {
        "accurate_po_id": accurate_po_id,
        "source_classification": detail.get("source_classification"),
        "lifecycle_risk_class": detail.get("lifecycle_risk_class"),
        "lifecycle_evidence": detail.get("lifecycle_evidence"),
        "matched_stages": detail.get("matched_stages"),
        "advisory_only": True,
        "operational_enforcement_active": False,
    }


@router.post("/{accurate_po_id}/observe")
def observe_po_cancellation_signal(
    accurate_po_id: str,
    auth: AuthContext = Depends(require_csrf),
) -> dict[str, Any]:
    """Open/refresh advisory observation case — no operational cancel."""
    from app.services.po_cancel_review_service import (
        CancelReviewPermissionError,
        observe_po_for_review,
    )

    try:
        return observe_po_for_review(get_db(), auth.user, accurate_po_id)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except CancelReviewPermissionError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc


@router.post("/{accurate_po_id}")
def post_po_cancellation_review(
    accurate_po_id: str,
    body: CancelReviewDecisionRequest,
    auth: AuthContext = Depends(require_csrf),
) -> dict[str, Any]:
    from app.services.po_cancel_review_service import (
        CancelReviewConflictError,
        CancelReviewPermissionError,
        CancelReviewValidationError,
        submit_cancel_review,
    )

    try:
        return submit_cancel_review(
            get_db(),
            auth.user,
            accurate_po_id=accurate_po_id,
            outcome=body.outcome,
            reason=body.reason,
            evidence_ref=body.evidence_ref,
            expected_source_fingerprint=body.expected_source_fingerprint,
            expected_review_version=body.expected_review_version,
            idempotency_key=body.idempotency_key,
            kp_approval_note=body.kp_approval_note,
            director_approval_note=body.director_approval_note,
        )
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except CancelReviewPermissionError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    except CancelReviewValidationError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    except CancelReviewConflictError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc

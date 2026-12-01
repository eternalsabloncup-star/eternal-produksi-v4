"""M9.4B — verified cancel/void signal classifier + admin review foundation."""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient
from pymongo.database import Database

from app.auth.permissions import PERM_PO_CANCEL_REVIEW, PERM_VIEW_REPORTS
from app.bootstrap import create_admin_user
from app.integrations.accurate.normalize import normalize_sales_order
from app.repositories import po_cancel_review_repository as cancel_reviews
from app.repositories.po_repository import upsert_sales_order
from app.services.audit_log import ensure_audit_indexes
from app.services.po_acceptance import is_po_accepted
from app.services.po_cancel_review_service import (
    OUTCOME_CLOSED_NO_ACTION,
    OUTCOME_CONFIRMED_FOR_FUTURE_ACTION,
    OUTCOME_ESCALATED,
    OUTCOME_REJECTED_SIGNAL,
    CancelReviewConflictError,
    CancelReviewPermissionError,
    CancelReviewValidationError,
    ensure_observation_case,
    submit_cancel_review,
)
from app.services.po_cancel_signal_classifier import (
    CANCEL_SOURCE_PROVEN,
    SIGNAL_ACTIVE_OBSERVED,
    SIGNAL_CANCEL_VERIFIED,
    SIGNAL_CANDIDATE_UNVERIFIED,
    SIGNAL_CONFLICTING_SOURCE,
    SIGNAL_MANUAL_CLOSED_OBSERVED,
    SIGNAL_UNKNOWN,
    SIGNAL_VOID_VERIFIED,
    SOURCE_DICTIONARY_LOCKED,
    VOID_SOURCE_PROVEN,
    classify_accurate_so_cancel_signal,
    compute_source_fingerprint,
)
from app.services.po_lifecycle_signals import extract_accurate_so_lifecycle_signals
from app.services.po_lifecycle_stage_classifier import (
    STAGE_A,
    STAGE_B,
    STAGE_C,
    STAGE_D,
    STAGE_E,
    STAGE_F,
    STAGE_G,
    STAGE_H,
    classify_lifecycle_stage,
)
from tests.po_accept_helpers import mark_po_accepted
from tests.scheduling_operator_fixtures import upsert_test_user

PASSWORD = "password-kuat-123"


def _raw_so(
    accurate_id: str = "94001",
    *,
    qty: float = 3000.0,
    status: str = "QUEUE",
    status_name: str = "Menunggu diproses",
    manual_closed: bool | None = False,
    cancelled: bool | None = None,
    voided: bool | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": int(accurate_id),
        "number": f"PO/TEST/{accurate_id}",
        "transDate": "01/11/2026",
        "status": status,
        "statusName": status_name,
        "approvalStatus": "APPROVED",
        "optLock": 1,
        "manualClosed": manual_closed,
        "branchId": 50,
        "customer": {"id": 1, "name": "Cust Test"},
        "detailItem": [
            {
                "id": int(accurate_id) + 1000,
                "quantity": qty,
                "item": {"no": "ITEM1", "name": "Item Test"},
                "charField1": "Cetak",
                "charField2": "Merah",
            }
        ],
    }
    if cancelled is not None:
        payload["cancelled"] = cancelled
    if voided is not None:
        payload["void"] = voided
    return payload


def _seed_po(
    db: Database,
    accurate_id: str,
    *,
    accepted: bool = False,
    branch_id: str = "50",
    qty: float = 3000.0,
    status: str = "QUEUE",
    status_name: str = "Menunggu diproses",
    manual_closed: bool | None = False,
    cancelled: bool | None = None,
    voided: bool | None = None,
) -> dict[str, Any]:
    raw = _raw_so(
        accurate_id,
        qty=qty,
        status=status,
        status_name=status_name,
        manual_closed=manual_closed,
        cancelled=cancelled,
        voided=voided,
    )
    po = normalize_sales_order(raw)
    upsert_sales_order(db, po, branch_id_on_insert=branch_id)
    db["accurate_sales_orders"].update_one(
        {"accurate_id": str(accurate_id)},
        {"$set": {"branch_id": branch_id}},
    )
    if accepted:
        mark_po_accepted(db, accurate_id)
    doc = db["accurate_sales_orders"].find_one({"accurate_id": str(accurate_id)})
    assert doc is not None
    return doc


def _seed_owner(db: Database) -> None:
    create_admin_user(
        db,
        email="owner@eternal.local",
        display_name="Owner",
        password=PASSWORD,
        allow_if_admin_exists=True,
    )


def _prep(db: Database) -> None:
    cancel_reviews.ensure_po_cancel_review_indexes(db)
    ensure_audit_indexes(db)


def _login(client: TestClient, email: str) -> dict[str, str]:
    res = client.post("/api/auth/login", json={"email": email, "password": PASSWORD})
    assert res.status_code == 200, res.text
    return {"X-CSRF-Token": res.json()["csrf_token"]}


def _observed_from_doc(doc: dict[str, Any]) -> dict[str, Any]:
    header = doc.get("header") or {}
    meta = header.get("raw_sync_meta") or {}
    signals = meta.get("lifecycle_signals") or {}
    observed = dict(signals.get("observed") or {})
    observed.setdefault("id", doc.get("accurate_id"))
    observed.setdefault("number", doc.get("po_no"))
    return observed


# --- Source classification -------------------------------------------------


def test_active_status_classified() -> None:
    result = classify_accurate_so_cancel_signal(
        {"id": 1, "status": "PROCEED", "statusName": "Terproses", "manualClosed": False}
    )
    assert result["source_signal_type"] == SIGNAL_ACTIVE_OBSERVED
    assert result["enforcement_active"] is False


def test_cancel_bool_not_verified_while_dictionary_unlocked() -> None:
    assert SOURCE_DICTIONARY_LOCKED is False
    assert CANCEL_SOURCE_PROVEN is False
    result = classify_accurate_so_cancel_signal(
        {"id": 2, "status": "CLOSED", "cancelled": True, "manualClosed": False}
    )
    assert result["source_signal_type"] == SIGNAL_CANDIDATE_UNVERIFIED
    assert result["source_signal_type"] != SIGNAL_CANCEL_VERIFIED


def test_void_bool_not_verified_while_dictionary_unlocked() -> None:
    assert VOID_SOURCE_PROVEN is False
    result = classify_accurate_so_cancel_signal(
        {"id": 3, "status": "CLOSED", "void": True, "manualClosed": False}
    )
    assert result["source_signal_type"] == SIGNAL_CANDIDATE_UNVERIFIED
    assert result["source_signal_type"] != SIGNAL_VOID_VERIFIED


def test_manual_closed_distinct_from_cancel() -> None:
    result = classify_accurate_so_cancel_signal(
        {"id": 4, "status": "QUEUE", "manualClosed": True, "closeReason": "owner"}
    )
    assert result["source_signal_type"] == SIGNAL_MANUAL_CLOSED_OBSERVED


def test_missing_fields_unknown() -> None:
    result = classify_accurate_so_cancel_signal({})
    assert result["source_signal_type"] == SIGNAL_UNKNOWN


def test_conflicting_fields() -> None:
    result = classify_accurate_so_cancel_signal(
        {"id": 5, "status": "PROCEED", "cancelled": True, "manualClosed": False}
    )
    assert result["source_signal_type"] == SIGNAL_CONFLICTING_SOURCE


def test_list_omission_alone_not_cancel() -> None:
    result = classify_accurate_so_cancel_signal(None, list_omission=True)
    assert result["source_signal_type"] == SIGNAL_UNKNOWN
    assert "list omission" in result["classification_reason"].lower()


def test_fingerprint_stable_and_changes_on_revision() -> None:
    a = {"id": 10, "status": "QUEUE", "optLock": 1, "manualClosed": False}
    b = dict(a)
    assert compute_source_fingerprint(a) == compute_source_fingerprint(b)
    b["optLock"] = 2
    assert compute_source_fingerprint(a) != compute_source_fingerprint(b)


def test_observer_captures_manual_closed() -> None:
    signals = extract_accurate_so_lifecycle_signals(
        {
            "id": 11,
            "status": "WAITING",
            "statusName": "Sebagian diproses",
            "manualClosed": False,
            "closeReason": None,
            "autoCloseVisible": True,
        }
    )
    assert "manualClosed" in signals["observed"]
    assert signals["enforcement_active"] is False
    assert signals["source_signal_type"] == SIGNAL_ACTIVE_OBSERVED


# --- Lifecycle A–H ---------------------------------------------------------


def test_lifecycle_a_not_accepted(db: Database) -> None:
    _prep(db)
    doc = _seed_po(db, "95001", accepted=False)
    result = classify_lifecycle_stage(db, doc)
    assert result["lifecycle_risk_class"] == STAGE_A


def test_lifecycle_b_accepted_unscheduled(db: Database) -> None:
    _prep(db)
    doc = _seed_po(db, "95002", accepted=True)
    result = classify_lifecycle_stage(db, doc)
    assert result["lifecycle_risk_class"] == STAGE_B


def test_lifecycle_c_scheduled_not_started(db: Database) -> None:
    _prep(db)
    doc = _seed_po(db, "95003", accepted=True)
    db["production_allocations"].insert_one(
        {
            "allocation_id": "alloc:95003:1",
            "accurate_po_id": "95003",
            "qty": 2000,
            "status": "active",
        }
    )
    result = classify_lifecycle_stage(db, doc)
    assert result["lifecycle_risk_class"] == STAGE_C


def test_lifecycle_d_production_in_progress(db: Database) -> None:
    _prep(db)
    doc = _seed_po(db, "95004", accepted=True)
    db["production_allocations"].insert_one(
        {
            "allocation_id": "alloc:95004:1",
            "accurate_po_id": "95004",
            "qty": 2000,
            "status": "active",
        }
    )
    db["operational_tasks"].insert_one(
        {
            "task_key": "task:cetak:95004",
            "task_type": "cetak",
            "ref": {"accurate_po_id": "95004"},
            "qty_confirmed": 1000,
            "qty_target": 2000,
            "status": "belum_dikerjakan",
        }
    )
    result = classify_lifecycle_stage(db, doc)
    assert result["lifecycle_risk_class"] == STAGE_D


def test_lifecycle_e_production_completed(db: Database) -> None:
    _prep(db)
    doc = _seed_po(db, "95005", accepted=True)
    db["production_allocations"].insert_one(
        {
            "allocation_id": "alloc:95005:1",
            "accurate_po_id": "95005",
            "qty": 1000,
            "status": "active",
        }
    )
    db["operational_tasks"].insert_one(
        {
            "task_key": "task:qc:95005",
            "task_type": "qc-packing",
            "ref": {"accurate_po_id": "95005"},
            "qty_confirmed": 1000,
            "qty_target": 1000,
            "status": "selesai",
        }
    )
    result = classify_lifecycle_stage(db, doc)
    assert result["lifecycle_risk_class"] == STAGE_E


def test_lifecycle_f_sj_loading(db: Database) -> None:
    _prep(db)
    doc = _seed_po(db, "95006", accepted=True)
    db["loading_events"].insert_one(
        {
            "loading_id": "loading:95006:v1",
            "accurate_sj_id": "sj95006",
            "accurate_po_id": "95006",
            "accurate_po_ids": ["95006"],
            "status": "aktif",
            "items": [{"accurate_po_id": "95006", "qty": 500}],
        }
    )
    result = classify_lifecycle_stage(db, doc)
    assert result["lifecycle_risk_class"] == STAGE_F


def test_lifecycle_g_partial_delivery(db: Database) -> None:
    _prep(db)
    doc = _seed_po(db, "95007", accepted=True, qty=3000)
    db["loading_events"].insert_one(
        {
            "loading_id": "loading:95007:v1",
            "accurate_sj_id": "sj95007",
            "accurate_po_id": "95007",
            "accurate_po_ids": ["95007"],
            "status": "aktif",
            "items": [{"accurate_po_id": "95007", "qty": 1000}],
        }
    )
    db["delivery_events"].insert_one(
        {
            "delivery_event_id": "delivery:95007:1",
            "accurate_sj_id": "sj95007",
            "accurate_po_id": "95007",
            "accurate_po_ids": ["95007"],
            "status": "berhasil",
        }
    )
    result = classify_lifecycle_stage(db, doc)
    assert result["lifecycle_risk_class"] == STAGE_G
    assert result["lifecycle_evidence"]["remaining_obligation_qty"] == 2000


def test_lifecycle_h_fully_delivered(db: Database) -> None:
    _prep(db)
    doc = _seed_po(db, "95008", accepted=True, qty=1000)
    db["loading_events"].insert_one(
        {
            "loading_id": "loading:95008:v1",
            "accurate_sj_id": "sj95008",
            "accurate_po_id": "95008",
            "accurate_po_ids": ["95008"],
            "status": "aktif",
            "items": [{"accurate_po_id": "95008", "qty": 1000}],
        }
    )
    db["delivery_events"].insert_one(
        {
            "delivery_event_id": "delivery:95008:1",
            "accurate_sj_id": "sj95008",
            "accurate_po_id": "95008",
            "accurate_po_ids": ["95008"],
            "status": "berhasil",
        }
    )
    result = classify_lifecycle_stage(db, doc)
    assert result["lifecycle_risk_class"] == STAGE_H


def test_overlapping_stages_preserve_evidence(db: Database) -> None:
    _prep(db)
    doc = _seed_po(db, "95009", accepted=True, qty=3000)
    db["operational_tasks"].insert_one(
        {
            "task_key": "task:cetak:95009",
            "task_type": "cetak",
            "ref": {"accurate_po_id": "95009"},
            "qty_confirmed": 500,
            "qty_target": 2000,
            "status": "belum_dikerjakan",
        }
    )
    db["loading_events"].insert_one(
        {
            "loading_id": "loading:95009:v1",
            "accurate_sj_id": "sj95009",
            "accurate_po_id": "95009",
            "status": "aktif",
            "items": [{"accurate_po_id": "95009", "qty": 200}],
        }
    )
    result = classify_lifecycle_stage(db, doc)
    assert result["lifecycle_risk_class"] == STAGE_F
    assert result["lifecycle_evidence"]["produced_qty"] == 500


def test_unknown_qty_no_guessed_remainder(db: Database) -> None:
    _prep(db)
    doc = _seed_po(db, "95010", accepted=True)
    db["accurate_sales_orders"].update_one(
        {"accurate_id": "95010"},
        {"$set": {"header.items": []}, "$unset": {"lines": ""}},
    )
    doc = db["accurate_sales_orders"].find_one({"accurate_id": "95010"})
    assert doc is not None
    result = classify_lifecycle_stage(db, doc)
    assert result["lifecycle_evidence"]["obligation_qty"] is None
    assert result["lifecycle_evidence"]["remaining_obligation_qty"] is None
    assert result["lifecycle_evidence"]["quantity_unknown"] is True


# --- Review / audit / ACL / safety -----------------------------------------


def test_authorized_submit_history_idempotency(db: Database) -> None:
    _prep(db)
    _seed_owner(db)
    doc = _seed_po(db, "96001", accepted=True, cancelled=True, status="CLOSED")
    ensure_observation_case(db, doc, actor_email="owner@eternal.local")
    owner = db["users"].find_one({"email_normalized": "owner@eternal.local"})
    assert owner is not None
    signal = classify_accurate_so_cancel_signal(_observed_from_doc(doc))
    fp = signal["source_fingerprint"]
    result = submit_cancel_review(
        db,
        owner,
        accurate_po_id="96001",
        outcome=OUTCOME_ESCALATED,
        reason="Perlu konfirmasi Accurate",
        evidence_ref="ticket-1",
        expected_source_fingerprint=fp,
        expected_review_version=1,
        idempotency_key="m94b-submit-96001-v1",
    )
    assert result["idempotent_replay"] is False
    assert result["operational_enforcement_active"] is False
    assert is_po_accepted(doc) is True

    replay = submit_cancel_review(
        db,
        owner,
        accurate_po_id="96001",
        outcome=OUTCOME_ESCALATED,
        reason="Perlu konfirmasi Accurate",
        evidence_ref="ticket-1",
        expected_source_fingerprint=fp,
        expected_review_version=2,
        idempotency_key="m94b-submit-96001-v1",
    )
    assert replay["idempotent_replay"] is True
    events = cancel_reviews.list_events(db, "96001")
    assert len(events) == 1


def test_reports_view_insufficient_for_write(db: Database) -> None:
    _prep(db)
    _seed_owner(db)
    upsert_test_user(
        db,
        email="finance@eternal.local",
        password=PASSWORD,
        role="admin",
        operational_role=None,
        effective_module_permissions=[PERM_VIEW_REPORTS],
        branch_ids=["50"],
    )
    doc = _seed_po(db, "96002", accepted=False, cancelled=True, status="CLOSED")
    ensure_observation_case(db, doc)
    user = db["users"].find_one({"email_normalized": "finance@eternal.local"})
    assert user is not None
    signal = classify_accurate_so_cancel_signal(_observed_from_doc(doc))
    try:
        submit_cancel_review(
            db,
            user,
            accurate_po_id="96002",
            outcome=OUTCOME_REJECTED_SIGNAL,
            reason="Bukan cancel",
            evidence_ref=None,
            expected_source_fingerprint=signal["source_fingerprint"],
            expected_review_version=1,
            idempotency_key="m94b-finance-denied-1",
        )
        raise AssertionError("expected permission error")
    except CancelReviewPermissionError:
        pass


def test_wrong_branch_rejected(db: Database) -> None:
    _prep(db)
    upsert_test_user(
        db,
        email="branchuser@eternal.local",
        password=PASSWORD,
        role="admin",
        operational_role=None,
        effective_module_permissions=[PERM_PO_CANCEL_REVIEW, PERM_VIEW_REPORTS],
        branch_ids=["99"],
    )
    doc = _seed_po(
        db, "96003", accepted=False, branch_id="50", cancelled=True, status="CLOSED"
    )
    ensure_observation_case(db, doc)
    user = db["users"].find_one({"email_normalized": "branchuser@eternal.local"})
    signal = classify_accurate_so_cancel_signal(_observed_from_doc(doc))
    try:
        submit_cancel_review(
            db,
            user,
            accurate_po_id="96003",
            outcome=OUTCOME_CLOSED_NO_ACTION,
            reason="Salah cabang test",
            evidence_ref=None,
            expected_source_fingerprint=signal["source_fingerprint"],
            expected_review_version=1,
            idempotency_key="m94b-branch-denied-1",
        )
        raise AssertionError("expected branch denial")
    except CancelReviewPermissionError:
        pass


def test_missing_branch_fails_closed(db: Database) -> None:
    _prep(db)
    upsert_test_user(
        db,
        email="nobranch@eternal.local",
        password=PASSWORD,
        role="admin",
        operational_role=None,
        effective_module_permissions=[PERM_PO_CANCEL_REVIEW],
        branch_ids=["50"],
    )
    doc = _seed_po(db, "96004", accepted=False, cancelled=True, status="CLOSED")
    db["accurate_sales_orders"].update_one(
        {"accurate_id": "96004"}, {"$unset": {"branch_id": ""}}
    )
    doc = db["accurate_sales_orders"].find_one({"accurate_id": "96004"})
    assert doc is not None
    ensure_observation_case(db, doc)
    user = db["users"].find_one({"email_normalized": "nobranch@eternal.local"})
    signal = classify_accurate_so_cancel_signal(_observed_from_doc(doc))
    try:
        submit_cancel_review(
            db,
            user,
            accurate_po_id="96004",
            outcome=OUTCOME_CLOSED_NO_ACTION,
            reason="Tanpa cabang",
            evidence_ref=None,
            expected_source_fingerprint=signal["source_fingerprint"],
            expected_review_version=1,
            idempotency_key="m94b-nobranch-1",
        )
        raise AssertionError("expected fail-closed")
    except CancelReviewPermissionError:
        pass


def test_stale_fingerprint_conflict(db: Database) -> None:
    _prep(db)
    _seed_owner(db)
    doc = _seed_po(db, "96005", accepted=True, cancelled=True, status="CLOSED")
    ensure_observation_case(db, doc)
    owner = db["users"].find_one({"email_normalized": "owner@eternal.local"})
    try:
        submit_cancel_review(
            db,
            owner,
            accurate_po_id="96005",
            outcome=OUTCOME_REJECTED_SIGNAL,
            reason="Stale fp",
            evidence_ref=None,
            expected_source_fingerprint="0" * 64,
            expected_review_version=1,
            idempotency_key="m94b-stale-fp-1",
        )
        raise AssertionError("expected stale fingerprint conflict")
    except CancelReviewConflictError:
        pass


def test_version_conflict_409(db: Database) -> None:
    _prep(db)
    _seed_owner(db)
    doc = _seed_po(db, "96006", accepted=True, cancelled=True, status="CLOSED")
    ensure_observation_case(db, doc)
    owner = db["users"].find_one({"email_normalized": "owner@eternal.local"})
    signal = classify_accurate_so_cancel_signal(_observed_from_doc(doc))
    try:
        submit_cancel_review(
            db,
            owner,
            accurate_po_id="96006",
            outcome=OUTCOME_REJECTED_SIGNAL,
            reason="Wrong version",
            evidence_ref=None,
            expected_source_fingerprint=signal["source_fingerprint"],
            expected_review_version=0,
            idempotency_key="m94b-ver-conflict-1",
        )
        raise AssertionError("expected version conflict")
    except CancelReviewConflictError:
        pass


def test_h_rejects_confirmed_for_future_action(db: Database) -> None:
    _prep(db)
    _seed_owner(db)
    doc = _seed_po(
        db, "96007", accepted=True, qty=100, cancelled=True, status="CLOSED"
    )
    db["loading_events"].insert_one(
        {
            "loading_id": "loading:96007:v1",
            "accurate_sj_id": "sj96007",
            "accurate_po_id": "96007",
            "status": "aktif",
            "items": [{"accurate_po_id": "96007", "qty": 100}],
        }
    )
    db["delivery_events"].insert_one(
        {
            "delivery_event_id": "delivery:96007:1",
            "accurate_sj_id": "sj96007",
            "accurate_po_id": "96007",
            "status": "berhasil",
        }
    )
    ensure_observation_case(db, doc)
    owner = db["users"].find_one({"email_normalized": "owner@eternal.local"})
    signal = classify_accurate_so_cancel_signal(_observed_from_doc(doc))
    try:
        submit_cancel_review(
            db,
            owner,
            accurate_po_id="96007",
            outcome=OUTCOME_CONFIRMED_FOR_FUTURE_ACTION,
            reason="Should reject on H",
            evidence_ref=None,
            expected_source_fingerprint=signal["source_fingerprint"],
            expected_review_version=1,
            idempotency_key="m94b-h-reject-1",
        )
        raise AssertionError("expected H validation error")
    except CancelReviewValidationError:
        pass


def test_review_does_not_mutate_ops(db: Database) -> None:
    _prep(db)
    _seed_owner(db)
    doc = _seed_po(db, "96008", accepted=True, cancelled=True, status="CLOSED")
    db["production_allocations"].insert_one(
        {
            "allocation_id": "alloc:96008:1",
            "accurate_po_id": "96008",
            "qty": 500,
            "status": "active",
        }
    )
    db["operational_tasks"].insert_one(
        {
            "task_key": "task:cetak:96008",
            "task_type": "cetak",
            "ref": {"accurate_po_id": "96008"},
            "qty_confirmed": 100,
            "qty_target": 500,
            "status": "belum_dikerjakan",
        }
    )
    ensure_observation_case(db, doc)
    owner = db["users"].find_one({"email_normalized": "owner@eternal.local"})
    signal = classify_accurate_so_cancel_signal(_observed_from_doc(doc))
    submit_cancel_review(
        db,
        owner,
        accurate_po_id="96008",
        outcome=OUTCOME_CONFIRMED_FOR_FUTURE_ACTION,
        reason="Catat untuk aksi nanti",
        evidence_ref="note-1",
        expected_source_fingerprint=signal["source_fingerprint"],
        expected_review_version=1,
        idempotency_key="m94b-no-mutate-1",
        kp_approval_note="KP advisory",
    )
    after = db["accurate_sales_orders"].find_one({"accurate_id": "96008"})
    assert is_po_accepted(after) is True
    alloc = db["production_allocations"].find_one({"allocation_id": "alloc:96008:1"})
    assert alloc["status"] == "active"
    task = db["operational_tasks"].find_one({"task_key": "task:cetak:96008"})
    assert task["qty_confirmed"] == 100
    assert task["status"] == "belum_dikerjakan"


def test_api_list_and_detail(db: Database, app_client: TestClient) -> None:
    _prep(db)
    _seed_owner(db)
    doc = _seed_po(db, "96009", accepted=False, cancelled=True, status="CLOSED")
    ensure_observation_case(db, doc)
    headers = _login(app_client, "owner@eternal.local")
    res = app_client.get("/api/po-cancellation-reviews", headers=headers)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["advisory_only"] is True
    assert body["operational_enforcement_active"] is False
    detail = app_client.get("/api/po-cancellation-reviews/96009", headers=headers)
    assert detail.status_code == 200, detail.text
    assert detail.json()["operational_enforcement_active"] is False
    hist = app_client.get(
        "/api/po-cancellation-reviews/96009/history", headers=headers
    )
    assert hist.status_code == 200
    src = app_client.get(
        "/api/po-cancellation-reviews/96009/source-evidence", headers=headers
    )
    assert src.status_code == 200


def test_invalid_outcome_rejected(db: Database) -> None:
    _prep(db)
    _seed_owner(db)
    doc = _seed_po(db, "96010", accepted=False, cancelled=True, status="CLOSED")
    ensure_observation_case(db, doc)
    owner = db["users"].find_one({"email_normalized": "owner@eternal.local"})
    signal = classify_accurate_so_cancel_signal(_observed_from_doc(doc))
    try:
        submit_cancel_review(
            db,
            owner,
            accurate_po_id="96010",
            outcome="OPERATIONAL_CANCEL",
            reason="Illegal",
            evidence_ref=None,
            expected_source_fingerprint=signal["source_fingerprint"],
            expected_review_version=1,
            idempotency_key="m94b-bad-outcome-1",
        )
        raise AssertionError("expected validation error")
    except CancelReviewValidationError:
        pass

"""M9.4C1 — SO missing reconciliation + in-app notice (review-only)."""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient
from pymongo.database import Database

from app.auth.permissions import PERM_PO_CANCEL_REVIEW, PERM_VIEW_REPORTS
from app.bootstrap import create_admin_user
from app.integrations.accurate.auth import AccurateAuthError
from app.integrations.accurate.normalize import normalize_sales_order
from app.repositories import po_cancel_review_repository as cancel_reviews
from app.repositories import po_missing_recon_repository as missing_recon
from app.repositories.po_repository import upsert_sales_order
from app.services.accurate_so_detail_lookup import (
    OUTCOME_AUTH_FAILURE,
    OUTCOME_DETAIL_UNAVAILABLE,
    OUTCOME_PRESENT,
    OUTCOME_RATE_LIMITED,
    OUTCOME_SOURCE_DELETED_VERIFIED,
    OUTCOME_TIMEOUT,
    SOURCE_NOT_FOUND_DICTIONARY_LOCKED,
    classify_sales_order_detail_response,
)
from app.services.audit_log import ensure_audit_indexes
from app.services.po_acceptance import is_po_accepted
from app.services.po_missing_recon_service import (
    OBSERVATION_KIND,
    PoMissingReconDisabledError,
    open_or_refresh_missing_candidate,
    require_po_missing_recon_enabled,
    run_po_missing_recon_cycle,
)
from tests.po_accept_helpers import mark_po_accepted
from tests.scheduling_operator_fixtures import upsert_test_user

PASSWORD = "password-kuat-123"


class _FakeAccurateClient:
    def __init__(self, outcomes: dict[str, dict[str, Any]]) -> None:
        self.outcomes = outcomes
        self.calls: list[str] = []

    def probe_sales_order_detail(self, accurate_id: str | int) -> dict[str, Any]:
        key = str(accurate_id)
        self.calls.append(key)
        if key not in self.outcomes:
            raise AssertionError(f"unexpected probe id {key}")
        return dict(self.outcomes[key])


def _seed_po(db: Database, accurate_id: str, *, accepted: bool = False) -> dict[str, Any]:
    raw = {
        "id": int(accurate_id),
        "number": f"PO/TEST/{accurate_id}",
        "transDate": "01/12/2026",
        "status": "QUEUE",
        "statusName": "Menunggu diproses",
        "approvalStatus": "APPROVED",
        "manualClosed": False,
        "branchId": 50,
        "customer": {"id": 1, "name": "Cust"},
        "detailItem": [
            {
                "id": int(accurate_id) + 10,
                "quantity": 100,
                "item": {"no": "X", "name": "Item"},
                "charField1": "Cetak",
                "charField2": "Merah",
            }
        ],
    }
    po = normalize_sales_order(raw)
    upsert_sales_order(db, po, branch_id_on_insert="50")
    db["accurate_sales_orders"].update_one(
        {"accurate_id": str(accurate_id)}, {"$set": {"branch_id": "50"}}
    )
    if accepted:
        mark_po_accepted(db, accurate_id)
    doc = db["accurate_sales_orders"].find_one({"accurate_id": str(accurate_id)})
    assert doc is not None
    return doc


def _prep(db: Database, monkeypatch) -> None:
    cancel_reviews.ensure_po_cancel_review_indexes(db)
    missing_recon.ensure_po_missing_recon_indexes(db)
    ensure_audit_indexes(db)
    monkeypatch.setenv("V4_PO_MISSING_RECON_ENABLED", "true")
    from app.config import clear_settings_cache

    clear_settings_cache()


def _unavailable(notices: list[str] | None = None) -> dict[str, Any]:
    return classify_sales_order_detail_response(
        http_status=200,
        payload={
            "s": False,
            "d": notices or ["Pesanan Penjualan tidak tepat"],
            "notice": "/accurate/ai-notice.txt",
        },
    )


def _present() -> dict[str, Any]:
    return classify_sales_order_detail_response(
        http_status=200,
        payload={"s": True, "d": {"id": 1, "number": "PO/OK", "status": "QUEUE"}},
    )


# --- Phase 1 classifier ----------------------------------------------------


def test_present_detail_classified() -> None:
    result = _present()
    assert result["lookup_outcome"] == OUTCOME_PRESENT
    assert result["source_deleted_verified"] is False


def test_generic_s_false_is_unavailable_not_deleted() -> None:
    assert SOURCE_NOT_FOUND_DICTIONARY_LOCKED is False
    result = _unavailable()
    assert result["lookup_outcome"] == OUTCOME_DETAIL_UNAVAILABLE
    assert result["lookup_outcome"] != OUTCOME_SOURCE_DELETED_VERIFIED
    assert result["source_deleted_verified"] is False


def test_timeout_and_429_and_auth_not_deletion() -> None:
    t = classify_sales_order_detail_response(
        http_status=None, payload=None, error=TimeoutError("Timeout Accurate")
    )
    assert t["lookup_outcome"] == OUTCOME_TIMEOUT
    r = classify_sales_order_detail_response(http_status=429, payload=None)
    assert r["lookup_outcome"] == OUTCOME_RATE_LIMITED
    a = classify_sales_order_detail_response(
        http_status=None,
        payload=None,
        error=AccurateAuthError("denied", code="accurate_http_error"),
    )
    assert a["lookup_outcome"] == OUTCOME_AUTH_FAILURE


# --- Reconciliation --------------------------------------------------------


def test_disabled_by_default(monkeypatch) -> None:
    monkeypatch.delenv("V4_PO_MISSING_RECON_ENABLED", raising=False)
    monkeypatch.setenv("V4_PO_MISSING_RECON_ENABLED", "false")
    from app.config import clear_settings_cache

    clear_settings_cache()
    try:
        require_po_missing_recon_enabled()
        raise AssertionError("expected disabled")
    except PoMissingReconDisabledError:
        pass


def test_present_so_no_candidate(db: Database, monkeypatch) -> None:
    _prep(db, monkeypatch)
    _seed_po(db, "97001")
    client = _FakeAccurateClient({"97001": _present()})
    out = run_po_missing_recon_cycle(
        db, client=client, batch_size=10, min_unavailable=2, sleep_seconds=0
    )
    assert out["processed"] == 1
    assert out["results"][0]["candidate_opened_or_refreshed"] is False
    assert cancel_reviews.get_state(db, "97001") is None


def test_unavailable_opens_candidate_after_threshold(db: Database, monkeypatch) -> None:
    _prep(db, monkeypatch)
    doc = _seed_po(db, "97002", accepted=True)
    client = _FakeAccurateClient({"97002": _unavailable()})
    run_po_missing_recon_cycle(
        db, client=client, batch_size=10, min_unavailable=2, sleep_seconds=0
    )
    # First pass consecutive=1 — no open yet
    assert cancel_reviews.get_state(db, "97002") is None
    run_po_missing_recon_cycle(
        db, client=client, batch_size=10, min_unavailable=2, sleep_seconds=0
    )
    state = cancel_reviews.get_state(db, "97002")
    assert state is not None
    assert state["observation_kind"] == OBSERVATION_KIND
    assert state["source_signal_type"] == "SOURCE_MISSING_CANDIDATE"
    assert state["source_deleted_verified"] is False
    assert state["operational_enforcement_active"] is False
    assert is_po_accepted(doc) is True
    # Notice deduped
    n1 = missing_recon.find_notice(db, "missing-candidate:97002")
    assert n1 is not None
    assert n1["customer_visible"] is False
    run_po_missing_recon_cycle(
        db, client=client, batch_size=10, min_unavailable=2, sleep_seconds=0
    )
    assert (
        missing_recon.notices_collection(db).count_documents(
            {"dedupe_key": "missing-candidate:97002"}
        )
        == 1
    )
    events = cancel_reviews.list_events(db, "97002")
    assert len(events) == 1


def test_auth_failure_does_not_open_candidate(db: Database, monkeypatch) -> None:
    _prep(db, monkeypatch)
    _seed_po(db, "97003")
    auth = classify_sales_order_detail_response(
        http_status=None,
        payload=None,
        error=AccurateAuthError("nope", code="accurate_http_error"),
    )
    client = _FakeAccurateClient({"97003": auth})
    for _ in range(3):
        run_po_missing_recon_cycle(
            db, client=client, batch_size=10, min_unavailable=1, sleep_seconds=0
        )
    assert cancel_reviews.get_state(db, "97003") is None


def test_idempotent_candidate_open(db: Database, monkeypatch) -> None:
    _prep(db, monkeypatch)
    doc = _seed_po(db, "97004")
    lookup = _unavailable()
    open_or_refresh_missing_candidate(
        db, doc, lookup=lookup, consecutive_unavailable=2
    )
    open_or_refresh_missing_candidate(
        db, doc, lookup=lookup, consecutive_unavailable=3
    )
    assert len(cancel_reviews.list_events(db, "97004")) == 1


def test_review_does_not_mutate_ops(db: Database, monkeypatch) -> None:
    _prep(db, monkeypatch)
    doc = _seed_po(db, "97005", accepted=True)
    db["production_allocations"].insert_one(
        {
            "allocation_id": "alloc:97005:1",
            "accurate_po_id": "97005",
            "qty": 10,
            "status": "active",
        }
    )
    client = _FakeAccurateClient({"97005": _unavailable()})
    run_po_missing_recon_cycle(
        db, client=client, batch_size=5, min_unavailable=1, sleep_seconds=0
    )
    after = db["accurate_sales_orders"].find_one({"accurate_id": "97005"})
    assert is_po_accepted(after) is True
    alloc = db["production_allocations"].find_one({"allocation_id": "alloc:97005:1"})
    assert alloc["status"] == "active"
    assert after.get("operational", {}).get("cancel_control") is None


def test_api_notices_branch_acl(db: Database, app_client: TestClient, monkeypatch) -> None:
    _prep(db, monkeypatch)
    create_admin_user(
        db,
        email="owner@eternal.local",
        display_name="Owner",
        password=PASSWORD,
        allow_if_admin_exists=True,
    )
    upsert_test_user(
        db,
        email="otherbranch@eternal.local",
        password=PASSWORD,
        role="admin",
        operational_role=None,
        effective_module_permissions=[PERM_PO_CANCEL_REVIEW, PERM_VIEW_REPORTS],
        branch_ids=["99"],
    )
    doc = _seed_po(db, "97006")
    open_or_refresh_missing_candidate(
        db, doc, lookup=_unavailable(), consecutive_unavailable=2
    )
    from app.services.po_missing_recon_service import _emit_in_app_notice

    _emit_in_app_notice(db, doc, lifecycle_risk_class="A_NOT_ACCEPTED")

    login = app_client.post(
        "/api/auth/login",
        json={"email": "otherbranch@eternal.local", "password": PASSWORD},
    )
    assert login.status_code == 200
    headers = {"X-CSRF-Token": login.json()["csrf_token"]}
    res = app_client.get(
        "/api/po-cancellation-reviews/notices/missing-source", headers=headers
    )
    assert res.status_code == 200
    assert res.json()["count"] == 0

    owner_login = app_client.post(
        "/api/auth/login",
        json={"email": "owner@eternal.local", "password": PASSWORD},
    )
    oh = {"X-CSRF-Token": owner_login.json()["csrf_token"]}
    res2 = app_client.get(
        "/api/po-cancellation-reviews/notices/missing-source", headers=oh
    )
    assert res2.status_code == 200
    assert res2.json()["count"] >= 1
    assert res2.json()["customer_visible"] is False

"""API Penjadwalan (Checkpoint C) — alokasi operator per item line Cetak."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from app.auth.deps import AuthContext, require_csrf, require_session
from app.db import get_db
from app.repositories import schedule_repository as schedules
from app.repositories import master_repository as master
from app.services import scheduling_service
from app.services.index_preflight import MissingRequiredIndexError
from app.services.object_auth import (
    ObjectAuthError,
    require_allocation_branch_access,
    require_po_branch_access,
)
from app.services.task_engine import TaskPermissionError

router = APIRouter(prefix="/api/scheduling", tags=["scheduling"])


class AllocationIn(BaseModel):
    operator_email: str = Field(min_length=3, max_length=200)
    qty: float = Field(gt=0)
    # Opsional agar Jadwal Produksi lama tidak regres; form Tugas Tim mengirim keduanya.
    print_color: str | None = Field(default=None, max_length=100)
    screen_kind: str | None = Field(default=None, max_length=20)


class CreateAllocationsRequest(BaseModel):
    allocations: list[AllocationIn] = Field(min_length=1)
    idempotency_key: str = Field(min_length=8, max_length=200)
    schedule_date: str | None = None


class ReviseAllocationRequest(BaseModel):
    qty: float = Field(ge=0)
    reason: str = Field(min_length=3, max_length=500)


class RescheduleScanRequest(BaseModel):
    as_of: str | None = None


@router.get("/operators")
def get_scheduling_operators(
    auth: AuthContext = Depends(require_session),
) -> dict[str, Any]:
    """Operator aktif Master Pengguna untuk dropdown penjadwalan.

    Identifier tetap email (kontrak alokasi); label UI memakai display_name.
    """
    from app.repositories import settings_user_repository as users
    from app.services.task_engine import can_act

    db = get_db()
    allowed = (
        can_act(db, auth.user, task_type="penjadwalan", action="confirm")
        or can_act(db, auth.user, task_type="penjadwalan", action="input")
        or can_act(db, auth.user, task_type="penjadwalan", action="edit")
        or can_act(db, auth.user, task_type="penjadwalan-ulang", action="edit")
        or can_act(db, auth.user, task_type="penjadwalan-ulang", action="input")
    )
    if not allowed:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Daftar operator hanya untuk peran penjadwalan.",
        )
    return {"items": users.list_active_operators(db)}


def _parse_board_column_filters(
    raw: str | None,
) -> dict[str, list[str] | None] | None:
    """Parse JSON columnFilters: { colId: string[] | null }."""
    import json

    if raw is None or not str(raw).strip():
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "columnFilters harus JSON objek.",
        ) from exc
    if not isinstance(data, dict):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "columnFilters harus objek.",
        )
    allowed = {
        "outletName",
        "paintColor",
        "poNo",
        "itemName",
        "lineId",
        "shipDates",
        "operators",
        "scheduleDates",
    }
    out: dict[str, list[str] | None] = {}
    for key, value in data.items():
        col = str(key)
        if col not in allowed:
            continue
        if value is None:
            out[col] = None
            continue
        if not isinstance(value, list):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                f"columnFilters.{col} harus array string atau null.",
            )
        out[col] = [str(v) for v in value]
    return out or None


@router.get("/capacity-advisory")
def get_capacity_advisory(
    accurate_po_id: str | None = Query(None, alias="accuratePoId"),
    accurate_line_id: str | None = Query(None, alias="accurateLineId"),
    branch_code: str | None = Query(None, alias="branchCode"),
    schedule_date: str | None = Query(None, alias="scheduleDate"),
    shift_code: str | None = Query(None, alias="shiftCode"),
    requested_qty: float | None = Query(None, alias="requestedQty", ge=0),
    auth: AuthContext = Depends(require_session),
) -> dict[str, Any]:
    """M8.3 read-only machine capacity + urgent quota advisory.

    Informational only — never mutates schedules; never enables machine/urgent
    enforcement. Fail-closed: INSUFFICIENT_DATA / POLICY_NOT_CONFIGURED when
    inputs incomplete. Branch-scoped even when accuratePoId is omitted.
    """
    from app.services import scheduling_capacity_advisory as advisory
    from app.services.object_auth import bypasses_branch, user_branch_ids
    from app.services.task_engine import can_act

    db = get_db()
    allowed = (
        can_act(db, auth.user, task_type="penjadwalan", action="confirm")
        or can_act(db, auth.user, task_type="penjadwalan", action="input")
        or can_act(db, auth.user, task_type="penjadwalan", action="edit")
        or can_act(db, auth.user, task_type="penjadwalan-ulang", action="edit")
        or can_act(db, auth.user, task_type="penjadwalan-ulang", action="input")
    )
    if not allowed:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Capacity advisory hanya untuk peran penjadwalan.",
        )

    elevated = bypasses_branch(auth.user)
    branch_scope: set[str] | None = None if elevated else user_branch_ids(auth.user)
    if not elevated:
        if not branch_scope:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "Akun tanpa scope cabang yang valid — akses ditolak.",
            )
        requested_branch = (branch_code or "").strip().upper() or None
        if requested_branch and requested_branch not in branch_scope:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "Cabang di luar scope akun — capacity advisory ditolak.",
            )

    po_doc: dict[str, Any] | None = None
    qty_target: float | None = None
    if accurate_po_id:
        try:
            po_doc = require_po_branch_access(db, auth.user, accurate_po_id)
        except LookupError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
        except ObjectAuthError as exc:
            raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
        if accurate_line_id:
            from app.services.scheduling_service import _line_from_po

            try:
                line = _line_from_po(po_doc, accurate_line_id)
            except LookupError as exc:
                raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
            qty_target = float(line.get("qty") or 0)

    return advisory.build_capacity_advisory(
        db,
        po_doc=po_doc,
        accurate_line_id=accurate_line_id,
        qty_target=qty_target,
        branch_code=branch_code,
        schedule_date=schedule_date,
        shift_code=shift_code,
        requested_qty=requested_qty,
        allowed_branch_codes=branch_scope,
    )


@router.get("/board")
def get_schedule_board(
    q: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=500, alias="pageSize"),
    column_filters: str | None = Query(None, alias="columnFilters"),
    sort_by: str | None = Query(None, alias="sortBy"),
    sort_dir: str | None = Query(None, alias="sortDir"),
    auth: AuthContext = Depends(require_session),
) -> dict[str, Any]:
    """Jadwal Produksi — accepted + Cetak, filter/sort server, KPI global."""
    from app.services.object_auth import bypasses_branch, user_branch_ids

    db = get_db()
    elevated = bypasses_branch(auth.user)
    scope_ids = None if elevated else user_branch_ids(auth.user)
    direction = (sort_dir or "desc").lower()
    if direction not in {"asc", "desc"}:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "sortDir harus asc atau desc.",
        )
    return scheduling_service.build_accepted_schedule_board(
        db,
        branch_ids=scope_ids,
        branch_scope=not elevated,
        q=q,
        page=page,
        page_size=page_size,
        column_filters=_parse_board_column_filters(column_filters),
        sort_by=sort_by,
        sort_dir=direction,
    )


def _require_accepted_po(po_doc: dict[str, Any]) -> None:
    from app.services.po_acceptance import PoAcceptanceError, require_po_accepted

    try:
        require_po_accepted(po_doc)
    except PoAcceptanceError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc


@router.get("/{accurate_po_id}/lines/{accurate_line_id}")
def get_line_schedule(
    accurate_po_id: str,
    accurate_line_id: str,
    auth: AuthContext = Depends(require_session),
) -> dict[str, Any]:
    db = get_db()
    try:
        po_doc = require_po_branch_access(db, auth.user, accurate_po_id)
        _require_accepted_po(po_doc)
        from app.services.display_enrichment import (
            list_active_delivery_notes_for_po,
            outlet_name_from_po,
            ship_dates_by_line_id,
        )

        notes = list_active_delivery_notes_for_po(db, accurate_po_id)
        by_line = ship_dates_by_line_id(notes)
        return scheduling_service.line_schedule_state(
            db,
            po_doc,
            accurate_line_id,
            outlet_name=outlet_name_from_po(po_doc),
            ship_dates=by_line.get(str(accurate_line_id), []),
        )
    except ObjectAuthError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc


@router.get("/{accurate_po_id}")
def get_po_schedule(
    accurate_po_id: str,
    auth: AuthContext = Depends(require_session),
) -> dict[str, Any]:
    db = get_db()
    try:
        po_doc = require_po_branch_access(db, auth.user, accurate_po_id)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except ObjectAuthError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    _require_accepted_po(po_doc)
    from app.services.display_enrichment import (
        list_active_delivery_notes_for_po,
        outlet_name_from_po,
        ship_dates_by_line_id,
    )

    header = po_doc.get("header") if isinstance(po_doc.get("header"), dict) else {}
    # Satu lookup SJ per PO — bukan per line.
    notes = list_active_delivery_notes_for_po(db, accurate_po_id)
    by_line = ship_dates_by_line_id(notes)
    outlet = outlet_name_from_po(po_doc)
    lines = [
        scheduling_service.line_schedule_state(
            db,
            po_doc,
            str(item.get("accurate_line_id")),
            outlet_name=outlet,
            ship_dates=by_line.get(str(item.get("accurate_line_id") or ""), []),
        )
        for item in (header.get("items") or [])
        if isinstance(item, dict) and item.get("process_kind") == "Cetak"
    ]
    return {
        "accurate_po_id": accurate_po_id,
        "lines": lines,
        "source": "mongodb",
        "accepted_only": True,
    }


@router.post("/{accurate_po_id}/lines/{accurate_line_id}/allocations")
def post_allocations(
    accurate_po_id: str,
    accurate_line_id: str,
    body: CreateAllocationsRequest,
    auth: AuthContext = Depends(require_csrf),
) -> dict[str, Any]:
    db = get_db()
    try:
        # Branch ACL before write — same fail-closed gate as GET schedule views.
        po_doc = require_po_branch_access(db, auth.user, accurate_po_id)
        return scheduling_service.create_allocations(
            db,
            auth.user,
            po_doc=po_doc,
            accurate_line_id=accurate_line_id,
            allocations=[a.model_dump() for a in body.allocations],
            idempotency_key=body.idempotency_key,
            schedule_date=body.schedule_date,
        )
    except ObjectAuthError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    except TaskPermissionError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    except master.MissingMasterConfigError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            {"code": exc.code, "detail": str(exc)},
        ) from exc
    except MissingRequiredIndexError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            {
                "code": exc.code,
                "detail": str(exc),
                "missing": exc.missing,
                "conflict": exc.conflict,
            },
        ) from exc
    except scheduling_service.ScheduleGateError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except scheduling_service.ScheduleQuantityError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc


@router.put("/allocations/{allocation_id}/qty")
def put_allocation_qty(
    allocation_id: str,
    body: ReviseAllocationRequest,
    auth: AuthContext = Depends(require_csrf),
) -> dict[str, Any]:
    db = get_db()
    try:
        # Branch ACL before revise — mirrors GET allocation history gate.
        _alloc, po_doc = require_allocation_branch_access(db, auth.user, allocation_id)
        if po_doc is None:
            raise LookupError(f"PO alokasi tidak ditemukan: {allocation_id}")
        return scheduling_service.revise_allocation_qty(
            db,
            auth.user,
            po_doc=po_doc,
            allocation_id=allocation_id,
            qty=body.qty,
            reason=body.reason,
        )
    except ObjectAuthError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except TaskPermissionError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    except scheduling_service.AllocationBelowConfirmedPrintError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {
                "code": scheduling_service.AllocationBelowConfirmedPrintError.code,
                "detail": str(exc),
            },
        ) from exc
    except scheduling_service.AllocationDownstreamConflictError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except scheduling_service.AllocationConcurrencyError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except scheduling_service.AllocationLockedError as exc:
        # Legacy path — tetap 409 bila masih terpanggil.
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except scheduling_service.ScheduleQuantityError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc


@router.get("/allocations/{allocation_id}/history")
def get_allocation_history(
    allocation_id: str,
    auth: AuthContext = Depends(require_session),
) -> dict[str, Any]:
    db = get_db()
    try:
        require_allocation_branch_access(db, auth.user, allocation_id)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except ObjectAuthError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    return {
        "allocation_id": allocation_id,
        "items": schedules.allocation_history(db, allocation_id),
    }


@router.post("/{accurate_po_id}/reschedule-scan")
def post_reschedule_scan(
    accurate_po_id: str,
    body: RescheduleScanRequest,
    auth: AuthContext = Depends(require_csrf),
) -> dict[str, Any]:
    db = get_db()
    try:
        po_doc = require_po_branch_access(db, auth.user, accurate_po_id)
        return scheduling_service.scan_reschedule(
            db, auth.user, po_doc=po_doc, as_of=body.as_of
        )
    except ObjectAuthError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except TaskPermissionError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    except master.MissingMasterConfigError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            {"code": exc.code, "detail": str(exc)},
        ) from exc
    except MissingRequiredIndexError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            {
                "code": exc.code,
                "detail": str(exc),
                "missing": exc.missing,
                "conflict": exc.conflict,
            },
        ) from exc

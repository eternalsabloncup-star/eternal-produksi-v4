"""Write-path isolasi PO+line — line_id sama lintas PO tidak mencampur kapasitas."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed

import pytest
from pymongo.database import Database

from app.domain.operational import TaskRef, build_task_key
from app.repositories import gate_repository as gates
from app.repositories import master_repository as master
from app.repositories import schedule_repository as schedules
from app.repositories import task_repository as tasks
from app.repositories.po_repository import get_by_accurate_id
from app.services import po_tasks, scheduling_capacity_advisory as advisory
from app.services import scheduling_service
from app.services.po_acceptance import ACCEPTANCE_ACCEPTED
from tests.scheduling_operator_fixtures import ensure_default_scheduling_operators

SHARED_LINE = "106318"
HEAD = {
    "email_normalized": "kp@eternal.local",
    "role": "user",
    "operational_role": "production-head",
    "effective_module_permissions": ["access.all_branches"],
}


def _seed_shared_line_pos(
    db: Database,
    *,
    po_a: str = "POA-SHARED",
    po_b: str = "POB-SHARED",
    qty_a: float = 1000.0,
    qty_b: float = 2000.0,
    branch_a: str = "BR-A",
    branch_b: str = "BR-B",
) -> tuple[dict, dict]:
    ensure_default_scheduling_operators(db)
    master.seed_master_defaults(db)
    for aid, qty, branch in ((po_a, qty_a, branch_a), (po_b, qty_b, branch_b)):
        db["accurate_sales_orders"].insert_one(
            {
                "accurate_id": aid,
                "po_no": f"PO/{aid}",
                "origin": "accurate",
                "updated_at": "2026-12-01T00:00:00Z",
                "branch_id": branch,
                "header": {
                    "customer": f"Outlet {aid}",
                    "items": [
                        {
                            "accurate_line_id": SHARED_LINE,
                            "item_code": "CUP-0",
                            "item_name": "Cup shared line",
                            "qty": qty,
                            "unit": "PCS",
                            "process_kind": "Cetak",
                            "color": "PUTIH",
                        }
                    ],
                },
                "operational": {
                    "acceptance": {
                        "status": ACCEPTANCE_ACCEPTED,
                        "accepted_by": "kp@eternal.local",
                    },
                    "inbox_status": "PO Diterima",
                },
            }
        )
        gates.set_gate(
            db, accurate_po_id=aid, gate="design", state=gates.GATE_OPEN, reason="uji"
        )
        gates.set_gate(
            db, accurate_po_id=aid, gate="payment", state=gates.GATE_OPEN, reason="uji"
        )
        po = get_by_accurate_id(db, aid)
        assert po is not None
        po_tasks.derive_tasks_for_po(db, po)
    return get_by_accurate_id(db, po_a), get_by_accurate_id(db, po_b)


def _confirm_print(
    db: Database,
    *,
    accurate_po_id: str,
    allocation_id: str,
    qty: float,
) -> None:
    ref = TaskRef(
        accurate_po_id=accurate_po_id,
        accurate_line_id=SHARED_LINE,
        allocation_id=allocation_id,
    )
    tasks.upsert_task(
        db,
        task_type="cetak",
        scope="po_line_allocation",
        assigned_role="operator",
        ref=ref,
        qty_target=qty + 10_000,
        label="Cetak",
    )
    tasks.confirm_task_qty(
        db,
        task_key=build_task_key("cetak", "po_line_allocation", ref),
        qty=qty,
        actor_email="operator@eternal.local",
        actor_role="operator",
        idempotency_key=f"print-{allocation_id}-{qty}",
    )


def test_write_path_shared_line_create_revise_release_parity(db: Database) -> None:
    po_a, po_b = _seed_shared_line_pos(db)

    # Board/modal/write sisa awal: 1000 dan 2000.
    for po, expect in ((po_a, 1000.0), (po_b, 2000.0)):
        state = scheduling_service.line_schedule_state(db, po, SHARED_LINE)
        assert state["qty_unallocated"] == expect
        snap = advisory.line_reservation_snapshot(
            db,
            accurate_line_id=SHARED_LINE,
            qty_target=float(state["qty_target"]),
            accurate_po_id=str(po["accurate_id"]),
        )
        assert snap["remaining_capacity"] == expect

    created_a = scheduling_service.create_allocations(
        db,
        HEAD,
        po_doc=po_a,
        accurate_line_id=SHARED_LINE,
        allocations=[{"operator_email": "op1@eternal.local", "qty": 500}],
        idempotency_key="wp-poa-500",
        schedule_date="2026-11-21",
    )
    alloc_a = created_a["allocations"][0]["allocation_id"]
    state_a = scheduling_service.line_schedule_state(db, po_a, SHARED_LINE)
    state_b = scheduling_service.line_schedule_state(db, po_b, SHARED_LINE)
    assert state_a["qty_allocated"] == 500.0
    assert state_a["qty_unallocated"] == 500.0
    assert state_b["qty_allocated"] == 0.0
    assert state_b["qty_unallocated"] == 2000.0
    assert schedules.active_allocated_qty(
        db, SHARED_LINE, accurate_po_id="POA-SHARED"
    ) == 500.0
    assert schedules.active_allocated_qty(
        db, SHARED_LINE, accurate_po_id="POB-SHARED"
    ) == 0.0

    created_b = scheduling_service.create_allocations(
        db,
        HEAD,
        po_doc=po_b,
        accurate_line_id=SHARED_LINE,
        allocations=[{"operator_email": "op2@eternal.local", "qty": 1000}],
        idempotency_key="wp-pob-1000",
        schedule_date="2026-11-20",
    )
    alloc_b = created_b["allocations"][0]["allocation_id"]
    state_a = scheduling_service.line_schedule_state(db, po_a, SHARED_LINE)
    state_b = scheduling_service.line_schedule_state(db, po_b, SHARED_LINE)
    assert state_a["qty_unallocated"] == 500.0
    assert state_b["qty_allocated"] == 1000.0
    assert state_b["qty_unallocated"] == 1000.0

    # Over-allocation ditolak per PO item.
    with pytest.raises(scheduling_service.ScheduleQuantityError):
        scheduling_service.create_allocations(
            db,
            HEAD,
            po_doc=po_a,
            accurate_line_id=SHARED_LINE,
            allocations=[{"operator_email": "op1@eternal.local", "qty": 501}],
            idempotency_key="wp-poa-over",
        )
    with pytest.raises(scheduling_service.ScheduleQuantityError):
        scheduling_service.create_allocations(
            db,
            HEAD,
            po_doc=po_b,
            accurate_line_id=SHARED_LINE,
            allocations=[{"operator_email": "op2@eternal.local", "qty": 1001}],
            idempotency_key="wp-pob-over",
        )

    # Full-schedule PO A tidak mengubah PO B.
    scheduling_service.create_allocations(
        db,
        HEAD,
        po_doc=po_a,
        accurate_line_id=SHARED_LINE,
        allocations=[{"operator_email": "op1@eternal.local", "qty": 500}],
        idempotency_key="wp-poa-full",
        schedule_date="2026-11-22",
    )
    state_a = scheduling_service.line_schedule_state(db, po_a, SHARED_LINE)
    state_b = scheduling_service.line_schedule_state(db, po_b, SHARED_LINE)
    assert state_a["qty_unallocated"] == 0.0
    assert state_b["qty_unallocated"] == 1000.0

    board = scheduling_service.build_accepted_schedule_board(db, page_size=50)
    rem_b = next(
        r
        for r in board["items"]
        if r["accurate_po_id"] == "POB-SHARED" and r["row_kind"] == "remainder"
    )
    assert rem_b["display_qty_unallocated"] == state_b["qty_unallocated"] == 1000.0
    assert board["kpi"]["total_qty_so"] == 3000.0
    assert board["kpi"]["qty_allocated"] == 2000.0

    # Revisi PO A tidak mengubah alokasi PO B.
    scheduling_service.revise_allocation_qty(
        db,
        HEAD,
        po_doc=po_a,
        allocation_id=alloc_a,
        qty=400,
        reason="revisi isolasi PO A",
    )
    assert schedules.get_allocation(db, alloc_b)["qty"] == 1000.0
    assert schedules.active_allocated_qty(
        db, SHARED_LINE, accurate_po_id="POB-SHARED"
    ) == 1000.0

    # Cross-PO revision ditolak: dokumen alokasi B dengan po_doc A.
    with pytest.raises(LookupError):
        scheduling_service.revise_allocation_qty(
            db,
            HEAD,
            po_doc=po_a,
            allocation_id=alloc_b,
            qty=900,
            reason="cross-po harus ditolak",
        )
    assert schedules.get_allocation(db, alloc_b)["qty"] == 1000.0

    # Cetak historis melindungi batas revisi.
    _confirm_print(
        db, accurate_po_id="POB-SHARED", allocation_id=alloc_b, qty=250
    )
    with pytest.raises(scheduling_service.AllocationBelowConfirmedPrintError):
        scheduling_service.revise_allocation_qty(
            db,
            HEAD,
            po_doc=po_b,
            allocation_id=alloc_b,
            qty=200,
            reason="di bawah cetak",
        )
    state_print = scheduling_service.line_schedule_state(db, po_b, SHARED_LINE)
    assert state_print["qty_printed"] == 250.0
    state_a_print = scheduling_service.line_schedule_state(db, po_a, SHARED_LINE)
    assert state_a_print["qty_printed"] == 0.0

    # Release hanya membebaskan sisa PO A.
    scheduling_service.revise_allocation_qty(
        db,
        HEAD,
        po_doc=po_a,
        allocation_id=alloc_a,
        qty=0,
        reason="lepas alokasi A",
    )
    released = schedules.get_allocation(db, alloc_a)
    assert released["status"] == schedules.STATUS_RELEASED
    state_a = scheduling_service.line_schedule_state(db, po_a, SHARED_LINE)
    state_b = scheduling_service.line_schedule_state(db, po_b, SHARED_LINE)
    assert state_b["qty_allocated"] == 1000.0
    board_rel = scheduling_service.build_accepted_schedule_board(db, page_size=50)
    assert alloc_a not in {
        r.get("board_allocation_id")
        for r in board_rel["items"]
        if r["row_kind"] == "allocation"
    }
    rem_a = next(
        r
        for r in board_rel["items"]
        if r["accurate_po_id"] == "POA-SHARED" and r["row_kind"] == "remainder"
    )
    assert rem_a["display_qty_unallocated"] == state_a["qty_unallocated"]

    # Task penjadwalan scoped PO+line — tidak menandai PO lain selesai.
    key_a = build_task_key(
        "penjadwalan",
        "po_line",
        TaskRef(accurate_po_id="POA-SHARED", accurate_line_id=SHARED_LINE),
    )
    key_b = build_task_key(
        "penjadwalan",
        "po_line",
        TaskRef(accurate_po_id="POB-SHARED", accurate_line_id=SHARED_LINE),
    )
    assert key_a != key_b
    task_b = tasks.get_task(db, key_b)
    assert task_b is not None
    assert float(task_b.get("qty_confirmed") or 0) == 1000.0

    # Capacity advisory line reservation memakai PO+line; machine advisory tetap aggregat.
    built = advisory.build_capacity_advisory(
        db,
        po_doc=po_b,
        accurate_line_id=SHARED_LINE,
        qty_target=2000.0,
        branch_code="BR-B",
    )
    assert built["line_reservation"]["reserved_capacity"] == 1000.0
    assert built["line_reservation"]["remaining_capacity"] == 1000.0
    assert built["enforcement"]["machine_shift_capacity"] is False
    advisory.assert_no_invented_machine_enforcement(built)


def test_write_path_idempotent_replay_and_gate_still_enforced(db: Database) -> None:
    po_a, _po_b = _seed_shared_line_pos(db)
    payload = {
        "po_doc": po_a,
        "accurate_line_id": SHARED_LINE,
        "allocations": [{"operator_email": "op1@eternal.local", "qty": 300}],
        "idempotency_key": "wp-idem-shared",
        "schedule_date": "2026-11-21",
    }
    first = scheduling_service.create_allocations(db, HEAD, **payload)
    second = scheduling_service.create_allocations(db, HEAD, **payload)
    assert first["duplicate"] is False
    assert second["duplicate"] is True
    assert len(schedules.list_allocations(
        db, accurate_line_id=SHARED_LINE, accurate_po_id="POA-SHARED"
    )) == 1

    gates.set_gate(
        db,
        accurate_po_id="POA-SHARED",
        gate="payment",
        state=gates.GATE_CLOSED,
        reason="tutup uji",
    )
    with pytest.raises(scheduling_service.ScheduleGateError):
        scheduling_service.create_allocations(
            db,
            HEAD,
            po_doc=po_a,
            accurate_line_id=SHARED_LINE,
            allocations=[{"operator_email": "op1@eternal.local", "qty": 100}],
            idempotency_key="wp-gate-closed",
        )


def test_write_path_no_duplicate_followup_tasks_across_pos(db: Database) -> None:
    po_a, po_b = _seed_shared_line_pos(db)
    a = scheduling_service.create_allocations(
        db,
        HEAD,
        po_doc=po_a,
        accurate_line_id=SHARED_LINE,
        allocations=[{"operator_email": "op1@eternal.local", "qty": 100}],
        idempotency_key="wp-task-a",
    )
    b = scheduling_service.create_allocations(
        db,
        HEAD,
        po_doc=po_b,
        accurate_line_id=SHARED_LINE,
        allocations=[{"operator_email": "op2@eternal.local", "qty": 100}],
        idempotency_key="wp-task-b",
    )
    prep_a = f"task:persiapan-cup:po:POA-SHARED:line:{SHARED_LINE}"
    prep_b = f"task:persiapan-cup:po:POB-SHARED:line:{SHARED_LINE}"
    assert prep_a in a["follow_up_task_keys"]
    assert prep_b in b["follow_up_task_keys"]
    assert prep_a != prep_b
    screens = tasks.list_tasks(db, task_type="screen")
    assert len(screens) == 2
    assert {s["ref"]["accurate_po_id"] for s in screens} == {
        "POA-SHARED",
        "POB-SHARED",
    }


def test_write_path_concurrent_create_cannot_exceed_target(db: Database) -> None:
    po_a, _po_b = _seed_shared_line_pos(db, qty_a=1000.0, qty_b=2000.0)

    def _attempt(i: int) -> str:
        try:
            scheduling_service.create_allocations(
                db,
                HEAD,
                po_doc=po_a,
                accurate_line_id=SHARED_LINE,
                allocations=[{"operator_email": "op1@eternal.local", "qty": 600}],
                idempotency_key=f"wp-conc-{i}",
                schedule_date="2026-11-21",
            )
            return "ok"
        except scheduling_service.ScheduleQuantityError:
            return "qty"
        except Exception as exc:  # noqa: BLE001 — klasifikasi hasil race
            return type(exc).__name__

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(_attempt, i) for i in range(4)]
        results = [f.result() for f in as_completed(futures)]

    total = schedules.active_allocated_qty(
        db, SHARED_LINE, accurate_po_id="POA-SHARED"
    )
    assert total <= 1000.0
    assert results.count("ok") >= 1
    assert total in {600.0, 1000.0} or total <= 1000.0

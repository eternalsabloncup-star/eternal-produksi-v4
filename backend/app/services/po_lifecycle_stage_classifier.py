"""M9.4B — read-only PO lifecycle A–H risk classifier.

Uses existing Eternal operational evidence. Never mutates PO/tasks/stock.
Primary risk class precedence (Owner-aligned): H > G > F > E > D > C > B > A.
Underlying evidence flags are preserved even when a higher risk class wins.
"""

from __future__ import annotations

from typing import Any, Final

from pymongo.database import Database

from app.services.po_acceptance import acceptance_block, is_po_accepted

STAGE_A: Final = "A_NOT_ACCEPTED"
STAGE_B: Final = "B_ACCEPTED_UNSCHEDULED"
STAGE_C: Final = "C_SCHEDULED_NOT_STARTED"
STAGE_D: Final = "D_PRODUCTION_IN_PROGRESS"
STAGE_E: Final = "E_PRODUCTION_COMPLETED"
STAGE_F: Final = "F_SJ_LOADING_EXISTS"
STAGE_G: Final = "G_PARTIALLY_DELIVERED"
STAGE_H: Final = "H_FULLY_DELIVERED"
STAGE_REVIEW_REQUIRED: Final = "REVIEW_REQUIRED"
STAGE_UNKNOWN: Final = "UNKNOWN"

_PRODUCTION_TASK_TYPES: Final[frozenset[str]] = frozenset(
    {
        "cetak",
        "qc-packing",
        "screen",
        "persiapan-cup",
        "konfirmasi-sample",
        "approval-sampel",
    }
)
_PACKING_TASK_TYPES: Final[frozenset[str]] = frozenset({"qc-packing"})
_LOADING_TASK_TYPES: Final[frozenset[str]] = frozenset(
    {"loading-sj", "loading-menunggu-sj", "qty-loading-sj-berbeda"}
)

# Risk precedence (highest first).
_PRECEDENCE: Final[tuple[str, ...]] = (
    STAGE_H,
    STAGE_G,
    STAGE_F,
    STAGE_E,
    STAGE_D,
    STAGE_C,
    STAGE_B,
    STAGE_A,
)


def _f(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _po_line_qty(po_doc: dict[str, Any] | None) -> float | None:
    """Sum line quantities when present. Missing lines → None (not guessed zero).

    Eternal persists Accurate lines at ``header.items[].qty`` (PoHeaderModel dump).
    """
    if not isinstance(po_doc, dict):
        return None
    header = po_doc.get("header") if isinstance(po_doc.get("header"), dict) else {}
    candidates = [
        po_doc.get("lines"),
        header.get("items"),
        header.get("lines"),
    ]
    lines = None
    for candidate in candidates:
        if isinstance(candidate, list) and candidate:
            lines = candidate
            break
    if not isinstance(lines, list) or not lines:
        return None
    total = 0.0
    seen = False
    for line in lines:
        if not isinstance(line, dict):
            continue
        qty = _f(
            line.get("qty")
            or line.get("quantity")
            or line.get("qty_order")
            or line.get("ordered_qty")
        )
        if qty is None:
            continue
        seen = True
        total += qty
    return total if seen else None


def collect_lifecycle_evidence(
    db: Database, po_doc: dict[str, Any] | None
) -> dict[str, Any]:
    """Gather operational quantities for one PO — read-only queries."""
    accurate_po_id = ""
    if isinstance(po_doc, dict):
        accurate_po_id = str(
            po_doc.get("accurate_id")
            or (po_doc.get("header") or {}).get("accurate_id")
            or ""
        ).strip()

    accepted = bool(po_doc is not None and is_po_accepted(po_doc))
    acceptance = acceptance_block(po_doc)

    scheduled_qty = 0.0
    active_alloc_count = 0
    if accurate_po_id:
        for alloc in db["production_allocations"].find(
            {"accurate_po_id": accurate_po_id},
            {"_id": 0, "qty": 1, "status": 1},
        ):
            if str(alloc.get("status") or "") != "active":
                continue
            q = _f(alloc.get("qty"))
            if q is None:
                continue
            active_alloc_count += 1
            scheduled_qty += q

    produced_qty = 0.0
    packing_qty = 0.0
    production_task_count = 0
    packing_done = False
    has_loading_sj_task = False
    if accurate_po_id:
        for task in db["operational_tasks"].find(
            {"ref.accurate_po_id": accurate_po_id},
            {
                "_id": 0,
                "task_type": 1,
                "qty_confirmed": 1,
                "qty_target": 1,
                "status": 1,
                "context": 1,
            },
        ):
            ttype = str(task.get("task_type") or "")
            qty_c = _f(task.get("qty_confirmed")) or 0.0
            if ttype in _PRODUCTION_TASK_TYPES:
                production_task_count += 1
                produced_qty += qty_c
            if ttype in _PACKING_TASK_TYPES:
                packing_qty += qty_c
                if str(task.get("status") or "") == "selesai" or (
                    (_f(task.get("qty_target")) or 0) > 0
                    and qty_c >= (_f(task.get("qty_target")) or 0)
                ):
                    packing_done = True
            if ttype in _LOADING_TASK_TYPES:
                has_loading_sj_task = True
            # Multi-PO loading tasks may only list PO in context.
            ctx = task.get("context") if isinstance(task.get("context"), dict) else {}
            po_ids = ctx.get("accurate_po_ids")
            if isinstance(po_ids, list) and accurate_po_id in {
                str(x) for x in po_ids
            }:
                if ttype in _LOADING_TASK_TYPES:
                    has_loading_sj_task = True

        # Loading SJ tasks keyed by SJ may omit ref.accurate_po_id.
        for task in db["operational_tasks"].find(
            {
                "task_type": {"$in": list(_LOADING_TASK_TYPES)},
                "context.accurate_po_ids": accurate_po_id,
            },
            {"_id": 0, "task_type": 1},
        ):
            has_loading_sj_task = True
            break

    loading_qty = 0.0
    loading_event_count = 0
    delivered_qty = 0.0
    delivery_success_count = 0
    if accurate_po_id:
        for loading in db["loading_events"].find(
            {
                "$or": [
                    {"accurate_po_id": accurate_po_id},
                    {"accurate_po_ids": accurate_po_id},
                ],
                "status": {"$ne": "dibatalkan"},
            },
            {"_id": 0, "items": 1, "status": 1},
        ):
            loading_event_count += 1
            for item in loading.get("items") or []:
                if not isinstance(item, dict):
                    continue
                if str(item.get("accurate_po_id") or accurate_po_id) != accurate_po_id:
                    # Multi-PO SJ: count only this PO's lines when tagged.
                    if item.get("accurate_po_id") and str(
                        item.get("accurate_po_id")
                    ) != accurate_po_id:
                        continue
                q = _f(item.get("qty"))
                if q is not None:
                    loading_qty += q

        for delivery in db["delivery_events"].find(
            {
                "$or": [
                    {"accurate_po_id": accurate_po_id},
                    {"accurate_po_ids": accurate_po_id},
                ],
                "status": "berhasil",
            },
            {"_id": 0, "accurate_sj_id": 1},
        ):
            delivery_success_count += 1
            # Delivered qty: sum active (non-cancelled) loading items for same SJ.
            sj_id = str(delivery.get("accurate_sj_id") or "")
            if not sj_id:
                continue
            for loading in db["loading_events"].find(
                {
                    "accurate_sj_id": sj_id,
                    "status": {"$ne": "dibatalkan"},
                },
                {"_id": 0, "items": 1},
            ):
                for item in loading.get("items") or []:
                    if not isinstance(item, dict):
                        continue
                    if item.get("accurate_po_id") and str(
                        item.get("accurate_po_id")
                    ) != accurate_po_id:
                        continue
                    q = _f(item.get("qty"))
                    if q is not None:
                        delivered_qty += q

    obligation_qty = _po_line_qty(po_doc)
    remaining: float | None
    if obligation_qty is None:
        remaining = None
    else:
        remaining = max(0.0, obligation_qty - delivered_qty)

    return {
        "accurate_po_id": accurate_po_id,
        "accepted": accepted,
        "acceptance": acceptance,
        "obligation_qty": obligation_qty,
        "scheduled_qty": scheduled_qty,
        "active_allocation_count": active_alloc_count,
        "produced_qty": produced_qty,
        "packing_qty": packing_qty,
        "packing_completed": packing_done,
        "production_task_count": production_task_count,
        "has_loading_sj_task": has_loading_sj_task,
        "loading_event_count": loading_event_count,
        "loading_qty": loading_qty,
        "delivery_success_count": delivery_success_count,
        "delivered_qty": delivered_qty,
        "remaining_obligation_qty": remaining,
        "quantity_unknown": obligation_qty is None,
    }


def classify_lifecycle_stage(
    db: Database, po_doc: dict[str, Any] | None
) -> dict[str, Any]:
    """Classify primary risk stage + evidence flags. Read-only."""
    if po_doc is None:
        return {
            "lifecycle_risk_class": STAGE_UNKNOWN,
            "matched_stages": [],
            "lifecycle_evidence": {},
            "classification_reason": "PO document missing",
            "enforcement_active": False,
        }

    evidence = collect_lifecycle_evidence(db, po_doc)
    matched: list[str] = []

    if not evidence["accepted"]:
        matched.append(STAGE_A)
    else:
        matched.append(STAGE_B)  # at least accepted; may be superseded

    if evidence["active_allocation_count"] > 0 and evidence["produced_qty"] <= 0:
        matched.append(STAGE_C)
    if evidence["produced_qty"] > 0 and not evidence["packing_completed"]:
        matched.append(STAGE_D)
    if evidence["packing_completed"] or (
        evidence["produced_qty"] > 0
        and evidence["production_task_count"] > 0
        and evidence["produced_qty"] >= (evidence["scheduled_qty"] or 0)
        and evidence["scheduled_qty"] > 0
        and not (
            evidence["has_loading_sj_task"]
            or evidence["loading_event_count"] > 0
            or evidence["delivery_success_count"] > 0
        )
    ):
        # Production completed relative to schedule without SJ/delivery yet.
        if evidence["packing_completed"] or (
            evidence["produced_qty"] > 0
            and evidence["scheduled_qty"] > 0
            and evidence["produced_qty"] >= evidence["scheduled_qty"]
        ):
            matched.append(STAGE_E)

    if evidence["has_loading_sj_task"] or evidence["loading_event_count"] > 0:
        matched.append(STAGE_F)

    obligation = evidence["obligation_qty"]
    delivered = evidence["delivered_qty"]
    if evidence["delivery_success_count"] > 0 and delivered > 0:
        if obligation is None:
            # Delivered without known obligation — cannot assert H.
            matched.append(STAGE_G)
        elif delivered + 1e-9 >= obligation:
            matched.append(STAGE_H)
        else:
            matched.append(STAGE_G)

    # Deduplicate preserving order.
    seen: set[str] = set()
    ordered_matched: list[str] = []
    for stage in matched:
        if stage not in seen:
            seen.add(stage)
            ordered_matched.append(stage)

    primary = STAGE_REVIEW_REQUIRED
    for candidate in _PRECEDENCE:
        if candidate in seen:
            primary = candidate
            break
    else:
        if not evidence["accepted"]:
            primary = STAGE_A
        else:
            primary = STAGE_B

    # Accepted but no schedule and no later evidence → B (strip bare A).
    if primary == STAGE_B and STAGE_A in ordered_matched:
        ordered_matched = [s for s in ordered_matched if s != STAGE_A]

    reason_map = {
        STAGE_A: "PO not accepted — Inbox only",
        STAGE_B: "Accepted without active schedule or later stage evidence",
        STAGE_C: "Active schedule allocations with zero confirmed production",
        STAGE_D: "Confirmed production in progress",
        STAGE_E: "Production/packing completed before SJ/delivery",
        STAGE_F: "SJ task and/or loading event exists",
        STAGE_G: "Partial delivery evidence; remainder may remain",
        STAGE_H: "Delivered qty covers known obligation",
        STAGE_REVIEW_REQUIRED: "Overlapping or ambiguous lifecycle evidence",
        STAGE_UNKNOWN: "Insufficient evidence",
    }

    return {
        "lifecycle_risk_class": primary,
        "matched_stages": ordered_matched,
        "lifecycle_evidence": evidence,
        "classification_reason": reason_map.get(primary, "classified"),
        "precedence": list(_PRECEDENCE),
        "enforcement_active": False,
        "operational_cancellation_allowed_hint": primary
        not in {STAGE_H, STAGE_UNKNOWN},
        # M9.4B: hint only — never enforce.
    }

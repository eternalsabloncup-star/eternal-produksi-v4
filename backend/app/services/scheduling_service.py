"""Penjadwalan Kepala Produksi: alokasi operator, revisi, penjadwalan ulang."""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

from pymongo.database import Database

from app.domain.operational import TaskRef, build_allocation_id, build_task_key
from app.repositories import gate_repository as gates
from app.repositories import master_repository as master
from app.repositories import schedule_repository as schedules
from app.repositories import task_repository as tasks
from app.services.audit_log import append_audit_event
from app.services.task_engine import require_action


class ScheduleGateError(RuntimeError):
    """Gate Design/Payment belum terpenuhi."""


class ScheduleQuantityError(ValueError):
    """Total alokasi melampaui Qty item line."""


class AllocationLockedError(RuntimeError):
    """Legacy: alokasi terkunci — digantikan aturan floor Qty cetak."""


class AllocationBelowConfirmedPrintError(RuntimeError):
    """Qty revisi di bawah Qty cetak terkonfirmasi untuk allocation_id ini."""

    code = "ALLOCATION_BELOW_CONFIRMED_PRINT"

    def __init__(self, message: str | None = None) -> None:
        super().__init__(
            message
            or "Qty alokasi tidak boleh lebih kecil dari Qty cetak yang sudah dikonfirmasi operator."
        )


class AllocationConcurrencyError(RuntimeError):
    """Revisi bentrok dengan perubahan konkuren pada alokasi yang sama."""


class AllocationDownstreamConflictError(RuntimeError):
    """Qty baru bentrok dengan progres Screen yang sudah tercatat (tanpa aturan pindah ledger)."""


# Pilihan operasional per alokasi — bukan Master Produk screen_size.
SCREEN_KIND_VALUES = frozenset({"Besar", "Kecil"})


def _line_from_po(po_doc: dict[str, Any], accurate_line_id: str) -> dict[str, Any]:
    header = po_doc.get("header") if isinstance(po_doc.get("header"), dict) else {}
    for item in header.get("items") or []:
        if isinstance(item, dict) and str(item.get("accurate_line_id")) == str(
            accurate_line_id
        ):
            return item
    raise LookupError(f"Item line tidak ditemukan pada PO: {accurate_line_id}")


def printed_qty_for_allocation(
    db: Database, *, accurate_po_id: str, accurate_line_id: str, allocation_id: str
) -> float:
    """Qty cetak terkonfirmasi dari ledger (0 bila tugas cetak belum ada)."""
    key = build_task_key(
        "cetak",
        "po_line_allocation",
        TaskRef(
            accurate_po_id=accurate_po_id,
            accurate_line_id=accurate_line_id,
            allocation_id=allocation_id,
        ),
    )
    task = tasks.get_task(db, key)
    return float((task or {}).get("qty_confirmed") or 0)


def printed_qty_for_line(
    db: Database, *, accurate_po_id: str, accurate_line_id: str
) -> float:
    """Jumlah cetak ledger untuk pasangan PO+line, termasuk alokasi released."""
    total = 0.0
    for alloc in schedules.list_allocations(
        db,
        accurate_line_id=accurate_line_id,
        accurate_po_id=accurate_po_id,
        include_released=True,
    ):
        total += printed_qty_for_allocation(
            db,
            accurate_po_id=accurate_po_id,
            accurate_line_id=accurate_line_id,
            allocation_id=alloc["allocation_id"],
        )
    return total


def _board_kpi_from_light_rows(
    db: Database, light_rows: list[dict[str, Any]]
) -> dict[str, Any]:
    """KPI global dari seluruh baris Cetak accepted — tanpa SJ detail / N+1 per line."""
    from app.repositories.gate_repository import GATE_OPEN, gates_collection
    from app.repositories.schedule_repository import (
        STATUS_ACTIVE,
        allocations_collection,
    )
    from app.repositories.task_repository import tasks_collection

    if not light_rows:
        return {
            "total_qty_so": 0.0,
            "qty_allocated": 0.0,
            "qty_printed": 0.0,
            "rows_unscheduled": 0,
            "rows_unlocked": 0,
            "print_line_count": 0,
        }

    # Key komposit PO+line — jangan gabungkan accurate_line_id lintas PO.
    line_ids = list({str(r["accurate_line_id"]) for r in light_rows})
    po_ids = list({str(r["accurate_po_id"]) for r in light_rows})
    pair_keys = {
        (str(r["accurate_po_id"]), str(r["accurate_line_id"])) for r in light_rows
    }

    alloc_by_pair: dict[tuple[str, str], float] = {}
    if line_ids and po_ids:
        for row in allocations_collection(db).aggregate(
            [
                {
                    "$match": {
                        "accurate_line_id": {"$in": line_ids},
                        "accurate_po_id": {"$in": po_ids},
                        "status": STATUS_ACTIVE,
                    }
                },
                {
                    "$group": {
                        "_id": {
                            "po": "$accurate_po_id",
                            "line": "$accurate_line_id",
                        },
                        "total": {"$sum": "$qty"},
                    }
                },
            ]
        ):
            key_doc = row.get("_id") if isinstance(row.get("_id"), dict) else {}
            po_k = str(key_doc.get("po") or "")
            line_k = str(key_doc.get("line") or "")
            if (po_k, line_k) in pair_keys:
                alloc_by_pair[(po_k, line_k)] = float(row.get("total") or 0)

    printed_by_pair: dict[tuple[str, str], float] = {}
    if line_ids and po_ids:
        for row in tasks_collection(db).aggregate(
            [
                {
                    "$match": {
                        "task_type": "cetak",
                        "ref.accurate_line_id": {"$in": line_ids},
                        "ref.accurate_po_id": {"$in": po_ids},
                    }
                },
                {
                    "$group": {
                        "_id": {
                            "po": "$ref.accurate_po_id",
                            "line": "$ref.accurate_line_id",
                        },
                        "total": {"$sum": "$qty_confirmed"},
                    }
                },
            ]
        ):
            key_doc = row.get("_id") if isinstance(row.get("_id"), dict) else {}
            po_k = str(key_doc.get("po") or "")
            line_k = str(key_doc.get("line") or "")
            if (po_k, line_k) in pair_keys:
                printed_by_pair[(po_k, line_k)] = float(row.get("total") or 0)

    unlocked_pos: set[str] = set()
    if po_ids:
        from app.repositories import gate_repository as gate_repo

        for doc in gates_collection(db).find(
            {"accurate_po_id": {"$in": po_ids}},
            {"_id": 0, "accurate_po_id": 1, "design": 1, "payment": 1},
        ):
            po_id = str(doc.get("accurate_po_id") or "")
            design = doc.get("design") if isinstance(doc.get("design"), dict) else {}
            payment = (
                doc.get("payment") if isinstance(doc.get("payment"), dict) else {}
            )
            # KPI must match write-path SoT (both_gates_open / Policy A),
            # not raw design.state alone — stale OPEN + unapproved latest ≠ unlocked.
            if (
                design.get("state") == GATE_OPEN
                and payment.get("state") == GATE_OPEN
                and gate_repo.design_unlocks_scheduling(db, po_id)
            ):
                unlocked_pos.add(po_id)

    total_qty = 0.0
    qty_allocated = 0.0
    qty_printed = 0.0
    rows_unscheduled = 0
    rows_unlocked = 0
    for row in light_rows:
        line_id = str(row["accurate_line_id"])
        po_id = str(row["accurate_po_id"])
        pair = (po_id, line_id)
        target = float(row.get("qty_target") or 0)
        allocated = float(alloc_by_pair.get(pair) or 0)
        printed = float(printed_by_pair.get(pair) or 0)
        total_qty += target
        qty_allocated += allocated
        qty_printed += printed
        if max(target - allocated, 0.0) > 0:
            rows_unscheduled += 1
        if po_id in unlocked_pos:
            rows_unlocked += 1

    return {
        "total_qty_so": total_qty,
        "qty_allocated": qty_allocated,
        "qty_printed": qty_printed,
        "rows_unscheduled": rows_unscheduled,
        "rows_unlocked": rows_unlocked,
        "print_line_count": len(light_rows),
    }


def _attach_ship_dates_to_light_rows(
    db: Database, rows: list[dict[str, Any]]
) -> None:
    """Isi ship_dates pada light rows via batch SJ aktif (bukan per line)."""
    from app.repositories.delivery_repository import delivery_notes_collection
    from app.services.display_enrichment import (
        is_active_delivery_note,
        ship_dates_by_line_id,
    )

    po_ids = list({str(r["accurate_po_id"]) for r in rows})
    if not po_ids:
        return
    notes = list(
        delivery_notes_collection(db).find(
            {
                "$or": [
                    {"accurate_po_id": {"$in": po_ids}},
                    {"accurate_po_ids": {"$in": po_ids}},
                    {"items.accurate_po_id": {"$in": po_ids}},
                ]
            },
            {"_id": 0},
        )
    )
    by_po: dict[str, list[dict[str, Any]]] = {}
    po_id_set = set(po_ids)
    for note in notes:
        if not is_active_delivery_note(note):
            continue
        from app.repositories.delivery_repository import note_parent_po_ids

        for po_id in note_parent_po_ids(note):
            if po_id in po_id_set:
                by_po.setdefault(po_id, []).append(note)
    dates_by_po = {
        po_id: ship_dates_by_line_id(po_notes, accurate_po_id=po_id)
        for po_id, po_notes in by_po.items()
    }
    for row in rows:
        po_id = str(row["accurate_po_id"])
        line_id = str(row["accurate_line_id"])
        row["ship_dates"] = list(dates_by_po.get(po_id, {}).get(line_id) or [])


def _apply_column_filters(
    rows: list[dict[str, Any]],
    column_filters: dict[str, list[str] | None] | None,
) -> list[dict[str, Any]]:
    if not column_filters:
        return rows
    out = rows
    mapping = {
        "outletName": "outlet_name",
        "paintColor": "paint_color",
        "poNo": "po_no",
        "itemName": "item_name",
        "lineId": "accurate_line_id",
    }
    for col_id, selected in column_filters.items():
        if selected is None:
            continue
        wanted = {str(v) for v in selected}
        if col_id == "shipDates":
            out = [
                r
                for r in out
                if wanted.intersection(
                    {str(d) for d in (r.get("ship_dates") or [])}
                )
            ]
            continue
        field = mapping.get(col_id)
        if not field:
            continue
        out = [r for r in out if str(r.get(field) or "") in wanted]
    return out


def _sort_light_rows(
    rows: list[dict[str, Any]],
    *,
    sort_by: str | None,
    sort_dir: str | None,
) -> list[dict[str, Any]]:
    from app.services.display_enrichment import _calendar_sort_key

    direction = (sort_dir or "desc").lower()
    reverse = direction != "asc"
    field_map = {
        "updated_at": "updated_at",
        "poNo": "po_no",
        "outletName": "outlet_name",
        "paintColor": "paint_color",
        "itemName": "item_name",
        "lineId": "accurate_line_id",
        "qtyTarget": "qty_target",
        "shipDates": "ship_dates",
    }
    key_field = field_map.get(sort_by or "", "updated_at")

    def sort_key(row: dict[str, Any]) -> tuple:
        if key_field == "ship_dates":
            dates = row.get("ship_dates") or []
            first = str(dates[0]) if dates else ""
            return (_calendar_sort_key(first), str(row.get("accurate_po_id") or ""), str(row.get("accurate_line_id") or ""))
        if key_field == "qty_target":
            return (
                float(row.get("qty_target") or 0),
                str(row.get("accurate_po_id") or ""),
                str(row.get("accurate_line_id") or ""),
            )
        return (
            str(row.get(key_field) or ""),
            str(row.get("accurate_po_id") or ""),
            str(row.get("accurate_line_id") or ""),
        )

    return sorted(rows, key=sort_key, reverse=reverse)


def _facets_from_light_rows(rows: list[dict[str, Any]]) -> dict[str, list[str]]:
    def uniq(field: str) -> list[str]:
        vals = sorted({str(r.get(field) or "") for r in rows if str(r.get(field) or "")})
        return vals

    ship: set[str] = set()
    for r in rows:
        for d in r.get("ship_dates") or []:
            text = str(d or "").strip()
            if text:
                ship.add(text)
    return {
        "outletName": uniq("outlet_name"),
        "paintColor": uniq("paint_color"),
        "poNo": uniq("po_no"),
        "itemName": uniq("item_name"),
        "lineId": uniq("accurate_line_id"),
        "shipDates": sorted(ship),
    }


def _created_sort_token(value: Any) -> str:
    """Token urutan created_at. Revisi qty tidak mengubah token ini."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    return str(value or "")


def _load_active_allocs_for_pairs(
    db: Database, light_rows: list[dict[str, Any]]
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Satu query alokasi aktif untuk pasangan PO+line yang sudah teridentifikasi."""
    from app.repositories.schedule_repository import (
        STATUS_ACTIVE,
        allocations_collection,
    )

    pair_keys = {
        (str(r["accurate_po_id"]), str(r["accurate_line_id"])) for r in light_rows
    }
    if not pair_keys:
        return {}
    po_ids = list({po for po, _line in pair_keys})
    line_ids = list({line for _po, line in pair_keys})
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for doc in allocations_collection(db).find(
        {
            "status": STATUS_ACTIVE,
            "accurate_po_id": {"$in": po_ids},
            "accurate_line_id": {"$in": line_ids},
        },
        {"_id": 0},
    ):
        key = (str(doc.get("accurate_po_id") or ""), str(doc.get("accurate_line_id") or ""))
        if key not in pair_keys:
            continue
        grouped.setdefault(key, []).append(doc)
    return grouped


def _active_operator_labels(db: Database, emails: set[str]) -> dict[str, str]:
    """Satu lookup Master untuk label operator aktif. Email lain → tidak ada label."""
    from app.db import users_collection
    from app.domain.operational import normalize_operational_role
    from app.models.user import normalize_email
    from app.repositories.settings_user_repository import operator_display_label

    needles: list[str] = []
    seen: set[str] = set()
    for raw in emails:
        email_n = normalize_email(str(raw or ""))
        if not email_n or email_n in seen:
            continue
        seen.add(email_n)
        needles.append(email_n)
    if not needles:
        return {}
    labels: dict[str, str] = {}
    for doc in users_collection(db).find(
        {"email_normalized": {"$in": needles}},
        {
            "email_normalized": 1,
            "display_name": 1,
            "is_active": 1,
            "operational_role": 1,
        },
    ):
        if not bool(doc.get("is_active", False)):
            continue
        if normalize_operational_role(
            str(doc.get("operational_role"))
            if doc.get("operational_role") is not None
            else None
        ) != "operator":
            continue
        email_n = str(doc.get("email_normalized") or "").strip()
        if not email_n:
            continue
        labels[email_n] = operator_display_label(doc.get("display_name"), email_n)
    return labels


def _operator_cell(email: str, labels: dict[str, str]) -> str:
    from app.models.user import normalize_email
    from app.repositories.settings_user_repository import USER_NAME_UNAVAILABLE

    email_n = normalize_email(str(email or ""))
    label = labels.get(email_n) or ""
    return label if label else USER_NAME_UNAVAILABLE


def _light_identity(light: dict[str, Any]) -> dict[str, Any]:
    return {
        "accurate_po_id": str(light.get("accurate_po_id") or ""),
        "accurate_line_id": str(light.get("accurate_line_id") or ""),
        "qty_target": float(light.get("qty_target") or 0),
        "updated_at": light.get("updated_at"),
        "po_no": light.get("po_no") or "",
        "outlet_name": light.get("outlet_name") or "",
        "paint_color": light.get("paint_color") or "",
        "item_name": light.get("item_name") or "",
        "ship_dates": list(light.get("ship_dates") or []),
    }


def _printed_qty_maps(
    db: Database, light_rows: list[dict[str, Any]]
) -> tuple[dict[str, float], dict[tuple[str, str], float]]:
    """Qty cetak ledger per allocation_id dan per pasangan PO+line — satu agregasi."""
    from app.repositories.task_repository import tasks_collection

    pair_keys = {
        (str(r["accurate_po_id"]), str(r["accurate_line_id"])) for r in light_rows
    }
    if not pair_keys:
        return {}, {}
    po_ids = list({po for po, _line in pair_keys})
    line_ids = list({line for _po, line in pair_keys})
    by_alloc: dict[str, float] = {}
    by_pair: dict[tuple[str, str], float] = {}
    for row in tasks_collection(db).aggregate(
        [
            {
                "$match": {
                    "task_type": "cetak",
                    "ref.accurate_po_id": {"$in": po_ids},
                    "ref.accurate_line_id": {"$in": line_ids},
                }
            },
            {
                "$group": {
                    "_id": {
                        "po": "$ref.accurate_po_id",
                        "line": "$ref.accurate_line_id",
                        "alloc": "$ref.allocation_id",
                    },
                    "total": {"$sum": "$qty_confirmed"},
                }
            },
        ]
    ):
        key_doc = row.get("_id") if isinstance(row.get("_id"), dict) else {}
        po_k = str(key_doc.get("po") or "")
        line_k = str(key_doc.get("line") or "")
        pair = (po_k, line_k)
        if pair not in pair_keys:
            continue
        printed = float(row.get("total") or 0)
        aid = str(key_doc.get("alloc") or "")
        if aid:
            by_alloc[aid] = by_alloc.get(aid, 0.0) + printed
        by_pair[pair] = by_pair.get(pair, 0.0) + printed
    return by_alloc, by_pair


def _expand_board_rows(
    light_rows: list[dict[str, Any]],
    allocs_by_pair: dict[tuple[str, str], list[dict[str, Any]]],
    labels: dict[str, str],
    *,
    printed_by_alloc: dict[str, float] | None = None,
    printed_by_pair: dict[tuple[str, str], float] | None = None,
) -> list[dict[str, Any]]:
    """Satu alokasi aktif = satu baris. Sisa qty = satu baris remainder.

    Qty cetak diisi sebelum sort/pagination dari ledger batch, sama sumbernya
    dengan printed_qty_for_allocation / printed_qty_for_line.
    """
    printed_by_alloc = printed_by_alloc or {}
    printed_by_pair = printed_by_pair or {}
    rows: list[dict[str, Any]] = []
    for light in light_rows:
        ident = _light_identity(light)
        key = (ident["accurate_po_id"], ident["accurate_line_id"])
        allocs = list(allocs_by_pair.get(key) or [])
        target = float(ident["qty_target"] or 0)
        # Sama semantik qty_unallocated: qty_target - jumlah qty alokasi aktif.
        allocated = sum(float(a.get("qty") or 0) for a in allocs)
        remaining = max(target - allocated, 0.0)
        active_printed = 0.0
        for alloc in allocs:
            aid = str(alloc.get("allocation_id") or "")
            schedule_date = str(alloc.get("schedule_date") or "").strip()
            if len(schedule_date) >= 10:
                schedule_date = schedule_date[:10]
            printed = float(printed_by_alloc.get(aid) or 0)
            active_printed += printed
            rows.append(
                {
                    **ident,
                    "row_kind": "allocation",
                    "row_key": aid,
                    "board_allocation_id": aid,
                    "schedule_date": schedule_date,
                    "created_at": alloc.get("created_at"),
                    "display_qty_allocated": float(alloc.get("qty") or 0),
                    "display_qty_unallocated": 0.0,
                    "display_qty_printed": printed,
                    "display_operator": _operator_cell(
                        str(alloc.get("operator_email") or ""), labels
                    ),
                }
            )
        if not allocs or remaining > 0:
            line_printed = float(printed_by_pair.get(key) or 0)
            rows.append(
                {
                    **ident,
                    "row_kind": "remainder",
                    "row_key": f"{ident['accurate_po_id']}:{ident['accurate_line_id']}:remainder",
                    "board_allocation_id": None,
                    "schedule_date": "",
                    "created_at": None,
                    "display_qty_allocated": 0.0,
                    "display_qty_unallocated": remaining,
                    "display_qty_printed": max(line_printed - active_printed, 0.0),
                    "display_operator": "",
                }
            )
    return rows


def _split_board_filters(
    column_filters: dict[str, list[str] | None] | None,
) -> tuple[dict[str, list[str] | None] | None, dict[str, list[str] | None] | None]:
    if not column_filters:
        return None, None
    item_keys = {
        "outletName",
        "paintColor",
        "poNo",
        "itemName",
        "lineId",
        "shipDates",
    }
    row_keys = {"operators", "scheduleDates"}
    item = {k: v for k, v in column_filters.items() if k in item_keys}
    row = {k: v for k, v in column_filters.items() if k in row_keys}
    return (item or None), (row or None)


def _apply_display_row_filters(
    rows: list[dict[str, Any]],
    column_filters: dict[str, list[str] | None] | None,
) -> list[dict[str, Any]]:
    if not column_filters:
        return rows
    out = rows
    for col_id, selected in column_filters.items():
        if selected is None:
            continue
        wanted = {str(v) for v in selected}
        if col_id == "operators":
            out = [r for r in out if str(r.get("display_operator") or "") in wanted]
        elif col_id == "scheduleDates":
            out = [r for r in out if str(r.get("schedule_date") or "") in wanted]
    return out


def _sort_board_rows_default(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Tanggal jadwal terbaru di atas. Baris tanpa tanggal di bawah."""
    dated = [r for r in rows if str(r.get("schedule_date") or "").strip()]
    undated = [r for r in rows if not str(r.get("schedule_date") or "").strip()]
    dated.sort(
        key=lambda r: (
            str(r.get("schedule_date") or ""),
            _created_sort_token(r.get("created_at")),
            str(r.get("board_allocation_id") or ""),
        ),
        reverse=True,
    )
    undated.sort(
        key=lambda r: (
            str(r.get("updated_at") or ""),
            str(r.get("accurate_po_id") or ""),
            str(r.get("accurate_line_id") or ""),
        ),
        reverse=True,
    )
    return dated + undated


def _sort_display_rows(
    rows: list[dict[str, Any]],
    *,
    sort_by: str,
    sort_dir: str | None,
) -> list[dict[str, Any]]:
    from app.services.display_enrichment import _calendar_sort_key

    direction = (sort_dir or "desc").lower()
    reverse = direction != "asc"
    field_map = {
        "updated_at": "updated_at",
        "poNo": "po_no",
        "outletName": "outlet_name",
        "paintColor": "paint_color",
        "itemName": "item_name",
        "lineId": "accurate_line_id",
        "qtyTarget": "qty_target",
        "shipDates": "ship_dates",
        "qtyAllocated": "display_qty_allocated",
        "qtyUnallocated": "display_qty_unallocated",
        "qtyPrinted": "display_qty_printed",
        "operators": "display_operator",
        "scheduleDates": "schedule_date",
    }
    key_field = field_map.get(sort_by, "updated_at")
    numeric = {
        "qty_target",
        "display_qty_allocated",
        "display_qty_unallocated",
        "display_qty_printed",
    }

    def sort_key(row: dict[str, Any]) -> tuple:
        if key_field == "ship_dates":
            dates = row.get("ship_dates") or []
            first = str(dates[0]) if dates else ""
            return (
                _calendar_sort_key(first),
                str(row.get("row_key") or ""),
            )
        if key_field == "schedule_date":
            return (
                _calendar_sort_key(str(row.get("schedule_date") or "")),
                str(row.get("row_key") or ""),
            )
        if key_field in numeric:
            return (
                float(row.get(key_field) or 0),
                str(row.get("row_key") or ""),
            )
        return (
            str(row.get(key_field) or ""),
            str(row.get("row_key") or ""),
        )

    return sorted(rows, key=sort_key, reverse=reverse)


def _overlay_board_row(
    state: dict[str, Any], skeleton: dict[str, Any]
) -> dict[str, Any]:
    """Baris tampilan di atas state item yang sama untuk modal."""
    from app.repositories.schedule_repository import STATUS_ACTIVE
    from app.repositories.settings_user_repository import USER_NAME_UNAVAILABLE

    item = dict(state)
    item["row_kind"] = skeleton["row_kind"]
    item["row_key"] = skeleton["row_key"]
    item["board_allocation_id"] = skeleton["board_allocation_id"]
    item["display_qty_allocated"] = float(skeleton["display_qty_allocated"])
    item["display_qty_unallocated"] = float(skeleton["display_qty_unallocated"])
    item["display_schedule_date"] = str(skeleton.get("schedule_date") or "")
    item["display_operator"] = str(skeleton.get("display_operator") or "")
    # Qty cetak sudah diisi sebelum sort; overlay hanya menyelaraskan label modal.
    item["display_qty_printed"] = float(skeleton.get("display_qty_printed") or 0)
    allocations = list(state.get("allocations") or [])
    if skeleton["row_kind"] == "allocation":
        aid = str(skeleton.get("board_allocation_id") or "")
        alloc = next(
            (a for a in allocations if str(a.get("allocation_id") or "") == aid),
            None,
        )
        if alloc is not None:
            # Sumber ledger halaman: printed_qty_for_allocation pada state.
            item["display_qty_printed"] = float(alloc.get("qty_printed") or 0)
            name = str(alloc.get("operator_display_name") or "").strip()
            item["display_operator"] = name or USER_NAME_UNAVAILABLE
            schedule_date = str(alloc.get("schedule_date") or "").strip()
            item["display_schedule_date"] = (
                schedule_date[:10] if len(schedule_date) >= 10 else schedule_date
            )
    else:
        active_printed = sum(
            float(a.get("qty_printed") or 0)
            for a in allocations
            if a.get("status") == STATUS_ACTIVE
        )
        line_printed = float(state.get("qty_printed") or 0)
        item["display_qty_printed"] = max(line_printed - active_printed, 0.0)
        item["display_operator"] = ""
        item["display_schedule_date"] = ""
        item["display_qty_allocated"] = 0.0
        item["display_qty_unallocated"] = float(skeleton["display_qty_unallocated"])
    return item


def build_accepted_schedule_board(
    db: Database,
    *,
    branch_ids: list[str] | set[str] | None = None,
    branch_scope: bool = False,
    q: str | None = None,
    page: int = 1,
    page_size: int = 100,
    column_filters: dict[str, list[str] | None] | None = None,
    sort_by: str | None = None,
    sort_dir: str | None = None,
) -> dict[str, Any]:
    """Board Jadwal: accepted-only + Cetak, filter/sort sebelum pagination, KPI global.

    Light rows di Python (bukan $facet BSON) agar aman dari batas dokumen agregasi.
    Enrich SJ penuh hanya untuk halaman; ship_dates batch dipakai bila filter/sort tanggal.
    """
    from app.repositories.po_repository import get_by_accurate_id, po_collection
    from app.services.display_enrichment import (
        list_active_delivery_notes_for_po,
        outlet_name_from_po,
        ship_dates_by_line_id,
    )
    from app.services.read_models import accepted_po_query

    page = max(1, int(page or 1))
    page_size = max(1, min(int(page_size or 100), 500))
    skip = (page - 1) * page_size

    query = accepted_po_query(
        branch_ids=branch_ids,
        branch_scope=branch_scope,
        q=None,
    )
    text = (q or "").strip()
    post_unwind: dict[str, Any] = {
        "header.items.process_kind": "Cetak",
        "header.items.accurate_line_id": {"$exists": True, "$nin": [None, ""]},
    }
    if text:
        safe = text.replace("\\", "\\\\")
        post_unwind = {
            "$and": [
                post_unwind,
                {
                    "$or": [
                        {"po_no": {"$regex": safe, "$options": "i"}},
                        {"header.customer": {"$regex": safe, "$options": "i"}},
                        {"accurate_id": {"$regex": safe, "$options": "i"}},
                        {"header.items.item_name": {"$regex": safe, "$options": "i"}},
                        {"header.items.item_code": {"$regex": safe, "$options": "i"}},
                        {"header.items.color": {"$regex": safe, "$options": "i"}},
                        {
                            "header.items.accurate_line_id": {
                                "$regex": safe,
                                "$options": "i",
                            }
                        },
                    ]
                },
            ]
        }

    pipeline: list[dict[str, Any]] = [
        {"$match": query},
        {
            "$project": {
                "_id": 0,
                "accurate_id": 1,
                "po_no": 1,
                "updated_at": 1,
                "header.customer": 1,
                "header.items": 1,
            }
        },
        {"$unwind": "$header.items"},
        {"$match": post_unwind},
        {
            "$project": {
                "accurate_po_id": {"$toString": "$accurate_id"},
                "accurate_line_id": {"$toString": "$header.items.accurate_line_id"},
                "qty_target": {
                    "$convert": {
                        "input": "$header.items.qty",
                        "to": "double",
                        "onError": 0,
                        "onNull": 0,
                    }
                },
                "po_no": {"$ifNull": ["$po_no", ""]},
                "outlet_name": {"$ifNull": ["$header.customer", ""]},
                "paint_color": {"$ifNull": ["$header.items.color", ""]},
                "item_name": {"$ifNull": ["$header.items.item_name", ""]},
                "item_code": {"$ifNull": ["$header.items.item_code", ""]},
                "updated_at": 1,
            }
        },
    ]

    light_rows = list(po_collection(db).aggregate(pipeline))
    # Batch SJ sekali untuk facet tanggal + filter/sort shipDates (bukan per line).
    if light_rows:
        _attach_ship_dates_to_light_rows(db, light_rows)

    # Checklist header dari scope q (sebelum filter kolom) agar opsi tidak hilang.
    facets = _facets_from_light_rows(light_rows)
    allocs_by_pair = _load_active_allocs_for_pairs(db, light_rows)
    printed_by_alloc, printed_by_pair = _printed_qty_maps(db, light_rows)
    operator_emails = {
        str(alloc.get("operator_email") or "")
        for allocs in allocs_by_pair.values()
        for alloc in allocs
    }
    operator_labels = _active_operator_labels(db, operator_emails)
    expanded_for_facets = _expand_board_rows(
        light_rows,
        allocs_by_pair,
        operator_labels,
        printed_by_alloc=printed_by_alloc,
        printed_by_pair=printed_by_pair,
    )
    facets["operators"] = sorted(
        {
            str(r.get("display_operator") or "")
            for r in expanded_for_facets
            if str(r.get("display_operator") or "")
        }
    )
    facets["scheduleDates"] = sorted(
        {
            str(r.get("schedule_date") or "")
            for r in expanded_for_facets
            if str(r.get("schedule_date") or "")
        }
    )

    item_filters, row_filters = _split_board_filters(column_filters)
    filtered = _apply_column_filters(light_rows, item_filters)
    # KPI tetap grain item setelah filter item. Filter operator/tanggal hanya
    # memotong baris tampilan — tidak mendefinisikan ulang KPI per alokasi.
    kpi = _board_kpi_from_light_rows(db, filtered)
    display_rows = _expand_board_rows(
        filtered,
        allocs_by_pair,
        operator_labels,
        printed_by_alloc=printed_by_alloc,
        printed_by_pair=printed_by_pair,
    )
    display_rows = _apply_display_row_filters(display_rows, row_filters)
    if sort_by:
        sorted_rows = _sort_display_rows(
            display_rows, sort_by=sort_by, sort_dir=sort_dir or "desc"
        )
        reported_sort = sort_by
    else:
        sorted_rows = _sort_board_rows_default(display_rows)
        reported_sort = "schedule_date"

    total_rows = len(sorted_rows)
    total_pages = max(1, (total_rows + page_size - 1) // page_size) if total_rows else 1
    page_keys = sorted_rows[skip : skip + page_size]
    if total_rows == 0:
        total_pages = 1
        page_keys = []
    elif page > total_pages:
        page_keys = []

    page_po_ids = list(dict.fromkeys(str(r["accurate_po_id"]) for r in page_keys))
    po_by_id: dict[str, dict[str, Any]] = {}
    dates_by_po: dict[str, dict[str, list[str]]] = {}
    for po_id in page_po_ids:
        doc = get_by_accurate_id(db, po_id)
        if doc is None:
            continue
        po_by_id[po_id] = doc
        notes = list_active_delivery_notes_for_po(db, po_id)
        dates_by_po[po_id] = ship_dates_by_line_id(notes)

    line_states: dict[tuple[str, str], dict[str, Any] | None] = {}
    items: list[dict[str, Any]] = []
    for key in page_keys:
        po_id = str(key["accurate_po_id"])
        line_id = str(key["accurate_line_id"])
        pair = (po_id, line_id)
        if pair not in line_states:
            po_doc = po_by_id.get(po_id)
            if po_doc is None:
                line_states[pair] = None
            else:
                line_states[pair] = line_schedule_state(
                    db,
                    po_doc,
                    line_id,
                    outlet_name=outlet_name_from_po(po_doc),
                    ship_dates=dates_by_po.get(po_id, {}).get(line_id, []),
                )
        state = line_states[pair]
        if state is None:
            continue
        items.append(_overlay_board_row(state, key))

    return {
        "items": items,
        "total": total_rows,
        "total_rows": total_rows,
        "page": page,
        "pageSize": page_size,
        "total_pages": total_pages,
        "po_count": len({str(r["accurate_po_id"]) for r in filtered}),
        "accepted_only": True,
        "source": "mongodb",
        "kpi": kpi,
        "filter_facets": facets,
        "sort_by": reported_sort,
        "sort_dir": (sort_dir or "desc").lower(),
    }


def line_schedule_state(
    db: Database,
    po_doc: dict[str, Any],
    accurate_line_id: str,
    *,
    outlet_name: str | None = None,
    ship_dates: list[str] | None = None,
) -> dict[str, Any]:
    accurate_po_id = str(po_doc.get("accurate_id") or "")
    line = _line_from_po(po_doc, accurate_line_id)
    # Isolasi PO+line — jangan mencampur alokasi PO lain dengan line_id sama.
    allocations = schedules.list_allocations(
        db,
        accurate_line_id=accurate_line_id,
        accurate_po_id=accurate_po_id,
        include_released=True,
    )
    from app.repositories import settings_user_repository as users

    allocated = schedules.active_allocated_qty(
        db, accurate_line_id, accurate_po_id=accurate_po_id
    )
    qty_target = float(line.get("qty") or 0)
    from app.services.production_service import screen_confirmed_qty

    for alloc in allocations:
        printed = printed_qty_for_allocation(
            db,
            accurate_po_id=accurate_po_id,
            accurate_line_id=accurate_line_id,
            allocation_id=alloc["allocation_id"],
        )
        alloc["qty_printed"] = printed
        # Jangan isi default palsu bila field opsional absen pada record lama.
        if "print_color" not in alloc:
            alloc["print_color"] = None
        if "screen_kind" not in alloc:
            alloc["screen_kind"] = None
        op = users.find_active_operator_by_email(
            db, str(alloc.get("operator_email") or "")
        )
        email = str(alloc.get("operator_email") or "")
        if op is not None:
            alloc["operator_display_name"] = users.operator_display_label(
                op.get("display_name"), str(op.get("email") or email)
            )
        else:
            alloc["operator_display_name"] = None
        alloc_qty = float(alloc.get("qty") or 0)
        others = (
            max(allocated - alloc_qty, 0.0)
            if alloc.get("status") == schedules.STATUS_ACTIVE
            else allocated
        )
        # Floor = max(cetak allocation ini, screen allocation ini); ceiling = sisa kapasitas PO.
        screened = screen_confirmed_qty(db, alloc)
        revise_min = max(printed, screened)
        revise_max = max(qty_target - others, revise_min)
        can_revise = (
            alloc.get("status") == schedules.STATUS_ACTIVE and revise_max >= revise_min
        )
        alloc["qty_revise_min"] = revise_min
        alloc["qty_revise_max"] = revise_max
        alloc["can_revise"] = can_revise
    from app.repositories import product_master_repository as products

    item_code = str(line.get("item_code") or "")
    from app.services.display_enrichment import (
        outlet_name_from_po,
        paint_color_from_line,
    )

    resolved_outlet = (
        outlet_name
        if outlet_name is not None
        else outlet_name_from_po(po_doc)
    )
    return {
        "accurate_po_id": accurate_po_id,
        "po_no": po_doc.get("po_no"),
        "accurate_line_id": accurate_line_id,
        "item_code": item_code,
        "item_name": line.get("item_name"),
        "process_kind": line.get("process_kind"),
        "outlet_name": resolved_outlet or "",
        "paint_color": paint_color_from_line(line),
        "ship_dates": list(ship_dates) if ship_dates is not None else [],
        "qty_target": qty_target,
        "qty_allocated": allocated,
        "qty_unallocated": max(qty_target - allocated, 0),
        "qty_printed": printed_qty_for_line(
            db, accurate_po_id=accurate_po_id, accurate_line_id=accurate_line_id
        ),
        # Ukuran screen dari Master Produk (bukan DEMO Kecil/Besar).
        "screen_size": products.screen_size_for_item(db, item_code),
        "allocations": allocations,
        "gates": gates.get_gates(db, accurate_po_id),
        "scheduling_unlocked": gates.both_gates_open(db, accurate_po_id),
    }


def create_allocations(
    db: Database,
    user: dict[str, Any],
    *,
    po_doc: dict[str, Any],
    accurate_line_id: str,
    allocations: list[dict[str, Any]],
    idempotency_key: str,
    schedule_date: str | None = None,
) -> dict[str, Any]:
    """Konfirmasi jadwal: bagi Qty item line ke satu/beberapa operator."""
    from app.services.po_acceptance import PoAcceptanceError, require_po_accepted
    from app.services.po_repair_maintenance import WriterFence, po_repair_writer_section

    with po_repair_writer_section(db) as fence:
        try:
            require_po_accepted(po_doc)
        except PoAcceptanceError as exc:
            raise ScheduleGateError(str(exc)) from exc

        return _create_allocations_under_writer_lease(
            db,
            user,
            po_doc=po_doc,
            accurate_line_id=accurate_line_id,
            allocations=allocations,
            idempotency_key=idempotency_key,
            schedule_date=schedule_date,
            writer_fence=fence,
        )


def _create_allocations_under_writer_lease(
    db: Database,
    user: dict[str, Any],
    *,
    po_doc: dict[str, Any],
    accurate_line_id: str,
    allocations: list[dict[str, Any]],
    idempotency_key: str,
    schedule_date: str | None = None,
    writer_fence: WriterFence,
) -> dict[str, Any]:
    writer_fence.assert_valid(db)
    require_action(db, user, task_type="penjadwalan", action="confirm")
    if not idempotency_key.strip():
        raise ValueError("idempotency_key wajib diisi.")

    cached = schedules.recall_command(db, idempotency_key.strip())
    if cached is not None:
        return {**cached, "duplicate": True}

    accurate_po_id = str(po_doc.get("accurate_id") or "")
    if not gates.both_gates_open(db, accurate_po_id):
        current = gates.get_gates(db, accurate_po_id)
        raise ScheduleGateError(
            "Penjadwalan terkunci: Gate Design "
            f"{current['design']['state']} / Gate Payment {current['payment']['state']}."
        )

    line = _line_from_po(po_doc, accurate_line_id)
    if str(line.get("process_kind")) != "Cetak":
        raise ScheduleQuantityError("Item Non-Cetak tidak melewati penjadwalan.")

    qty_target = float(line.get("qty") or 0)
    requested = sum(float(a.get("qty") or 0) for a in allocations)
    if requested <= 0:
        raise ScheduleQuantityError("Qty alokasi harus lebih besar dari nol.")
    # Kapasitas item milik PO ini saja — jangan mencampur PO lain dengan line_id sama.
    already = schedules.active_allocated_qty(
        db, accurate_line_id, accurate_po_id=accurate_po_id
    )
    if already + requested > qty_target:
        raise ScheduleQuantityError(
            f"Total alokasi {already + requested:g} melampaui Qty item line {qty_target:g}."
        )

    # Fail-closed Master SEBELUM mutasi alokasi — cegah alokasi tanpa follow-up.
    master.require_task_type_assigned_role(db, "persiapan-cup")
    master.require_task_type_assigned_role(db, "screen")
    master.require_task_type_assigned_role(db, "konfirmasi-sample")

    actor = str(user.get("email_normalized") or "")
    # Tanggal kerja sebagai string kalender YYYY-MM-DD — tanpa geser timezone.
    sched_date = (schedule_date or date.today().isoformat()).strip()
    if len(sched_date) >= 10:
        sched_date = sched_date[:10]
    from app.repositories import settings_user_repository as users
    from app.services.object_auth import object_branch_code
    from app.services.po_repair_maintenance import mutate_under_writer_fence

    pending: list[dict[str, Any]] = []
    for entry in allocations:
        operator = str(entry.get("operator_email") or "").strip()
        qty = float(entry.get("qty") or 0)
        if not operator:
            raise ScheduleQuantityError("Setiap alokasi wajib memiliki operator.")
        if qty <= 0:
            raise ScheduleQuantityError("Qty alokasi harus lebih besar dari nol.")

        print_color_raw = entry.get("print_color")
        print_color: str | None = None
        if print_color_raw is not None and str(print_color_raw).strip():
            print_color = str(print_color_raw).strip()[:100]

        screen_kind_raw = entry.get("screen_kind")
        screen_kind: str | None = None
        if screen_kind_raw is not None and str(screen_kind_raw).strip():
            screen_kind = str(screen_kind_raw).strip()
            if screen_kind not in SCREEN_KIND_VALUES:
                raise ScheduleQuantityError(
                    "Jenis screen alokasi harus Besar atau Kecil "
                    "(terpisah dari ukuran screen Master Produk)."
                )

        # Alokasi baru: wajib Operator aktif di Master Pengguna (email identifier).
        # Alokasi historis tetap terbaca meski operator sudah tidak memenuhi kontrak.
        master_op = users.find_active_operator_by_email(db, operator)
        if master_op is None:
            raise ScheduleQuantityError(
                "Operator harus pengguna aktif ber-peran Operator di Master Pengguna."
            )
        operator = str(master_op["email"])
        if not operator:
            raise ScheduleQuantityError(
                "Operator Master tidak memiliki identifier email sah."
            )

        pending.append(
            {
                "operator_email": operator,
                "qty": qty,
                "print_color": print_color,
                "screen_kind": screen_kind,
            }
        )

    # ID di luar txn: next_sequence berbasis count tidak melihat insert uncommitted.
    base_seq = schedules.next_sequence(db, accurate_line_id)
    for i, item in enumerate(pending):
        item["allocation_id"] = build_allocation_id(accurate_line_id, base_seq + i)

    branch_code = object_branch_code(po_doc)
    po_no = str(po_doc.get("po_no") or "")
    item_code = str(line.get("item_code") or "")

    def _write_allocations(session: Any) -> list[dict[str, Any]]:
        # Guard line_id + recek kapasitas PO+line di dalam txn (tanpa migrasi indeks).
        schedules.touch_line_guard(db, accurate_line_id, session=session)
        live_already = schedules.active_allocated_qty(
            db,
            accurate_line_id,
            accurate_po_id=accurate_po_id,
            session=session,
        )
        if live_already + requested > qty_target:
            raise ScheduleQuantityError(
                f"Total alokasi {live_already + requested:g} melampaui "
                f"Qty item line {qty_target:g}."
            )
        out: list[dict[str, Any]] = []
        for item in pending:
            out.append(
                schedules.insert_allocation(
                    db,
                    allocation_id=item["allocation_id"],
                    accurate_po_id=accurate_po_id,
                    po_no=po_no,
                    accurate_line_id=accurate_line_id,
                    item_code=item_code,
                    operator_email=item["operator_email"],
                    qty=item["qty"],
                    schedule_date=sched_date,
                    created_by=actor,
                    print_color=item["print_color"],
                    screen_kind=item["screen_kind"],
                    branch_code=branch_code,
                    session=session,
                )
            )
        return out

    created = mutate_under_writer_fence(db, writer_fence, _write_allocations)

    def _write_followups(session: Any) -> list[str]:
        keys = _create_follow_up_tasks(
            db, po_doc, line, created, session=session
        )
        _mark_scheduling_task(
            db, accurate_po_id, accurate_line_id, requested, session=session
        )
        return keys

    follow_ups = mutate_under_writer_fence(db, writer_fence, _write_followups)

    append_audit_event(
        db,
        action="schedule.allocations.create",
        actor_email=actor,
        target_email=None,
        detail={
            "accurate_po_id": accurate_po_id,
            "accurate_line_id": accurate_line_id,
            "allocation_ids": [a["allocation_id"] for a in created],
            "qty_total": requested,
        },
    )

    result = {
        "allocations": created,
        "follow_up_task_keys": follow_ups,
        "duplicate": False,
    }
    schedules.remember_command(db, idempotency_key=idempotency_key.strip(), result=result)
    return result


def _create_follow_up_tasks(
    db: Database,
    po_doc: dict[str, Any],
    line: dict[str, Any],
    created: list[dict[str, Any]],
    *,
    session: Any | None = None,
) -> list[str]:
    """Persiapan Helper (per item line) dan Screen (per alokasi) berjalan paralel.

    Konfirmasi keduanya baru dilengkapi pada Checkpoint D.
    """
    # Fail-closed Master sebelum membuat tugas turunan (tanpa seed/fallback).
    prep_role = master.require_task_type_assigned_role(db, "persiapan-cup")
    screen_role = master.require_task_type_assigned_role(db, "screen")
    sample_role = master.require_task_type_assigned_role(db, "konfirmasi-sample")

    accurate_po_id = str(po_doc.get("accurate_id") or "")
    po_no = str(po_doc.get("po_no") or "")
    line_id = str(line.get("accurate_line_id") or "")
    keys: list[str] = []

    prep = tasks.upsert_task(
        db,
        task_type="persiapan-cup",
        scope="po_line",
        assigned_role=prep_role,
        ref=TaskRef(
            accurate_po_id=accurate_po_id,
            po_no=po_no,
            accurate_line_id=line_id,
            item_code=str(line.get("item_code") or ""),
            process_kind="Cetak",
        ),
        qty_target=float(line.get("qty") or 0),
        label="Persiapan Cup",
        context={"item_name": line.get("item_name")},
        session=session,
    )
    keys.append(prep["task_key"])

    for alloc in created:
        alloc_ref = TaskRef(
            accurate_po_id=accurate_po_id,
            po_no=po_no,
            accurate_line_id=line_id,
            item_code=str(line.get("item_code") or ""),
            allocation_id=alloc["allocation_id"],
        )
        screen = tasks.upsert_task(
            db,
            task_type="screen",
            scope="po_line_allocation",
            assigned_role=screen_role,
            ref=alloc_ref,
            label="Screen",
            # Qty Screen diinput manual — tidak set qty_target (= tidak cap ke jadwal).
            context={
                "operator_email": alloc["operator_email"],
                "qty_alokasi": alloc["qty"],
                "item_name": line.get("item_name"),
            },
            session=session,
        )
        keys.append(screen["task_key"])

        sample = tasks.upsert_task(
            db,
            task_type="konfirmasi-sample",
            scope="po_line_allocation",
            assigned_role=sample_role,
            ref=alloc_ref,
            label="Konfirmasi Sampel",
            context={
                "operator_email": alloc["operator_email"],
                "qty_alokasi": alloc["qty"],
                "display_kind": "perlu-sampel",
            },
            session=session,
        )
        keys.append(sample["task_key"])
    return keys


def _mark_scheduling_task(
    db: Database,
    accurate_po_id: str,
    accurate_line_id: str,
    qty: float,
    *,
    session: Any | None = None,
) -> None:
    key = build_task_key(
        "penjadwalan",
        "po_line",
        TaskRef(accurate_po_id=accurate_po_id, accurate_line_id=accurate_line_id),
    )
    task = tasks.get_task(db, key, session=session)
    if task is None:
        return
    allocated = schedules.active_allocated_qty(
        db,
        accurate_line_id,
        accurate_po_id=accurate_po_id,
        session=session,
    )
    target = float(task.get("qty_target") or 0)
    status = (
        tasks.TASK_STATUS_DONE
        if target and allocated >= target
        else tasks.TASK_STATUS_PARTIAL
    )
    tasks.tasks_collection(db).update_one(
        {"task_key": key},
        {"$set": {"qty_confirmed": allocated, "status": status}},
        session=session,
    )


def revise_allocation_qty(
    db: Database,
    user: dict[str, Any],
    *,
    po_doc: dict[str, Any],
    allocation_id: str,
    qty: float,
    reason: str,
) -> dict[str, Any]:
    """Revisi Qty alokasi — boleh meski sudah ada cetak, selama >= Qty cetak & <= kapasitas PO.

    Mutasi alokasi + sync target cetak + kapasitas line berjalan dalam satu
    transaksi replica set agar tidak commit state invalid terhadap print konkuren
    atau revisi alokasi lain pada item yang sama.
    """
    from app.services.po_repair_maintenance import WriterFence, po_repair_writer_section

    with po_repair_writer_section(db) as fence:
        return _revise_allocation_qty_under_writer_lease(
            db,
            user,
            po_doc=po_doc,
            allocation_id=allocation_id,
            qty=qty,
            reason=reason,
            writer_fence=fence,
        )


def _revise_allocation_qty_under_writer_lease(
    db: Database,
    user: dict[str, Any],
    *,
    po_doc: dict[str, Any],
    allocation_id: str,
    qty: float,
    reason: str,
    writer_fence: WriterFence,
) -> dict[str, Any]:
    writer_fence.assert_valid(db)
    require_action(db, user, task_type="penjadwalan", action="edit")
    if qty < 0:
        raise ScheduleQuantityError("Qty alokasi tidak boleh negatif.")
    # Semantik Qty alokasi: bilangan bulat nonnegatif (tolak pecahan).
    if float(qty) != float(int(qty)):
        raise ScheduleQuantityError("Qty alokasi harus bilangan bulat.")
    qty = float(int(qty))
    if not reason.strip():
        raise ValueError("Alasan revisi wajib diisi.")

    alloc = schedules.get_allocation(db, allocation_id)
    if alloc is None:
        raise LookupError(f"Alokasi tidak ditemukan: {allocation_id}")
    if alloc.get("status") != schedules.STATUS_ACTIVE and qty > 0:
        # Qty > 0 pada alokasi released tidak diizinkan lewat jalur revisi biasa.
        if alloc.get("status") == schedules.STATUS_RELEASED:
            raise ScheduleQuantityError("Alokasi tidak aktif tidak dapat direvisi.")

    # Ownership otoritatif dari dokumen alokasi — jangan percaya PO dari klien.
    accurate_po_id = str(alloc["accurate_po_id"])
    line_id = str(alloc["accurate_line_id"])
    expected_qty = float(alloc["qty"])
    po_accurate_id = str(po_doc.get("accurate_id") or "")
    if not po_accurate_id or po_accurate_id != accurate_po_id:
        raise LookupError(
            f"Alokasi {allocation_id} tidak milik PO {po_accurate_id or '(kosong)'}."
        )

    printed = printed_qty_for_allocation(
        db,
        accurate_po_id=accurate_po_id,
        accurate_line_id=line_id,
        allocation_id=allocation_id,
    )
    if qty < printed:
        raise AllocationBelowConfirmedPrintError()

    # Screen per-alokasi: jangan biarkan Qty di bawah progres Screen tanpa aturan bisnis pindah ledger.
    from app.services.production_service import print_task_key, screen_confirmed_qty

    screened = screen_confirmed_qty(db, alloc)
    if qty < screened:
        raise AllocationDownstreamConflictError(
            "Qty alokasi tidak boleh lebih kecil dari Qty Screen yang sudah dikonfirmasi "
            f"({screened:g}) untuk alokasi ini."
        )

    line = _line_from_po(po_doc, line_id)
    qty_target = float(line.get("qty") or 0)
    others = (
        schedules.active_allocated_qty(
            db, line_id, accurate_po_id=accurate_po_id
        )
        - expected_qty
    )
    if others < 0:
        others = 0.0
    if others + qty > qty_target:
        raise ScheduleQuantityError(
            f"Total alokasi {others + qty:g} melampaui Qty item line {qty_target:g}."
        )

    actor = str(user.get("email_normalized") or "")
    reason_s = reason.strip()
    print_key = print_task_key(alloc)

    def _operation(session: Any) -> dict[str, Any]:
        writer_fence.assert_valid(db, session=session)
        # Guard tetap line_id: serialisasi konservatif tanpa migrasi indeks.
        schedules.touch_line_guard(db, line_id, session=session)
        live = schedules.get_allocation(db, allocation_id, session=session)
        if live is None:
            raise LookupError(f"Alokasi tidak ditemukan: {allocation_id}")
        if str(live.get("accurate_po_id") or "") != accurate_po_id:
            raise LookupError(
                f"Alokasi {allocation_id} tidak milik PO {accurate_po_id}."
            )
        if float(live["qty"]) != expected_qty:
            raise AllocationConcurrencyError(
                "Alokasi berubah oleh proses lain — muat ulang lalu coba revisi lagi."
            )

        print_task = tasks.get_task(db, print_key, session=session)
        printed_now = float((print_task or {}).get("qty_confirmed") or 0)
        if qty < printed_now:
            raise AllocationBelowConfirmedPrintError()

        total_others = (
            schedules.active_allocated_qty(
                db, line_id, accurate_po_id=accurate_po_id, session=session
            )
            - expected_qty
        )
        if total_others < 0:
            total_others = 0.0
        if total_others + qty > qty_target:
            raise ScheduleQuantityError(
                f"Total alokasi {total_others + qty:g} melampaui Qty item line {qty_target:g}."
            )

        updated = schedules.update_allocation_qty(
            db,
            allocation_id=allocation_id,
            qty=qty,
            actor_email=actor,
            reason=reason_s,
            expected_qty=expected_qty,
            session=session,
        )
        if updated is None:
            raise AllocationConcurrencyError(
                "Alokasi berubah oleh proses lain — muat ulang lalu coba revisi lagi."
            )

        # Sinkronkan target cetak agar print konkuren tidak memakai stale qty_target.
        if print_task is not None:
            synced = tasks.tasks_collection(db).find_one_and_update(
                {
                    "task_key": print_key,
                    "$expr": {
                        "$lte": [{"$ifNull": ["$qty_confirmed", 0]}, qty]
                    },
                },
                {
                    "$set": {
                        "qty_target": qty,
                        "updated_at": datetime.now(timezone.utc),
                    }
                },
                session=session,
            )
            if synced is None:
                raise AllocationBelowConfirmedPrintError()

        final_total = schedules.active_allocated_qty(
            db, line_id, accurate_po_id=accurate_po_id, session=session
        )
        if final_total > qty_target:
            raise ScheduleQuantityError(
                f"Total alokasi {final_total:g} melampaui Qty item line {qty_target:g}."
            )
        return updated

    try:
        updated = tasks.run_in_transaction(db, _operation)
    except AllocationConcurrencyError:
        fresh = schedules.get_allocation(db, allocation_id)
        if fresh is None:
            raise LookupError(f"Alokasi tidak ditemukan: {allocation_id}") from None
        printed_now = printed_qty_for_allocation(
            db,
            accurate_po_id=accurate_po_id,
            accurate_line_id=line_id,
            allocation_id=allocation_id,
        )
        if qty < printed_now:
            raise AllocationBelowConfirmedPrintError() from None
        raise

    _mark_scheduling_task(db, accurate_po_id, line_id, qty)
    append_audit_event(
        db,
        action="schedule.allocation.revise",
        actor_email=actor,
        target_email=None,
        detail={
            "allocation_id": allocation_id,
            "accurate_po_id": accurate_po_id,
            "accurate_line_id": line_id,
            "qty_before": expected_qty,
            "qty_after": qty,
            "qty_printed": printed,
            "reason": reason_s,
        },
    )
    # Enrich response untuk konsumen UI.
    updated["qty_printed"] = printed_qty_for_allocation(
        db,
        accurate_po_id=accurate_po_id,
        accurate_line_id=line_id,
        allocation_id=allocation_id,
    )
    return updated


def scan_reschedule(
    db: Database,
    user: dict[str, Any],
    *,
    po_doc: dict[str, Any],
    as_of: str | None = None,
) -> dict[str, Any]:
    """Pergantian hari dengan Qty cetak kurang → satu tugas Penjadwalan Ulang."""
    from app.services.po_repair_maintenance import WriterFence, po_repair_writer_section

    with po_repair_writer_section(db) as fence:
        return _scan_reschedule_under_writer_lease(
            db, user, po_doc=po_doc, as_of=as_of, writer_fence=fence
        )


def _scan_reschedule_under_writer_lease(
    db: Database,
    user: dict[str, Any],
    *,
    po_doc: dict[str, Any],
    as_of: str | None = None,
    writer_fence: WriterFence,
) -> dict[str, Any]:
    from app.services.po_repair_maintenance import mutate_under_writer_fence

    require_action(db, user, task_type="penjadwalan-ulang", action="input")
    today = as_of or date.today().isoformat()
    accurate_po_id = str(po_doc.get("accurate_id") or "")
    header = po_doc.get("header") if isinstance(po_doc.get("header"), dict) else {}
    pending: list[dict[str, Any]] = []
    skipped: list[str] = []

    for line in header.get("items") or []:
        if not isinstance(line, dict) or line.get("process_kind") != "Cetak":
            continue
        line_id = str(line.get("accurate_line_id") or "")
        allocations = schedules.list_allocations(
            db,
            accurate_line_id=line_id,
            accurate_po_id=accurate_po_id,
            include_released=True,
        )
        stale = [a for a in allocations if str(a.get("schedule_date")) < today]
        if not stale:
            skipped.append(f"{line_id}:tidak-ada-jadwal-hari-sebelumnya")
            continue

        scheduled = sum(
            float(a["qty"]) for a in stale if a.get("status") == schedules.STATUS_ACTIVE
        )
        printed = printed_qty_for_line(
            db, accurate_po_id=accurate_po_id, accurate_line_id=line_id
        )
        shortfall = scheduled - printed
        if shortfall <= 0:
            skipped.append(f"{line_id}:tidak-ada-kekurangan")
            continue
        pending.append(
            {
                "line_id": line_id,
                "item_code": str(line.get("item_code") or ""),
                "shortfall": shortfall,
                "scheduled": scheduled,
                "printed": printed,
            }
        )

    def _write(session: Any) -> list[str]:
        created: list[str] = []
        reschedule_role = master.require_task_type_assigned_role(
            db, "penjadwalan-ulang"
        )
        for item in pending:
            task = tasks.upsert_task(
                db,
                task_type="penjadwalan-ulang",
                scope="po_line",
                assigned_role=reschedule_role,
                ref=TaskRef(
                    accurate_po_id=accurate_po_id,
                    po_no=str(po_doc.get("po_no") or ""),
                    accurate_line_id=item["line_id"],
                    item_code=item["item_code"],
                    process_kind="Cetak",
                ),
                qty_target=item["shortfall"],
                label="Penjadwalan Ulang",
                context={
                    "as_of": today,
                    "qty_scheduled": item["scheduled"],
                    "qty_printed": item["printed"],
                    "qty_shortfall": item["shortfall"],
                },
                session=session,
            )
            created.append(task["task_key"])
        return created

    created = (
        mutate_under_writer_fence(db, writer_fence, _write) if pending else []
    )

    if created:
        append_audit_event(
            db,
            action="schedule.reschedule.scan",
            actor_email=str(user.get("email_normalized") or ""),
            target_email=None,
            detail={"accurate_po_id": accurate_po_id, "as_of": today, "tasks": created},
        )
    return {"as_of": today, "created_task_keys": created, "skipped": skipped}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()

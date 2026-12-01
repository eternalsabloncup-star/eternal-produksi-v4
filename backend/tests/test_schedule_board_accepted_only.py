"""Jadwal Produksi board: accepted-only + pagination per PO-line Cetak + KPI global."""

from __future__ import annotations

import copy
from datetime import datetime, timezone

from fastapi.testclient import TestClient
from pymongo.database import Database

from app.auth.passwords import hash_password
from app.bootstrap import create_admin_user
from app.integrations.accurate.normalize import normalize_sales_order
from app.integrations.accurate.sample_payload import SAMPLE_SALES_ORDER_STRUCTURE
from app.models.user import normalize_email
from app.repositories.po_repository import get_by_accurate_id, upsert_sales_order
from app.services import scheduling_service
from app.services.po_acceptance import ACCEPTANCE_ACCEPTED, ACCEPTANCE_PENDING
from tests.po_accept_helpers import mark_po_accepted

PASSWORD = "password-kuat-123"
PO_ID = "95106"
LINE_PRINT = "106318"
LINE_NC = "106319"


def _login(client: TestClient, email: str) -> str:
    res = client.post("/api/auth/login", json={"email": email, "password": PASSWORD})
    assert res.status_code == 200, res.text
    return res.json()["csrf_token"]


def _seed_owner(db: Database) -> None:
    create_admin_user(
        db,
        email="owner@eternal.local",
        display_name="Owner",
        password=PASSWORD,
        allow_if_admin_exists=True,
    )


def _seed_po(db: Database, *, accurate_id: str = PO_ID) -> dict:
    payload = copy.deepcopy(SAMPLE_SALES_ORDER_STRUCTURE)
    payload["id"] = int(accurate_id) if str(accurate_id).isdigit() else accurate_id
    payload["number"] = f"PO/TEST/{accurate_id}"
    upsert_sales_order(db, normalize_sales_order(payload))
    return get_by_accurate_id(db, str(accurate_id))


def _set_acceptance(db: Database, accurate_id: str, status: str) -> None:
    db["accurate_sales_orders"].update_one(
        {"accurate_id": str(accurate_id)},
        {
            "$set": {
                "operational.acceptance.status": status,
                "operational.acceptance.accepted_by": "kp@eternal.local"
                if status == ACCEPTANCE_ACCEPTED
                else None,
            }
        },
    )


def _bulk_accepted_pos(
    db: Database,
    n: int,
    *,
    lines_per_po: int = 1,
    start: int = 200000,
    mixed_non_cetak: bool = False,
) -> None:
    docs: list[dict] = []
    for i in range(n):
        aid = str(start + i)
        items: list[dict] = []
        for j in range(lines_per_po):
            items.append(
                {
                    "accurate_line_id": f"{aid}-L{j}",
                    "item_code": f"CUP-{j}",
                    "item_name": f"Cup line {j}",
                    "qty": 100.0,
                    "unit": "PCS",
                    "process_kind": "Cetak",
                    "color": "PUTIH",
                }
            )
        if mixed_non_cetak:
            items.append(
                {
                    "accurate_line_id": f"{aid}-NC",
                    "item_code": "LID",
                    "item_name": "Lid Non-Cetak",
                    "qty": 50.0,
                    "unit": "PCS",
                    "process_kind": "Non-Cetak",
                    "color": "NATURAL",
                }
            )
        docs.append(
            {
                "accurate_id": aid,
                "po_no": f"PO/BULK/{aid}",
                "origin": "accurate",
                "updated_at": f"2026-11-{(i % 28) + 1:02d}T10:00:00Z",
                "header": {
                    "customer": f"Outlet {aid}",
                    "items": items,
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
    if docs:
        db["accurate_sales_orders"].insert_many(docs)


def test_board_shows_accepted_cetak_only(db: Database) -> None:
    _seed_po(db)
    mark_po_accepted(db)
    board = scheduling_service.build_accepted_schedule_board(db, page_size=100)
    assert board["accepted_only"] is True
    assert board["total"] >= 1
    assert all(l["process_kind"] == "Cetak" for l in board["items"])
    assert all(l["accurate_po_id"] == PO_ID for l in board["items"])
    assert LINE_PRINT in {l["accurate_line_id"] for l in board["items"]}
    assert LINE_NC not in {l["accurate_line_id"] for l in board["items"]}
    assert board["kpi"]["print_line_count"] == board["total"]
    assert "outlet_name" in board["items"][0]
    assert "paint_color" in board["items"][0]
    assert "ship_dates" in board["items"][0]


def test_board_hides_pending_rejected_and_missing(db: Database) -> None:
    _seed_po(db, accurate_id="90001")
    _set_acceptance(db, "90001", ACCEPTANCE_PENDING)
    _seed_po(db, accurate_id="90002")
    _set_acceptance(db, "90002", "rejected")
    _seed_po(db, accurate_id="90003")
    board = scheduling_service.build_accepted_schedule_board(db)
    ids = {l["accurate_po_id"] for l in board["items"]}
    assert "90001" not in ids
    assert "90002" not in ids
    assert "90003" not in ids
    assert board["total"] == 0


def test_board_accepted_non_cetak_only_hidden(db: Database) -> None:
    po = _seed_po(db, accurate_id="90010")
    mark_po_accepted(db, "90010")
    items = [
        i
        for i in (po["header"]["items"] or [])
        if i.get("process_kind") != "Cetak"
    ]
    assert items
    db["accurate_sales_orders"].update_one(
        {"accurate_id": "90010"},
        {"$set": {"header.items": items}},
    )
    board = scheduling_service.build_accepted_schedule_board(db)
    assert board["total"] == 0


def test_board_mixed_po_only_cetak_lines(db: Database) -> None:
    _seed_po(db)
    mark_po_accepted(db)
    board = scheduling_service.build_accepted_schedule_board(db)
    assert {l["process_kind"] for l in board["items"]} == {"Cetak"}


def test_board_pagination_population_not_inbox_mixed(db: Database) -> None:
    for i, pid in enumerate(("91001", "91002", "91003")):
        _seed_po(db, accurate_id=pid)
        _set_acceptance(db, pid, ACCEPTANCE_PENDING)
        db["accurate_sales_orders"].update_one(
            {"accurate_id": pid},
            {"$set": {"updated_at": f"2026-11-2{i}T12:00:00Z"}},
        )
    _seed_po(db, accurate_id="91099")
    mark_po_accepted(db, "91099")
    db["accurate_sales_orders"].update_one(
        {"accurate_id": "91099"},
        {"$set": {"updated_at": "2026-11-01T12:00:00Z"}},
    )
    board = scheduling_service.build_accepted_schedule_board(db)
    ids = {l["accurate_po_id"] for l in board["items"]}
    assert "91099" in ids
    assert "91001" not in ids


def test_detail_rejects_non_accepted(
    app_client: TestClient, db: Database
) -> None:
    _seed_po(db)
    _set_acceptance(db, PO_ID, ACCEPTANCE_PENDING)
    _seed_owner(db)
    _login(app_client, "owner@eternal.local")
    res = app_client.get(f"/api/scheduling/{PO_ID}")
    assert res.status_code == 409


def test_board_http_accepted_only(app_client: TestClient, db: Database) -> None:
    _seed_po(db, accurate_id="92001")
    _set_acceptance(db, "92001", ACCEPTANCE_PENDING)
    _seed_po(db, accurate_id="92002")
    mark_po_accepted(db, "92002")
    _seed_owner(db)
    _login(app_client, "owner@eternal.local")
    res = app_client.get("/api/scheduling/board")
    assert res.status_code == 200
    body = res.json()
    assert body["accepted_only"] is True
    ids = {l["accurate_po_id"] for l in body["items"]}
    assert "92002" in ids
    assert "92001" not in ids
    assert body["kpi"]["print_line_count"] == body["total"]
    assert body["page"] == 1
    assert body["pageSize"] == 100


def test_board_branch_isolation(app_client: TestClient, db: Database) -> None:
    _seed_po(db, accurate_id="93001")
    _set_acceptance(db, "93001", ACCEPTANCE_ACCEPTED)
    db["accurate_sales_orders"].update_one(
        {"accurate_id": "93001"}, {"$set": {"branch_id": "BR-A"}}
    )
    _seed_po(db, accurate_id="93002")
    _set_acceptance(db, "93002", ACCEPTANCE_ACCEPTED)
    db["accurate_sales_orders"].update_one(
        {"accurate_id": "93002"}, {"$set": {"branch_id": "BR-B"}}
    )
    db["users"].insert_one(
        {
            "email_normalized": normalize_email("branch@eternal.local"),
            "display_name": "Branch User",
            "password_hash": hash_password(PASSWORD),
            "role": "user",
            "operational_role": "production-head",
            "is_active": True,
            "branch_ids": ["BR-A"],
        }
    )
    _login(app_client, "branch@eternal.local")
    res = app_client.get("/api/scheduling/board")
    assert res.status_code == 200
    ids = {l["accurate_po_id"] for l in res.json()["items"]}
    assert "93001" in ids
    assert "93002" not in ids


def test_board_zero_and_one(db: Database) -> None:
    empty = scheduling_service.build_accepted_schedule_board(db)
    assert empty["total"] == 0
    assert empty["kpi"]["print_line_count"] == 0
    assert empty["items"] == []
    assert empty["total_pages"] == 1

    _bulk_accepted_pos(db, 1, start=300000)
    one = scheduling_service.build_accepted_schedule_board(db, page_size=100)
    assert one["total"] == 1
    assert len(one["items"]) == 1
    assert one["kpi"]["total_qty_so"] == 100.0


def test_board_no_500_cap_501_and_750(db: Database) -> None:
    _bulk_accepted_pos(db, 501, start=310000)
    board_501 = scheduling_service.build_accepted_schedule_board(
        db, page=1, page_size=100
    )
    assert board_501["total"] == 501
    assert board_501["kpi"]["print_line_count"] == 501
    assert board_501["total_pages"] == 6
    assert len(board_501["items"]) == 100

    # Semua baris terjangkau tanpa cap PO.
    seen: set[str] = set()
    for p in range(1, board_501["total_pages"] + 1):
        page = scheduling_service.build_accepted_schedule_board(
            db, page=p, page_size=100
        )
        assert page["kpi"] == board_501["kpi"]  # KPI global stabil antar halaman
        for row in page["items"]:
            key = f"{row['accurate_po_id']}:{row['accurate_line_id']}"
            assert key not in seen
            seen.add(key)
    assert len(seen) == 501

    _bulk_accepted_pos(db, 249, start=310000 + 501)  # total 750
    board_750 = scheduling_service.build_accepted_schedule_board(
        db, page=1, page_size=100
    )
    assert board_750["total"] == 750
    assert board_750["kpi"]["print_line_count"] == 750
    assert board_750["kpi"]["total_qty_so"] == 750 * 100.0
    last = scheduling_service.build_accepted_schedule_board(
        db, page=board_750["total_pages"], page_size=100
    )
    assert last["kpi"] == board_750["kpi"]
    assert len(last["items"]) == 50  # 750 % 100


def test_board_multi_line_and_mixed_non_cetak(db: Database) -> None:
    _bulk_accepted_pos(db, 100, start=320000, lines_per_po=2, mixed_non_cetak=True)
    board = scheduling_service.build_accepted_schedule_board(
        db, page=1, page_size=200
    )
    # 100 PO × 2 Cetak — Non-Cetak tidak dihitung.
    assert board["total"] == 200
    assert board["kpi"]["print_line_count"] == 200
    assert board["kpi"]["total_qty_so"] == 200 * 100.0
    assert all(r["process_kind"] == "Cetak" for r in board["items"])


def test_board_page_out_of_range(db: Database) -> None:
    _bulk_accepted_pos(db, 5, start=330000)
    board = scheduling_service.build_accepted_schedule_board(
        db, page=99, page_size=100
    )
    assert board["total"] == 5
    assert board["items"] == []
    assert board["kpi"]["print_line_count"] == 5


def test_board_search_before_pagination(db: Database) -> None:
    _bulk_accepted_pos(db, 50, start=340000)
    # Override satu PO agar match q unik.
    db["accurate_sales_orders"].update_one(
        {"accurate_id": "340010"},
        {"$set": {"po_no": "PO/UNIQUE-SEARCH/ZZZ", "header.customer": "Outlet ZZZ"}},
    )
    board = scheduling_service.build_accepted_schedule_board(
        db, q="UNIQUE-SEARCH", page=1, page_size=10
    )
    assert board["total"] == 1
    assert board["items"][0]["po_no"] == "PO/UNIQUE-SEARCH/ZZZ"
    assert board["kpi"]["print_line_count"] == 1


def test_board_header_filter_and_sort_across_pages(db: Database) -> None:
    """Filter/sort server sebelum skip/limit — melewati batas halaman."""
    _bulk_accepted_pos(db, 120, start=350000)
    for aid, color in (("350005", "Merah"), ("350090", "Biru")):
        doc = db["accurate_sales_orders"].find_one({"accurate_id": aid})
        assert doc is not None
        items = list(doc["header"]["items"])
        items[0] = {**items[0], "color": color}
        db["accurate_sales_orders"].update_one(
            {"accurate_id": aid},
            {"$set": {"header.customer": "Outlet Alpha", "header.items": items}},
        )

    filtered = scheduling_service.build_accepted_schedule_board(
        db,
        page=1,
        page_size=10,
        column_filters={"outletName": ["Outlet Alpha"]},
        sort_by="paintColor",
        sort_dir="asc",
    )
    assert filtered["total"] == 2
    assert filtered["kpi"]["print_line_count"] == 2
    assert len(filtered["items"]) == 2
    assert filtered["items"][0]["paint_color"] == "Biru"
    assert filtered["items"][1]["paint_color"] == "Merah"
    assert "Outlet Alpha" in filtered["filter_facets"]["outletName"]

    # Reset filter → dataset penuh kembali.
    reset = scheduling_service.build_accepted_schedule_board(
        db, page=1, page_size=10
    )
    assert reset["total"] == 120
    assert reset["kpi"]["print_line_count"] == 120


def test_board_filter_empty_selection(db: Database) -> None:
    _bulk_accepted_pos(db, 5, start=360000)
    board = scheduling_service.build_accepted_schedule_board(
        db, column_filters={"outletName": []}
    )
    assert board["total"] == 0
    assert board["items"] == []
    assert board["kpi"]["print_line_count"] == 0


def test_board_kpi_allocation_uses_po_line_composite(db: Database) -> None:
    """KPI alokasi/cetak tidak mencampur accurate_line_id lintas PO."""
    from app.repositories.schedule_repository import insert_allocation

    _bulk_accepted_pos(db, 2, start=370000)
    # Samakan line id antar PO agar regresi key non-komposit terlihat.
    for aid in ("370000", "370001"):
        doc = db["accurate_sales_orders"].find_one({"accurate_id": aid})
        assert doc is not None
        items = list(doc["header"]["items"])
        items[0] = {**items[0], "accurate_line_id": "SHARED-LINE"}
        db["accurate_sales_orders"].update_one(
            {"accurate_id": aid},
            {"$set": {"header.items": items}},
        )

    insert_allocation(
        db,
        allocation_id="alloc-kpi-370000",
        accurate_po_id="370000",
        po_no="PO/BULK/370000",
        accurate_line_id="SHARED-LINE",
        item_code="CUP-0",
        operator_email="op@eternal.local",
        qty=40,
        schedule_date="2026-11-21",
        created_by="test",
    )
    insert_allocation(
        db,
        allocation_id="alloc-kpi-370001",
        accurate_po_id="370001",
        po_no="PO/BULK/370001",
        accurate_line_id="SHARED-LINE",
        item_code="CUP-0",
        operator_email="op@eternal.local",
        qty=10,
        schedule_date="2026-11-21",
        created_by="test",
    )

    board = scheduling_service.build_accepted_schedule_board(db, page_size=10)
    # Dua alokasi parsial → dua baris alokasi + dua baris sisa. KPI tetap 2 item.
    assert board["kpi"]["print_line_count"] == 2
    assert board["total"] == 4
    assert board["kpi"]["total_qty_so"] == 200.0
    # Tanpa komposit PO+line, kedua baris bisa mendapat 50 — harus 40+10.
    assert board["kpi"]["qty_allocated"] == 50.0


def _line_id(aid: str) -> str:
    return f"{aid}-L0"


def _set_qty(db: Database, aid: str, qty: float) -> None:
    doc = db["accurate_sales_orders"].find_one({"accurate_id": aid})
    assert doc is not None
    items = list(doc["header"]["items"])
    items[0] = {**items[0], "qty": qty, "accurate_line_id": _line_id(aid)}
    db["accurate_sales_orders"].update_one(
        {"accurate_id": aid},
        {"$set": {"header.items": items}},
    )


def _put_alloc(
    db: Database,
    *,
    aid: str,
    allocation_id: str,
    qty: float,
    schedule_date: str,
    created_at: datetime,
    operator_email: str = "op@eternal.local",
    accurate_line_id: str | None = None,
) -> None:
    from app.repositories.schedule_repository import insert_allocation

    line = accurate_line_id or _line_id(aid)
    insert_allocation(
        db,
        allocation_id=allocation_id,
        accurate_po_id=aid,
        po_no=f"PO/BULK/{aid}",
        accurate_line_id=line,
        item_code="CUP-0",
        operator_email=operator_email,
        qty=qty,
        schedule_date=schedule_date,
        created_by="test",
    )
    db["production_allocations"].update_one(
        {"allocation_id": allocation_id},
        {"$set": {"created_at": created_at}},
    )


def test_board_one_row_per_active_allocation(db: Database) -> None:
    """Kontrak Owner: alokasi terpisah, sisa di bawah, KPI tidak menggandakan qty."""
    from app.repositories import gate_repository as gates
    from app.repositories.schedule_repository import update_allocation_qty

    _bulk_accepted_pos(db, 1, start=380000)
    _set_qty(db, "380000", 1000)
    empty = scheduling_service.build_accepted_schedule_board(db)
    assert empty["total"] == 1
    assert empty["kpi"]["print_line_count"] == 1
    assert empty["items"][0]["row_kind"] == "remainder"
    assert empty["items"][0]["board_allocation_id"] is None
    assert empty["items"][0]["display_qty_unallocated"] == 1000
    assert empty["items"][0]["display_qty_allocated"] == 0
    assert empty["items"][0]["qty_target"] == 1000

    _put_alloc(
        db,
        aid="380000",
        allocation_id="alloc:380000-L0:1",
        qty=500,
        schedule_date="2026-11-16",
        created_at=datetime(2026, 11, 16, 8, 0, tzinfo=timezone.utc),
    )
    partial = scheduling_service.build_accepted_schedule_board(db)
    assert partial["kpi"]["print_line_count"] == 1
    assert partial["kpi"]["total_qty_so"] == 1000
    assert partial["kpi"]["qty_allocated"] == 500
    assert partial["total"] == 2
    assert [r["row_kind"] for r in partial["items"]] == ["allocation", "remainder"]
    alloc_row, rest_row = partial["items"]
    assert alloc_row["row_key"] == "alloc:380000-L0:1"
    assert alloc_row["display_qty_allocated"] == 500
    assert alloc_row["display_qty_unallocated"] == 0
    assert alloc_row["qty_target"] == 1000
    assert alloc_row["display_schedule_date"] == "2026-11-16"
    assert rest_row["row_key"] == "380000:380000-L0:remainder"
    assert rest_row["display_qty_unallocated"] == 500
    assert rest_row["display_qty_allocated"] == 0
    assert rest_row["display_schedule_date"] == ""
    assert rest_row["allocations"]

    _put_alloc(
        db,
        aid="380000",
        allocation_id="alloc:380000-L0:2",
        qty=500,
        schedule_date="2026-11-27",
        created_at=datetime(2026, 11, 27, 9, 0, tzinfo=timezone.utc),
    )
    full = scheduling_service.build_accepted_schedule_board(db)
    assert full["total"] == 2
    assert full["kpi"]["print_line_count"] == 1
    assert full["kpi"]["total_qty_so"] == 1000
    assert full["kpi"]["qty_allocated"] == 1000
    assert [r["row_kind"] for r in full["items"]] == ["allocation", "allocation"]
    assert [r["display_schedule_date"] for r in full["items"]] == [
        "2026-11-27",
        "2026-11-16",
    ]
    assert {r["row_key"] for r in full["items"]} == {
        "alloc:380000-L0:1",
        "alloc:380000-L0:2",
    }
    for row in full["items"]:
        assert row["qty_target"] == 1000
        assert row["display_qty_allocated"] == 500
        assert row["display_qty_unallocated"] == 0
        assert len(row["display_schedule_date"]) == 10
        assert "," not in (row["display_operator"] or "")

    for gate in ("design", "payment"):
        gates.set_gate(
            db,
            accurate_po_id="380000",
            gate=gate,
            state=gates.GATE_OPEN,
            reason="uji",
        )
    opened = scheduling_service.build_accepted_schedule_board(db)
    assert opened["total"] == 2
    assert all(r["scheduling_unlocked"] is True for r in opened["items"])
    assert all(len(r["allocations"]) == 2 for r in opened["items"])

    update_allocation_qty(
        db,
        allocation_id="alloc:380000-L0:2",
        qty=400,
        actor_email="test",
        reason="revisi",
    )
    revised = scheduling_service.build_accepted_schedule_board(db)
    assert [r["row_key"] for r in revised["items"] if r["row_kind"] == "allocation"] == [
        "alloc:380000-L0:2",
        "alloc:380000-L0:1",
    ]
    changed = next(r for r in revised["items"] if r["row_key"] == "alloc:380000-L0:2")
    assert changed["display_qty_allocated"] == 400
    remainder = next(r for r in revised["items"] if r["row_kind"] == "remainder")
    assert remainder["display_qty_unallocated"] == 100
    assert revised["kpi"]["qty_allocated"] == 900
    assert revised["kpi"]["total_qty_so"] == 1000

    update_allocation_qty(
        db,
        allocation_id="alloc:380000-L0:1",
        qty=0,
        actor_email="test",
        reason="lepas",
    )
    released = scheduling_service.build_accepted_schedule_board(db)
    keys = {r["row_key"] for r in released["items"]}
    assert "alloc:380000-L0:1" not in keys
    assert "alloc:380000-L0:2" in keys
    hist = next(r for r in released["items"] if r["row_kind"] == "remainder")
    assert any(
        a["allocation_id"] == "alloc:380000-L0:1" and a["status"] == "released"
        for a in hist["allocations"]
    )
    assert hist["display_qty_unallocated"] == 600


def test_board_identical_allocations_stay_separate_and_sort(db: Database) -> None:
    _bulk_accepted_pos(db, 2, start=381000)
    _set_qty(db, "381000", 1000)
    _set_qty(db, "381001", 1000)
    _put_alloc(
        db,
        aid="381000",
        allocation_id="alloc:381000-L0:1",
        qty=100,
        schedule_date="2026-11-20",
        created_at=datetime(2026, 11, 20, 8, 0, tzinfo=timezone.utc),
        operator_email="noval@eternal.local",
    )
    _put_alloc(
        db,
        aid="381000",
        allocation_id="alloc:381000-L0:2",
        qty=100,
        schedule_date="2026-11-20",
        created_at=datetime(2026, 11, 20, 9, 0, tzinfo=timezone.utc),
        operator_email="noval@eternal.local",
    )
    _put_alloc(
        db,
        aid="381001",
        allocation_id="alloc:381001-L0:1",
        qty=1000,
        schedule_date="2026-11-10",
        created_at=datetime(2026, 11, 10, 8, 0, tzinfo=timezone.utc),
    )
    board = scheduling_service.build_accepted_schedule_board(db, page_size=10)
    dated = [r for r in board["items"] if r["row_kind"] == "allocation"]
    undated = [r for r in board["items"] if r["row_kind"] == "remainder"]
    assert [r["row_key"] for r in dated] == [
        "alloc:381000-L0:2",
        "alloc:381000-L0:1",
        "alloc:381001-L0:1",
    ]
    assert len({r["row_key"] for r in dated}) == 3
    assert undated
    assert all(r["accurate_po_id"] == "381000" for r in undated)
    assert board["items"].index(dated[-1]) < board["items"].index(undated[0])

    from app.repositories.schedule_repository import update_allocation_qty

    update_allocation_qty(
        db,
        allocation_id="alloc:381000-L0:2",
        qty=150,
        actor_email="test",
        reason="revisi tidak mengubah urutan",
    )
    again = scheduling_service.build_accepted_schedule_board(db, page_size=10)
    again_dated = [r["row_key"] for r in again["items"] if r["row_kind"] == "allocation"]
    assert again_dated[:2] == ["alloc:381000-L0:2", "alloc:381000-L0:1"]


def test_board_pagination_expands_before_page_cut(db: Database) -> None:
    _bulk_accepted_pos(db, 1, start=382000)
    _set_qty(db, "382000", 1000)
    dates = ("2026-11-01", "2026-11-16", "2026-11-27")
    for i, day in enumerate(dates, start=1):
        _put_alloc(
            db,
            aid="382000",
            allocation_id=f"alloc:382000-L0:{i}",
            qty=200,
            schedule_date=day,
            created_at=datetime(2026, 11, i, 8, 0, tzinfo=timezone.utc),
        )
    first = scheduling_service.build_accepted_schedule_board(db, page=1, page_size=2)
    second = scheduling_service.build_accepted_schedule_board(db, page=2, page_size=2)
    assert first["total"] == 4
    assert first["kpi"]["print_line_count"] == 1
    assert first["total_pages"] == 2
    assert [r["display_schedule_date"] for r in first["items"]] == [
        "2026-11-27",
        "2026-11-16",
    ]
    assert [r["row_kind"] for r in second["items"]] == ["allocation", "remainder"]
    assert second["items"][0]["display_schedule_date"] == "2026-11-01"
    seen = [r["row_key"] for r in first["items"] + second["items"]]
    assert len(seen) == len(set(seen)) == 4
    assert first["kpi"] == second["kpi"]

    only_date = scheduling_service.build_accepted_schedule_board(
        db,
        column_filters={"scheduleDates": ["2026-11-16"]},
    )
    assert only_date["total"] == 1
    assert only_date["items"][0]["row_key"] == "alloc:382000-L0:2"
    assert only_date["kpi"]["print_line_count"] == 1
    assert only_date["kpi"]["total_qty_so"] == 1000

    explicit = scheduling_service.build_accepted_schedule_board(
        db, sort_by="scheduleDates", sort_dir="asc", page_size=10
    )
    assert explicit["items"][0]["display_schedule_date"] == "2026-11-01"
    assert explicit["items"][-1]["row_kind"] == "remainder"
    assert explicit["sort_by"] == "scheduleDates"


def _confirm_print_alloc(
    db: Database,
    *,
    accurate_po_id: str,
    accurate_line_id: str,
    allocation_id: str,
    qty: float,
) -> None:
    from app.domain.operational import TaskRef, build_task_key
    from app.repositories import master_repository as master
    from app.repositories import task_repository as tasks

    master.seed_master_defaults(db)
    ref = TaskRef(
        accurate_po_id=accurate_po_id,
        accurate_line_id=accurate_line_id,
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


def test_board_qty_printed_sort_before_pagination(db: Database) -> None:
    """Qty Cetak harus diurutkan dari ledger sebelum page cut — bukan setelah overlay."""
    from app.repositories.po_repository import get_by_accurate_id

    _bulk_accepted_pos(db, 1, start=383000)
    _set_qty(db, "383000", 1000)
    prints = (10.0, 300.0, 50.0, 200.0)
    for i, printed in enumerate(prints, start=1):
        aid = f"alloc:383000-L0:{i}"
        _put_alloc(
            db,
            aid="383000",
            allocation_id=aid,
            qty=200,
            schedule_date=f"2026-11-{10 + i:02d}",
            created_at=datetime(2026, 11, i, 8, 0, tzinfo=timezone.utc),
        )
        _confirm_print_alloc(
            db,
            accurate_po_id="383000",
            accurate_line_id=_line_id("383000"),
            allocation_id=aid,
            qty=printed,
        )

    desc_p1 = scheduling_service.build_accepted_schedule_board(
        db, sort_by="qtyPrinted", sort_dir="desc", page=1, page_size=2
    )
    desc_p2 = scheduling_service.build_accepted_schedule_board(
        db, sort_by="qtyPrinted", sort_dir="desc", page=2, page_size=2
    )
    # 4 alokasi × 200 + sisa 200 → 5 baris. Sort desc: 300,200,50,10, lalu sisa 0.
    assert desc_p1["total"] == 5
    assert [r["display_qty_printed"] for r in desc_p1["items"]] == [300.0, 200.0]
    assert [r["row_kind"] for r in desc_p1["items"]] == ["allocation", "allocation"]
    assert [r["display_qty_printed"] for r in desc_p2["items"]] == [50.0, 10.0]
    desc_p3 = scheduling_service.build_accepted_schedule_board(
        db, sort_by="qtyPrinted", sort_dir="desc", page=3, page_size=2
    )
    assert len(desc_p3["items"]) == 1
    assert desc_p3["items"][0]["row_kind"] == "remainder"
    assert desc_p3["items"][0]["display_qty_printed"] == 0.0

    asc_p1 = scheduling_service.build_accepted_schedule_board(
        db, sort_by="qtyPrinted", sort_dir="asc", page=1, page_size=2
    )
    asc_p2 = scheduling_service.build_accepted_schedule_board(
        db, sort_by="qtyPrinted", sort_dir="asc", page=2, page_size=2
    )
    asc_p3 = scheduling_service.build_accepted_schedule_board(
        db, sort_by="qtyPrinted", sort_dir="asc", page=3, page_size=2
    )
    # Asc: sisa 0 dulu, lalu 10,50,200,300.
    assert [r["display_qty_printed"] for r in asc_p1["items"]] == [0.0, 10.0]
    assert asc_p1["items"][0]["row_kind"] == "remainder"
    assert [r["display_qty_printed"] for r in asc_p2["items"]] == [50.0, 200.0]
    assert [r["display_qty_printed"] for r in asc_p3["items"]] == [300.0]

    # Overlay halaman sama dengan nilai yang dipakai sort.
    for row in desc_p1["items"] + desc_p2["items"]:
        if row["row_kind"] != "allocation":
            continue
        state = scheduling_service.line_schedule_state(
            db,
            get_by_accurate_id(db, "383000"),
            _line_id("383000"),
        )
        alloc = next(
            a
            for a in state["allocations"]
            if a["allocation_id"] == row["board_allocation_id"]
        )
        assert row["display_qty_printed"] == float(alloc["qty_printed"])


def test_board_remainder_matches_line_schedule_state(db: Database) -> None:
    """Sisa board = qty_unallocated otoritatif untuk line id unik."""
    from app.repositories.po_repository import get_by_accurate_id
    from app.repositories.schedule_repository import update_allocation_qty

    _bulk_accepted_pos(db, 1, start=384000)
    _set_qty(db, "384000", 1000)
    po = get_by_accurate_id(db, "384000")
    line = _line_id("384000")

    empty = scheduling_service.build_accepted_schedule_board(db)
    state0 = scheduling_service.line_schedule_state(db, po, line)
    assert empty["items"][0]["display_qty_unallocated"] == state0["qty_unallocated"] == 1000

    _put_alloc(
        db,
        aid="384000",
        allocation_id="alloc:384000-L0:1",
        qty=400,
        schedule_date="2026-11-16",
        created_at=datetime(2026, 11, 16, 8, 0, tzinfo=timezone.utc),
    )
    _confirm_print_alloc(
        db,
        accurate_po_id="384000",
        accurate_line_id=line,
        allocation_id="alloc:384000-L0:1",
        qty=40,
    )
    partial = scheduling_service.build_accepted_schedule_board(db)
    state1 = scheduling_service.line_schedule_state(db, po, line)
    rem = next(r for r in partial["items"] if r["row_kind"] == "remainder")
    assert rem["display_qty_unallocated"] == state1["qty_unallocated"] == 600
    assert rem["qty_target"] == state1["qty_target"] == 1000
    alloc_row = next(r for r in partial["items"] if r["row_kind"] == "allocation")
    assert alloc_row["display_qty_printed"] == 40
    assert rem["display_qty_printed"] == 0

    update_allocation_qty(
        db,
        allocation_id="alloc:384000-L0:1",
        qty=250,
        actor_email="test",
        reason="revisi",
    )
    revised = scheduling_service.build_accepted_schedule_board(db)
    state2 = scheduling_service.line_schedule_state(db, get_by_accurate_id(db, "384000"), line)
    rem2 = next(r for r in revised["items"] if r["row_kind"] == "remainder")
    assert rem2["display_qty_unallocated"] == state2["qty_unallocated"] == 750
    assert rem2["row_key"] == "384000:384000-L0:remainder"

    update_allocation_qty(
        db,
        allocation_id="alloc:384000-L0:1",
        qty=0,
        actor_email="test",
        reason="lepas",
    )
    released = scheduling_service.build_accepted_schedule_board(db)
    state3 = scheduling_service.line_schedule_state(db, get_by_accurate_id(db, "384000"), line)
    rem3 = next(r for r in released["items"] if r["row_kind"] == "remainder")
    assert rem3["display_qty_unallocated"] == state3["qty_unallocated"] == 1000
    # Cetak historis pada alokasi released tetap terbaca di baris sisa.
    assert rem3["display_qty_printed"] == state3["qty_printed"] == 40

    db["accurate_sales_orders"].update_one(
        {"accurate_id": "384000"},
        {"$set": {"header.items.0.qty": 800}},
    )
    target_changed = scheduling_service.build_accepted_schedule_board(db)
    state4 = scheduling_service.line_schedule_state(
        db, get_by_accurate_id(db, "384000"), line
    )
    rem4 = next(r for r in target_changed["items"] if r["row_kind"] == "remainder")
    assert rem4["qty_target"] == state4["qty_target"] == 800
    assert rem4["display_qty_unallocated"] == state4["qty_unallocated"] == 800


def test_board_kpi_ignores_operator_row_filter(db: Database) -> None:
    """Filter operator memotong baris tampilan; KPI tetap grain item tanpa double count."""
    from app.repositories.settings_user_repository import operator_display_label

    _bulk_accepted_pos(db, 1, start=385000)
    _set_qty(db, "385000", 1000)
    db["users"].insert_one(
        {
            "email_normalized": "noval@eternal.local",
            "display_name": "Noval",
            "operational_role": "operator",
            "is_active": True,
            "role": "user",
            "password_hash": "x",
        }
    )
    db["users"].insert_one(
        {
            "email_normalized": "budi@eternal.local",
            "display_name": "Budi",
            "operational_role": "operator",
            "is_active": True,
            "role": "user",
            "password_hash": "x",
        }
    )
    _put_alloc(
        db,
        aid="385000",
        allocation_id="alloc:385000-L0:1",
        qty=400,
        schedule_date="2026-11-16",
        created_at=datetime(2026, 11, 16, 8, 0, tzinfo=timezone.utc),
        operator_email="noval@eternal.local",
    )
    _put_alloc(
        db,
        aid="385000",
        allocation_id="alloc:385000-L0:2",
        qty=300,
        schedule_date="2026-11-20",
        created_at=datetime(2026, 11, 20, 8, 0, tzinfo=timezone.utc),
        operator_email="budi@eternal.local",
    )
    full = scheduling_service.build_accepted_schedule_board(db)
    filtered = scheduling_service.build_accepted_schedule_board(
        db,
        column_filters={
            "operators": [operator_display_label("Noval", "noval@eternal.local")]
        },
    )
    assert filtered["total"] == 1
    assert filtered["items"][0]["board_allocation_id"] == "alloc:385000-L0:1"
    assert filtered["kpi"] == full["kpi"]
    assert filtered["kpi"]["print_line_count"] == 1
    assert filtered["kpi"]["total_qty_so"] == 1000
    assert filtered["kpi"]["qty_allocated"] == 700


def test_board_modal_parity_shared_line_id_across_pos(db: Database) -> None:
    """Opsi B: line_id sama lintas PO tidak mencampur sisa, alokasi, atau cetak."""
    from app.repositories.po_repository import get_by_accurate_id
    from app.repositories.schedule_repository import update_allocation_qty

    shared = "106318"
    specs = (
        ("POA", 1000.0, 500.0, "alloc-poa-shared"),
        ("POB", 2000.0, 1000.0, "alloc-pob-shared"),
    )
    for aid, qty, alloc_qty, alloc_id in specs:
        db["accurate_sales_orders"].insert_one(
            {
                "accurate_id": aid,
                "po_no": f"PO/{aid}",
                "origin": "accurate",
                "updated_at": "2026-12-01T00:00:00Z",
                "header": {
                    "customer": f"Outlet {aid}",
                    "items": [
                        {
                            "accurate_line_id": shared,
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
                "branch_id": "BR-A" if aid == "POA" else "BR-B",
            }
        )
        _put_alloc(
            db,
            aid=aid,
            allocation_id=alloc_id,
            qty=alloc_qty,
            schedule_date="2026-11-21",
            created_at=datetime(2026, 11, 21, 8, 0, tzinfo=timezone.utc),
            accurate_line_id=shared,
        )

    _confirm_print_alloc(
        db,
        accurate_po_id="POA",
        accurate_line_id=shared,
        allocation_id="alloc-poa-shared",
        qty=120,
    )
    _confirm_print_alloc(
        db,
        accurate_po_id="POB",
        accurate_line_id=shared,
        allocation_id="alloc-pob-shared",
        qty=80,
    )

    board = scheduling_service.build_accepted_schedule_board(db, page_size=20)
    assert board["kpi"]["print_line_count"] == 2
    assert board["kpi"]["total_qty_so"] == 3000.0
    assert board["kpi"]["qty_allocated"] == 1500.0
    assert board["kpi"]["qty_printed"] == 200.0

    for aid, expect_rem, expect_alloc, expect_print, alloc_id in (
        ("POA", 500.0, 500.0, 120.0, "alloc-poa-shared"),
        ("POB", 1000.0, 1000.0, 80.0, "alloc-pob-shared"),
    ):
        rows = [r for r in board["items"] if r["accurate_po_id"] == aid]
        rem = next(r for r in rows if r["row_kind"] == "remainder")
        alloc_row = next(r for r in rows if r["row_kind"] == "allocation")
        state = scheduling_service.line_schedule_state(
            db, get_by_accurate_id(db, aid), shared
        )
        assert rem["display_qty_unallocated"] == expect_rem
        assert state["qty_unallocated"] == expect_rem
        assert rem["display_qty_unallocated"] == state["qty_unallocated"]
        assert state["qty_allocated"] == expect_alloc
        assert alloc_row["display_qty_allocated"] == expect_alloc
        assert alloc_row["display_qty_printed"] == expect_print
        assert state["qty_printed"] == expect_print
        assert [a["allocation_id"] for a in state["allocations"]] == [alloc_id]
        assert all(a["accurate_po_id"] == aid for a in state["allocations"])

    update_allocation_qty(
        db,
        allocation_id="alloc-poa-shared",
        qty=400,
        actor_email="test",
        reason="revisi isolasi PO",
    )
    after = scheduling_service.build_accepted_schedule_board(db, page_size=20)
    state_a = scheduling_service.line_schedule_state(
        db, get_by_accurate_id(db, "POA"), shared
    )
    state_b = scheduling_service.line_schedule_state(
        db, get_by_accurate_id(db, "POB"), shared
    )
    rem_a = next(
        r
        for r in after["items"]
        if r["accurate_po_id"] == "POA" and r["row_kind"] == "remainder"
    )
    assert rem_a["display_qty_unallocated"] == state_a["qty_unallocated"] == 600.0
    assert state_b["qty_unallocated"] == 1000.0
    assert state_b["qty_allocated"] == 1000.0
    assert [a["allocation_id"] for a in state_b["allocations"]] == ["alloc-pob-shared"]

    update_allocation_qty(
        db,
        allocation_id="alloc-poa-shared",
        qty=0,
        actor_email="test",
        reason="lepas POA",
    )
    released = scheduling_service.build_accepted_schedule_board(db, page_size=20)
    state_rel = scheduling_service.line_schedule_state(
        db, get_by_accurate_id(db, "POA"), shared
    )
    rem_rel = next(
        r
        for r in released["items"]
        if r["accurate_po_id"] == "POA" and r["row_kind"] == "remainder"
    )
    assert "alloc-poa-shared" not in {
        r["board_allocation_id"] for r in released["items"] if r["row_kind"] == "allocation"
    }
    assert rem_rel["display_qty_unallocated"] == state_rel["qty_unallocated"] == 1000.0
    assert rem_rel["display_qty_printed"] == state_rel["qty_printed"] == 120.0
    assert any(
        a["allocation_id"] == "alloc-poa-shared" and a["status"] == "released"
        for a in state_rel["allocations"]
    )


def test_board_expand_query_budget(db: Database) -> None:
    """Expand tidak menambah N+1: satu query alokasi + satu agregasi cetak."""
    import time

    from app.repositories.schedule_repository import allocations_collection
    from app.repositories.task_repository import tasks_collection

    _bulk_accepted_pos(db, 40, start=386000, lines_per_po=2)
    for i in range(40):
        aid = str(386000 + i)
        for j in range(2):
            line = f"{aid}-L{j}"
            for k in range(2):
                _put_alloc(
                    db,
                    aid=aid,
                    allocation_id=f"alloc:{line}:{k + 1}",
                    qty=20,
                    schedule_date=f"2026-11-{(k + 1):02d}",
                    created_at=datetime(2026, 11, k + 1, 8, 0, tzinfo=timezone.utc),
                    accurate_line_id=line,
                )
    # Pastikan indeks dan data siap.
    assert allocations_collection(db).count_documents({"status": "active"}) == 160
    t0 = time.perf_counter()
    board = scheduling_service.build_accepted_schedule_board(db, page=1, page_size=25)
    elapsed = time.perf_counter() - t0
    assert board["kpi"]["print_line_count"] == 80
    # 80 item × (2 alokasi + 1 sisa) = 240 baris tampilan.
    assert board["total"] == 240
    assert len(board["items"]) == 25
    assert elapsed < 5.0
    # Sanity: tidak ada scan cap yang memotong total.
    page_last = scheduling_service.build_accepted_schedule_board(
        db, page=board["total_pages"], page_size=25
    )
    assert page_last["kpi"]["print_line_count"] == 80
    assert page_last["total"] == 240
    assert tasks_collection(db).count_documents({"task_type": "cetak"}) == 0

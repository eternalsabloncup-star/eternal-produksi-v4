"""Guard lastUpdate kronologis — regresi false-positive lexicographic (Dec 2026)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest
from pymongo.database import Database

from app.services.accurate_auto_sync.checkpoint import (
    SORT_INCREMENTAL,
    load_job_checkpoint,
)
from app.services.accurate_auto_sync.date_floor import (
    last_update_timestamps_desc_ok,
    parse_accurate_last_update,
)
from app.services.accurate_auto_sync.discovery import (
    _last_update_desc_ok,
    _lexicographic_last_update_desc_ok,
    run_discovery_cycle,
)
from app.services.accurate_auto_sync.locks import acquire_job_lock, release_job_lock
from app.services.accurate_auto_sync.status import ensure_auto_sync_status_indexes


# Sanitized production boundary (PO page 3 / SJ page 2 / invoice page 8 / receipt page 2).
PROD_MONTH_BOUNDARY_ROWS: list[dict[str, Any]] = [
    {"id": 1001, "lastUpdate": "01/12/2026 08:30:48", "transDate": "01/12/2026"},
    {"id": 1002, "lastUpdate": "30/11/2026 17:16:27", "transDate": "30/11/2026"},
]


def test_production_month_boundary_lex_fails_chrono_passes() -> None:
    assert _lexicographic_last_update_desc_ok(PROD_MONTH_BOUNDARY_ROWS) is False
    assert _last_update_desc_ok(PROD_MONTH_BOUNDARY_ROWS) is True
    assert last_update_timestamps_desc_ok(PROD_MONTH_BOUNDARY_ROWS) is True


def test_parse_live_format_and_epoch() -> None:
    assert parse_accurate_last_update("01/12/2026 16:15:49") == datetime(
        2026, 12, 1, 16, 15, 49
    )
    assert parse_accurate_last_update("30/11/2026 17:16:27") == datetime(
        2026, 11, 30, 17, 16, 27
    )
    assert parse_accurate_last_update("1800000001") is not None
    assert parse_accurate_last_update("") is None
    assert parse_accurate_last_update("not-a-date") is None


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        (
            [
                {"lastUpdate": "01/12/2026 12:00:00"},
                {"lastUpdate": "01/12/2026 11:00:00"},
            ],
            True,
        ),
        (
            [
                {"lastUpdate": "01/01/2027 00:00:00"},
                {"lastUpdate": "31/12/2026 23:59:59"},
            ],
            True,
        ),
        (
            [
                {"lastUpdate": "01/12/2026 10:00:00"},
                {"lastUpdate": "01/12/2026 10:00:00"},
            ],
            True,
        ),
        (
            [
                {"lastUpdate": "01/12/2026 10:00:00"},
                {"lastUpdate": "01/12/2026 10:00:01"},
            ],
            False,
        ),
        (
            [
                {"lastUpdate": "01/12/2026 10:00:00.123"},
                {"lastUpdate": "01/12/2026 10:00:00"},
            ],
            True,
        ),
        ([{"lastUpdate": None}, {"lastUpdate": "01/12/2026 10:00:00"}], None),
        ([{"lastUpdate": "bogus"}, {"lastUpdate": "01/12/2026 10:00:00"}], False),
        (
            [
                {"lastUpdate": "01/12/2026 10:00:00"},
                {"lastUpdate": "2026-11-30 09:00:00"},
            ],
            True,
        ),
        ([], None),
    ],
)
def test_chrono_guard_matrix(
    rows: list[dict[str, Any]], expected: bool | None
) -> None:
    assert _last_update_desc_ok(rows) is expected


def test_backfill_id_ascending_unchanged() -> None:
    from app.services.accurate_auto_sync.discovery import _ids_monotonic_asc

    assert _ids_monotonic_asc([{"id": 1}, {"id": 2}, {"id": 2}]) is True
    assert _ids_monotonic_asc([{"id": 3}, {"id": 2}]) is False


def test_discovery_month_boundary_page_does_not_false_fail(db: Database) -> None:
    ensure_auto_sync_status_indexes(db)
    token = acquire_job_lock(db, job="po")
    try:
        # page_size=2 agar hot page penuh dan crawl page 2 (boundary) dijalankan.
        pages = {
            1: [
                {
                    "id": 10,
                    "lastUpdate": "01/12/2026 16:00:00",
                    "transDate": "01/12/2026",
                },
                {
                    "id": 11,
                    "lastUpdate": "01/12/2026 15:00:00",
                    "transDate": "01/12/2026",
                },
            ],
            2: list(PROD_MONTH_BOUNDARY_ROWS),
        }
        synced: list[str] = []

        def fetch_list(params: dict[str, Any]) -> list[dict[str, Any]]:
            page = int(params["sp.page"])
            return list(pages.get(page, []))

        def sync_one(accurate_id: str) -> dict[str, Any]:
            synced.append(str(accurate_id))
            return {"outcome": "unchanged"}

        from app.services.accurate_auto_sync import checkpoint as cp
        import time

        base = cp.default_checkpoint(contract_status=cp.CONTRACT_SO)
        base["backfill_complete"] = True
        base["phase"] = "incremental"
        base["incremental_next_page"] = 2
        cp.save_job_checkpoint(
            db, "po", base, owner_token=token, contract_status=cp.CONTRACT_SO
        )

        counters = {
            "listed": 0,
            "fetched": 0,
            "created": 0,
            "updated": 0,
            "unchanged": 0,
            "skipped": 0,
            "review_required": 0,
            "excluded": 0,
            "failed": 0,
        }
        failures: list[dict[str, Any]] = []

        disc = run_discovery_cycle(
            db,
            job="po",
            owner_token=token,
            fetch_list=fetch_list,
            sync_one=sync_one,
            counters=counters,
            failures=failures,
            page_size=2,
            max_pages=5,
            max_rows=100,
            timeout_seconds=30,
            started=time.monotonic(),
            contract_status=cp.CONTRACT_SO,
        )
        assert disc["stopped_reason"] != "sort_unstable"
        assert counters["failed"] == 0
        assert {"1001", "1002", "10", "11"} <= set(synced)
        after = load_job_checkpoint(db, "po", contract_status=cp.CONTRACT_SO)
        assert after.get("date_floor") == base.get("date_floor")
    finally:
        release_job_lock(db, job="po", owner_token=token)


def test_genuine_inversion_still_stops_and_preserves_cursor(db: Database) -> None:
    ensure_auto_sync_status_indexes(db)
    token = acquire_job_lock(db, job="invoice")
    try:
        from app.services.accurate_auto_sync import checkpoint as cp
        import time

        base = cp.default_checkpoint(contract_status=cp.CONTRACT_SI)
        base["backfill_complete"] = True
        base["phase"] = "incremental"
        base["incremental_next_page"] = 2
        cp.save_job_checkpoint(
            db, "invoice", base, owner_token=token, contract_status=cp.CONTRACT_SI
        )
        before_page = 2

        def fetch_list(params: dict[str, Any]) -> list[dict[str, Any]]:
            page = int(params["sp.page"])
            if page == 1:
                # Penuh page_size agar crawl page 2 (inversi sejati) dijalankan.
                return [
                    {
                        "id": 1,
                        "lastUpdate": "01/12/2026 12:00:00",
                        "transDate": "01/12/2026",
                    },
                    {
                        "id": 4,
                        "lastUpdate": "01/12/2026 11:30:00",
                        "transDate": "01/12/2026",
                    },
                ]
            return [
                {
                    "id": 2,
                    "lastUpdate": "01/12/2026 10:00:00",
                    "transDate": "01/12/2026",
                },
                {
                    "id": 3,
                    "lastUpdate": "01/12/2026 11:00:00",
                    "transDate": "01/12/2026",
                },
            ]

        counters = {
            "listed": 0,
            "fetched": 0,
            "created": 0,
            "updated": 0,
            "unchanged": 0,
            "skipped": 0,
            "review_required": 0,
            "excluded": 0,
            "failed": 0,
        }
        failures: list[dict[str, Any]] = []
        disc = run_discovery_cycle(
            db,
            job="invoice",
            owner_token=token,
            fetch_list=fetch_list,
            sync_one=lambda _aid: {"outcome": "unchanged"},
            counters=counters,
            failures=failures,
            page_size=2,
            max_pages=5,
            max_rows=100,
            timeout_seconds=30,
            started=time.monotonic(),
            contract_status=cp.CONTRACT_SI,
        )
        assert disc["ok"] is False
        assert disc["stopped_reason"] == "sort_unstable"
        assert failures and failures[-1]["code"] == "sort_unstable"
        assert "break" in failures[-1]
        after = load_job_checkpoint(db, "invoice", contract_status=cp.CONTRACT_SI)
        # Crawl cursor tidak maju melewati page gagal sebagai sukses penuh.
        assert int(after.get("incremental_next_page") or 0) <= before_page + 1
    finally:
        release_job_lock(db, job="invoice", owner_token=token)


@pytest.mark.parametrize("job", ["po", "sj", "invoice", "receipt"])
def test_four_jobs_accept_month_boundary_fixture(job: str) -> None:
    rows = [
        {"id": 1, "lastUpdate": "01/12/2026 09:46:49"},
        {"id": 2, "lastUpdate": "30/11/2026 16:51:51"},
    ]
    assert _lexicographic_last_update_desc_ok(rows) is False
    assert _last_update_desc_ok(rows) is True
    assert SORT_INCREMENTAL == "lastUpdate|desc"


def test_timezone_suffix_formats_normalized_to_utc() -> None:
    # Offset eksplisit menunjukkan instant absolut, bukan wall-clock naive.
    a = parse_accurate_last_update("2026-12-01T10:00:00Z")
    b = parse_accurate_last_update("2026-12-01T09:00:00+00:00")
    assert a == datetime(2026, 12, 1, 10, tzinfo=timezone.utc)
    assert b == datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
    assert _last_update_desc_ok(
        [{"lastUpdate": "2026-12-01T10:00:00Z"}, {"lastUpdate": "2026-12-01T09:00:00+00:00"}]
    ) is True


def test_sanitize_break_omits_customer_and_money() -> None:
    from app.services.accurate_auto_sync.date_floor import sanitize_last_update_sort_break

    rows = [
        {
            "id": 99,
            "lastUpdate": "01/12/2026 08:00:00",
            "customerName": "SECRET_CUSTOMER",
            "totalAmount": 999999,
        },
        {
            "id": 98,
            "lastUpdate": "30/11/2026 20:00:00",
            "customerName": "SECRET_CUSTOMER",
            "totalAmount": 1,
        },
    ]
    meta = sanitize_last_update_sort_break(rows)
    assert meta is not None
    blob = str(meta)
    assert "SECRET_CUSTOMER" not in blob
    assert "999999" not in blob
    assert meta["lex_ok_pair"] is False
    assert meta["chrono_ok_pair"] is True


def test_hot_ok_crawl_fail_preserves_budget_lock_and_allows_retry(db: Database) -> None:
    ensure_auto_sync_status_indexes(db)
    token = acquire_job_lock(db, job="sj")
    try:
        from app.services.accurate_auto_sync import checkpoint as cp
        import time

        base = cp.default_checkpoint(contract_status=cp.CONTRACT_DO)
        base["backfill_complete"] = True
        base["phase"] = "incremental"
        base["incremental_next_page"] = 2
        floor = base.get("date_floor")
        cp.save_job_checkpoint(
            db, "sj", base, owner_token=token, contract_status=cp.CONTRACT_DO
        )

        calls: list[int] = []

        def fetch_list(params: dict[str, Any]) -> list[dict[str, Any]]:
            page = int(params["sp.page"])
            calls.append(page)
            # date-floor params harus tetap ada
            assert params.get("filter.transDate.op") == "BETWEEN"
            if page == 1:
                return [
                    {"id": 10, "lastUpdate": "01/12/2026 12:00:00", "transDate": "01/12/2026"},
                    {"id": 10, "lastUpdate": "01/12/2026 11:00:00", "transDate": "01/12/2026"},
                ]
            # Inversi sejati di crawl page
            return [
                {"id": 20, "lastUpdate": "01/12/2026 09:00:00", "transDate": "01/12/2026"},
                {"id": 21, "lastUpdate": "01/12/2026 10:00:00", "transDate": "01/12/2026"},
            ]

        synced: list[str] = []

        def sync_one(accurate_id: str) -> dict[str, Any]:
            synced.append(str(accurate_id))
            return {"outcome": "unchanged"}

        counters = {
            "listed": 0,
            "fetched": 0,
            "created": 0,
            "updated": 0,
            "unchanged": 0,
            "skipped": 0,
            "review_required": 0,
            "excluded": 0,
            "failed": 0,
        }
        failures: list[dict[str, Any]] = []
        disc = run_discovery_cycle(
            db,
            job="sj",
            owner_token=token,
            fetch_list=fetch_list,
            sync_one=sync_one,
            counters=counters,
            failures=failures,
            page_size=2,
            max_pages=3,
            max_rows=100,
            timeout_seconds=30,
            started=time.monotonic(),
            contract_status=cp.CONTRACT_DO,
        )
        assert disc["stopped_reason"] == "sort_unstable"
        assert disc["accurate_requests"] <= 3
        assert "10" in synced  # hot page processed (dedupe id)
        assert counters["fetched"] <= counters["listed"]
        after = load_job_checkpoint(db, "sj", contract_status=cp.CONTRACT_DO)
        assert after.get("date_floor") == floor
        # Lock masih dimiliki token yang sama.
        from app.services.accurate_auto_sync.locks import require_owns_job_lock

        require_owns_job_lock(db, job="sj", owner_token=token)

        # Retry: invert page diganti descending → tidak stuck.
        def fetch_list_ok(params: dict[str, Any]) -> list[dict[str, Any]]:
            page = int(params["sp.page"])
            if page == 1:
                return [
                    {"id": 10, "lastUpdate": "01/12/2026 12:00:00", "transDate": "01/12/2026"},
                    {"id": 11, "lastUpdate": "01/12/2026 11:00:00", "transDate": "01/12/2026"},
                ]
            return [
                {"id": 20, "lastUpdate": "01/12/2026 10:00:00", "transDate": "01/12/2026"},
                {"id": 21, "lastUpdate": "01/12/2026 09:00:00", "transDate": "01/12/2026"},
            ]

        counters2 = {k: 0 for k in counters}
        failures2: list[dict[str, Any]] = []
        disc2 = run_discovery_cycle(
            db,
            job="sj",
            owner_token=token,
            fetch_list=fetch_list_ok,
            sync_one=sync_one,
            counters=counters2,
            failures=failures2,
            page_size=2,
            max_pages=5,
            max_rows=100,
            timeout_seconds=30,
            started=time.monotonic(),
            contract_status=cp.CONTRACT_DO,
        )
        assert disc2["stopped_reason"] != "sort_unstable"
        assert counters2["failed"] == 0
    finally:
        release_job_lock(db, job="sj", owner_token=token)


def test_offsets_compare_absolute_instants() -> None:
    rows = [
        {"lastUpdate": "2026-12-01T10:00:00+07:00"},
        {"lastUpdate": "2026-12-01T09:00:00Z"},
    ]
    assert _last_update_desc_ok(rows) is False
    assert _last_update_desc_ok(list(reversed(rows))) is True
    assert _last_update_desc_ok([
        {"lastUpdate": "2026-12-01T10:00:00+07:00"},
        {"lastUpdate": "2026-12-01T03:00:00Z"},
    ]) is True


def test_mixed_naive_and_aware_fails_closed() -> None:
    rows = [
        {"lastUpdate": "01/12/2026 10:00:00"},
        {"lastUpdate": "2026-12-01T09:00:00Z"},
    ]
    assert _last_update_desc_ok(rows) is False
    assert _last_update_desc_ok(list(reversed(rows))) is False


def test_epoch_seconds_and_milliseconds_are_utc() -> None:
    expected = datetime.fromtimestamp(1800000001, tz=timezone.utc)
    assert parse_accurate_last_update("1800000001") == expected
    assert parse_accurate_last_update("1800000001000") == expected


def test_diagnostic_prioritizes_real_inversion_over_lexical_break() -> None:
    from app.services.accurate_auto_sync.date_floor import sanitize_last_update_sort_break

    rows = [
        {"id": 1, "lastUpdate": "01/12/2026 10:00:00"},
        {"id": 2, "lastUpdate": "30/11/2026 09:00:00"},
        {"id": 3, "lastUpdate": "30/11/2026 11:00:00"},
    ]
    assert _last_update_desc_ok(rows) is False
    meta = sanitize_last_update_sort_break(rows)
    assert meta is not None
    assert meta["pos_curr"] == 2
    assert meta["chrono_ok_pair"] is False


def test_diagnostic_invalid_timestamp_does_not_echo_raw_value() -> None:
    from app.services.accurate_auto_sync.date_floor import sanitize_last_update_sort_break

    rows = [{"id": 1, "lastUpdate": "unexpected-value"}]
    assert _last_update_desc_ok(rows) is False
    meta = sanitize_last_update_sort_break(rows)
    assert meta is not None
    assert meta["reason"] == "invalid_timestamp"
    assert "unexpected-value" not in str(meta)

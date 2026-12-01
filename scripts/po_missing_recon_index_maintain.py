#!/usr/bin/env python3
"""M9.4C1 (+ M9.4B dependency) index maintenance — Owner-approved only.

READ-ONLY by default (prints specs + duplicate/conflict preflight).
createIndex runs ONLY with:
  --execute --i-own-this-maintenance
and never against legacy 27017.
Production 27018 additionally requires --allow-production-write.

This task must NOT execute createIndex. Dry-run / docs only.

Required indexes
================
po_missing_recon_checkpoint
  - uniq_po_missing_recon_checkpoint_job: unique(job)
po_missing_recon_attempts
  - uniq_po_missing_recon_attempts_po: unique(accurate_po_id)
po_missing_in_app_notices
  - uniq_po_missing_in_app_notice_dedupe: unique(dedupe_key)
  - idx_po_missing_in_app_notice_branch_created: (branch_id, created_at)
po_cancel_review_events (M9.4B dependency)
  - uniq_po_cancel_review_idempotency: unique(idempotency_key)
  - idx_po_cancel_review_events_po_created: (accurate_po_id, created_at)
po_cancel_review_state
  - uniq_po_cancel_review_state_po: unique(accurate_po_id)
  - idx_po_cancel_review_state_branch_status: (branch_id, review_status)

Duplicate preflight: count docs that would violate unique keys before create.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

_BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))


def _ports_from_uri(uri: str) -> list[int]:
    raw = (uri or "").strip()
    if not raw:
        return []
    without_scheme = raw.split("://", 1)[-1]
    hosts_part = without_scheme.split("@")[-1].split("/")[0].split("?")[0]
    ports: list[int] = []
    for host in hosts_part.split(","):
        if ":" in host:
            try:
                ports.append(int(host.rsplit(":", 1)[-1]))
            except ValueError:
                continue
    return ports


def _duplicate_preflight(db, specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for spec in specs:
        coll_name = spec["collection"]
        keys = [k[0] for k in spec["keys"]]
        unique = bool(spec.get("unique"))
        exists = coll_name in db.list_collection_names()
        count = db[coll_name].estimated_document_count() if exists else 0
        dup_groups = 0
        if unique and exists and count:
            # Single-field unique preflight (all current specs are single-field unique
            # or non-unique compounds).
            if len(keys) == 1:
                field = keys[0]
                pipeline = [
                    {"$group": {"_id": f"${field}", "n": {"$sum": 1}}},
                    {"$match": {"n": {"$gt": 1}}},
                    {"$count": "dup_groups"},
                ]
                rows = list(db[coll_name].aggregate(pipeline))
                dup_groups = int(rows[0]["dup_groups"]) if rows else 0
        out.append(
            {
                "collection": coll_name,
                "name": spec["name"],
                "keys": keys,
                "unique": unique,
                "exists": exists,
                "approx_count": count,
                "duplicate_groups": dup_groups,
                "partial_filter": spec.get("partialFilterExpression"),
                "collation": spec.get("collation"),
            }
        )
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="M9.4C1/M9.4B index maintenance (Owner-approved execute only)"
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Actually createIndex (requires --i-own-this-maintenance).",
    )
    parser.add_argument(
        "--i-own-this-maintenance",
        action="store_true",
        help="Owner acknowledgment for write maintenance.",
    )
    parser.add_argument(
        "--allow-production-write",
        action="store_true",
        help="Required to createIndex against Mongo port 27018.",
    )
    args = parser.parse_args(argv)

    from app.config import clear_settings_cache, get_settings
    from app.db import close_client, get_db
    from app.repositories.po_cancel_review_repository import (
        REQUIRED_PO_CANCEL_REVIEW_INDEX_SPECS,
        ensure_po_cancel_review_indexes,
    )
    from app.repositories.po_missing_recon_repository import (
        REQUIRED_PO_MISSING_RECON_INDEX_SPECS,
        ensure_po_missing_recon_indexes,
    )
    from app.services.index_preflight import require_index_specs

    clear_settings_cache()
    close_client()
    settings = get_settings()
    ports = _ports_from_uri(settings.mongodb_uri)
    if 27017 in ports:
        print(
            json.dumps(
                {
                    "ok": False,
                    "code": "legacy_mongo_prohibited",
                    "create_index_executed": False,
                }
            )
        )
        return 2

    specs = list(REQUIRED_PO_MISSING_RECON_INDEX_SPECS) + list(
        REQUIRED_PO_CANCEL_REVIEW_INDEX_SPECS
    )
    try:
        db = get_db(settings)
        preflight = _duplicate_preflight(db, specs)
        present_ok = True
        try:
            require_index_specs(db, specs)
        except Exception as exc:  # noqa: BLE001
            present_ok = False
            missing_err = {
                "type": type(exc).__name__,
                "code": getattr(exc, "code", None),
                "missing": getattr(exc, "missing", None),
            }
        else:
            missing_err = None

        executed = False
        if args.execute:
            if not args.i_own_this_maintenance:
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "code": "owner_ack_required",
                            "create_index_executed": False,
                        }
                    )
                )
                return 2
            if 27018 in ports and not args.allow_production_write:
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "code": "production_write_not_allowed",
                            "create_index_executed": False,
                            "ports": ports,
                        }
                    )
                )
                return 2
            if any(row["duplicate_groups"] > 0 for row in preflight if row["unique"]):
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "code": "duplicate_preflight_failed",
                            "create_index_executed": False,
                            "preflight": preflight,
                        },
                        default=str,
                    )
                )
                return 2
            ensure_po_missing_recon_indexes(db)
            ensure_po_cancel_review_indexes(db)
            executed = True
            require_index_specs(db, specs)
            present_ok = True
            missing_err = None

        print(
            json.dumps(
                {
                    "ok": bool(present_ok) if not args.execute else True,
                    "create_index_executed": executed,
                    "ports": ports,
                    "db_name": settings.mongodb_db,
                    "specs": [
                        {
                            "collection": s["collection"],
                            "name": s["name"],
                            "keys": [k[0] for k in s["keys"]],
                            "unique": bool(s.get("unique")),
                        }
                        for s in specs
                    ],
                    "duplicate_preflight": preflight,
                    "index_status": missing_err,
                    "note": (
                        "Runtime recon worker refuses without these indexes. "
                        "Do not run --execute without Owner approval."
                    ),
                },
                default=str,
            )
        )
        return 0 if (present_ok or not args.execute) else 1
    finally:
        close_client()
        clear_settings_cache()


if __name__ == "__main__":
    raise SystemExit(main())

"""M9.4C1 — checkpoint + per-PO lookup attempts for missing-SO reconciliation.

Independent from Accurate PO sync checkpoints.
``ensure_po_missing_recon_indexes`` is for tests / Owner maintenance only —
runtime reconciliation must call ``require_po_missing_recon_indexes``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from pymongo import ASCENDING, ReturnDocument
from pymongo.collection import Collection
from pymongo.database import Database

CHECKPOINT_COLLECTION = "po_missing_recon_checkpoint"
ATTEMPTS_COLLECTION = "po_missing_recon_attempts"
NOTICES_COLLECTION = "po_missing_in_app_notices"

JOB_NAME = "po_missing_recon"

REQUIRED_PO_MISSING_RECON_INDEX_SPECS: list[dict[str, Any]] = [
    {
        "collection": CHECKPOINT_COLLECTION,
        "keys": [("job", ASCENDING)],
        "name": "uniq_po_missing_recon_checkpoint_job",
        "unique": True,
    },
    {
        "collection": ATTEMPTS_COLLECTION,
        "keys": [("accurate_po_id", ASCENDING)],
        "name": "uniq_po_missing_recon_attempts_po",
        "unique": True,
    },
    {
        "collection": NOTICES_COLLECTION,
        "keys": [("dedupe_key", ASCENDING)],
        "name": "uniq_po_missing_in_app_notice_dedupe",
        "unique": True,
    },
    {
        "collection": NOTICES_COLLECTION,
        "keys": [("branch_id", ASCENDING), ("created_at", ASCENDING)],
        "name": "idx_po_missing_in_app_notice_branch_created",
        "unique": False,
    },
]


def ensure_po_missing_recon_indexes(db: Database) -> list[str]:
    created: list[str] = []
    for spec in REQUIRED_PO_MISSING_RECON_INDEX_SPECS:
        created.append(
            db[spec["collection"]].create_index(
                spec["keys"],
                name=spec["name"],
                unique=bool(spec.get("unique")),
            )
        )
    from app.services.index_preflight import mark_index_specs_verified

    mark_index_specs_verified(
        [s["name"] for s in REQUIRED_PO_MISSING_RECON_INDEX_SPECS], db=db
    )
    return created


def require_po_missing_recon_indexes(db: Database) -> None:
    from app.services.index_preflight import require_index_specs

    require_index_specs(db, REQUIRED_PO_MISSING_RECON_INDEX_SPECS)


def checkpoint_collection(db: Database) -> Collection:
    return db[CHECKPOINT_COLLECTION]


def attempts_collection(db: Database) -> Collection:
    return db[ATTEMPTS_COLLECTION]


def notices_collection(db: Database) -> Collection:
    return db[NOTICES_COLLECTION]


def default_checkpoint() -> dict[str, Any]:
    return {
        "job": JOB_NAME,
        "cursor_accurate_id": "",
        "cycles_completed": 0,
        "last_batch_count": 0,
        "updated_at": None,
        "enforcement_active": False,
    }


def load_checkpoint(db: Database) -> dict[str, Any]:
    require_po_missing_recon_indexes(db)
    doc = checkpoint_collection(db).find_one({"job": JOB_NAME}, {"_id": 0})
    if not isinstance(doc, dict):
        return default_checkpoint()
    return doc


def save_checkpoint(db: Database, patch: dict[str, Any]) -> dict[str, Any]:
    require_po_missing_recon_indexes(db)
    now = datetime.now(timezone.utc)
    payload = {
        **default_checkpoint(),
        **patch,
        "job": JOB_NAME,
        "updated_at": now,
        "enforcement_active": False,
    }
    return checkpoint_collection(db).find_one_and_update(
        {"job": JOB_NAME},
        {"$set": payload},
        upsert=True,
        return_document=ReturnDocument.AFTER,
        projection={"_id": 0},
    )


def get_attempts(db: Database, accurate_po_id: str) -> dict[str, Any] | None:
    require_po_missing_recon_indexes(db)
    return attempts_collection(db).find_one(
        {"accurate_po_id": str(accurate_po_id)}, {"_id": 0}
    )


def record_attempt(
    db: Database,
    *,
    accurate_po_id: str,
    lookup: dict[str, Any],
    consecutive_unavailable: int,
) -> dict[str, Any]:
    require_po_missing_recon_indexes(db)
    now = datetime.now(timezone.utc)
    history_entry = {
        "checked_at": lookup.get("checked_at") or now,
        "lookup_outcome": lookup.get("lookup_outcome"),
        "classification_reason": lookup.get("classification_reason"),
        "notices": list(lookup.get("notices") or [])[:5],
        "http_status": lookup.get("http_status"),
    }
    updated = attempts_collection(db).find_one_and_update(
        {"accurate_po_id": str(accurate_po_id)},
        {
            "$set": {
                "accurate_po_id": str(accurate_po_id),
                "last_lookup_outcome": lookup.get("lookup_outcome"),
                "last_classification_reason": lookup.get("classification_reason"),
                "consecutive_unavailable": int(consecutive_unavailable),
                "updated_at": now,
                "source_deleted_verified": False,
                "enforcement_active": False,
            },
            "$push": {
                "history": {
                    "$each": [history_entry],
                    "$slice": -20,
                }
            },
            "$setOnInsert": {"created_at": now},
        },
        upsert=True,
        return_document=ReturnDocument.AFTER,
        projection={"_id": 0},
    )
    assert updated is not None
    return updated


def find_notice(db: Database, dedupe_key: str) -> dict[str, Any] | None:
    require_po_missing_recon_indexes(db)
    return notices_collection(db).find_one({"dedupe_key": str(dedupe_key)}, {"_id": 0})


def upsert_notice_once(
    db: Database,
    *,
    dedupe_key: str,
    notice: dict[str, Any],
) -> tuple[dict[str, Any], bool]:
    """Insert notice if dedupe_key new. Returns (doc, created)."""
    require_po_missing_recon_indexes(db)
    now = datetime.now(timezone.utc)
    existing = find_notice(db, dedupe_key)
    if existing is not None:
        return existing, False
    doc = {
        **notice,
        "dedupe_key": str(dedupe_key),
        "created_at": now,
        "updated_at": now,
        "enforcement_active": False,
        "source_deleted_verified": False,
        "customer_visible": False,
    }
    from pymongo.errors import DuplicateKeyError

    try:
        notices_collection(db).insert_one(dict(doc))
    except DuplicateKeyError:
        again = find_notice(db, dedupe_key)
        if again is not None:
            return again, False
        raise
    return {k: v for k, v in doc.items() if k != "_id"}, True


def list_notices(
    db: Database,
    *,
    branch_ids: list[str] | set[str] | None,
    branch_scope: bool,
    limit: int = 50,
    skip: int = 0,
) -> list[dict[str, Any]]:
    require_po_missing_recon_indexes(db)
    query: dict[str, Any] = {}
    if branch_scope:
        ids = [str(x) for x in (branch_ids or []) if str(x).strip()]
        if not ids:
            return []
        query["branch_id"] = {"$in": ids}
    return list(
        notices_collection(db)
        .find(query, {"_id": 0})
        .sort("created_at", -1)
        .skip(max(0, int(skip)))
        .limit(max(1, min(int(limit), 200)))
    )

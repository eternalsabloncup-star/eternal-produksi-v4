"""Company documents — GridFS binaries + folder/file metadata.

createIndex only via ``ensure_company_documents_indexes`` (bootstrap/test).
Request path uses require/verify fail-closed.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from datetime import datetime, timezone
from typing import Any, BinaryIO

import gridfs
from bson import ObjectId
from pymongo import ASCENDING, DESCENDING, ReturnDocument
from pymongo.collection import Collection
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

FOLDERS_COLLECTION = "company_folders"
DOCUMENTS_COLLECTION = "company_documents"
QUOTA_COLLECTION = "company_document_quota"
GRIDFS_BUCKET = "company_docs"
UPLOAD_CHUNK = 64 * 1024
SNIFF_BYTES = 512

_NAME_SAFE = re.compile(r"^[^\\/\x00-\x1f]{1,200}$")

REQUIRED_COMPANY_DOCUMENTS_INDEX_SPECS: list[dict[str, Any]] = [
    {
        "collection": FOLDERS_COLLECTION,
        "keys": [("folder_id", ASCENDING)],
        "name": "uniq_company_folder_id",
        "unique": True,
    },
    {
        "collection": FOLDERS_COLLECTION,
        "keys": [
            ("branch_scope", ASCENDING),
            ("parent_folder_id", ASCENDING),
            ("name_lower", ASCENDING),
            ("deleted_at", ASCENDING),
        ],
        "name": "uniq_company_folder_name_active",
        "unique": True,
        "partialFilterExpression": {"deleted_at": None},
    },
    {
        "collection": FOLDERS_COLLECTION,
        "keys": [("branch_scope", ASCENDING), ("deleted_at", ASCENDING)],
        "name": "idx_company_folder_branch",
        "unique": False,
    },
    {
        "collection": DOCUMENTS_COLLECTION,
        "keys": [("document_id", ASCENDING)],
        "name": "uniq_company_document_id",
        "unique": True,
    },
    {
        "collection": DOCUMENTS_COLLECTION,
        "keys": [
            ("branch_scope", ASCENDING),
            ("folder_id", ASCENDING),
            ("name_lower", ASCENDING),
            ("deleted_at", ASCENDING),
        ],
        "name": "uniq_company_document_name_active",
        "unique": True,
        "partialFilterExpression": {"deleted_at": None},
    },
    {
        "collection": DOCUMENTS_COLLECTION,
        "keys": [("branch_scope", ASCENDING), ("idempotency_key", ASCENDING)],
        "name": "uniq_company_document_idempotency",
        "unique": True,
        "partialFilterExpression": {
            "idempotency_key": {"$type": "string"},
            "deleted_at": None,
        },
    },
    {
        "collection": DOCUMENTS_COLLECTION,
        "keys": [("branch_scope", ASCENDING), ("deleted_at", ASCENDING)],
        "name": "idx_company_document_branch",
        "unique": False,
    },
    {
        "collection": DOCUMENTS_COLLECTION,
        "keys": [("checksum", ASCENDING), ("branch_scope", ASCENDING)],
        "name": "idx_company_document_checksum",
        "unique": False,
    },
    {
        "collection": QUOTA_COLLECTION,
        "keys": [("branch_scope", ASCENDING)],
        "name": "uniq_company_document_quota_branch",
        "unique": True,
    },
]


def folders_collection(db: Database) -> Collection:
    return db[FOLDERS_COLLECTION]


def documents_collection(db: Database) -> Collection:
    return db[DOCUMENTS_COLLECTION]


def quota_collection(db: Database) -> Collection:
    return db[QUOTA_COLLECTION]


def ensure_company_documents_indexes(db: Database) -> list[str]:
    created: list[str] = []
    for spec in REQUIRED_COMPANY_DOCUMENTS_INDEX_SPECS:
        coll = db[spec["collection"]]
        kwargs: dict[str, Any] = {
            "name": spec["name"],
            "unique": bool(spec.get("unique")),
        }
        if "partialFilterExpression" in spec:
            kwargs["partialFilterExpression"] = spec["partialFilterExpression"]
        created.append(coll.create_index(spec["keys"], **kwargs))
    from app.services.index_preflight import mark_index_specs_verified

    mark_index_specs_verified(
        [s["name"] for s in REQUIRED_COMPANY_DOCUMENTS_INDEX_SPECS], db=db
    )
    return created


def require_company_documents_indexes(
    db: Database, *, session: Any | None = None
) -> None:
    # Skip verify inside multi-doc transactions (indexes already bootstrapped).
    if session is not None:
        return
    from app.services.index_preflight import require_index_specs

    require_index_specs(db, REQUIRED_COMPANY_DOCUMENTS_INDEX_SPECS)


def _bucket(db: Database) -> gridfs.GridFS:
    return gridfs.GridFS(db, collection=GRIDFS_BUCKET)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def new_folder_id() -> str:
    return f"fld_{uuid.uuid4().hex}"


def new_document_id() -> str:
    return f"doc_{uuid.uuid4().hex}"


def sanitize_display_name(raw: str) -> str:
    original = str(raw or "")
    if any(ch in original for ch in ("/", "\\", "\x00")) or ".." in original:
        raise ValueError("Nama file/folder tidak valid.")
    name = original.strip()
    name = re.sub(r"[\x00-\x1f]", "", name)
    if not name or name in {".", ".."} or not _NAME_SAFE.match(name):
        raise ValueError("Nama file/folder tidak valid.")
    if len(name) > 200:
        raise ValueError("Nama terlalu panjang (maks 200).")
    return name


def extension_of(filename: str) -> str:
    base = filename.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    if "." not in base or base.startswith("."):
        return ""
    return base.rsplit(".", 1)[-1].lower()[:32]


def sniff_content_type(content: bytes, declared: str | None) -> str:
    """Best-effort magic sniff — never trust browser MIME alone."""
    declared_n = (declared or "").split(";")[0].strip().lower()
    if content.startswith(b"%PDF"):
        return "application/pdf"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if content.startswith(b"RIFF") and b"WEBP" in content[:16]:
        return "image/webp"
    if content.startswith(b"GIF87a") or content.startswith(b"GIF89a"):
        return "image/gif"
    head = content[:256].lstrip().lower()
    if head.startswith(b"<!doctype html") or head.startswith(b"<html"):
        return "text/html"
    if declared_n and declared_n != "application/octet-stream":
        return declared_n
    return "application/octet-stream"


SAFE_PREVIEW_TYPES = frozenset(
    {
        "application/pdf",
        "image/png",
        "image/jpeg",
        "image/webp",
        "image/gif",
    }
)


def is_safe_preview(content_type: str) -> bool:
    return (content_type or "").split(";")[0].strip().lower() in SAFE_PREVIEW_TYPES


def public_folder(doc: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in doc.items() if k != "_id"}
    return out


def public_document(doc: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in doc.items() if k != "_id"}
    if "storage_key" in out:
        out["storage_key"] = str(out["storage_key"])
    out["preview_allowed"] = is_safe_preview(str(out.get("content_type") or ""))
    return out


def get_folder(
    db: Database, folder_id: str, *, include_deleted: bool = False
) -> dict[str, Any] | None:
    require_company_documents_indexes(db)
    q: dict[str, Any] = {"folder_id": folder_id}
    if not include_deleted:
        q["deleted_at"] = None
    return folders_collection(db).find_one(q, {"_id": 0})


def get_document(
    db: Database, document_id: str, *, include_deleted: bool = False
) -> dict[str, Any] | None:
    require_company_documents_indexes(db)
    q: dict[str, Any] = {"document_id": document_id}
    if not include_deleted:
        q["deleted_at"] = None
    doc = documents_collection(db).find_one(q, {"_id": 0})
    if doc and "storage_key" in doc:
        doc["storage_key"] = str(doc["storage_key"])
    return doc


def insert_folder(db: Database, doc: dict[str, Any]) -> dict[str, Any]:
    require_company_documents_indexes(db)
    try:
        folders_collection(db).insert_one(dict(doc))
    except DuplicateKeyError as exc:
        raise ValueError("Folder dengan nama sama sudah ada di lokasi ini.") from exc
    return public_folder(doc)


def insert_document_meta(db: Database, doc: dict[str, Any]) -> dict[str, Any]:
    require_company_documents_indexes(db)
    try:
        documents_collection(db).insert_one(dict(doc))
    except DuplicateKeyError as exc:
        raise ValueError(
            "Dokumen duplikat (nama atau idempotency) di lokasi ini."
        ) from exc
    return public_document(doc)


def store_bytes(
    db: Database,
    *,
    content: bytes,
    filename: str,
    content_type: str,
    document_id: str,
) -> str:
    """Legacy helper for small in-memory fixtures — prefer ``store_stream``."""
    require_company_documents_indexes(db)
    file_id = _bucket(db).put(
        content,
        filename=filename,
        contentType=content_type,
        document_id=document_id,
    )
    return str(file_id)


def store_stream(
    db: Database,
    *,
    stream: BinaryIO,
    size_bytes: int,
    filename: str,
    content_type: str,
    document_id: str,
) -> tuple[str, str]:
    """Stream seekable content into GridFS; returns (storage_key, sha256).

    Does not load the full payload into a single contiguous bytes object.
    """
    require_company_documents_indexes(db)
    if size_bytes <= 0:
        raise ValueError("File kosong ditolak.")
    stream.seek(0)
    digest = hashlib.sha256()
    gout = _bucket(db).new_file(
        filename=filename,
        contentType=content_type,
        document_id=document_id,
    )
    written = 0
    try:
        while True:
            chunk = stream.read(UPLOAD_CHUNK)
            if not chunk:
                break
            written += len(chunk)
            if written > size_bytes:
                raise ValueError("Ukuran stream melebihi deklarasi.")
            digest.update(chunk)
            gout.write(chunk)
        if written != size_bytes:
            raise ValueError("Ukuran stream tidak konsisten.")
        gout.close()
    except Exception:
        try:
            gout.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            if getattr(gout, "_id", None) is not None:
                _bucket(db).delete(gout._id)
        except Exception:  # noqa: BLE001
            pass
        raise
    return str(gout._id), digest.hexdigest()


def delete_gridfs(db: Database, storage_key: str) -> None:
    try:
        _bucket(db).delete(ObjectId(storage_key))
    except Exception:  # noqa: BLE001
        pass


def open_stream(db: Database, storage_key: str) -> Any:
    return _bucket(db).get(ObjectId(storage_key))


def branch_used_bytes(db: Database, branch_scope: str) -> int:
    """Committed usage from active documents (not reserved holds)."""
    require_company_documents_indexes(db)
    pipeline = [
        {
            "$match": {
                "branch_scope": branch_scope,
                "deleted_at": None,
            }
        },
        {"$group": {"_id": None, "total": {"$sum": "$size_bytes"}}},
    ]
    rows = list(documents_collection(db).aggregate(pipeline))
    if not rows:
        return 0
    return int(rows[0].get("total") or 0)


def ensure_quota_row(
    db: Database, branch_scope: str, *, session: Any | None = None
) -> None:
    require_company_documents_indexes(db, session=session)
    try:
        quota_collection(db).insert_one(
            {
                "branch_scope": branch_scope,
                "committed_bytes": branch_used_bytes(db, branch_scope),
                "reserved_bytes": 0,
            },
            session=session,
        )
    except DuplicateKeyError:
        pass


def reserve_branch_quota(
    db: Database,
    *,
    branch_scope: str,
    size_bytes: int,
    max_branch_bytes: int,
    session: Any | None = None,
) -> None:
    """Atomic reservation — prevents concurrent uploads from overshooting quota."""
    if size_bytes <= 0:
        raise ValueError("Reservasi kuota membutuhkan ukuran positif.")
    require_company_documents_indexes(db, session=session)
    ensure_quota_row(db, branch_scope, session=session)
    updated = quota_collection(db).find_one_and_update(
        {
            "branch_scope": branch_scope,
            "$expr": {
                "$lte": [
                    {
                        "$add": [
                            "$committed_bytes",
                            "$reserved_bytes",
                            size_bytes,
                        ]
                    },
                    max_branch_bytes,
                ]
            },
        },
        {"$inc": {"reserved_bytes": size_bytes}},
        return_document=ReturnDocument.AFTER,
        session=session,
    )
    if updated is None:
        raise ValueError("Kuota penyimpanan cabang habis.")


def commit_branch_quota(
    db: Database,
    *,
    branch_scope: str,
    size_bytes: int,
    session: Any | None = None,
) -> None:
    require_company_documents_indexes(db, session=session)
    quota_collection(db).update_one(
        {"branch_scope": branch_scope},
        {
            "$inc": {
                "committed_bytes": size_bytes,
                "reserved_bytes": -size_bytes,
            }
        },
        session=session,
    )


def release_branch_quota(
    db: Database,
    *,
    branch_scope: str,
    size_bytes: int,
    session: Any | None = None,
) -> None:
    """Release a reservation after failed upload — never touches committed."""
    require_company_documents_indexes(db, session=session)
    # Clamp at zero so double-release stays idempotent.
    quota_collection(db).update_one(
        {"branch_scope": branch_scope},
        [
            {
                "$set": {
                    "reserved_bytes": {
                        "$max": [
                            0,
                            {"$subtract": ["$reserved_bytes", size_bytes]},
                        ]
                    }
                }
            }
        ],
        session=session,
    )


def adjust_committed_quota(
    db: Database,
    *,
    branch_scope: str,
    delta_bytes: int,
    session: Any | None = None,
) -> None:
    """Adjust committed usage on trash/restore without touching reservations.

    When ``session`` is set, the quota row must already exist — do not insert
    inside a multi-doc transaction (DuplicateKeyError aborts the txn).
    """
    require_company_documents_indexes(db, session=session)
    if session is None:
        ensure_quota_row(db, branch_scope)
    if delta_bytes == 0:
        return
    res = quota_collection(db).update_one(
        {"branch_scope": branch_scope},
        {"$inc": {"committed_bytes": delta_bytes}},
        session=session,
    )
    if res.matched_count == 0:
        raise RuntimeError(
            f"Baris kuota cabang belum siap: {branch_scope}"
        )


def list_children(
    db: Database,
    *,
    branch_scope: str,
    parent_folder_id: str | None,
    trash: bool,
    q: str | None,
    sort: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    require_company_documents_indexes(db)
    deleted = {"$ne": None} if trash else None
    folder_query: dict[str, Any] = {
        "branch_scope": branch_scope,
        "parent_folder_id": parent_folder_id,
        "deleted_at": deleted,
    }
    file_query: dict[str, Any] = {
        "branch_scope": branch_scope,
        "folder_id": parent_folder_id,
        "deleted_at": deleted,
    }
    if q:
        needle = q.strip()
        if needle:
            folder_query["name"] = {"$regex": re.escape(needle), "$options": "i"}
            file_query["$or"] = [
                {"name": {"$regex": re.escape(needle), "$options": "i"}},
                {"original_filename": {"$regex": re.escape(needle), "$options": "i"}},
                {"extension": {"$regex": re.escape(needle), "$options": "i"}},
            ]

    sort_key = "name_lower"
    sort_dir = ASCENDING
    if sort == "name_desc":
        sort_dir = DESCENDING
    elif sort == "updated_asc":
        sort_key = "updated_at"
        sort_dir = ASCENDING
    elif sort == "updated_desc":
        sort_key = "updated_at"
        sort_dir = DESCENDING
    elif sort == "size_asc":
        sort_key = "size_bytes"
        sort_dir = ASCENDING
    elif sort == "size_desc":
        sort_key = "size_bytes"
        sort_dir = DESCENDING

    folders = list(
        folders_collection(db)
        .find(folder_query, {"_id": 0})
        .sort(sort_key if sort_key != "size_bytes" else "name_lower", sort_dir)
    )
    files = list(
        documents_collection(db).find(file_query, {"_id": 0}).sort(sort_key, sort_dir)
    )
    for f in files:
        if "storage_key" in f:
            f["storage_key"] = str(f["storage_key"])
        f["preview_allowed"] = is_safe_preview(str(f.get("content_type") or ""))
    return folders, files


def update_folder(
    db: Database,
    folder_id: str,
    expected_version: int,
    patch: dict[str, Any],
    *,
    session: Any | None = None,
) -> dict[str, Any] | None:
    require_company_documents_indexes(db, session=session)
    patch = dict(patch)
    patch["version"] = expected_version + 1
    patch["updated_at"] = _now()
    try:
        res = folders_collection(db).find_one_and_update(
            {
                "folder_id": folder_id,
                "version": expected_version,
                "deleted_at": None,
            },
            {"$set": patch},
            return_document=ReturnDocument.AFTER,
            projection={"_id": 0},
            session=session,
        )
    except DuplicateKeyError as exc:
        raise ValueError("Nama folder bentrok di lokasi tujuan.") from exc
    return res


def update_document(
    db: Database,
    document_id: str,
    expected_version: int,
    patch: dict[str, Any],
    *,
    session: Any | None = None,
) -> dict[str, Any] | None:
    require_company_documents_indexes(db, session=session)
    patch = dict(patch)
    patch["version"] = expected_version + 1
    patch["updated_at"] = _now()
    try:
        res = documents_collection(db).find_one_and_update(
            {
                "document_id": document_id,
                "version": expected_version,
                "deleted_at": None,
            },
            {"$set": patch},
            return_document=ReturnDocument.AFTER,
            projection={"_id": 0},
            session=session,
        )
    except DuplicateKeyError as exc:
        raise ValueError("Nama dokumen bentrok di lokasi tujuan.") from exc
    if res and "storage_key" in res:
        res["storage_key"] = str(res["storage_key"])
    return res


def soft_delete_folder(
    db: Database,
    folder_id: str,
    *,
    actor: str,
    expected_version: int,
    session: Any | None = None,
) -> dict[str, Any] | None:
    return update_folder(
        db,
        folder_id,
        expected_version,
        {"deleted_at": _now(), "deleted_by": actor},
        session=session,
    )


def soft_delete_document(
    db: Database,
    document_id: str,
    *,
    actor: str,
    expected_version: int,
    session: Any | None = None,
) -> dict[str, Any] | None:
    return update_document(
        db,
        document_id,
        expected_version,
        {"deleted_at": _now(), "deleted_by": actor},
        session=session,
    )


def restore_folder(
    db: Database,
    folder_id: str,
    *,
    actor: str,
    expected_version: int,
    session: Any | None = None,
) -> dict[str, Any] | None:
    require_company_documents_indexes(db, session=session)
    patch = {
        "deleted_at": None,
        "deleted_by": None,
        "updated_by": actor,
        "version": expected_version + 1,
        "updated_at": _now(),
    }
    try:
        return folders_collection(db).find_one_and_update(
            {
                "folder_id": folder_id,
                "version": expected_version,
                "deleted_at": {"$ne": None},
            },
            {"$set": patch},
            return_document=ReturnDocument.AFTER,
            projection={"_id": 0},
            session=session,
        )
    except DuplicateKeyError as exc:
        raise ValueError("Restore gagal: nama folder bentrok.") from exc


def restore_document(
    db: Database,
    document_id: str,
    *,
    actor: str,
    expected_version: int,
    session: Any | None = None,
) -> dict[str, Any] | None:
    require_company_documents_indexes(db, session=session)
    patch = {
        "deleted_at": None,
        "deleted_by": None,
        "updated_by": actor,
        "version": expected_version + 1,
        "updated_at": _now(),
    }
    try:
        res = documents_collection(db).find_one_and_update(
            {
                "document_id": document_id,
                "version": expected_version,
                "deleted_at": {"$ne": None},
            },
            {"$set": patch},
            return_document=ReturnDocument.AFTER,
            projection={"_id": 0},
            session=session,
        )
    except DuplicateKeyError as exc:
        raise ValueError("Restore gagal: nama dokumen bentrok.") from exc
    if res and "storage_key" in res:
        res["storage_key"] = str(res["storage_key"])
    return res


def sha256_bytes(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()

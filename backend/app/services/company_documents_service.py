"""Dokumen Perusahaan — folder/file management with fail-closed RBAC."""

from __future__ import annotations

import random
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from io import BytesIO
from typing import Any, BinaryIO, Callable

from pymongo.database import Database
from pymongo.errors import ConnectionFailure, OperationFailure

from app.auth.permissions import (
    PERM_DOCUMENTS_DELETE,
    PERM_DOCUMENTS_DOWNLOAD,
    PERM_DOCUMENTS_EDIT,
    PERM_DOCUMENTS_MANAGE,
    PERM_DOCUMENTS_UPLOAD,
    PERM_DOCUMENTS_VIEW,
    has_permission,
)
from app.auth.roles import is_super_admin
from app.config import get_settings
from app.repositories import company_documents_repository as docs
from app.repositories import org_master_repository as org
from app.services.audit_log import append_audit_event
from app.services.branch_identity import normalize_branch_identity
from app.services.object_auth import (
    ObjectAuthError,
    actor_email,
    bypasses_branch,
    user_branch_ids,
)


class DocumentsPermissionError(PermissionError):
    pass


class DocumentsNotFoundError(LookupError):
    pass


class DocumentsValidationError(ValueError):
    pass


class DocumentsConflictError(RuntimeError):
    pass


def require_documents_permission(user: dict[str, Any], permission: str) -> None:
    if is_super_admin(user.get("role")):
        return
    if not has_permission(user, permission):
        raise DocumentsPermissionError("Akses Dokumen Perusahaan ditolak.")


def assert_documents_branch(user: dict[str, Any], branch_id: str) -> str:
    code = normalize_branch_identity(branch_id)
    if not code:
        raise DocumentsValidationError("Cabang wajib diisi.")
    if bypasses_branch(user):
        return code
    allowed = user_branch_ids(user)
    if not allowed or code not in allowed:
        raise ObjectAuthError("Akses cabang ditolak untuk Dokumen Perusahaan.")
    return code


def _require_branch_exists(db: Database, branch_id: str) -> None:
    if org.get_branch(db, branch_id) is None:
        raise DocumentsValidationError(f"Cabang tidak ditemukan: {branch_id}")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _audit(
    db: Database,
    *,
    action: str,
    actor: str,
    detail: dict[str, Any],
) -> None:
    append_audit_event(
        db,
        action=action,
        actor_email=actor,
        target_email=None,
        detail=detail,
    )


def list_accessible_branches(
    db: Database, user: dict[str, Any]
) -> list[dict[str, str]]:
    require_documents_permission(user, PERM_DOCUMENTS_VIEW)
    if bypasses_branch(user):
        rows = org.list_active_branches(db)
        return [
            {"code": str(r["code"]), "name": str(r.get("name") or r["code"])}
            for r in rows
        ]
    out: list[dict[str, str]] = []
    for code in sorted(user_branch_ids(user)):
        row = org.get_branch(db, code)
        out.append(
            {
                "code": code,
                "name": str((row or {}).get("name") or code),
            }
        )
    return out


def quota(db: Database, user: dict[str, Any], branch_id: str) -> dict[str, Any]:
    require_documents_permission(user, PERM_DOCUMENTS_VIEW)
    code = assert_documents_branch(user, branch_id)
    settings = get_settings()
    used = docs.branch_used_bytes(db, code)
    return {
        "branch_id": code,
        "used_bytes": used,
        "max_branch_bytes": settings.documents_max_branch_bytes,
        "max_upload_bytes": settings.documents_max_upload_bytes,
    }


def browse(
    db: Database,
    user: dict[str, Any],
    *,
    branch_id: str,
    folder_id: str | None,
    trash: bool,
    q: str | None,
    sort: str,
) -> dict[str, Any]:
    require_documents_permission(user, PERM_DOCUMENTS_VIEW)
    if trash:
        require_documents_permission(user, PERM_DOCUMENTS_MANAGE)
    code = assert_documents_branch(user, branch_id)
    breadcrumb: list[dict[str, Any]] = []
    parent_id: str | None = None
    if folder_id:
        folder = docs.get_folder(db, folder_id, include_deleted=trash)
        if folder is None or folder.get("branch_scope") != code:
            raise DocumentsNotFoundError("Folder tidak ditemukan.")
        parent_id = folder["folder_id"]
        for anc_id in folder.get("path_ids") or []:
            anc = docs.get_folder(db, anc_id, include_deleted=True)
            if anc:
                breadcrumb.append(
                    {"folder_id": anc["folder_id"], "name": anc["name"]}
                )
        breadcrumb.append(
            {"folder_id": folder["folder_id"], "name": folder["name"]}
        )
    folders, files = docs.list_children(
        db,
        branch_scope=code,
        parent_folder_id=parent_id,
        trash=trash,
        q=q,
        sort=sort or "name_asc",
    )
    return {
        "branch_id": code,
        "folder_id": parent_id,
        "breadcrumb": breadcrumb,
        "folders": [docs.public_folder(f) for f in folders],
        "files": [docs.public_document(f) for f in files],
        "trash": trash,
    }


def create_folder(
    db: Database,
    user: dict[str, Any],
    *,
    branch_id: str,
    name: str,
    parent_folder_id: str | None,
) -> dict[str, Any]:
    require_documents_permission(user, PERM_DOCUMENTS_EDIT)
    code = assert_documents_branch(user, branch_id)
    _require_branch_exists(db, code)
    actor = actor_email(user)
    display = docs.sanitize_display_name(name)
    path_ids: list[str] = []
    if parent_folder_id:
        parent = docs.get_folder(db, parent_folder_id)
        if parent is None or parent.get("branch_scope") != code:
            raise DocumentsNotFoundError("Folder induk tidak ditemukan.")
        path_ids = list(parent.get("path_ids") or []) + [parent["folder_id"]]
    now = _now()
    folder = {
        "folder_id": docs.new_folder_id(),
        "parent_folder_id": parent_folder_id,
        "name": display,
        "name_lower": display.lower(),
        "branch_scope": code,
        "path_ids": path_ids,
        "version": 1,
        "created_by": actor,
        "updated_by": actor,
        "created_at": now,
        "updated_at": now,
        "deleted_at": None,
        "deleted_by": None,
    }
    saved = docs.insert_folder(db, folder)
    _audit(
        db,
        action="documents.folder.create",
        actor=actor,
        detail={
            "folder_id": saved["folder_id"],
            "branch_scope": code,
            "name": display,
            "parent_folder_id": parent_folder_id,
        },
    )
    return saved


def rename_folder(
    db: Database,
    user: dict[str, Any],
    *,
    folder_id: str,
    name: str,
    expected_version: int,
) -> dict[str, Any]:
    require_documents_permission(user, PERM_DOCUMENTS_EDIT)
    folder = docs.get_folder(db, folder_id)
    if folder is None:
        raise DocumentsNotFoundError("Folder tidak ditemukan.")
    code = assert_documents_branch(user, folder["branch_scope"])
    actor = actor_email(user)
    display = docs.sanitize_display_name(name)
    updated = docs.update_folder(
        db,
        folder_id,
        expected_version,
        {
            "name": display,
            "name_lower": display.lower(),
            "updated_by": actor,
        },
    )
    if updated is None:
        raise DocumentsConflictError("Folder berubah — muat ulang lalu coba lagi.")
    _audit(
        db,
        action="documents.folder.rename",
        actor=actor,
        detail={
            "folder_id": folder_id,
            "branch_scope": code,
            "name": display,
        },
    )
    return docs.public_folder(updated)


def _run_docs_transaction(
    db: Database, operation: Callable[[Any], Any], *, attempts: int = 5
) -> Any:
    """Mongo multi-doc transaction with transient retry (replica-set required)."""
    last_error: Exception | None = None
    total = max(1, attempts)
    for attempt in range(total):
        try:
            with db.client.start_session() as session:
                with session.start_transaction():
                    return operation(session)
        except (ConnectionFailure, OperationFailure) as exc:
            if getattr(exc, "has_error_label", lambda _l: False)(
                "TransientTransactionError"
            ):
                last_error = exc
                if attempt + 1 < total:
                    time.sleep(0.005 + random.random() * 0.02 * (attempt + 1))
                    continue
            raise
    raise last_error if last_error else RuntimeError("Transaksi dokumen gagal.")


def move_folder(
    db: Database,
    user: dict[str, Any],
    *,
    folder_id: str,
    new_parent_folder_id: str | None,
    expected_version: int,
) -> dict[str, Any]:
    require_documents_permission(user, PERM_DOCUMENTS_EDIT)
    folder = docs.get_folder(db, folder_id)
    if folder is None:
        raise DocumentsNotFoundError("Folder tidak ditemukan.")
    code = assert_documents_branch(user, folder["branch_scope"])
    if new_parent_folder_id == folder_id:
        raise DocumentsValidationError("Tidak dapat memindahkan folder ke dirinya sendiri.")
    path_ids: list[str] = []
    if new_parent_folder_id:
        parent = docs.get_folder(db, new_parent_folder_id)
        if parent is None or parent.get("branch_scope") != code:
            raise DocumentsNotFoundError("Folder tujuan tidak ditemukan.")
        parent_path = list(parent.get("path_ids") or []) + [parent["folder_id"]]
        if folder_id in parent_path:
            raise DocumentsValidationError(
                "Tidak dapat memindahkan folder ke dalam turunannya."
            )
        path_ids = parent_path
    actor = actor_email(user)
    new_prefix = path_ids + [folder_id]

    def _txn(session: Any) -> dict[str, Any]:
        updated = docs.update_folder(
            db,
            folder_id,
            expected_version,
            {
                "parent_folder_id": new_parent_folder_id,
                "path_ids": path_ids,
                "updated_by": actor,
            },
            session=session,
        )
        if updated is None:
            raise DocumentsConflictError("Folder berubah — muat ulang lalu coba lagi.")
        _repath_descendants(
            db,
            folder_id=folder_id,
            new_prefix=new_prefix,
            session=session,
        )
        return updated

    updated = _run_docs_transaction(db, _txn)
    _audit(
        db,
        action="documents.folder.move",
        actor=actor,
        detail={
            "folder_id": folder_id,
            "branch_scope": code,
            "new_parent_folder_id": new_parent_folder_id,
        },
    )
    return docs.public_folder(updated)


def _repath_descendants(
    db: Database,
    *,
    folder_id: str,
    new_prefix: list[str],
    session: Any | None = None,
) -> None:
    """Update path_ids for descendants after a move (same transaction when provided)."""
    coll = docs.folders_collection(db)
    for child in coll.find(
        {"path_ids": folder_id, "deleted_at": None},
        {"folder_id": 1, "path_ids": 1, "parent_folder_id": 1},
        session=session,
    ):
        old_path = list(child.get("path_ids") or [])
        try:
            idx = old_path.index(folder_id)
        except ValueError:
            continue
        rebuilt = new_prefix + old_path[idx + 1 :]
        coll.update_one(
            {"folder_id": child["folder_id"]},
            {"$set": {"path_ids": rebuilt, "updated_at": _now()}},
            session=session,
        )


def trash_folder(
    db: Database,
    user: dict[str, Any],
    *,
    folder_id: str,
    expected_version: int,
) -> dict[str, Any]:
    require_documents_permission(user, PERM_DOCUMENTS_DELETE)
    folder = docs.get_folder(db, folder_id)
    if folder is None:
        raise DocumentsNotFoundError("Folder tidak ditemukan.")
    code = assert_documents_branch(user, folder["branch_scope"])
    actor = actor_email(user)
    batch = uuid.uuid4().hex

    # Snapshot files that will be trashed (pre-txn) for quota adjustment size.
    descendant_folder_ids = [
        f["folder_id"]
        for f in docs.folders_collection(db).find(
            {
                "branch_scope": code,
                "path_ids": folder_id,
                "deleted_at": None,
            },
            {"folder_id": 1},
        )
    ]
    subtree_ids = [folder_id] + descendant_folder_ids
    to_trash = list(
        docs.documents_collection(db).find(
            {
                "branch_scope": code,
                "folder_id": {"$in": subtree_ids},
                "deleted_at": None,
            },
            {"size_bytes": 1},
        )
    )
    freed = sum(int(r.get("size_bytes") or 0) for r in to_trash)
    # Quota row must exist before txn — inserts inside txn can abort on DupKey.
    docs.ensure_quota_row(db, code)

    def _txn(session: Any) -> dict[str, Any]:
        updated = docs.soft_delete_folder(
            db,
            folder_id,
            actor=actor,
            expected_version=expected_version,
            session=session,
        )
        if updated is None:
            raise DocumentsConflictError("Folder berubah — muat ulang lalu coba lagi.")
        now = _now()
        docs.folders_collection(db).update_one(
            {"folder_id": folder_id},
            {"$set": {"trash_batch_id": batch}},
            session=session,
        )
        docs.folders_collection(db).update_many(
            {
                "branch_scope": code,
                "path_ids": folder_id,
                "deleted_at": None,
            },
            {
                "$set": {
                    "deleted_at": now,
                    "deleted_by": actor,
                    "trash_batch_id": batch,
                    "updated_at": now,
                },
                "$inc": {"version": 1},
            },
            session=session,
        )
        docs.documents_collection(db).update_many(
            {
                "branch_scope": code,
                "folder_id": {"$in": subtree_ids},
                "deleted_at": None,
            },
            {
                "$set": {
                    "deleted_at": now,
                    "deleted_by": actor,
                    "trash_batch_id": batch,
                    "updated_at": now,
                },
                "$inc": {"version": 1},
            },
            session=session,
        )
        if freed:
            docs.adjust_committed_quota(
                db, branch_scope=code, delta_bytes=-freed, session=session
            )
        return {**updated, "trash_batch_id": batch}

    updated = _run_docs_transaction(db, _txn)
    _audit(
        db,
        action="documents.folder.trash",
        actor=actor,
        detail={"folder_id": folder_id, "branch_scope": code, "trash_batch_id": batch},
    )
    return docs.public_folder(updated)


def restore_folder(
    db: Database,
    user: dict[str, Any],
    *,
    folder_id: str,
    expected_version: int,
) -> dict[str, Any]:
    """Restore folder tree — reserve quota before any visibility change."""
    require_documents_permission(user, PERM_DOCUMENTS_MANAGE)
    folder = docs.get_folder(db, folder_id, include_deleted=True)
    if folder is None or folder.get("deleted_at") is None:
        raise DocumentsNotFoundError("Folder di tempat sampah tidak ditemukan.")
    code = assert_documents_branch(user, folder["branch_scope"])
    actor = actor_email(user)
    batch = folder.get("trash_batch_id")

    restore_total = 0
    if batch:
        restore_files = list(
            docs.documents_collection(db).find(
                {"trash_batch_id": batch, "deleted_at": {"$ne": None}},
                {"size_bytes": 1},
            )
        )
        restore_total = sum(int(r.get("size_bytes") or 0) for r in restore_files)

    reserved = False
    if restore_total:
        settings = get_settings()
        try:
            docs.reserve_branch_quota(
                db,
                branch_scope=code,
                size_bytes=restore_total,
                max_branch_bytes=settings.documents_max_branch_bytes,
            )
        except ValueError as exc:
            raise DocumentsValidationError(str(exc)) from exc
        reserved = True

    try:

        def _txn(session: Any) -> dict[str, Any]:
            updated = docs.restore_folder(
                db,
                folder_id,
                actor=actor,
                expected_version=expected_version,
                session=session,
            )
            if updated is None:
                raise DocumentsConflictError(
                    "Restore folder gagal — bentrok atau versi berubah."
                )
            if batch:
                docs.folders_collection(db).update_many(
                    {"trash_batch_id": batch, "deleted_at": {"$ne": None}},
                    {
                        "$set": {
                            "deleted_at": None,
                            "deleted_by": None,
                            "updated_by": actor,
                            "updated_at": _now(),
                        },
                        "$inc": {"version": 1},
                        "$unset": {"trash_batch_id": ""},
                    },
                    session=session,
                )
                docs.documents_collection(db).update_many(
                    {"trash_batch_id": batch, "deleted_at": {"$ne": None}},
                    {
                        "$set": {
                            "deleted_at": None,
                            "deleted_by": None,
                            "updated_by": actor,
                            "updated_at": _now(),
                        },
                        "$inc": {"version": 1},
                        "$unset": {"trash_batch_id": ""},
                    },
                    session=session,
                )
                docs.folders_collection(db).update_one(
                    {"folder_id": folder_id},
                    {"$unset": {"trash_batch_id": ""}},
                    session=session,
                )
            if restore_total:
                docs.commit_branch_quota(
                    db,
                    branch_scope=code,
                    size_bytes=restore_total,
                    session=session,
                )
            return updated

        updated = _run_docs_transaction(db, _txn)
        reserved = False
    except Exception:
        if reserved:
            docs.release_branch_quota(
                db, branch_scope=code, size_bytes=restore_total
            )
        raise

    _audit(
        db,
        action="documents.folder.restore",
        actor=actor,
        detail={"folder_id": folder_id, "branch_scope": code, "trash_batch_id": batch},
    )
    return docs.public_folder(updated)


@dataclass
class StagedUpload:
    """Seekable staged upload — never requires full RAM contiguous buffer."""

    filename: str
    content_type: str | None
    stream: BinaryIO
    size_bytes: int
    idempotency_key: str | None
    head: bytes


def _coerce_staged(
    files: list[StagedUpload | tuple[str, str | None, bytes, str | None]],
) -> list[StagedUpload]:
    staged: list[StagedUpload] = []
    for item in files:
        if isinstance(item, StagedUpload):
            staged.append(item)
            continue
        filename, content_type, content, idem_key = item
        raw = content if isinstance(content, (bytes, bytearray)) else b""
        bio = BytesIO(bytes(raw))
        staged.append(
            StagedUpload(
                filename=filename,
                content_type=content_type,
                stream=bio,
                size_bytes=len(raw),
                idempotency_key=idem_key,
                head=bytes(raw[: docs.SNIFF_BYTES]),
            )
        )
    return staged


def upload_files(
    db: Database,
    user: dict[str, Any],
    *,
    branch_id: str,
    folder_id: str | None,
    files: list[StagedUpload | tuple[str, str | None, bytes, str | None]],
) -> list[dict[str, Any]]:
    """Upload one or more staged streams with atomic quota reservation."""
    require_documents_permission(user, PERM_DOCUMENTS_UPLOAD)
    code = assert_documents_branch(user, branch_id)
    _require_branch_exists(db, code)
    if folder_id:
        folder = docs.get_folder(db, folder_id)
        if folder is None or folder.get("branch_scope") != code:
            raise DocumentsNotFoundError("Folder tidak ditemukan.")
    settings = get_settings()
    staged = _coerce_staged(files)
    if len(staged) > settings.documents_max_files_per_request:
        raise DocumentsValidationError("Terlalu banyak file dalam satu permintaan.")
    total_request = sum(s.size_bytes for s in staged)
    if total_request > settings.documents_max_request_bytes:
        raise DocumentsValidationError("Total unggahan melebihi batas permintaan.")
    actor = actor_email(user)
    results: list[dict[str, Any]] = []
    for item in staged:
        if item.size_bytes <= 0:
            raise DocumentsValidationError("File kosong ditolak.")
        if item.size_bytes > settings.documents_max_upload_bytes:
            raise DocumentsValidationError("Ukuran file melebihi batas unggah.")
        display = docs.sanitize_display_name(item.filename)
        sniffed = docs.sniff_content_type(item.head, item.content_type)
        document_id = docs.new_document_id()
        storage_key: str | None = None
        reserved = False
        try:
            try:
                docs.reserve_branch_quota(
                    db,
                    branch_scope=code,
                    size_bytes=item.size_bytes,
                    max_branch_bytes=settings.documents_max_branch_bytes,
                )
            except ValueError as exc:
                raise DocumentsValidationError(str(exc)) from exc
            reserved = True
            storage_key, checksum = docs.store_stream(
                db,
                stream=item.stream,
                size_bytes=item.size_bytes,
                filename=display,
                content_type=sniffed,
                document_id=document_id,
            )
            now = _now()
            meta = {
                "document_id": document_id,
                "folder_id": folder_id,
                "name": display,
                "name_lower": display.lower(),
                "original_filename": display,
                "content_type": sniffed,
                "declared_content_type": (item.content_type or "")[:120] or None,
                "extension": docs.extension_of(display),
                "size_bytes": item.size_bytes,
                "storage_key": storage_key,
                "checksum": checksum,
                "branch_scope": code,
                "uploaded_by": actor,
                "updated_by": actor,
                "idempotency_key": (item.idempotency_key or "").strip() or None,
                "version": 1,
                "created_at": now,
                "updated_at": now,
                "deleted_at": None,
                "deleted_by": None,
            }
            saved = docs.insert_document_meta(db, meta)
            docs.commit_branch_quota(
                db, branch_scope=code, size_bytes=item.size_bytes
            )
            reserved = False
        except Exception:
            if storage_key:
                docs.delete_gridfs(db, storage_key)
            if reserved:
                docs.release_branch_quota(
                    db, branch_scope=code, size_bytes=item.size_bytes
                )
            raise
        _audit(
            db,
            action="documents.file.upload",
            actor=actor,
            detail={
                "document_id": document_id,
                "branch_scope": code,
                "folder_id": folder_id,
                "name": display,
                "size_bytes": item.size_bytes,
                "content_type": sniffed,
                "checksum": checksum,
            },
        )
        results.append(saved)
    return results


def rename_file(
    db: Database,
    user: dict[str, Any],
    *,
    document_id: str,
    name: str,
    expected_version: int,
) -> dict[str, Any]:
    require_documents_permission(user, PERM_DOCUMENTS_EDIT)
    doc = docs.get_document(db, document_id)
    if doc is None:
        raise DocumentsNotFoundError("Dokumen tidak ditemukan.")
    code = assert_documents_branch(user, doc["branch_scope"])
    actor = actor_email(user)
    display = docs.sanitize_display_name(name)
    updated = docs.update_document(
        db,
        document_id,
        expected_version,
        {
            "name": display,
            "name_lower": display.lower(),
            "extension": docs.extension_of(display),
            "updated_by": actor,
        },
    )
    if updated is None:
        raise DocumentsConflictError("Dokumen berubah — muat ulang lalu coba lagi.")
    _audit(
        db,
        action="documents.file.rename",
        actor=actor,
        detail={"document_id": document_id, "branch_scope": code, "name": display},
    )
    return docs.public_document(updated)


def move_file(
    db: Database,
    user: dict[str, Any],
    *,
    document_id: str,
    new_folder_id: str | None,
    expected_version: int,
) -> dict[str, Any]:
    require_documents_permission(user, PERM_DOCUMENTS_EDIT)
    doc = docs.get_document(db, document_id)
    if doc is None:
        raise DocumentsNotFoundError("Dokumen tidak ditemukan.")
    code = assert_documents_branch(user, doc["branch_scope"])
    if new_folder_id:
        folder = docs.get_folder(db, new_folder_id)
        if folder is None or folder.get("branch_scope") != code:
            raise DocumentsNotFoundError("Folder tujuan tidak ditemukan.")
    actor = actor_email(user)
    updated = docs.update_document(
        db,
        document_id,
        expected_version,
        {"folder_id": new_folder_id, "updated_by": actor},
    )
    if updated is None:
        raise DocumentsConflictError("Dokumen berubah — muat ulang lalu coba lagi.")
    _audit(
        db,
        action="documents.file.move",
        actor=actor,
        detail={
            "document_id": document_id,
            "branch_scope": code,
            "new_folder_id": new_folder_id,
        },
    )
    return docs.public_document(updated)


def trash_file(
    db: Database,
    user: dict[str, Any],
    *,
    document_id: str,
    expected_version: int,
) -> dict[str, Any]:
    require_documents_permission(user, PERM_DOCUMENTS_DELETE)
    doc = docs.get_document(db, document_id)
    if doc is None:
        raise DocumentsNotFoundError("Dokumen tidak ditemukan.")
    code = assert_documents_branch(user, doc["branch_scope"])
    actor = actor_email(user)
    size = int(doc.get("size_bytes") or 0)
    if size:
        # Quota row must exist before txn — inserts inside txn can abort on DupKey.
        docs.ensure_quota_row(db, code)

    def _txn(session: Any) -> dict[str, Any]:
        updated = docs.soft_delete_document(
            db,
            document_id,
            actor=actor,
            expected_version=expected_version,
            session=session,
        )
        if updated is None:
            raise DocumentsConflictError(
                "Dokumen berubah — muat ulang lalu coba lagi."
            )
        if size:
            docs.adjust_committed_quota(
                db, branch_scope=code, delta_bytes=-size, session=session
            )
        return updated

    updated = _run_docs_transaction(db, _txn)
    _audit(
        db,
        action="documents.file.trash",
        actor=actor,
        detail={"document_id": document_id, "branch_scope": code},
    )
    return docs.public_document(updated)


def restore_file(
    db: Database,
    user: dict[str, Any],
    *,
    document_id: str,
    expected_version: int,
) -> dict[str, Any]:
    require_documents_permission(user, PERM_DOCUMENTS_MANAGE)
    doc = docs.get_document(db, document_id, include_deleted=True)
    if doc is None or doc.get("deleted_at") is None:
        raise DocumentsNotFoundError("Dokumen di tempat sampah tidak ditemukan.")
    code = assert_documents_branch(user, doc["branch_scope"])
    actor = actor_email(user)
    size = int(doc.get("size_bytes") or 0)
    reserved = False
    if size:
        settings = get_settings()
        try:
            docs.reserve_branch_quota(
                db,
                branch_scope=code,
                size_bytes=size,
                max_branch_bytes=settings.documents_max_branch_bytes,
            )
        except ValueError as exc:
            raise DocumentsValidationError(str(exc)) from exc
        reserved = True
    try:

        def _txn(session: Any) -> dict[str, Any]:
            updated = docs.restore_document(
                db,
                document_id,
                actor=actor,
                expected_version=expected_version,
                session=session,
            )
            if updated is None:
                raise DocumentsConflictError(
                    "Restore gagal — bentrok atau versi berubah."
                )
            if size:
                docs.commit_branch_quota(
                    db, branch_scope=code, size_bytes=size, session=session
                )
            return updated

        updated = _run_docs_transaction(db, _txn)
        reserved = False
    except Exception:
        if reserved:
            docs.release_branch_quota(db, branch_scope=code, size_bytes=size)
        raise
    _audit(
        db,
        action="documents.file.restore",
        actor=actor,
        detail={"document_id": document_id, "branch_scope": code},
    )
    return docs.public_document(updated)


def file_detail(
    db: Database, user: dict[str, Any], *, document_id: str
) -> dict[str, Any]:
    require_documents_permission(user, PERM_DOCUMENTS_VIEW)
    doc = docs.get_document(db, document_id, include_deleted=True)
    if doc is None:
        raise DocumentsNotFoundError("Dokumen tidak ditemukan.")
    assert_documents_branch(user, doc["branch_scope"])
    if doc.get("deleted_at") is not None:
        require_documents_permission(user, PERM_DOCUMENTS_MANAGE)
    return docs.public_document(doc)


def open_download(
    db: Database,
    user: dict[str, Any],
    *,
    document_id: str,
    preview: bool,
) -> tuple[dict[str, Any], Any]:
    if preview:
        require_documents_permission(user, PERM_DOCUMENTS_VIEW)
    else:
        require_documents_permission(user, PERM_DOCUMENTS_DOWNLOAD)
    doc = docs.get_document(db, document_id)
    if doc is None:
        raise DocumentsNotFoundError("Dokumen tidak ditemukan.")
    assert_documents_branch(user, doc["branch_scope"])
    ctype = str(doc.get("content_type") or "application/octet-stream")
    if preview and not docs.is_safe_preview(ctype):
        raise DocumentsValidationError(
            "Pratinjau tidak tersedia untuk tipe file ini — unduh saja."
        )
    try:
        stream = docs.open_stream(db, str(doc["storage_key"]))
    except Exception as exc:  # noqa: BLE001
        raise DocumentsNotFoundError("File fisik tidak ditemukan di penyimpanan.") from exc
    actor = actor_email(user)
    _audit(
        db,
        action="documents.file.preview" if preview else "documents.file.download",
        actor=actor,
        detail={
            "document_id": document_id,
            "branch_scope": doc["branch_scope"],
            "preview": preview,
        },
    )
    return doc, stream

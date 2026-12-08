"""M13 restore atomicity — quota before visibility; no partial trees."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

import pytest
from pymongo.database import Database

from app.auth.permissions import (
    PERM_DOCUMENTS_DELETE,
    PERM_DOCUMENTS_DOWNLOAD,
    PERM_DOCUMENTS_EDIT,
    PERM_DOCUMENTS_MANAGE,
    PERM_DOCUMENTS_UPLOAD,
    PERM_DOCUMENTS_VIEW,
)
from app.config import clear_settings_cache
from app.repositories import company_documents_repository as docs
from app.repositories.org_master_repository import upsert_branch
from app.services import company_documents_service as svc

ALL_DOC_PERMS = [
    PERM_DOCUMENTS_VIEW,
    PERM_DOCUMENTS_DOWNLOAD,
    PERM_DOCUMENTS_UPLOAD,
    PERM_DOCUMENTS_EDIT,
    PERM_DOCUMENTS_DELETE,
    PERM_DOCUMENTS_MANAGE,
]

EDITOR = {
    "email": "docs-edit@eternal.local",
    "email_normalized": "docs-edit@eternal.local",
    "role": "user",
    "branch_ids": ["50"],
    "effective_module_permissions": ALL_DOC_PERMS,
}


@pytest.fixture()
def docs_env(db: Database) -> Database:
    upsert_branch(db, code="50", name="Yogyakarta", is_active=True)
    return db


def _tree_with_files(db: Database) -> dict[str, Any]:
    root = svc.create_folder(
        db, EDITOR, branch_id="50", name="RootRestore", parent_folder_id=None
    )
    child = svc.create_folder(
        db,
        EDITOR,
        branch_id="50",
        name="ChildRestore",
        parent_folder_id=root["folder_id"],
    )
    f1 = svc.upload_files(
        db,
        EDITOR,
        branch_id="50",
        folder_id=root["folder_id"],
        files=[("a.bin", None, b"a" * 800, "a1")],
    )[0]
    f2 = svc.upload_files(
        db,
        EDITOR,
        branch_id="50",
        folder_id=child["folder_id"],
        files=[("b.bin", None, b"b" * 800, "b1")],
    )[0]
    return {"root": root, "child": child, "f1": f1, "f2": f2}


def test_restore_folder_quota_fail_keeps_tree_trashed(
    docs_env: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOCUMENTS_MAX_BRANCH_BYTES", "2000")
    clear_settings_cache()
    tree = _tree_with_files(docs_env)
    root = docs.get_folder(docs_env, tree["root"]["folder_id"])
    assert root is not None
    trashed = svc.trash_folder(
        docs_env,
        EDITOR,
        folder_id=root["folder_id"],
        expected_version=root["version"],
    )
    # Fill remaining quota so restore (1600) cannot fit.
    svc.upload_files(
        docs_env,
        EDITOR,
        branch_id="50",
        folder_id=None,
        files=[("fill.bin", None, b"f" * 1500, "fill")],
    )
    with pytest.raises(svc.DocumentsValidationError, match="Kuota"):
        svc.restore_folder(
            docs_env,
            EDITOR,
            folder_id=trashed["folder_id"],
            expected_version=trashed["version"],
        )
    still = docs.get_folder(
        docs_env, trashed["folder_id"], include_deleted=True
    )
    assert still is not None
    assert still.get("deleted_at") is not None
    child = docs.get_folder(
        docs_env, tree["child"]["folder_id"], include_deleted=True
    )
    assert child is not None
    assert child.get("deleted_at") is not None
    for doc_id in (tree["f1"]["document_id"], tree["f2"]["document_id"]):
        d = docs.get_document(docs_env, doc_id, include_deleted=True)
        assert d is not None
        assert d.get("deleted_at") is not None
    row = docs.quota_collection(docs_env).find_one({"branch_scope": "50"})
    assert int(row.get("reserved_bytes") or 0) == 0
    clear_settings_cache()


def test_restore_file_quota_fail_leaves_file_trashed(
    docs_env: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOCUMENTS_MAX_BRANCH_BYTES", "2000")
    clear_settings_cache()
    uploaded = svc.upload_files(
        docs_env,
        EDITOR,
        branch_id="50",
        folder_id=None,
        files=[("solo.bin", None, b"s" * 800, "solo")],
    )[0]
    trashed = svc.trash_file(
        docs_env,
        EDITOR,
        document_id=uploaded["document_id"],
        expected_version=uploaded["version"],
    )
    svc.upload_files(
        docs_env,
        EDITOR,
        branch_id="50",
        folder_id=None,
        files=[("block.bin", None, b"b" * 1500, "block")],
    )
    with pytest.raises(svc.DocumentsValidationError, match="Kuota"):
        svc.restore_file(
            docs_env,
            EDITOR,
            document_id=trashed["document_id"],
            expected_version=trashed["version"],
        )
    d = docs.get_document(
        docs_env, trashed["document_id"], include_deleted=True
    )
    assert d is not None and d.get("deleted_at") is not None
    row = docs.quota_collection(docs_env).find_one({"branch_scope": "50"})
    assert int(row.get("reserved_bytes") or 0) == 0
    clear_settings_cache()


def test_concurrent_restore_and_upload_quota(
    docs_env: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOCUMENTS_MAX_UPLOAD_BYTES", "2000")
    monkeypatch.setenv("DOCUMENTS_MAX_BRANCH_BYTES", "2500")
    monkeypatch.setenv("DOCUMENTS_MAX_REQUEST_BYTES", "10000")
    clear_settings_cache()
    uploaded = svc.upload_files(
        docs_env,
        EDITOR,
        branch_id="50",
        folder_id=None,
        files=[("need.bin", None, b"n" * 1500, "need")],
    )[0]
    trashed = svc.trash_file(
        docs_env,
        EDITOR,
        document_id=uploaded["document_id"],
        expected_version=uploaded["version"],
    )
    # After trash, committed≈0; both restore(1500) and upload(1500) compete for 2500.

    def _restore() -> str:
        try:
            svc.restore_file(
                docs_env,
                EDITOR,
                document_id=trashed["document_id"],
                expected_version=trashed["version"],
            )
            return "restore"
        except svc.DocumentsValidationError:
            return "quota"
        except svc.DocumentsConflictError:
            return "conflict"

    def _upload() -> str:
        try:
            svc.upload_files(
                docs_env,
                EDITOR,
                branch_id="50",
                folder_id=None,
                files=[("race.bin", None, b"r" * 1500, "race")],
            )
            return "upload"
        except svc.DocumentsValidationError:
            return "quota"

    results: list[str] = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = [pool.submit(_restore), pool.submit(_upload)]
        for fut in as_completed(futs):
            results.append(fut.result())

    assert results.count("quota") == 1
    assert ("restore" in results) ^ ("upload" in results)
    used = docs.branch_used_bytes(docs_env, "50")
    assert used <= 2500
    assert used == 1500
    row = docs.quota_collection(docs_env).find_one({"branch_scope": "50"})
    assert int(row.get("reserved_bytes") or 0) == 0
    clear_settings_cache()


def test_move_folder_repaths_descendants_atomically(docs_env: Database) -> None:
    a = svc.create_folder(
        docs_env, EDITOR, branch_id="50", name="A", parent_folder_id=None
    )
    b = svc.create_folder(
        docs_env,
        EDITOR,
        branch_id="50",
        name="B",
        parent_folder_id=a["folder_id"],
    )
    c = svc.create_folder(
        docs_env,
        EDITOR,
        branch_id="50",
        name="C",
        parent_folder_id=b["folder_id"],
    )
    dest = svc.create_folder(
        docs_env, EDITOR, branch_id="50", name="Dest", parent_folder_id=None
    )
    moved = svc.move_folder(
        docs_env,
        EDITOR,
        folder_id=b["folder_id"],
        new_parent_folder_id=dest["folder_id"],
        expected_version=b["version"],
    )
    assert moved["parent_folder_id"] == dest["folder_id"]
    assert moved["path_ids"] == [dest["folder_id"]]
    child = docs.get_folder(docs_env, c["folder_id"])
    assert child is not None
    assert child["path_ids"] == [dest["folder_id"], b["folder_id"]]

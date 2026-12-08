"""M13 trash_file — soft-delete + quota adjust share one Mongo transaction."""

from __future__ import annotations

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


def test_trash_file_quota_failure_rolls_back_soft_delete(
    docs_env: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Injected quota failure after soft-delete must leave the file active."""
    uploaded = svc.upload_files(
        docs_env,
        EDITOR,
        branch_id="50",
        folder_id=None,
        files=[("keep.bin", None, b"k" * 500, "keep")],
    )[0]
    committed_before = docs.quota_collection(docs_env).find_one(
        {"branch_scope": "50"}
    )
    used_before = docs.branch_used_bytes(docs_env, "50")
    assert used_before == 500

    def _boom(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        raise RuntimeError("injected quota failure")

    monkeypatch.setattr(docs, "adjust_committed_quota", _boom)

    with pytest.raises(RuntimeError, match="injected quota failure"):
        svc.trash_file(
            docs_env,
            EDITOR,
            document_id=uploaded["document_id"],
            expected_version=uploaded["version"],
        )

    still = docs.get_document(docs_env, uploaded["document_id"])
    assert still is not None
    assert still.get("deleted_at") is None
    assert int(still.get("version") or 0) == int(uploaded["version"])
    assert docs.branch_used_bytes(docs_env, "50") == used_before
    row = docs.quota_collection(docs_env).find_one({"branch_scope": "50"})
    assert row is not None
    assert int(row.get("committed_bytes") or 0) == int(
        (committed_before or {}).get("committed_bytes") or used_before
    )


def test_trash_file_success_updates_quota(docs_env: Database) -> None:
    uploaded = svc.upload_files(
        docs_env,
        EDITOR,
        branch_id="50",
        folder_id=None,
        files=[("gone.bin", None, b"g" * 400, "gone")],
    )[0]
    trashed = svc.trash_file(
        docs_env,
        EDITOR,
        document_id=uploaded["document_id"],
        expected_version=uploaded["version"],
    )
    assert trashed.get("deleted_at") is not None
    assert docs.branch_used_bytes(docs_env, "50") == 0
    row = docs.quota_collection(docs_env).find_one({"branch_scope": "50"})
    assert int(row.get("committed_bytes") or 0) == 0

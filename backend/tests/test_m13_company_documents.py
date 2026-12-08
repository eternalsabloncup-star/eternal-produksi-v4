"""M13 Dokumen Perusahaan — permissions, branch, upload security, trash."""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient
from pymongo.database import Database

from app.auth.permissions import (
    PERM_DOCUMENTS_DELETE,
    PERM_DOCUMENTS_DOWNLOAD,
    PERM_DOCUMENTS_EDIT,
    PERM_DOCUMENTS_MANAGE,
    PERM_DOCUMENTS_UPLOAD,
    PERM_DOCUMENTS_VIEW,
)
from app.repositories.org_master_repository import upsert_branch
from app.services import company_documents_service as svc
from app.services.object_auth import ObjectAuthError
from tests.scheduling_operator_fixtures import upsert_test_user

PASSWORD = "password-kuat-123"

ALL_DOC_PERMS = [
    PERM_DOCUMENTS_VIEW,
    PERM_DOCUMENTS_DOWNLOAD,
    PERM_DOCUMENTS_UPLOAD,
    PERM_DOCUMENTS_EDIT,
    PERM_DOCUMENTS_DELETE,
    PERM_DOCUMENTS_MANAGE,
]

VIEWER = {
    "email": "docs-view@eternal.local",
    "email_normalized": "docs-view@eternal.local",
    "role": "user",
    "branch_ids": ["50"],
    "effective_module_permissions": [PERM_DOCUMENTS_VIEW],
}

EDITOR = {
    "email": "docs-edit@eternal.local",
    "email_normalized": "docs-edit@eternal.local",
    "role": "user",
    "branch_ids": ["50"],
    "effective_module_permissions": ALL_DOC_PERMS,
}

OTHER = {
    "email": "docs-other@eternal.local",
    "email_normalized": "docs-other@eternal.local",
    "role": "user",
    "branch_ids": ["150"],
    "effective_module_permissions": ALL_DOC_PERMS,
}

NONE_USER = {
    "email": "docs-none@eternal.local",
    "email_normalized": "docs-none@eternal.local",
    "role": "user",
    "branch_ids": ["50"],
    "effective_module_permissions": [],
}


@pytest.fixture()
def docs_env(db: Database) -> Database:
    upsert_branch(db, code="50", name="Yogyakarta", is_active=True)
    upsert_branch(db, code="150", name="Semarang", is_active=True)
    return db


def test_default_deny_without_permission(docs_env: Database) -> None:
    with pytest.raises(svc.DocumentsPermissionError):
        svc.browse(
            docs_env,
            NONE_USER,
            branch_id="50",
            folder_id=None,
            trash=False,
            q=None,
            sort="name_asc",
        )


def test_branch_isolation(docs_env: Database) -> None:
    folder = svc.create_folder(
        docs_env, EDITOR, branch_id="50", name="Kontrak", parent_folder_id=None
    )
    with pytest.raises(ObjectAuthError):
        svc.browse(
            docs_env,
            OTHER,
            branch_id="50",
            folder_id=None,
            trash=False,
            q=None,
            sort="name_asc",
        )
    uploaded = svc.upload_files(
        docs_env,
        EDITOR,
        branch_id="50",
        folder_id=None,
        files=[("x.pdf", "application/pdf", b"%PDF-1.4 x", None)],
    )[0]
    with pytest.raises(ObjectAuthError):
        svc.file_detail(docs_env, OTHER, document_id=uploaded["document_id"])
    # Same user wrong branch browse of other branch's folder id.
    with pytest.raises(svc.DocumentsNotFoundError):
        svc.browse(
            docs_env,
            OTHER,
            branch_id="150",
            folder_id=folder["folder_id"],
            trash=False,
            q=None,
            sort="name_asc",
        )


def test_folder_cycle_and_move_into_self(docs_env: Database) -> None:
    root = svc.create_folder(
        docs_env, EDITOR, branch_id="50", name="RootA", parent_folder_id=None
    )
    child = svc.create_folder(
        docs_env,
        EDITOR,
        branch_id="50",
        name="ChildA",
        parent_folder_id=root["folder_id"],
    )
    with pytest.raises(svc.DocumentsValidationError):
        svc.move_folder(
            docs_env,
            EDITOR,
            folder_id=root["folder_id"],
            new_parent_folder_id=child["folder_id"],
            expected_version=root["version"],
        )
    with pytest.raises(svc.DocumentsValidationError):
        svc.move_folder(
            docs_env,
            EDITOR,
            folder_id=root["folder_id"],
            new_parent_folder_id=root["folder_id"],
            expected_version=root["version"],
        )


def test_upload_arbitrary_extension_and_safe_preview(docs_env: Database) -> None:
    pdf = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
    exeish = b"MZ\x90\x00" + b"\x00" * 64
    html = b"<!DOCTYPE html><html><body><script>alert(1)</script></body></html>"
    items = svc.upload_files(
        docs_env,
        EDITOR,
        branch_id="50",
        folder_id=None,
        files=[
            ("report.pdf", "application/pdf", pdf, None),
            ("tool.exe", "application/octet-stream", exeish, None),
            ("page.html", "text/html", html, None),
        ],
    )
    assert len(items) == 3
    assert items[0]["preview_allowed"] is True
    assert items[0]["content_type"] == "application/pdf"
    assert items[1]["extension"] == "exe"
    assert items[1]["preview_allowed"] is False
    assert items[2]["content_type"] == "text/html"
    assert items[2]["preview_allowed"] is False
    with pytest.raises(svc.DocumentsValidationError):
        svc.open_download(
            docs_env, EDITOR, document_id=items[2]["document_id"], preview=True
        )
    # Download still works without executing.
    doc, stream = svc.open_download(
        docs_env, EDITOR, document_id=items[1]["document_id"], preview=False
    )
    assert doc["document_id"] == items[1]["document_id"]
    assert stream.read(2) == b"MZ"
    stream.close()


def test_path_traversal_filename_rejected(docs_env: Database) -> None:
    with pytest.raises(ValueError):
        svc.upload_files(
            docs_env,
            EDITOR,
            branch_id="50",
            folder_id=None,
            files=[("../etc/passwd", "text/plain", b"secret", None)],
        )


def test_size_and_quota_limits(docs_env: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import clear_settings_cache

    monkeypatch.setenv("DOCUMENTS_MAX_UPLOAD_BYTES", "1024")
    monkeypatch.setenv("DOCUMENTS_MAX_BRANCH_BYTES", "2048")
    clear_settings_cache()
    with pytest.raises(svc.DocumentsValidationError, match="batas unggah"):
        svc.upload_files(
            docs_env,
            EDITOR,
            branch_id="50",
            folder_id=None,
            files=[("big.bin", None, b"x" * 2000, None)],
        )
    svc.upload_files(
        docs_env,
        EDITOR,
        branch_id="50",
        folder_id=None,
        files=[("a.bin", None, b"x" * 1000, "idem-a")],
    )
    svc.upload_files(
        docs_env,
        EDITOR,
        branch_id="50",
        folder_id=None,
        files=[("b.bin", None, b"x" * 1000, "idem-b")],
    )
    with pytest.raises(svc.DocumentsValidationError, match="Kuota"):
        svc.upload_files(
            docs_env,
            EDITOR,
            branch_id="50",
            folder_id=None,
            files=[("c.bin", None, b"x" * 100, "idem-c")],
        )
    # Reset env for subsequent tests in same process if any.
    monkeypatch.delenv("DOCUMENTS_MAX_UPLOAD_BYTES", raising=False)
    monkeypatch.delenv("DOCUMENTS_MAX_BRANCH_BYTES", raising=False)
    clear_settings_cache()


def test_idempotent_upload_and_failed_cleanup(docs_env: Database) -> None:
    content = b"%PDF-1.4 tiny"
    first = svc.upload_files(
        docs_env,
        EDITOR,
        branch_id="50",
        folder_id=None,
        files=[("same.pdf", "application/pdf", content, "same-key")],
    )
    assert len(first) == 1
    with pytest.raises(ValueError):
        svc.upload_files(
            docs_env,
            EDITOR,
            branch_id="50",
            folder_id=None,
            files=[("same2.pdf", "application/pdf", content, "same-key")],
        )


def test_trash_restore_and_search(docs_env: Database) -> None:
    folder = svc.create_folder(
        docs_env, EDITOR, branch_id="50", name="Arsip", parent_folder_id=None
    )
    uploaded = svc.upload_files(
        docs_env,
        EDITOR,
        branch_id="50",
        folder_id=folder["folder_id"],
        files=[("nota.pdf", "application/pdf", b"%PDF-1.4 x", None)],
    )[0]
    svc.trash_file(
        docs_env,
        EDITOR,
        document_id=uploaded["document_id"],
        expected_version=uploaded["version"],
    )
    active = svc.browse(
        docs_env,
        EDITOR,
        branch_id="50",
        folder_id=folder["folder_id"],
        trash=False,
        q="nota",
        sort="name_asc",
    )
    assert active["files"] == []
    trashed = svc.browse(
        docs_env,
        EDITOR,
        branch_id="50",
        folder_id=folder["folder_id"],
        trash=True,
        q="nota",
        sort="name_asc",
    )
    assert len(trashed["files"]) == 1
    restored = svc.restore_file(
        docs_env,
        EDITOR,
        document_id=uploaded["document_id"],
        expected_version=trashed["files"][0]["version"],
    )
    assert restored["deleted_at"] is None
    # Viewer cannot trash; manage required for trash browse.
    with pytest.raises(svc.DocumentsPermissionError):
        svc.trash_folder(
            docs_env,
            VIEWER,
            folder_id=folder["folder_id"],
            expected_version=folder["version"],
        )
    with pytest.raises(svc.DocumentsPermissionError):
        svc.browse(
            docs_env,
            VIEWER,
            branch_id="50",
            folder_id=None,
            trash=True,
            q=None,
            sort="name_asc",
        )


def test_concurrent_rename_conflict(docs_env: Database) -> None:
    folder = svc.create_folder(
        docs_env, EDITOR, branch_id="50", name="V1", parent_folder_id=None
    )
    svc.rename_folder(
        docs_env,
        EDITOR,
        folder_id=folder["folder_id"],
        name="V2",
        expected_version=folder["version"],
    )
    with pytest.raises(svc.DocumentsConflictError):
        svc.rename_folder(
            docs_env,
            EDITOR,
            folder_id=folder["folder_id"],
            name="V3",
            expected_version=folder["version"],
        )


def test_api_auth_matrix(docs_env: Database, app_client: TestClient) -> None:
    upsert_test_user(
        docs_env,
        "docs-none@eternal.local",
        operational_role=None,
        effective_module_permissions=[],
        branch_ids=["50"],
        password=PASSWORD,
    )
    upsert_test_user(
        docs_env,
        "docs-edit@eternal.local",
        operational_role=None,
        effective_module_permissions=ALL_DOC_PERMS,
        branch_ids=["50"],
        password=PASSWORD,
    )
    login = app_client.post(
        "/api/auth/login",
        json={"email": "docs-none@eternal.local", "password": PASSWORD},
    )
    assert login.status_code == 200
    h = {"X-CSRF-Token": login.json()["csrf_token"]}
    denied = app_client.get("/api/documents/browse", params={"branch_id": "50"})
    assert denied.status_code == 403

    login2 = app_client.post(
        "/api/auth/login",
        json={"email": "docs-edit@eternal.local", "password": PASSWORD},
    )
    assert login2.status_code == 200
    h2 = {"X-CSRF-Token": login2.json()["csrf_token"]}
    created = app_client.post(
        "/api/documents/folders",
        json={"branch_id": "50", "name": f"API-{uuid.uuid4().hex[:6]}"},
        headers=h2,
    )
    assert created.status_code == 201
    folder_id = created.json()["folder_id"]
    pdf = b"%PDF-1.4 api"
    up = app_client.post(
        "/api/documents/upload",
        data={"branch_id": "50", "folder_id": folder_id},
        files=[("files", ("api.pdf", pdf, "application/pdf"))],
        headers=h2,
    )
    assert up.status_code == 201
    doc_id = up.json()["items"][0]["document_id"]
    dl = app_client.get(f"/api/documents/files/{doc_id}/download")
    assert dl.status_code == 200
    assert dl.headers.get("content-disposition", "").startswith("attachment")
    assert "nosniff" in (dl.headers.get("x-content-type-options") or "").lower()
    assert dl.content.startswith(b"%PDF")
    # No anonymous
    app_client.cookies.clear()
    anon = app_client.get(f"/api/documents/files/{doc_id}/download")
    assert anon.status_code in {401, 403}

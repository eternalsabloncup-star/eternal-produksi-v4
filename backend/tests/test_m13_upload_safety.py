"""M13 upload safety — bounded spool, concurrent quota, cleanup."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from io import BytesIO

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
from app.config import clear_settings_cache
from app.repositories import company_documents_repository as docs
from app.repositories.org_master_repository import upsert_branch
from app.services import company_documents_service as svc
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
    upsert_branch(db, code="150", name="Semarang", is_active=True)
    return db


def test_aggregate_request_limit(docs_env: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOCUMENTS_MAX_UPLOAD_BYTES", "2000")
    monkeypatch.setenv("DOCUMENTS_MAX_REQUEST_BYTES", "2500")
    monkeypatch.setenv("DOCUMENTS_MAX_BRANCH_BYTES", "100000")
    clear_settings_cache()
    with pytest.raises(svc.DocumentsValidationError, match="batas permintaan"):
        svc.upload_files(
            docs_env,
            EDITOR,
            branch_id="50",
            folder_id=None,
            files=[
                ("a.bin", None, b"x" * 1500, None),
                ("b.bin", None, b"y" * 1500, None),
            ],
        )
    clear_settings_cache()


def test_stream_upload_does_not_require_full_bytes_object(docs_env: Database) -> None:
    payload = b"%PDF-1.4 " + (b"z" * 50_000)
    staged = svc.StagedUpload(
        filename="stream.pdf",
        content_type="application/pdf",
        stream=BytesIO(payload),
        size_bytes=len(payload),
        idempotency_key=None,
        head=payload[:512],
    )
    items = svc.upload_files(
        docs_env, EDITOR, branch_id="50", folder_id=None, files=[staged]
    )
    assert items[0]["size_bytes"] == len(payload)
    assert items[0]["checksum"] == docs.sha256_bytes(payload)


def test_failed_upload_releases_reservation(
    docs_env: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOCUMENTS_MAX_BRANCH_BYTES", "5000")
    clear_settings_cache()
    # Occupy most quota.
    svc.upload_files(
        docs_env,
        EDITOR,
        branch_id="50",
        folder_id=None,
        files=[("pad.bin", None, b"p" * 4000, "pad")],
    )
    # Force metadata failure via duplicate idempotency after reserve+gridfs.
    with pytest.raises(ValueError):
        svc.upload_files(
            docs_env,
            EDITOR,
            branch_id="50",
            folder_id=None,
            files=[("dup.bin", None, b"d" * 500, "pad")],
        )
    row = docs.quota_collection(docs_env).find_one({"branch_scope": "50"})
    assert row is not None
    assert int(row.get("reserved_bytes") or 0) == 0
    # Retry with unique key still fits remaining 1000.
    ok = svc.upload_files(
        docs_env,
        EDITOR,
        branch_id="50",
        folder_id=None,
        files=[("retry.bin", None, b"r" * 500, "retry-1")],
    )
    assert len(ok) == 1
    clear_settings_cache()


def test_concurrent_quota_not_exceeded(
    docs_env: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOCUMENTS_MAX_UPLOAD_BYTES", "2000")
    monkeypatch.setenv("DOCUMENTS_MAX_BRANCH_BYTES", "3000")
    monkeypatch.setenv("DOCUMENTS_MAX_REQUEST_BYTES", "10000")
    clear_settings_cache()
    # Leave only 2000 bytes free after 1000 used.
    svc.upload_files(
        docs_env,
        EDITOR,
        branch_id="50",
        folder_id=None,
        files=[("seed.bin", None, b"s" * 1000, "seed")],
    )
    results: list[str] = []
    lock = threading.Lock()

    def _race(name: str) -> str:
        try:
            svc.upload_files(
                docs_env,
                EDITOR,
                branch_id="50",
                folder_id=None,
                files=[(f"{name}.bin", None, b"x" * 1500, name)],
            )
            return "ok"
        except svc.DocumentsValidationError:
            return "quota"
        except Exception as exc:  # noqa: BLE001
            return f"err:{exc}"

    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = [pool.submit(_race, f"race-{i}") for i in range(2)]
        for fut in as_completed(futs):
            with lock:
                results.append(fut.result())

    assert results.count("ok") == 1
    assert results.count("quota") == 1
    used = docs.branch_used_bytes(docs_env, "50")
    assert used <= 3000
    assert used == 1000 + 1500
    row = docs.quota_collection(docs_env).find_one({"branch_scope": "50"})
    assert int(row.get("reserved_bytes") or 0) == 0
    assert int(row.get("committed_bytes") or 0) == used
    clear_settings_cache()


def test_api_oversized_rejected_during_spool(
    docs_env: Database, app_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOCUMENTS_MAX_UPLOAD_BYTES", "1024")
    monkeypatch.setenv("DOCUMENTS_MAX_REQUEST_BYTES", "4096")
    clear_settings_cache()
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
        json={"email": "docs-edit@eternal.local", "password": PASSWORD},
    )
    assert login.status_code == 200
    headers = {"X-CSRF-Token": login.json()["csrf_token"]}
    big = b"x" * 5000
    res = app_client.post(
        "/api/documents/upload",
        data={"branch_id": "50"},
        files=[("files", ("big.bin", big, "application/octet-stream"))],
        headers=headers,
    )
    assert res.status_code == 400
    assert "batas" in (res.json().get("detail") or "").lower()
    clear_settings_cache()


def test_cross_branch_and_unauthorized_upload(
    docs_env: Database, app_client: TestClient
) -> None:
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
        "docs-other@eternal.local",
        operational_role=None,
        effective_module_permissions=ALL_DOC_PERMS,
        branch_ids=["150"],
        password=PASSWORD,
    )
    login = app_client.post(
        "/api/auth/login",
        json={"email": "docs-none@eternal.local", "password": PASSWORD},
    )
    headers = {"X-CSRF-Token": login.json()["csrf_token"]}
    denied = app_client.post(
        "/api/documents/upload",
        data={"branch_id": "50"},
        files=[("files", ("a.bin", b"abc", "application/octet-stream"))],
        headers=headers,
    )
    assert denied.status_code == 403

    login2 = app_client.post(
        "/api/auth/login",
        json={"email": "docs-other@eternal.local", "password": PASSWORD},
    )
    h2 = {"X-CSRF-Token": login2.json()["csrf_token"]}
    cross = app_client.post(
        "/api/documents/upload",
        data={"branch_id": "50"},
        files=[("files", ("a.bin", b"abc", "application/octet-stream"))],
        headers=h2,
    )
    assert cross.status_code == 403

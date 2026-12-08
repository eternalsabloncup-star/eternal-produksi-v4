"""API Dokumen Perusahaan — authenticated, CSRF on mutations, fail-closed."""

from __future__ import annotations

import tempfile
import urllib.parse
from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.auth.deps import AuthContext, require_csrf, require_session
from app.config import get_settings
from app.db import get_db
from app.repositories import company_documents_repository as docs_repo
from app.services import company_documents_service as svc
from app.services.object_auth import ObjectAuthError

_READ_CHUNK = 64 * 1024

router = APIRouter(prefix="/api/documents", tags=["documents"])


def _handle(exc: Exception) -> HTTPException:
    if isinstance(exc, svc.DocumentsPermissionError):
        return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    if isinstance(exc, ObjectAuthError):
        return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    if isinstance(exc, svc.DocumentsNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, svc.DocumentsConflictError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if isinstance(exc, (svc.DocumentsValidationError, ValueError)):
        return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Kesalahan server."
    )


class FolderCreateBody(BaseModel):
    branch_id: str
    name: str = Field(min_length=1, max_length=200)
    parent_folder_id: str | None = None


class RenameBody(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    expected_version: int = Field(ge=1)


class MoveFolderBody(BaseModel):
    new_parent_folder_id: str | None = None
    expected_version: int = Field(ge=1)


class MoveFileBody(BaseModel):
    new_folder_id: str | None = None
    expected_version: int = Field(ge=1)


class VersionBody(BaseModel):
    expected_version: int = Field(ge=1)


@router.get("/branches")
def list_branches(
    auth: AuthContext = Depends(require_session),
) -> dict[str, Any]:
    try:
        return {"items": svc.list_accessible_branches(get_db(), auth.user)}
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc


@router.get("/quota")
def get_quota(
    branch_id: str = Query(...),
    auth: AuthContext = Depends(require_session),
) -> dict[str, Any]:
    try:
        return svc.quota(get_db(), auth.user, branch_id)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc


@router.get("/browse")
def browse(
    branch_id: str = Query(...),
    folder_id: str | None = Query(None),
    trash: bool = Query(False),
    q: str | None = Query(None, max_length=200),
    sort: str = Query("name_asc"),
    auth: AuthContext = Depends(require_session),
) -> dict[str, Any]:
    try:
        return svc.browse(
            get_db(),
            auth.user,
            branch_id=branch_id,
            folder_id=folder_id,
            trash=trash,
            q=q,
            sort=sort,
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc


@router.post("/folders", status_code=status.HTTP_201_CREATED)
def create_folder(
    body: FolderCreateBody,
    auth: AuthContext = Depends(require_csrf),
) -> dict[str, Any]:
    try:
        return svc.create_folder(
            get_db(),
            auth.user,
            branch_id=body.branch_id,
            name=body.name,
            parent_folder_id=body.parent_folder_id,
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc


@router.patch("/folders/{folder_id}")
def rename_folder(
    folder_id: str,
    body: RenameBody,
    auth: AuthContext = Depends(require_csrf),
) -> dict[str, Any]:
    try:
        return svc.rename_folder(
            get_db(),
            auth.user,
            folder_id=folder_id,
            name=body.name,
            expected_version=body.expected_version,
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc


@router.post("/folders/{folder_id}/move")
def move_folder(
    folder_id: str,
    body: MoveFolderBody,
    auth: AuthContext = Depends(require_csrf),
) -> dict[str, Any]:
    try:
        return svc.move_folder(
            get_db(),
            auth.user,
            folder_id=folder_id,
            new_parent_folder_id=body.new_parent_folder_id,
            expected_version=body.expected_version,
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc


@router.post("/folders/{folder_id}/trash")
def trash_folder(
    folder_id: str,
    body: VersionBody,
    auth: AuthContext = Depends(require_csrf),
) -> dict[str, Any]:
    try:
        return svc.trash_folder(
            get_db(),
            auth.user,
            folder_id=folder_id,
            expected_version=body.expected_version,
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc


@router.post("/folders/{folder_id}/restore")
def restore_folder(
    folder_id: str,
    body: VersionBody,
    auth: AuthContext = Depends(require_csrf),
) -> dict[str, Any]:
    try:
        return svc.restore_folder(
            get_db(),
            auth.user,
            folder_id=folder_id,
            expected_version=body.expected_version,
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc


async def _spool_upload_file(
    upload_file: UploadFile,
    *,
    max_file_bytes: int,
    remaining_request_bytes: int,
    spool_memory_bytes: int,
) -> tuple[tempfile.SpooledTemporaryFile, int, bytes]:
    """Chunked read into spool — reject early; never load full file in RAM."""
    spool = tempfile.SpooledTemporaryFile(max_size=spool_memory_bytes)
    total = 0
    head = bytearray()
    try:
        while True:
            chunk = await upload_file.read(_READ_CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if total > max_file_bytes:
                raise svc.DocumentsValidationError(
                    "Ukuran file melebihi batas unggah."
                )
            if total > remaining_request_bytes:
                raise svc.DocumentsValidationError(
                    "Total unggahan melebihi batas permintaan."
                )
            if len(head) < docs_repo.SNIFF_BYTES:
                need = docs_repo.SNIFF_BYTES - len(head)
                head.extend(chunk[:need])
            spool.write(chunk)
        spool.seek(0)
        return spool, total, bytes(head)
    except Exception:
        try:
            spool.close()
        except Exception:  # noqa: BLE001
            pass
        raise


@router.post("/upload", status_code=status.HTTP_201_CREATED)
async def upload(
    branch_id: str = Form(...),
    folder_id: str | None = Form(None),
    idempotency_key: str | None = Form(None),
    files: list[UploadFile] = File(...),
    auth: AuthContext = Depends(require_csrf),
) -> dict[str, Any]:
    settings = get_settings()
    if len(files) > settings.documents_max_files_per_request:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Terlalu banyak file dalam satu permintaan.",
        )
    staged: list[svc.StagedUpload] = []
    spools: list[tempfile.SpooledTemporaryFile] = []
    remaining = settings.documents_max_request_bytes
    try:
        for idx, upload_file in enumerate(files):
            spool, size, head = await _spool_upload_file(
                upload_file,
                max_file_bytes=settings.documents_max_upload_bytes,
                remaining_request_bytes=remaining,
                spool_memory_bytes=settings.documents_upload_spool_memory_bytes,
            )
            spools.append(spool)
            remaining -= size
            key = None
            if idempotency_key and len(files) == 1:
                key = idempotency_key
            elif idempotency_key:
                key = f"{idempotency_key}:{idx}"
            staged.append(
                svc.StagedUpload(
                    filename=upload_file.filename or f"upload-{idx}",
                    content_type=upload_file.content_type,
                    stream=spool,
                    size_bytes=size,
                    idempotency_key=key,
                    head=head,
                )
            )
        items = svc.upload_files(
            get_db(),
            auth.user,
            branch_id=branch_id,
            folder_id=folder_id or None,
            files=staged,
        )
        return {"items": items}
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    finally:
        for spool in spools:
            try:
                spool.close()
            except Exception:  # noqa: BLE001
                pass


@router.get("/files/{document_id}")
def file_detail(
    document_id: str,
    auth: AuthContext = Depends(require_session),
) -> dict[str, Any]:
    try:
        return svc.file_detail(get_db(), auth.user, document_id=document_id)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc


@router.patch("/files/{document_id}")
def rename_file(
    document_id: str,
    body: RenameBody,
    auth: AuthContext = Depends(require_csrf),
) -> dict[str, Any]:
    try:
        return svc.rename_file(
            get_db(),
            auth.user,
            document_id=document_id,
            name=body.name,
            expected_version=body.expected_version,
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc


@router.post("/files/{document_id}/move")
def move_file(
    document_id: str,
    body: MoveFileBody,
    auth: AuthContext = Depends(require_csrf),
) -> dict[str, Any]:
    try:
        return svc.move_file(
            get_db(),
            auth.user,
            document_id=document_id,
            new_folder_id=body.new_folder_id,
            expected_version=body.expected_version,
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc


@router.post("/files/{document_id}/trash")
def trash_file(
    document_id: str,
    body: VersionBody,
    auth: AuthContext = Depends(require_csrf),
) -> dict[str, Any]:
    try:
        return svc.trash_file(
            get_db(),
            auth.user,
            document_id=document_id,
            expected_version=body.expected_version,
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc


@router.post("/files/{document_id}/restore")
def restore_file(
    document_id: str,
    body: VersionBody,
    auth: AuthContext = Depends(require_csrf),
) -> dict[str, Any]:
    try:
        return svc.restore_file(
            get_db(),
            auth.user,
            document_id=document_id,
            expected_version=body.expected_version,
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc


def _stream_file(
    auth: AuthContext,
    document_id: str,
    *,
    preview: bool,
) -> StreamingResponse:
    doc, stream = svc.open_download(
        get_db(), auth.user, document_id=document_id, preview=preview
    )
    filename = str(doc.get("original_filename") or doc.get("name") or "file")
    ctype = str(doc.get("content_type") or "application/octet-stream")
    if preview:
        disposition = f"inline; filename*=UTF-8''{urllib.parse.quote(filename)}"
    else:
        disposition = f"attachment; filename*=UTF-8''{urllib.parse.quote(filename)}"
        if ctype in {"text/html", "application/xhtml+xml", "image/svg+xml"}:
            ctype = "application/octet-stream"

    def generate():
        try:
            while True:
                chunk = stream.read(64 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            try:
                stream.close()
            except Exception:  # noqa: BLE001
                pass

    headers = {
        "Content-Disposition": disposition,
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-store",
        "Content-Length": str(int(doc.get("size_bytes") or 0)),
    }
    return StreamingResponse(generate(), media_type=ctype, headers=headers)


@router.get("/files/{document_id}/download")
def download_file(
    document_id: str,
    auth: AuthContext = Depends(require_session),
) -> StreamingResponse:
    try:
        return _stream_file(auth, document_id, preview=False)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc


@router.get("/files/{document_id}/preview")
def preview_file(
    document_id: str,
    auth: AuthContext = Depends(require_session),
) -> StreamingResponse:
    try:
        return _stream_file(auth, document_id, preview=True)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc

import { getCsrfToken } from "../api";

export class DocumentsApiError extends Error {
  status: number;
  constructor(message: string, status: number) {
    super(message);
    this.name = "DocumentsApiError";
    this.status = status;
  }
}

async function readError(res: Response): Promise<string> {
  try {
    const body = (await res.json()) as { detail?: string | { msg?: string }[] };
    if (typeof body.detail === "string") return body.detail;
    if (Array.isArray(body.detail) && body.detail[0]?.msg) {
      return String(body.detail[0].msg);
    }
  } catch {
    /* ignore */
  }
  return `Permintaan gagal (HTTP ${res.status}).`;
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const csrf = getCsrfToken();
  const method = (init?.method || "GET").toUpperCase();
  const headers: Record<string, string> = {
    ...(init?.headers as Record<string, string> | undefined),
  };
  if (method !== "GET" && csrf) headers["X-CSRF-Token"] = csrf;
  if (init?.body && !headers["Content-Type"]) {
    headers["Content-Type"] = "application/json";
  }
  const res = await fetch(path, {
    ...init,
    method,
    headers,
    credentials: "include",
  });
  if (!res.ok) {
    throw new DocumentsApiError(await readError(res), res.status);
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

export type DocumentsFolder = {
  folder_id: string;
  parent_folder_id: string | null;
  name: string;
  branch_scope: string;
  version: number;
  deleted_at?: string | null;
};

export type DocumentsFile = {
  document_id: string;
  folder_id: string | null;
  name: string;
  original_filename: string;
  content_type: string;
  extension: string;
  size_bytes: number;
  checksum: string;
  branch_scope: string;
  version: number;
  preview_allowed: boolean;
  deleted_at?: string | null;
  uploaded_by?: string;
  updated_at?: string;
};

export type BrowseResponse = {
  branch_id: string;
  folder_id: string | null;
  breadcrumb: { folder_id: string; name: string }[];
  folders: DocumentsFolder[];
  files: DocumentsFile[];
  trash: boolean;
};

export type QuotaResponse = {
  branch_id: string;
  used_bytes: number;
  max_branch_bytes: number;
  max_upload_bytes: number;
};

function qs(params: Record<string, string | boolean | null | undefined>): string {
  const sp = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v === null || v === undefined || v === "") continue;
    sp.set(k, String(v));
  }
  const s = sp.toString();
  return s ? `?${s}` : "";
}

export function listDocumentBranches(): Promise<{
  items: { code: string; name: string }[];
}> {
  return request("/api/documents/branches");
}

export function browseDocuments(params: {
  branch_id: string;
  folder_id?: string | null;
  trash?: boolean;
  q?: string;
  sort?: string;
}): Promise<BrowseResponse> {
  return request(`/api/documents/browse${qs(params)}`);
}

export function documentsQuota(branch_id: string): Promise<QuotaResponse> {
  return request(`/api/documents/quota${qs({ branch_id })}`);
}

export function createFolder(body: {
  branch_id: string;
  name: string;
  parent_folder_id?: string | null;
}): Promise<DocumentsFolder> {
  return request("/api/documents/folders", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function renameFolder(
  folderId: string,
  body: { name: string; expected_version: number },
): Promise<DocumentsFolder> {
  return request(`/api/documents/folders/${encodeURIComponent(folderId)}`, {
    method: "PATCH",
    body: JSON.stringify(body),
  });
}

export function moveFolder(
  folderId: string,
  body: { new_parent_folder_id: string | null; expected_version: number },
): Promise<DocumentsFolder> {
  return request(
    `/api/documents/folders/${encodeURIComponent(folderId)}/move`,
    { method: "POST", body: JSON.stringify(body) },
  );
}

export function trashFolder(
  folderId: string,
  expected_version: number,
): Promise<DocumentsFolder> {
  return request(
    `/api/documents/folders/${encodeURIComponent(folderId)}/trash`,
    { method: "POST", body: JSON.stringify({ expected_version }) },
  );
}

export function restoreFolder(
  folderId: string,
  expected_version: number,
): Promise<DocumentsFolder> {
  return request(
    `/api/documents/folders/${encodeURIComponent(folderId)}/restore`,
    { method: "POST", body: JSON.stringify({ expected_version }) },
  );
}

export function renameFile(
  documentId: string,
  body: { name: string; expected_version: number },
): Promise<DocumentsFile> {
  return request(`/api/documents/files/${encodeURIComponent(documentId)}`, {
    method: "PATCH",
    body: JSON.stringify(body),
  });
}

export function moveFile(
  documentId: string,
  body: { new_folder_id: string | null; expected_version: number },
): Promise<DocumentsFile> {
  return request(
    `/api/documents/files/${encodeURIComponent(documentId)}/move`,
    { method: "POST", body: JSON.stringify(body) },
  );
}

export function trashFile(
  documentId: string,
  expected_version: number,
): Promise<DocumentsFile> {
  return request(
    `/api/documents/files/${encodeURIComponent(documentId)}/trash`,
    { method: "POST", body: JSON.stringify({ expected_version }) },
  );
}

export function restoreFile(
  documentId: string,
  expected_version: number,
): Promise<DocumentsFile> {
  return request(
    `/api/documents/files/${encodeURIComponent(documentId)}/restore`,
    { method: "POST", body: JSON.stringify({ expected_version }) },
  );
}

export async function uploadDocuments(params: {
  branch_id: string;
  folder_id?: string | null;
  files: File[];
  onProgress?: (pct: number) => void;
}): Promise<{ items: DocumentsFile[] }> {
  const fd = new FormData();
  fd.append("branch_id", params.branch_id);
  if (params.folder_id) fd.append("folder_id", params.folder_id);
  for (const f of params.files) fd.append("files", f);

  const csrf = getCsrfToken();

  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/api/documents/upload");
    if (csrf) xhr.setRequestHeader("X-CSRF-Token", csrf);
    xhr.withCredentials = true;
    xhr.upload.onprogress = (ev) => {
      if (!ev.lengthComputable || !params.onProgress) return;
      params.onProgress(Math.round((ev.loaded / ev.total) * 100));
    };
    xhr.onload = () => {
      try {
        const body = JSON.parse(xhr.responseText || "{}");
        if (xhr.status >= 200 && xhr.status < 300) resolve(body);
        else reject(new Error(body.detail || `Upload gagal (${xhr.status})`));
      } catch (err) {
        reject(err);
      }
    };
    xhr.onerror = () => reject(new Error("Koneksi upload gagal"));
    xhr.send(fd);
  });
}

export function downloadUrl(documentId: string): string {
  return `/api/documents/files/${encodeURIComponent(documentId)}/download`;
}

export function previewUrl(documentId: string): string {
  return `/api/documents/files/${encodeURIComponent(documentId)}/preview`;
}

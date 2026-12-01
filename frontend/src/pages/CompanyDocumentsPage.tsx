import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useAuth } from "../auth";
import {
  browseDocuments,
  createFolder,
  documentsQuota,
  downloadUrl,
  listDocumentBranches,
  moveFile,
  moveFolder,
  previewUrl,
  renameFile,
  renameFolder,
  restoreFile,
  restoreFolder,
  trashFile,
  trashFolder,
  uploadDocuments,
  type BrowseResponse,
  type DocumentsFile,
  type DocumentsFolder,
  type QuotaResponse,
} from "../api/documents";
import { hasPermission, isSuperAdmin } from "../roles";
import "./companyDocuments.css";

function formatBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

export function CompanyDocumentsPage() {
  const { user } = useAuth();
  const perms = user?.permissions || [];
  const canView =
    isSuperAdmin(user?.role) || hasPermission(perms, "documents.view");
  const canUpload =
    isSuperAdmin(user?.role) || hasPermission(perms, "documents.upload");
  const canEdit =
    isSuperAdmin(user?.role) || hasPermission(perms, "documents.edit");
  const canDelete =
    isSuperAdmin(user?.role) || hasPermission(perms, "documents.delete");
  const canManage =
    isSuperAdmin(user?.role) || hasPermission(perms, "documents.manage");
  const canDownload =
    isSuperAdmin(user?.role) || hasPermission(perms, "documents.download");

  const [branches, setBranches] = useState<{ code: string; name: string }[]>(
    [],
  );
  const [branchId, setBranchId] = useState("");
  const [folderId, setFolderId] = useState<string | null>(null);
  const [trash, setTrash] = useState(false);
  const [q, setQ] = useState("");
  const [sort, setSort] = useState("name_asc");
  const [data, setData] = useState<BrowseResponse | null>(null);
  const [quota, setQuota] = useState<QuotaResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [uploadPct, setUploadPct] = useState<number | null>(null);
  const [selected, setSelected] = useState<DocumentsFile | null>(null);
  const [menu, setMenu] = useState<{
    kind: "folder" | "file";
    id: string;
    version: number;
    name: string;
  } | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const dropRef = useRef<HTMLDivElement>(null);

  const load = useCallback(async () => {
    if (!branchId || !canView) return;
    setBusy(true);
    setError(null);
    try {
      const [browse, qta] = await Promise.all([
        browseDocuments({
          branch_id: branchId,
          folder_id: folderId,
          trash,
          q: q.trim() || undefined,
          sort,
        }),
        documentsQuota(branchId),
      ]);
      setData(browse);
      setQuota(qta);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Gagal memuat dokumen");
    } finally {
      setBusy(false);
    }
  }, [branchId, folderId, trash, q, sort, canView]);

  useEffect(() => {
    if (!canView) return;
    let cancelled = false;
    (async () => {
      try {
        const res = await listDocumentBranches();
        if (cancelled) return;
        setBranches(res.items);
        setBranchId((prev) => prev || res.items[0]?.code || "");
      } catch (err) {
        if (!cancelled) {
          setError(
            err instanceof Error ? err.message : "Gagal memuat cabang",
          );
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [canView]);

  useEffect(() => {
    void load();
  }, [load]);

  const onCreateFolder = async () => {
    const name = window.prompt("Nama folder baru");
    if (!name || !branchId) return;
    setBusy(true);
    try {
      await createFolder({
        branch_id: branchId,
        name,
        parent_folder_id: folderId,
      });
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Gagal membuat folder");
    } finally {
      setBusy(false);
    }
  };

  const onUploadFiles = async (files: FileList | File[]) => {
    const list = Array.from(files);
    if (!list.length || !branchId) return;
    setUploadPct(0);
    setBusy(true);
    setError(null);
    try {
      await uploadDocuments({
        branch_id: branchId,
        folder_id: folderId,
        files: list,
        onProgress: setUploadPct,
      });
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Upload gagal");
    } finally {
      setBusy(false);
      setUploadPct(null);
    }
  };

  useEffect(() => {
    const el = dropRef.current;
    if (!el || !canUpload || trash) return;
    const prevent = (e: DragEvent) => {
      e.preventDefault();
      e.stopPropagation();
    };
    const onDrop = (e: DragEvent) => {
      prevent(e);
      if (e.dataTransfer?.files?.length) {
        void onUploadFiles(e.dataTransfer.files);
      }
    };
    el.addEventListener("dragenter", prevent);
    el.addEventListener("dragover", prevent);
    el.addEventListener("drop", onDrop);
    return () => {
      el.removeEventListener("dragenter", prevent);
      el.removeEventListener("dragover", prevent);
      el.removeEventListener("drop", onDrop);
    };
  });

  const runRename = async () => {
    if (!menu) return;
    const name = window.prompt("Nama baru", menu.name);
    if (!name) return;
    try {
      if (menu.kind === "folder") {
        await renameFolder(menu.id, {
          name,
          expected_version: menu.version,
        });
      } else {
        await renameFile(menu.id, { name, expected_version: menu.version });
      }
      setMenu(null);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Gagal mengubah nama");
    }
  };

  const runMove = async () => {
    if (!menu) return;
    const target = window.prompt(
      "ID folder tujuan (kosong = root)",
      folderId || "",
    );
    if (target === null) return;
    const dest = target.trim() || null;
    try {
      if (menu.kind === "folder") {
        await moveFolder(menu.id, {
          new_parent_folder_id: dest,
          expected_version: menu.version,
        });
      } else {
        await moveFile(menu.id, {
          new_folder_id: dest,
          expected_version: menu.version,
        });
      }
      setMenu(null);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Gagal memindahkan");
    }
  };

  const runTrash = async () => {
    if (!menu) return;
    if (!window.confirm(`Pindahkan "${menu.name}" ke tempat sampah?`)) return;
    try {
      if (menu.kind === "folder") {
        await trashFolder(menu.id, menu.version);
      } else {
        await trashFile(menu.id, menu.version);
      }
      setMenu(null);
      setSelected(null);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Gagal menghapus");
    }
  };

  const runRestore = async () => {
    if (!menu) return;
    try {
      if (menu.kind === "folder") {
        await restoreFolder(menu.id, menu.version);
      } else {
        await restoreFile(menu.id, menu.version);
      }
      setMenu(null);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Gagal memulihkan");
    }
  };

  const quotaLabel = useMemo(() => {
    if (!quota) return null;
    return `${formatBytes(quota.used_bytes)} / ${formatBytes(quota.max_branch_bytes)}`;
  }, [quota]);

  if (!canView) {
    return (
      <div className="page ep-docs">
        <h1 className="ep-docs-title">Dokumen Perusahaan</h1>
        <p className="muted">
          Akses ditolak. Minta Administrator memberikan izin melalui Pengaturan
          Global.
        </p>
      </div>
    );
  }

  return (
    <div className="page ep-docs" ref={dropRef}>
      <header className="ep-docs-header">
        <div>
          <h1 className="ep-docs-title">Dokumen Perusahaan</h1>
          <p className="ep-docs-sub muted">
            Kelola folder dan file perusahaan per cabang. Izin diatur di
            Pengaturan Global.
          </p>
        </div>
        <div className="ep-docs-quota" aria-live="polite">
          {quotaLabel ? <span>Penyimpanan: {quotaLabel}</span> : null}
          {uploadPct != null ? <span>Upload {uploadPct}%</span> : null}
        </div>
      </header>

      <div className="ep-docs-toolbar">
        <label className="ep-docs-field">
          <span>Cabang</span>
          <select
            value={branchId}
            onChange={(e) => {
              setBranchId(e.target.value);
              setFolderId(null);
            }}
          >
            {branches.map((b) => (
              <option key={b.code} value={b.code}>
                {b.code} — {b.name}
              </option>
            ))}
          </select>
        </label>
        <label className="ep-docs-field ep-docs-grow">
          <span>Cari</span>
          <input
            value={q}
            onChange={(e) => setQ(e.target.value)}
            placeholder="Nama file atau folder"
          />
        </label>
        <label className="ep-docs-field">
          <span>Urut</span>
          <select value={sort} onChange={(e) => setSort(e.target.value)}>
            <option value="name_asc">Nama A–Z</option>
            <option value="name_desc">Nama Z–A</option>
            <option value="updated_desc">Terbaru</option>
            <option value="updated_asc">Terlama</option>
            <option value="size_desc">Ukuran besar</option>
            <option value="size_asc">Ukuran kecil</option>
          </select>
        </label>
        {canManage ? (
          <button
            type="button"
            className={`ep-docs-btn${trash ? " is-active" : ""}`}
            onClick={() => setTrash((v) => !v)}
          >
            {trash ? "Keluar sampah" : "Tempat sampah"}
          </button>
        ) : null}
        {!trash && canEdit ? (
          <button type="button" className="ep-docs-btn" onClick={onCreateFolder}>
            Folder Baru
          </button>
        ) : null}
        {!trash && canUpload ? (
          <>
            <button
              type="button"
              className="ep-docs-btn ep-docs-btn-primary"
              onClick={() => fileInputRef.current?.click()}
            >
              Upload File
            </button>
            <input
              ref={fileInputRef}
              type="file"
              multiple
              hidden
              onChange={(e) => {
                if (e.target.files) void onUploadFiles(e.target.files);
                e.target.value = "";
              }}
            />
          </>
        ) : null}
      </div>

      <nav className="ep-docs-crumb" aria-label="Breadcrumb">
        <button
          type="button"
          className="ep-docs-crumb-btn"
          onClick={() => setFolderId(null)}
        >
          Root
        </button>
        {(data?.breadcrumb || []).map((b) => (
          <span key={b.folder_id}>
            <span className="ep-docs-crumb-sep" aria-hidden>
              /
            </span>
            <button
              type="button"
              className="ep-docs-crumb-btn"
              onClick={() => setFolderId(b.folder_id)}
            >
              {b.name}
            </button>
          </span>
        ))}
      </nav>

      {error ? (
        <p className="ep-docs-error" role="alert">
          {error}
        </p>
      ) : null}
      {busy ? <p className="muted">Memuat…</p> : null}

      <div className="ep-docs-layout">
        <div className="ep-docs-list" role="list">
          {(data?.folders || []).map((f: DocumentsFolder) => (
            <div
              key={f.folder_id}
              className="ep-docs-row"
              role="listitem"
              onDoubleClick={() => !trash && setFolderId(f.folder_id)}
            >
              <button
                type="button"
                className="ep-docs-row-main"
                onClick={() => !trash && setFolderId(f.folder_id)}
              >
                <span className="ep-docs-ico" aria-hidden>
                  ▣
                </span>
                <span className="ep-docs-name">{f.name}</span>
                <span className="muted">Folder</span>
              </button>
              <button
                type="button"
                className="ep-docs-more"
                aria-label={`Aksi ${f.name}`}
                onClick={() =>
                  setMenu({
                    kind: "folder",
                    id: f.folder_id,
                    version: f.version,
                    name: f.name,
                  })
                }
              >
                ⋯
              </button>
            </div>
          ))}
          {(data?.files || []).map((f: DocumentsFile) => (
            <div key={f.document_id} className="ep-docs-row" role="listitem">
              <button
                type="button"
                className="ep-docs-row-main"
                onClick={() => setSelected(f)}
              >
                <span className="ep-docs-ico" aria-hidden>
                  ▭
                </span>
                <span className="ep-docs-name">{f.name}</span>
                <span className="muted">
                  {f.extension || "file"} · {formatBytes(f.size_bytes)}
                </span>
              </button>
              <button
                type="button"
                className="ep-docs-more"
                aria-label={`Aksi ${f.name}`}
                onClick={() =>
                  setMenu({
                    kind: "file",
                    id: f.document_id,
                    version: f.version,
                    name: f.name,
                  })
                }
              >
                ⋯
              </button>
            </div>
          ))}
          {!busy &&
          (data?.folders.length || 0) === 0 &&
          (data?.files.length || 0) === 0 ? (
            <p className="muted ep-docs-empty">
              {trash
                ? "Tempat sampah kosong."
                : "Folder kosong. Buat folder atau unggah file (seret ke sini)."}
            </p>
          ) : null}
        </div>

        <aside className="ep-docs-detail" aria-label="Detail file">
          {selected ? (
            <>
              <h2>{selected.name}</h2>
              <dl className="ep-docs-dl">
                <dt>Tipe</dt>
                <dd>{selected.content_type}</dd>
                <dt>Ukuran</dt>
                <dd>{formatBytes(selected.size_bytes)}</dd>
                <dt>Checksum</dt>
                <dd className="ep-docs-mono">{selected.checksum}</dd>
                <dt>Diunggah</dt>
                <dd>{selected.uploaded_by || "—"}</dd>
              </dl>
              <div className="ep-docs-detail-actions">
                {canDownload ? (
                  <a
                    className="ep-docs-btn ep-docs-btn-primary"
                    href={downloadUrl(selected.document_id)}
                  >
                    Unduh
                  </a>
                ) : null}
                {selected.preview_allowed ? (
                  <a
                    className="ep-docs-btn"
                    href={previewUrl(selected.document_id)}
                    target="_blank"
                    rel="noreferrer"
                  >
                    Pratinjau
                  </a>
                ) : (
                  <span className="muted">Pratinjau tidak tersedia</span>
                )}
              </div>
            </>
          ) : (
            <p className="muted">Pilih file untuk melihat detail.</p>
          )}
        </aside>
      </div>

      {menu ? (
        <div className="ep-docs-menu" role="menu">
          <div className="ep-docs-menu-card">
            <p className="ep-docs-menu-title">{menu.name}</p>
            {!trash && canEdit ? (
              <>
                <button type="button" onClick={() => void runRename()}>
                  Ubah nama
                </button>
                <button type="button" onClick={() => void runMove()}>
                  Pindahkan
                </button>
              </>
            ) : null}
            {!trash && canDelete ? (
              <button type="button" onClick={() => void runTrash()}>
                Ke tempat sampah
              </button>
            ) : null}
            {trash && canManage ? (
              <button type="button" onClick={() => void runRestore()}>
                Pulihkan
              </button>
            ) : null}
            <button type="button" onClick={() => setMenu(null)}>
              Tutup
            </button>
          </div>
        </div>
      ) : null}
    </div>
  );
}

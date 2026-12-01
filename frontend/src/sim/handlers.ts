/**
 * Route handlers for local API simulation (DEV only).
 */

import {
  ALLOC_A,
  LINE_CETAK,
  PO_ID,
  PO_NO,
  SJ_ID,
  SIM_ACTOR,
  SIM_BUFFER,
  SIM_CAPABILITIES,
  SIM_CSRF,
  SIM_DASHBOARD,
  SIM_DELIVERY_SCHEDULE,
  SIM_FLOW,
  SIM_PO_DOCS,
  SIM_ROLE_ACTIONS,
  SIM_SCHEDULE_LINES,
  SIM_TASK_TYPES,
  SIM_TRACKING,
  SIM_USER,
  simConfirmations,
  simTasks,
  type SimConfirmation,
} from "./fixtures";

export type SimSession = { active: boolean };

type SimTrackingLink = {
  id: string;
  accurate_po_id: string;
  po_no: string;
  customer_name: string;
  customer_slug: string;
  po_slug: string;
  status: "active" | "revoked" | "expired";
  scopes: string[];
  created_at: string;
  created_by: string | null;
  revoked_at: string | null;
  expires_at: string | null;
  access_count: number;
  last_accessed_at: string | null;
  /** Sim only — stands in for Owner-approved recoverable ciphertext → public path. */
  path?: string;
};

const SIM_TRACKING_STORE_KEY = "eternal.v4.sim.trackingLinks.v1";

/** Per-PO mutable link store. Persisted so refresh keeps "Sudah Dibuat" in DEV sim. */
const simTrackingLinksByPo = new Map<string, SimTrackingLink[]>();
let simTrackingStoreHydrated = false;

function seedActiveLink(poKey: string): SimTrackingLink {
  const customer_slug = "pt-contoh-kemasan";
  const po_slug = `po-${poKey}`;
  const token = `SIMSEED${poKey.replace(/[^a-zA-Z0-9]/g, "").toUpperCase().padEnd(6, "X").slice(0, 6)}TOKEN22CHARS`;
  return {
    id: `link-sim-seed-${poKey}`,
    accurate_po_id: poKey,
    po_no: `SO-${poKey}`,
    customer_name: "PT Contoh Kemasan",
    customer_slug,
    po_slug,
    status: "active",
    scopes: ["progress", "documents"],
    created_at: "2026-11-18T00:00:00Z",
    created_by: SIM_ACTOR,
    revoked_at: null,
    expires_at: null,
    access_count: 1,
    last_accessed_at: "2026-11-19T08:00:00Z",
    path: `/t/${customer_slug}/${po_slug}/${token}`,
  };
}

function hydrateSimTrackingStore(): void {
  if (simTrackingStoreHydrated) return;
  simTrackingStoreHydrated = true;
  if (typeof sessionStorage !== "undefined") {
    try {
      const raw = sessionStorage.getItem(SIM_TRACKING_STORE_KEY);
      if (raw) {
        const parsed = JSON.parse(raw) as Record<string, SimTrackingLink[]>;
        for (const [poKey, links] of Object.entries(parsed)) {
          simTrackingLinksByPo.set(poKey, links);
        }
      }
    } catch {
      // ignore corrupt sim store
    }
  }
  // Fixture preview: 10002 already has active link; 10001 starts empty.
  if (!simTrackingLinksByPo.has("10002")) {
    simTrackingLinksByPo.set("10002", [seedActiveLink("10002")]);
  }
  if (!simTrackingLinksByPo.has("10001")) {
    simTrackingLinksByPo.set("10001", []);
  }
  persistSimTrackingStore();
}

function persistSimTrackingStore(): void {
  if (typeof sessionStorage === "undefined") return;
  const obj: Record<string, SimTrackingLink[]> = {};
  for (const [poKey, links] of simTrackingLinksByPo) {
    obj[poKey] = links;
  }
  try {
    sessionStorage.setItem(SIM_TRACKING_STORE_KEY, JSON.stringify(obj));
  } catch {
    // ignore quota
  }
}

function extractTrackingPoKey(path: string): string {
  const m = path.match(/^\/api\/tracking\/([^/]+)/);
  return decodeURIComponent(m?.[1] || PO_ID);
}

function getSimTrackingLinks(poKey: string): SimTrackingLink[] {
  hydrateSimTrackingStore();
  if (!simTrackingLinksByPo.has(poKey)) {
    simTrackingLinksByPo.set(poKey, []);
  }
  return simTrackingLinksByPo.get(poKey) || [];
}

function setSimTrackingLinks(poKey: string, links: SimTrackingLink[]): void {
  hydrateSimTrackingStore();
  simTrackingLinksByPo.set(poKey, links);
  persistSimTrackingStore();
}

function json(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function ensureCsrfCookie(): void {
  if (typeof document === "undefined") return;
  if (!document.cookie.includes("eternal_csrf=")) {
    document.cookie = `eternal_csrf=${SIM_CSRF}; path=/; SameSite=Lax`;
  }
}

function mePayload() {
  return {
    user: SIM_USER,
    csrf_token: SIM_CSRF,
    capabilities: SIM_CAPABILITIES,
  };
}

function findTask(taskKey: string) {
  const decoded = decodeURIComponent(taskKey);
  return simTasks.find((t) => t.task_key === decoded || t.task_key === taskKey);
}

function applyConfirm(
  taskKey: string,
  qty: number,
  idempotencyKey: string,
  note?: string,
) {
  const task = findTask(taskKey);
  if (!task) return { error: "Tugas tidak ditemukan", status: 404 as const };
  const existing = simConfirmations.get(task.task_key) || [];
  const dup = existing.find((c) => c.idempotency_key === idempotencyKey);
  if (dup) {
    return { task, duplicate: true };
  }
  const nextQty = task.qty_confirmed + qty;
  task.qty_confirmed = nextQty;
  const target = task.qty_target ?? nextQty;
  if (nextQty >= target) task.status = "selesai";
  else if (nextQty > 0) task.status = "sebagian";
  const row: SimConfirmation = {
    idempotency_key: idempotencyKey,
    qty,
    actor_email: SIM_ACTOR,
    actor_display_name: SIM_USER.display_name,
    actor_role: "super_admin",
    note: note ?? null,
    created_at: new Date().toISOString(),
  };
  simConfirmations.set(task.task_key, [...existing, row]);
  return { task, duplicate: false };
}

function filterTasks(url: URL) {
  const role = url.searchParams.get("role");
  const taskType = url.searchParams.get("task_type");
  const done = url.searchParams.get("done");
  const limit = Number(url.searchParams.get("limit") || "200");
  let items = [...simTasks];
  if (role) items = items.filter((t) => t.assigned_role === role);
  if (taskType) items = items.filter((t) => t.task_type === taskType);
  if (done === "true") items = items.filter((t) => t.status === "selesai");
  if (done === "false") items = items.filter((t) => t.status !== "selesai");
  items = items.slice(0, Number.isFinite(limit) ? limit : 200);
  return { items, total: items.length, source: "api-simulation" };
}

/** Returns Response if handled; null to pass through to network. */
export function handleSimRequest(
  input: RequestInfo | URL,
  init: RequestInit | undefined,
  session: SimSession,
): Response | null {
  const raw =
    typeof input === "string"
      ? input
      : input instanceof URL
        ? input.toString()
        : input.url;
  let url: URL;
  try {
    url = new URL(raw, "http://local.sim");
  } catch {
    return null;
  }
  if (!url.pathname.startsWith("/api/")) return null;

  const method = (init?.method || "GET").toUpperCase();
  const path = url.pathname;
  ensureCsrfCookie();

  // --- Auth ---
  if (path === "/api/auth/me" && method === "GET") {
    if (!session.active) return json({ detail: "Tidak terautentikasi" }, 401);
    return json(mePayload());
  }
  if (path === "/api/auth/login" && method === "POST") {
    session.active = true;
    ensureCsrfCookie();
    return json(mePayload());
  }
  if (path === "/api/auth/logout" && method === "POST") {
    session.active = false;
    return json({ ok: true });
  }
  if (path === "/api/health" && method === "GET") {
    return json({
      status: "ok",
      app_env: "simulation",
      mongodb: false,
      simulation: true,
    });
  }

  // Public design-approval — no internal session (parity production).
  if (path.startsWith("/api/public/design-approval/")) {
    const parts = path.split("/").filter(Boolean);
    const tokenPart = parts[3] || "";
    if (!tokenPart || tokenPart.includes("INVALID")) {
      return json({ detail: "Link approval tidak valid atau sudah kedaluwarsa." }, 404);
    }
    if (parts[4] === "evidence" && method === "GET") {
      const wantPdf = tokenPart.toUpperCase().includes("PDF");
      if (wantPdf) {
        // Minimal 1-page PDF fixture for PDF.js smoke (DEV sim only).
        const pdfStr = [
          "%PDF-1.1",
          "1 0 obj<< /Type /Catalog /Pages 2 0 R >>endobj",
          "2 0 obj<< /Type /Pages /Kids [3 0 R] /Count 1 >>endobj",
          "3 0 obj<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] /Contents 4 0 R /Resources<< /Font<< /F1 5 0 R >> >> >>endobj",
          "4 0 obj<< /Length 55 >>stream",
          "BT /F1 18 Tf 40 140 Td (Eternal Design) Tj ET",
          "endstream",
          "endobj",
          "5 0 obj<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>endobj",
          "trailer<< /Root 1 0 R >>",
          "%%EOF",
        ].join("\n");
        return new Response(new TextEncoder().encode(pdfStr), {
          status: 200,
          headers: {
            "Content-Type": "application/pdf",
            "Cache-Control": "private, no-store",
          },
        });
      }
      // 320×180 solid #1a4d3e PNG — visible in-app preview smoke (DEV sim only).
      const png = Uint8Array.from(
        atob(
          "iVBORw0KGgoAAAANSUhEUgAAAUAAAAC0CAIAAABqhmJGAAABlElEQVR42u3TAQkAAAzDsOm4mDu4fzvXMQhEQaGZW6BUJAADAwYGDAwGBgwMGBgwMBgYMDBgYDAwYGDAwICBwcCAgQEDAwYGAwMGBgwMBgYMDBgYMDAYGDAwYGDAwGBgwMCAgcHAgIEBAwMGBgMDBgYMDAZWAQwMGBgwMBgYMDBgYMDAYGDAwICBwcCAgQEDAwYGAwMGBgwMGBgMDBgYMDAYGDAwYGDAwGBgwMCAgQEDg4EBAwMGBgMDBgYMDBgYDAwYGDAwGBgwMGBgwMBgYMDAgIEBA4OBAQMDBgYDAwYGDAwYGAwMGBgwMGBgMDBgYMDAYGDAwICBAQODgQEDAwYGDAwGBgwMGBgMDBgYMDBgYDAwYGDAwGBgwMCAgQEDg4EBAwMGBgwMBgYMDBgYDAwYGDAwYGAwMGBgwMCAgcHAgIEBA4OBAQMDBgYMDAYGDAwYGAysAhgYMDBgYDAwYGDAwICBwcCAgQEDg4EBAwMGBgwMBgYMDBgYMDAYGDAwYGAwMGBgwMCAgcHAgIEBAwMGhm4PtlcNgG0R1wMAAAAASUVORK5CYII=",
        ),
        (c) => c.charCodeAt(0),
      );
      return new Response(png, {
        status: 200,
        headers: {
          "Content-Type": "image/png",
          "Cache-Control": "private, no-store",
        },
      });
    }
    if (parts[4] === "approve" && method === "POST") {
      if (tokenPart.toUpperCase().includes("ERROR")) {
        return json({ detail: "Sim error — gagal menyimpan approval." }, 500);
      }
      return json({
        approval: { design_version: 1, signer_name: "Sim Customer" },
        duplicate: false,
        gates: { design: { state: "open" } },
        simulation: true,
      });
    }
    if (parts[4] === "reject" && method === "POST") {
      return json({
        rejected: true,
        duplicate: false,
        design_version: 1,
        reject_reason: "Sim reject",
        gates: { design: { state: "review" } },
        simulation: true,
      });
    }
    if (method === "GET" && parts.length === 4) {
      const wantPdf = tokenPart.toUpperCase().includes("PDF");
      const rejected = tokenPart.toUpperCase().includes("REJECT");
      return json({
        po_no: PO_NO,
        customer: "PT Contoh Kemasan",
        design_version: 1,
        design_filename: wantPdf ? "desain-cup.pdf" : "desain-cup.png",
        design_evidence_id: wantPdf ? "evid:design:sim:pdf" : "evid:design:sim:v1",
        design_content_type: wantPdf ? "application/pdf" : "image/png",
        preview_supported: true,
        items: [
          {
            item_name: "Cup 12oz Cetak",
            item_code: "CUP-12OZ",
            qty: 3000,
            unit: "PCS",
            color: "Putih",
          },
        ],
        already_approved: tokenPart.toUpperCase().includes("APPR"),
        approved_at: null,
        decision: tokenPart.toUpperCase().includes("APPR")
          ? "approved"
          : rejected
            ? "rejected"
            : "pending",
        rejected_at: rejected ? "2026-11-23T10:00:00Z" : null,
        reject_reason: rejected ? "Warna tidak sesuai" : null,
      });
    }
  }

  if (!session.active) {
    return json({ detail: "Tidak terautentikasi" }, 401);
  }

  // --- PO / Inbox ---
  if (path === "/api/po" && method === "GET") {
    return json({
      items: SIM_PO_DOCS,
      total: SIM_PO_DOCS.length,
      page: 1,
      pageSize: 50,
      source: "api-simulation",
    });
  }
  if (path === "/api/po/metrics" && method === "GET") {
    return json({
      total: SIM_PO_DOCS.length,
      baru: 1,
      qty: 12000,
      lines: 3,
      source: "api-simulation",
    });
  }
  if (path.startsWith("/api/po/") && path.endsWith("/accept") && method === "POST") {
    const id = path.split("/")[3];
    const doc = SIM_PO_DOCS.find((d) => String(d.accurate_id) === id);
    if (!doc) return json({ detail: "PO tidak ditemukan" }, 404);
    doc.acceptance = {
      status: "accepted",
      accepted_by: SIM_ACTOR,
      accepted_at: new Date().toISOString(),
      inbox_status: "PO Diterima",
    };
    return json(doc);
  }
  if (path.startsWith("/api/po/") && method === "GET") {
    const id = decodeURIComponent(path.slice("/api/po/".length));
    const doc =
      SIM_PO_DOCS.find((d) => String(d.accurate_id) === id) ||
      SIM_PO_DOCS.find(
        (d) => String((d.header as { po_no?: string })?.po_no) === id,
      );
    if (!doc) return json({ detail: "PO tidak ditemukan" }, 404);
    // Selaras backend _serialize_po_doc: top-level customer dari header.customer.
    const header = (doc.header || {}) as Record<string, unknown>;
    const items = Array.isArray(header.items) ? header.items : [];
    return json({
      ...doc,
      po_no: header.po_no || doc.po_no,
      customer: header.customer ?? null,
      item_count: items.length,
    });
  }

  // --- Master / tasks ---
  if (path === "/api/master/task-types" && method === "GET") {
    return json(SIM_TASK_TYPES);
  }
  if (path === "/api/master/role-actions" && method === "GET") {
    return json(SIM_ROLE_ACTIONS);
  }
  if (path === "/api/master/products" && method === "GET") {
    return json({
      items: [
        {
          item_code: "CUP-12OZ",
          item_name: "Cup 12oz Cetak",
          screen_size: "Besar",
        },
      ],
    });
  }
  if (path === "/api/tasks" && method === "GET") {
    return json(filterTasks(url));
  }
  if (path.startsWith("/api/tasks/") && path.endsWith("/confirmations") && method === "GET") {
    const key = path.slice("/api/tasks/".length, -"/confirmations".length);
    const task = findTask(key);
    if (!task) return json({ detail: "Tugas tidak ditemukan" }, 404);
    return json({
      task_key: task.task_key,
      items: simConfirmations.get(task.task_key) || [],
    });
  }
  if (path.startsWith("/api/tasks/") && path.endsWith("/confirm") && method === "POST") {
    const key = path.slice("/api/tasks/".length, -"/confirm".length);
    let body: { qty?: number; idempotency_key?: string; note?: string } = {};
    try {
      body = JSON.parse(String(init?.body || "{}")) as typeof body;
    } catch {
      body = {};
    }
    const result = applyConfirm(
      key,
      Number(body.qty || 0),
      String(body.idempotency_key || `sim:${Date.now()}`),
      body.note,
    );
    if ("error" in result) return json({ detail: result.error }, result.status);
    return json(result);
  }

  // Production qty confirmations
  if (
    (path.includes("/preparation") ||
      path.includes("/qc-packing") ||
      path.includes("/screen") ||
      path.includes("/print")) &&
    method === "POST"
  ) {
    let body: { qty?: number; idempotency_key?: string } = {};
    try {
      body = JSON.parse(String(init?.body || "{}")) as typeof body;
    } catch {
      body = {};
    }
    const lineMatch = path.match(
      /^\/api\/production\/([^/]+)\/lines\/([^/]+)\/(preparation|qc-packing)$/,
    );
    const allocMatch = path.match(
      /^\/api\/production\/allocations\/([^/]+)\/(screen|print)$/,
    );
    let task =
      lineMatch != null
        ? simTasks.find(
            (t) =>
              t.task_type ===
                (lineMatch[3] === "qc-packing" ? "qc-packing" : "persiapan-cup") &&
              t.ref.accurate_po_id === decodeURIComponent(lineMatch[1]) &&
              t.ref.accurate_line_id === decodeURIComponent(lineMatch[2]),
          )
        : allocMatch != null
          ? simTasks.find(
              (t) =>
                t.task_type === (allocMatch[2] === "screen" ? "screen" : "cetak") &&
                t.ref.allocation_id === decodeURIComponent(allocMatch[1]),
            )
          : undefined;
    if (!task) {
      const roleHint = path.includes("/screen")
        ? "screener"
        : path.includes("/print")
          ? "operator"
          : "helper";
      task =
        simTasks.find(
          (t) =>
            t.assigned_role === roleHint &&
            t.status !== "selesai" &&
            (t.ref.allocation_id === ALLOC_A || t.ref.accurate_po_id === PO_ID),
        ) || simTasks.find((t) => t.assigned_role === roleHint);
    }
    if (!task) return json({ detail: "Tugas tidak ditemukan" }, 404);
    const result = applyConfirm(
      task.task_key,
      Number(body.qty || 0),
      String(body.idempotency_key || `sim:${Date.now()}`),
    );
    if ("error" in result) return json({ detail: result.error }, result.status);
    return json(result);
  }
  if (path.includes("/samples/evidence/") && path.endsWith("/content") && method === "GET") {
    const bytes = new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
    return new Response(bytes, {
      status: 200,
      headers: {
        "Content-Type": "image/png",
        "Cache-Control": "private, no-store",
      },
    });
  }
  if (path.includes("/samples/confirm") && method === "POST") {
    return json({
      sample: {
        sample_id: "sample-draft",
        allocation_id: ALLOC_A,
        version: 2,
        filename: "upload-sim.jpg",
        evidence_id: "evid:sample:sim:v2",
        status: "menunggu_approval",
        submitted_by: SIM_ACTOR,
        submitted_at: new Date().toISOString(),
      },
      duplicate: false,
      phase: "menunggu_approval",
    });
  }
  if (path.includes("/samples") && method === "GET") {
    return json({
      allocation_id: ALLOC_A,
      items: [
        {
          sample_id: "sample-1",
          allocation_id: ALLOC_A,
          version: 1,
          filename: "sample-v1.jpg",
          evidence_id: "evid:sample:sim:v1",
          status: "ditolak",
          submitted_by: "operator@eternal.local",
          submitted_at: "2026-11-18T09:00:00Z",
          reject_reason: "Warna kurang tajam",
        },
        {
          sample_id: "sample-draft",
          allocation_id: ALLOC_A,
          version: 2,
          filename: "upload-sim.jpg",
          evidence_id: "evid:sample:sim:v2",
          status: "draft",
          submitted_by: SIM_ACTOR,
          submitted_at: null,
        },
      ],
    });
  }
  if (path.includes("/samples") && method === "POST") {
    return json({
      sample: {
        sample_id: "sample-new",
        allocation_id: ALLOC_A,
        version: 3,
        filename: "upload-sim.jpg",
        evidence_id: "evid:sample:sim:v3",
        status: "draft",
        submitted_by: SIM_ACTOR,
        submitted_at: null,
      },
      phase: "draft",
    });
  }
  if (path.includes("/samples/decision") && method === "POST") {
    return json({
      sample_id: "sample-1",
      allocation_id: ALLOC_A,
      version: 1,
      filename: "sample-v1.jpg",
      status: "disetujui",
      submitted_by: "screener@eternal.local",
      submitted_at: "2026-11-18T09:00:00Z",
    });
  }

  // Scheduling
  if (path === "/api/scheduling/operators" && method === "GET") {
    return json({
      items: [
        {
          id: "sim-op-1",
          email: "operator@eternal.local",
          display_name: "Operator Cetak",
        },
        {
          id: "sim-op-2",
          email: "operator2@eternal.local",
          display_name: "Operator Cadangan",
        },
      ],
    });
  }
  if (path === "/api/scheduling/capacity-advisory" && method === "GET") {
    return json({
      milestone: "M8_3_URGENT_SCHEDULING_MACHINE_CAPACITY",
      advisory_only: true,
      mode: "INFORMATIONAL",
      enforcement: {
        line_qty_reservation: true,
        machine_shift_capacity: false,
        urgent_quota: false,
        urgent_margin_restriction: false,
        auto_reschedule: false,
        auto_urgent_override: false,
      },
      line_reservation: {
        status: "OK",
        unit: "pcs",
        qty_target: 5000,
        reserved_capacity: 2500,
        remaining_capacity: 2500,
        projected_utilization: 0.5,
        enforcement_active: true,
      },
      machine_capacity: {
        status: "INSUFFICIENT_DATA",
        unit: "pcs_per_shift",
        available_capacity: null,
        reserved_capacity: null,
        remaining_capacity: null,
        active_machine_count: 0,
        active_shift_count: 0,
        enforcement_active: false,
        gaps: ["sim: master machines empty"],
      },
      urgent_quota: {
        status: "POLICY_NOT_CONFIGURED",
        urgent_daily_quota: null,
        urgent_remaining: null,
        sales_owner: null,
        enforcement_active: false,
        gaps: ["sim: urgent policy not configured"],
      },
      urgent_eligibility: {
        urgent_flag: false,
        sales_owner: null,
        margin_status: "INSUFFICIENT_DATA",
        eligible_for_urgent_priority: null,
        enforcement_active: false,
      },
      data_limitations: ["sim advisory informational"],
    });
  }
  if (path === "/api/scheduling/board" && method === "GET") {
    const cetak = SIM_SCHEDULE_LINES.lines.filter(
      (l) => (l as { process_kind?: string }).process_kind === "Cetak",
    );
    const page = Math.max(1, Number(url.searchParams.get("page") || 1));
    const pageSize = Math.max(
      1,
      Math.min(500, Number(url.searchParams.get("pageSize") || 100)),
    );
    const q = (url.searchParams.get("q") || "").trim().toLowerCase();
    let filtered = q
      ? cetak.filter(
          (l) =>
            l.po_no.toLowerCase().includes(q) ||
            (l.outlet_name || "").toLowerCase().includes(q) ||
            (l.paint_color || "").toLowerCase().includes(q) ||
            l.item_name.toLowerCase().includes(q) ||
            l.item_code.toLowerCase().includes(q) ||
            l.accurate_line_id.toLowerCase().includes(q),
        )
      : [...cetak];

    const facets: Record<string, string[]> = {
      outletName: Array.from(
        new Set(filtered.map((l) => l.outlet_name || "").filter(Boolean)),
      ).sort(),
      paintColor: Array.from(
        new Set(filtered.map((l) => l.paint_color || "").filter(Boolean)),
      ).sort(),
      poNo: Array.from(new Set(filtered.map((l) => l.po_no))).sort(),
      itemName: Array.from(new Set(filtered.map((l) => l.item_name))).sort(),
      lineId: Array.from(
        new Set(filtered.map((l) => l.accurate_line_id)),
      ).sort(),
      shipDates: Array.from(
        new Set(
          filtered.flatMap((l) =>
            Array.isArray(l.ship_dates) ? l.ship_dates : [],
          ),
        ),
      ).sort(),
    };

    const rawCf = url.searchParams.get("columnFilters");
    if (rawCf) {
      try {
        const cf = JSON.parse(rawCf) as Record<string, string[] | null>;
        const map: Record<string, (l: (typeof filtered)[number]) => string> = {
          outletName: (l) => l.outlet_name || "",
          paintColor: (l) => l.paint_color || "",
          poNo: (l) => l.po_no,
          itemName: (l) => l.item_name,
          lineId: (l) => l.accurate_line_id,
        };
        for (const [col, selected] of Object.entries(cf)) {
          if (selected == null) continue;
          const wanted = new Set(selected.map(String));
          if (col === "shipDates") {
            filtered = filtered.filter((l) =>
              (l.ship_dates || []).some((d) => wanted.has(String(d))),
            );
            continue;
          }
          const getter = map[col];
          if (!getter) continue;
          filtered = filtered.filter((l) => wanted.has(getter(l)));
        }
      } catch {
        // ignore invalid JSON in sim
      }
    }

    type SimLine = (typeof filtered)[number];
    type SimBoardRow = SimLine & {
      row_kind: "allocation" | "remainder";
      row_key: string;
      board_allocation_id: string | null;
      display_qty_allocated: number;
      display_qty_unallocated: number;
      display_qty_printed: number;
      display_operator: string;
      display_schedule_date: string;
      schedule_date?: string;
      created_at?: string;
    };
    const expanded: SimBoardRow[] = [];
    for (const line of filtered) {
      const active = (line.allocations || []).filter((a) => a.status === "active");
      const activePrinted = active.reduce((s, a) => s + (a.qty_printed || 0), 0);
      for (const alloc of active) {
        const scheduleDate = (alloc.schedule_date || "").slice(0, 10);
        expanded.push({
          ...line,
          row_kind: "allocation",
          row_key: alloc.allocation_id,
          board_allocation_id: alloc.allocation_id,
          display_qty_allocated: alloc.qty,
          display_qty_unallocated: 0,
          display_qty_printed: alloc.qty_printed || 0,
          display_operator:
            (alloc.operator_display_name || "").trim() || "Nama belum tersedia",
          display_schedule_date: scheduleDate,
          schedule_date: scheduleDate,
          created_at: (alloc as { created_at?: string }).created_at || "",
        });
      }
      const remaining = Math.max(line.qty_target - active.reduce((s, a) => s + a.qty, 0), 0);
      if (active.length === 0 || remaining > 0) {
        expanded.push({
          ...line,
          row_kind: "remainder",
          row_key: `${line.accurate_po_id}:${line.accurate_line_id}:remainder`,
          board_allocation_id: null,
          display_qty_allocated: 0,
          display_qty_unallocated: remaining,
          display_qty_printed: Math.max(line.qty_printed - activePrinted, 0),
          display_operator: "",
          display_schedule_date: "",
          schedule_date: "",
          created_at: "",
        });
      }
    }
    let displayRows = expanded;
    if (rawCf) {
      try {
        const cf = JSON.parse(rawCf) as Record<string, string[] | null>;
        if (cf.operators != null) {
          const wanted = new Set(cf.operators.map(String));
          displayRows = displayRows.filter((r) => wanted.has(r.display_operator));
        }
        if (cf.scheduleDates != null) {
          const wanted = new Set(cf.scheduleDates.map(String));
          displayRows = displayRows.filter((r) =>
            wanted.has(r.display_schedule_date),
          );
        }
      } catch {
        // ignore invalid JSON in sim
      }
    }
    facets.operators = Array.from(
      new Set(expanded.map((r) => r.display_operator).filter(Boolean)),
    ).sort();
    facets.scheduleDates = Array.from(
      new Set(expanded.map((r) => r.display_schedule_date).filter(Boolean)),
    ).sort();

    const sortBy = url.searchParams.get("sortBy") || "";
    const sortDir = (url.searchParams.get("sortDir") || "desc").toLowerCase();
    const mul = sortDir === "asc" ? 1 : -1;
    const sortGet: Record<string, (l: SimBoardRow) => string | number> = {
      poNo: (l) => l.po_no,
      outletName: (l) => l.outlet_name || "",
      paintColor: (l) => l.paint_color || "",
      itemName: (l) => l.item_name,
      lineId: (l) => l.accurate_line_id,
      qtyTarget: (l) => l.qty_target,
      shipDates: (l) => (l.ship_dates && l.ship_dates[0]) || "",
      qtyAllocated: (l) => l.display_qty_allocated,
      qtyUnallocated: (l) => l.display_qty_unallocated,
      qtyPrinted: (l) => l.display_qty_printed,
      operators: (l) => l.display_operator,
      scheduleDates: (l) => l.display_schedule_date,
    };
    if (sortBy && sortGet[sortBy]) {
      const get = sortGet[sortBy];
      displayRows = [...displayRows].sort((a, b) => {
        const va = get(a);
        const vb = get(b);
        if (typeof va === "number" && typeof vb === "number") {
          return (va - vb) * mul;
        }
        return String(va).localeCompare(String(vb), "id", { numeric: true }) * mul;
      });
    } else {
      const dated = displayRows.filter((r) => r.display_schedule_date);
      const undated = displayRows.filter((r) => !r.display_schedule_date);
      dated.sort((a, b) => {
        const byDate = b.display_schedule_date.localeCompare(a.display_schedule_date);
        if (byDate) return byDate;
        const byCreated = String(b.created_at || "").localeCompare(String(a.created_at || ""));
        if (byCreated) return byCreated;
        return String(b.board_allocation_id || "").localeCompare(
          String(a.board_allocation_id || ""),
        );
      });
      displayRows = [...dated, ...undated];
    }

    const total = displayRows.length;
    const totalPages = Math.max(1, Math.ceil(total / pageSize) || 1);
    const start = (page - 1) * pageSize;
    const items = displayRows.slice(start, start + pageSize);
    const totalQty = filtered.reduce((s, l) => s + l.qty_target, 0);
    const qtyAllocated = filtered.reduce((s, l) => s + l.qty_allocated, 0);
    const qtyPrinted = filtered.reduce((s, l) => s + l.qty_printed, 0);
    return json({
      items,
      total,
      total_rows: total,
      page,
      pageSize,
      total_pages: totalPages,
      po_count: 1,
      accepted_only: true,
      source: "api-simulation",
      filter_facets: facets,
      sort_by: sortBy || "schedule_date",
      sort_dir: sortDir,
      kpi: {
        total_qty_so: totalQty,
        qty_allocated: qtyAllocated,
        qty_printed: qtyPrinted,
        rows_unscheduled: filtered.filter((l) => l.qty_unallocated > 0).length,
        rows_unlocked: filtered.filter((l) => l.scheduling_unlocked).length,
        print_line_count: filtered.length,
      },
    });
  }
  if (path.startsWith("/api/scheduling/") && method === "GET") {
    if (path.includes("/lines/")) {
      const lineId = path.split("/lines/")[1]?.split("/")[0];
      const line = SIM_SCHEDULE_LINES.lines.find(
        (l) => l.accurate_line_id === lineId,
      );
      if (!line) return json({ detail: "Line tidak ditemukan" }, 404);
      return json(line);
    }
    const poId = decodeURIComponent(path.slice("/api/scheduling/".length).split("/")[0] || "");
    if (poId && poId !== PO_ID) {
      return json({ accurate_po_id: poId, po_no: poId, lines: [] });
    }
    // Selaras backend: hanya item Cetak masuk jadwal penjadwalan.
    return json({
      ...SIM_SCHEDULE_LINES,
      lines: SIM_SCHEDULE_LINES.lines.filter(
        (l) => (l as { process_kind?: string }).process_kind === "Cetak",
      ),
    });
  }
  if (path.includes("/allocations") && method === "POST") {
    const line = SIM_SCHEDULE_LINES.lines[0];
    const body = (init?.body ? JSON.parse(String(init.body)) : {}) as {
      allocations?: Array<{
        operator_email?: string;
        qty?: number;
        print_color?: string;
        screen_kind?: string;
      }>;
      schedule_date?: string;
    };
    const entry = body.allocations?.[0];
    return json({
      allocations: [
        {
          allocation_id: `alloc-sim-${Date.now()}`,
          accurate_po_id: line?.accurate_po_id || PO_ID,
          po_no: line?.po_no || PO_NO,
          accurate_line_id: line?.accurate_line_id || LINE_CETAK,
          item_code: line?.item_code || "CUP-12OZ",
          operator_email: entry?.operator_email || "operator@eternal.local",
          operator_display_name:
            entry?.operator_email === "operator2@eternal.local"
              ? "Operator Cadangan"
              : "Operator Cetak",
          qty: entry?.qty ?? 1000,
          status: "active",
          schedule_date: body.schedule_date || "2026-11-21",
          qty_printed: 0,
          print_color: entry?.print_color ?? null,
          screen_kind: entry?.screen_kind ?? null,
        },
      ],
      duplicate: false,
    });
  }
  if (path.includes("/allocations/") && path.endsWith("/qty") && method === "PUT") {
    const line = SIM_SCHEDULE_LINES.lines[0];
    const alloc = line?.allocations?.[0];
    const body = (init?.body ? JSON.parse(String(init.body)) : {}) as {
      qty?: number;
      reason?: string;
    };
    const printed = alloc?.qty_printed || 0;
    const qtyNew = Number(body.qty);
    if (!body.reason?.trim()) {
      return json({ detail: "Alasan revisi wajib diisi." }, 422);
    }
    if (!Number.isFinite(qtyNew) || qtyNew < 0 || qtyNew !== Math.trunc(qtyNew)) {
      return json({ detail: "Qty alokasi harus bilangan bulat." }, 422);
    }
    if (qtyNew < printed) {
      return json(
        {
          detail: {
            code: "ALLOCATION_BELOW_CONFIRMED_PRINT",
            detail:
              "Qty alokasi tidak boleh lebih kecil dari Qty cetak yang sudah dikonfirmasi operator.",
          },
        },
        409,
      );
    }
    const qtyTarget = line?.qty_target ?? 5000;
    if (qtyNew > qtyTarget) {
      return json(
        {
          detail: `Total alokasi ${qtyNew} melampaui Qty item line ${qtyTarget}.`,
        },
        422,
      );
    }
    if (alloc) {
      alloc.qty = qtyNew;
      alloc.qty_revise_min = printed;
      alloc.qty_revise_max = qtyTarget;
      alloc.can_revise = true;
      if (line) {
        line.qty_allocated = qtyNew;
        line.qty_unallocated = Math.max(qtyTarget - qtyNew, 0);
        line.qty_printed = printed;
      }
    }
    return json({
      allocation_id: ALLOC_A,
      accurate_po_id: alloc?.accurate_po_id || PO_ID,
      po_no: alloc?.po_no || PO_NO,
      accurate_line_id: alloc?.accurate_line_id || LINE_CETAK,
      item_code: alloc?.item_code || "CUP-12OZ",
      operator_email: alloc?.operator_email || "operator-sim@eternal.local",
      operator_display_name: alloc?.operator_display_name || "Operator Cetak",
      qty: qtyNew,
      status: "active",
      schedule_date: alloc?.schedule_date || "2026-11-20",
      qty_printed: printed,
      qty_revise_min: printed,
      qty_revise_max: qtyTarget,
      can_revise: true,
      print_color: alloc?.print_color ?? null,
      screen_kind: alloc?.screen_kind ?? null,
    });
  }

  // Delivery
  if (path.startsWith("/api/delivery/schedule") && method === "GET") {
    return json(SIM_DELIVERY_SCHEDULE);
  }
  if (
    path.includes("/api/delivery/") &&
    path.includes("/evidence/") &&
    path.endsWith("/content") &&
    method === "GET"
  ) {
    const bytes = new Uint8Array([0xff, 0xd8, 0xff, 0xd9]);
    return new Response(bytes, {
      status: 200,
      headers: {
        "Content-Type": "image/jpeg",
        "Cache-Control": "private, no-store",
      },
    });
  }
  if (
    path.startsWith("/api/design/") &&
    path.includes("/evidence/") &&
    path.endsWith("/content") &&
    method === "GET"
  ) {
    const bytes = new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
    return new Response(bytes, {
      status: 200,
      headers: {
        "Content-Type": "image/png",
        "Cache-Control": "private, no-store",
      },
    });
  }
  if (path.match(/^\/api\/delivery\/[^/]+$/) && method === "GET") {
    const sj = SIM_DELIVERY_SCHEDULE.items[0];
    const driverEmail = sj.driver_email || SIM_ACTOR;
    return json({
      delivery_note: sj,
      loading: {
        loading_id: "load-active-1",
        sequence: 2,
        sj_version: 1,
        status: "aktif",
        actor_email: SIM_ACTOR,
        actor_display_name: SIM_USER.display_name,
        created_at: "2026-11-20T08:00:00Z",
        cancelled_by: null,
        cancel_reason: null,
        items: [],
      },
      loadings: [
        {
          loading_id: "load-cancel-1",
          sequence: 1,
          sj_version: 1,
          status: "dibatalkan",
          actor_email: "loader@eternal.local",
          actor_display_name: "Petugas Loading",
          created_at: "2026-11-19T09:00:00Z",
          cancelled_by: "kp@eternal.local",
          cancelled_by_display_name: "Kepala Produksi",
          cancel_reason: "Qty salah",
          items: [],
        },
        {
          loading_id: "load-cancel-unresolved",
          sequence: 0,
          sj_version: 1,
          status: "dibatalkan",
          actor_email: "ghost-loader@eternal.local",
          actor_display_name: "Nama belum tersedia",
          created_at: "2026-11-18T09:00:00Z",
          cancelled_by: "ghost@eternal.local",
          cancelled_by_display_name: "Nama belum tersedia",
          cancel_reason: "User historis",
          items: [],
        },
        {
          loading_id: "load-active-1",
          sequence: 2,
          sj_version: 1,
          status: "aktif",
          actor_email: SIM_ACTOR,
          actor_display_name: SIM_USER.display_name,
          created_at: "2026-11-20T08:00:00Z",
          cancelled_by: null,
          cancel_reason: null,
          items: [],
        },
      ],
      revisions: [],
      events: [
        {
          attempt: 1,
          status: sj.delivery_status || "pending",
          courier_email: driverEmail,
          actor_display_name: SIM_USER.display_name,
          recipient_name: sj.recipient_name || null,
          failure_reason: null,
          photo_evidence_ids: [],
          created_at: "2026-11-19T10:00:00Z",
        },
      ],
      evidence: { photos: [], signatures: [] },
    });
  }
  if (path.includes("/loading-validation") && method === "GET") {
    return json({
      accurate_sj_id: SIM_DELIVERY_SCHEDULE.items[0].accurate_sj_id,
      sj_no: SIM_DELIVERY_SCHEDULE.items[0].sj_no,
      sj_version: 1,
      revision_status: "current",
      needs_reloading: false,
      delivered: false,
      active_loading_id: null,
      all_matched: true,
      already_loaded: false,
      items: [
        {
          sj_line_id: "sjl-1",
          accurate_line_id: "L-100",
          item_code: "CUP-12OZ",
          item_name: "Cup 12oz Cetak",
          qty: 2000,
          unit: "PCS",
          process_kind: "Cetak",
          qty_available: 2000,
          matched: true,
          reason: null,
        },
        {
          sj_line_id: "sjl-2",
          accurate_line_id: "L-301",
          item_code: "LID-16",
          item_name: "Lid 16oz Non-Cetak",
          qty: 1000,
          unit: "PCS",
          process_kind: "Non-Cetak",
          qty_available: 3000,
          matched: true,
          reason: null,
        },
      ],
    });
  }
  if (path.endsWith("/loading/match") && method === "POST") {
    const loadingTask = simTasks.find((t) => t.task_type === "loading-sj");
    if (loadingTask) {
      loadingTask.status = "selesai";
      loadingTask.qty_confirmed = 1;
    }
    return json({ duplicate: false, simulation: true, loading: { status: "active" } });
  }
  if (path.endsWith("/loading/mismatch") && method === "POST") {
    const exists = simTasks.some((t) => t.task_type === "qty-loading-sj-berbeda");
    if (!exists) {
      simTasks.push({
        task_key: `sj:${SJ_ID}:qty-loading-sj-berbeda`,
        task_type: "qty-loading-sj-berbeda",
        label: "Qty Loading dan SJ Berbeda",
        scope: "delivery_note",
        assigned_role: "production-head",
        status: "belum_dikerjakan",
        qty_confirmed: 0,
        ref: {
          accurate_po_id: PO_ID,
          accurate_delivery_note_id: SJ_ID,
          sj_no: "SJ-2026/11/88",
        },
        context: {
          message:
            "Mohon konfirmasi ke administrasi karena qty loading dan SJ berbeda",
        },
      });
    }
    return json({
      discrepancy_task: {
        task_key: `sj:${SJ_ID}:qty-loading-sj-berbeda`,
        task_type: "qty-loading-sj-berbeda",
      },
      simulation: true,
    });
  }
  if (
    (path.includes("/loading") ||
      path.includes("/delivered") ||
      path.includes("/failed") ||
      path.includes("/coordination") ||
      path.includes("/discrepancy") ||
      path.includes("/evidence")) &&
    method === "POST"
  ) {
    return json({ ok: true, simulation: true });
  }
  if (path.includes("/revisions") && method === "GET") {
    return json({ items: [] });
  }

  // Analytics
  if (path === "/api/buffer-stock" && method === "GET") return json(SIM_BUFFER);
  if (path.startsWith("/api/production-flow/stage-counts") && method === "GET") {
    const accuratePoId = url.searchParams.get("accurate_po_id") || "";
    const q = (url.searchParams.get("q") || "").trim().toLowerCase();
    const urgentRaw = url.searchParams.get("urgent");
    const acceptedDocs = SIM_PO_DOCS.filter((d) => {
      const acc = d.acceptance as { status?: string } | undefined;
      if (acc?.status !== "accepted") return false;
      if (accuratePoId && String(d.accurate_id) !== accuratePoId) return false;
      const header = (d.header || {}) as Record<string, unknown>;
      if (urgentRaw === "true" && header.urgent !== true) return false;
      if (urgentRaw === "false" && header.urgent === true) return false;
      if (q) {
        const hay = [
          String(d.po_no || ""),
          String(header.po_no || ""),
          String(header.customer || ""),
          String(d.accurate_id || ""),
        ]
          .join(" ")
          .toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
    const flowItem = SIM_FLOW.items[0];
    const active = flowItem?.active_stages || ["flow-order-masuk"];
    const counts: Record<string, number> = {
      "flow-all": acceptedDocs.length,
      "flow-order-masuk": 0,
      "flow-design": 0,
      "flow-approval-design": 0,
      "flow-payment": 0,
      "flow-approval-payment": 0,
      "flow-penjadwalan": 0,
      "flow-screener": 0,
      "flow-persiapan": 0,
      "flow-operator": 0,
      "flow-konfirmasi-sample": 0,
      "flow-cetak": 0,
      "flow-packing": 0,
      "flow-surat-jalan": 0,
      "flow-loading": 0,
      "flow-pengiriman": 0,
      "flow-selesai": 0,
    };
    for (const nid of active) {
      if (nid in counts && nid !== "flow-all") {
        counts[nid] = acceptedDocs.length;
      }
    }
    return json({
      counts,
      scanned: acceptedDocs.length,
      accepted_only: true,
      source: "api-simulation",
      supportedFilters: ["q", "urgent"],
    });
  }
  if (path.startsWith("/api/production-flow/by-stage") && method === "GET") {
    const nodeId = url.searchParams.get("node_id") || "flow-order-masuk";
    const page = Math.max(1, Number(url.searchParams.get("page") || 1));
    const pageSize = Math.min(
      100,
      Math.max(1, Number(url.searchParams.get("pageSize") || 50)),
    );
    const accuratePoId = url.searchParams.get("accurate_po_id") || "";
    const q = (url.searchParams.get("q") || "").trim().toLowerCase();
    const urgentRaw = url.searchParams.get("urgent");
    const acceptedDocs = SIM_PO_DOCS.filter((d) => {
      const acc = d.acceptance as { status?: string } | undefined;
      if (acc?.status !== "accepted") return false;
      if (accuratePoId && String(d.accurate_id) !== accuratePoId) return false;
      const header = (d.header || {}) as Record<string, unknown>;
      if (urgentRaw === "true" && header.urgent !== true) return false;
      if (urgentRaw === "false" && header.urgent === true) return false;
      if (q) {
        const hay = [
          String(d.po_no || ""),
          String(header.po_no || ""),
          String(header.customer || ""),
          String(d.accurate_id || ""),
        ]
          .join(" ")
          .toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
    const flowItem = SIM_FLOW.items[0];
    const active = new Set(flowItem?.active_stages || ["flow-order-masuk"]);
    const inStage =
      nodeId === "flow-all"
        ? acceptedDocs
        : nodeId === "flow-selesai"
          ? []
          : active.has(nodeId)
            ? acceptedDocs
            : [];
    const node =
      nodeId === "flow-all"
        ? {
            id: "flow-all",
            label: "Semua",
            status: "menunggu" as const,
            detail: "",
          }
        : flowItem?.nodes.find((n) => n.id === nodeId) ||
          ({
            id: nodeId,
            label: nodeId,
            status: "menunggu" as const,
            detail: "",
          });
    const start = (page - 1) * pageSize;
    const slice = inStage.slice(start, start + pageSize);
    const monLabel =
      nodeId === "flow-selesai"
        ? "Selesai"
        : nodeId === "flow-all"
          ? "Aktif"
          : String(node.status) === "berjalan"
            ? "Dalam Proses"
            : "Aktif";
    return json({
      node_id: nodeId,
      stage_label: node.label,
      items: slice.map((doc) => {
        const header = (doc.header || {}) as Record<string, unknown>;
        return {
          accurate_po_id: String(doc.accurate_id),
          po_no: header.po_no || doc.po_no,
          node_id: nodeId,
          stage_label: node.label,
          stage_status: node.status,
          stage_detail: node.detail,
          monitoring_label: monLabel,
          active_stages: flowItem?.active_stages || ["flow-order-masuk"],
          has_print_items: true,
          acceptance: doc.acceptance,
          po: {
            ...doc,
            po_no: header.po_no || doc.po_no,
            customer: header.customer ?? null,
            item_count: Array.isArray(header.items) ? header.items.length : 0,
          },
        };
      }),
      total: inStage.length,
      page,
      pageSize,
      scan_capped: false,
      accepted_only: true,
      source: "api-simulation",
    });
  }
  if (path.startsWith("/api/production-flow") && method === "GET") {
    const accuratePoId = url.searchParams.get("accurate_po_id");
    if (accuratePoId) {
      const hit = SIM_FLOW.items.find((i) => i.accurate_po_id === accuratePoId);
      if (!hit) return json({ detail: "PO Accurate tidak ditemukan" }, 404);
      return json({ items: [hit], accepted_only: true });
    }
    return json(SIM_FLOW);
  }
  if (path === "/api/dashboard" && method === "GET") return json(SIM_DASHBOARD);
  if (path.startsWith("/api/reports/") && method === "GET") {
    const kind = path.split("/")[3];
    return json({
      kind,
      items: [{ po_no: "SO-2026/11/001", status: "berjalan", qty: 800 }],
      total: 1,
    });
  }
  if (path === "/api/reports" && method === "GET") {
    return json({ kinds: ["po", "tasks", "deliveries"] });
  }

  // Settings
  if (path === "/api/settings/catalog" && method === "GET") {
    return json({
      module_permissions: SIM_USER.permissions,
      sensitive_module_permissions: ["manage_roles"],
      operational_roles: SIM_TASK_TYPES.roles,
      workflow_policies: {
        items: [
          {
            id: "design-gate",
            label: "Gate Desain",
            status: "active",
            note: "Wajib sebelum jadwal Cetak",
          },
        ],
      },
    });
  }
  if (path === "/api/settings/users" && method === "GET") {
    return json({
      items: [
        {
          id: SIM_USER.id,
          email: SIM_USER.email,
          display_name: SIM_USER.display_name,
          role: SIM_USER.role,
          operational_role: null,
          branch_ids: ["HQ"],
          is_active: true,
          effective_module_permissions: SIM_USER.permissions,
        },
      ],
    });
  }
  if (path === "/api/settings/users" && method === "POST") {
    const body = (init?.body ? JSON.parse(String(init.body)) : {}) as {
      email?: string;
      display_name?: string;
      role?: string;
      operational_role?: string | null;
      branch_ids?: string[];
    };
    return json({
      id: "sim-new-user",
      email: body.email || "new@eternal.local",
      display_name: body.display_name || "User Baru",
      role: body.role || "user",
      operational_role: body.operational_role ?? "operator",
      branch_ids: Array.isArray(body.branch_ids) ? body.branch_ids : [],
      is_active: true,
      effective_module_permissions: [],
    });
  }
  if (path.startsWith("/api/settings/users/") && method === "PATCH") {
    const body = (init?.body ? JSON.parse(String(init.body)) : {}) as {
      display_name?: string;
      role?: string;
      operational_role?: string | null;
      branch_ids?: string[];
    };
    return json({
      id: path.split("/").pop(),
      email: SIM_USER.email,
      display_name: body.display_name || SIM_USER.display_name,
      role: body.role || SIM_USER.role,
      operational_role: body.operational_role ?? null,
      branch_ids: Array.isArray(body.branch_ids) ? body.branch_ids : ["HQ"],
      is_active: true,
      effective_module_permissions: SIM_USER.permissions,
    });
  }
  if (
    path.startsWith("/api/settings/branches/") &&
    path.endsWith("/active") &&
    method === "POST"
  ) {
    const code = decodeURIComponent(path.split("/")[4] || "HQ");
    const body = (init?.body ? JSON.parse(String(init.body)) : {}) as {
      is_active?: boolean;
    };
    return json({
      code,
      name: code === "HQ" ? "Head Office" : code,
      is_active: Boolean(body.is_active),
      accurate_branch_id: null,
      mapping_status: "unmapped",
      accurate_verified: false,
    });
  }
  if (
    path.startsWith("/api/settings/branches/") &&
    path.endsWith("/accurate-mapping") &&
    method === "PUT"
  ) {
    const code = decodeURIComponent(path.split("/")[4] || "HQ");
    const body = (init?.body ? JSON.parse(String(init.body)) : {}) as {
      accurate_branch_id?: string | null;
      reason?: string;
    };
    const aid =
      body.accurate_branch_id != null && String(body.accurate_branch_id).trim()
        ? String(body.accurate_branch_id).trim()
        : null;
    return json({
      code,
      name: code === "HQ" ? "Head Office" : code === "YGY" ? "Yogyakarta" : code,
      is_active: true,
      accurate_branch_id: aid,
      mapping_status: aid ? "mapped" : "unmapped",
      accurate_verified: false,
    });
  }
  if (path === "/api/settings/roles" && method === "GET") {
    return json({
      items: [
        {
          role_key: "super_admin",
          label: "Super Admin",
          kind: "system",
          module_permissions: SIM_USER.permissions,
          is_active: true,
          version: 1,
        },
        {
          role_key: "admin",
          label: "Admin",
          kind: "system",
          module_permissions: SIM_USER.permissions,
          is_active: true,
          version: 1,
        },
      ],
    });
  }
  if (path === "/api/settings/branches" && method === "GET") {
    return json({
      items: [
        {
          code: "HQ",
          name: "Head Office",
          is_active: true,
          accurate_branch_id: null,
          mapping_status: "unmapped",
          accurate_verified: false,
        },
        {
          code: "YGY",
          name: "Yogyakarta",
          is_active: true,
          accurate_branch_id: null,
          mapping_status: "unmapped",
          accurate_verified: false,
        },
      ],
    });
  }
  if (path === "/api/settings/branches" && method === "PUT") {
    const body = (init?.body ? JSON.parse(String(init.body)) : {}) as {
      code?: string;
      name?: string;
      is_active?: boolean;
    };
    return json({
      code: String(body.code || "HQ").toUpperCase(),
      name: body.name || "Cabang",
      is_active: body.is_active !== false,
      accurate_branch_id: null,
      mapping_status: "unmapped",
      accurate_verified: false,
    });
  }
  if (path === "/api/settings/machines" && method === "GET") {
    return json({
      items: [{ code: "M1", label: "Mesin 1", branch_code: "HQ" }],
    });
  }
  if (path === "/api/settings/shifts" && method === "GET") {
    return json({
      items: [
        {
          code: "Pagi",
          label: "Pagi",
          start_time: "08:00",
          end_time: "16:00",
        },
      ],
    });
  }
  if (path === "/api/settings/products" && method === "GET") {
    return json({
      items: [
        {
          item_code: "CUP-12OZ",
          item_name: "Cup 12oz Cetak",
          screen_size: "Besar",
        },
      ],
    });
  }
  if (path === "/api/settings/accurate" && method === "GET") {
    return json({
      configured: { account: false, token: false, signature: false },
      sj_live_sync_enabled: false,
      note: "Simulasi — Accurate sync OFF",
    });
  }
  if (path === "/api/settings/audit" && method === "GET") {
    return json({
      items: [
        {
          action: "settings.role.permissions",
          actor_email: SIM_ACTOR,
          created_at: "2026-11-19T10:00:00Z",
          detail: { simulation: true },
        },
      ],
      total: 1,
    });
  }
  if (path === "/api/settings/workflow-policies" && method === "GET") {
    return json({
      items: [
        {
          id: "design-gate",
          label: "Gate Desain",
          status: "active",
          note: "Wajib",
        },
      ],
    });
  }
  if (path.startsWith("/api/settings/") && method !== "GET") {
    return json({ ok: true, simulation: true });
  }

  // Tracking — mutable per-PO (simulasi lokal; bukan Mongo production).
  // `path` on list items previews Owner-approved recoverable storage — not production.
  if (path.startsWith("/api/tracking/") && method === "GET") {
    const poKey = extractTrackingPoKey(path);
    if (path.endsWith("/links/active-url")) {
      const active = getSimTrackingLinks(poKey).find((l) => l.status === "active");
      if (!active?.path) {
        if (active && !active.path) {
          return json(
            {
              detail: {
                code: "legacy_unrecoverable",
                message:
                  "Link aktif ini dibuat sebelum penyimpanan URL terenkripsi. Salin ulang memerlukan pemulihan terkendali.",
                link_id: active.id,
                accurate_po_id: poKey,
                requires_explicit_recovery: true,
              },
            },
            409,
          );
        }
        return json({ detail: "Tidak ada link Live Tracking aktif untuk PO ini." }, 404);
      }
      return json({
        status: "ok",
        path: active.path,
        link_id: active.id,
        accurate_po_id: poKey,
        customer_slug: active.customer_slug,
        po_slug: active.po_slug,
        url_recoverable: true,
      });
    }
    if (path.endsWith("/links")) {
      return json({ items: getSimTrackingLinks(poKey), accurate_po_id: poKey });
    }
    return json({
      ...SIM_TRACKING,
      order: { ...SIM_TRACKING.order, accurate_po_id: poKey },
      links: getSimTrackingLinks(poKey),
    });
  }
  if (path.startsWith("/api/tracking/") && method === "POST") {
    if (path.includes("/revoke")) {
      hydrateSimTrackingStore();
      for (const [poKey, links] of simTrackingLinksByPo) {
        const next = links.map((l) =>
          path.includes(l.id)
            ? { ...l, status: "revoked" as const, revoked_at: new Date().toISOString(), path: undefined }
            : l,
        );
        setSimTrackingLinks(poKey, next);
      }
      return json({ ok: true, revoked: true });
    }
    const poKey = extractTrackingPoKey(path);
    const isRegen = path.includes("/regenerate");
    const existing = getSimTrackingLinks(poKey);
    const activeExisting = existing.find((l) => l.status === "active");

    // Generate when active already exists → reject (no replacement link).
    if (!isRegen && activeExisting) {
      return json(
        { detail: "Link aktif sudah ada untuk PO ini." },
        409,
      );
    }

    if (isRegen) {
      const revoked = existing.map((l) =>
        l.status === "active"
          ? {
              ...l,
              status: "revoked" as const,
              revoked_at: new Date().toISOString(),
              path: undefined,
            }
          : l,
      );
      setSimTrackingLinks(poKey, revoked);
    }
    const token = `SIMNEW${poKey.replace(/[^a-zA-Z0-9]/g, "").toUpperCase().padEnd(6, "X").slice(0, 6)}${Date.now().toString(36).slice(-8).toUpperCase()}`;
    const customer_slug = "pt-contoh-kemasan";
    const po_slug = `po-${poKey}`;
    const publicPath = `/t/${customer_slug}/${po_slug}/${token}`;
    const link: SimTrackingLink = {
      id: `link-sim-${poKey}-${Date.now().toString(36)}`,
      accurate_po_id: poKey,
      po_no: `SO-${poKey}`,
      customer_name: "PT Contoh Kemasan",
      customer_slug,
      po_slug,
      status: "active",
      scopes: ["progress", "documents"],
      created_at: new Date().toISOString(),
      created_by: SIM_ACTOR,
      revoked_at: null,
      expires_at: null,
      access_count: 0,
      last_accessed_at: null,
      path: publicPath,
    };
    const prev = getSimTrackingLinks(poKey);
    setSimTrackingLinks(poKey, [
      ...prev.filter((l) => l.status !== "active"),
      link,
    ]);
    return json({
      token,
      path: publicPath,
      link,
      accurate_po_id: poKey,
      po_no: link.po_no,
      customer_slug,
      po_slug,
      revoked_previous: isRegen
        ? existing.filter((l) => l.status === "active").length
        : 0,
    });
  }
  if (path.startsWith("/api/public/tracking/") && method === "GET") {
    // DEV fixture only: reject obvious invalid/revoked dummy tokens.
    const parts = path.split("/").filter(Boolean);
    // /api/public/tracking/:c/:po/:token[/design-approval|/invoices/:id/pdf]
    if (parts[parts.length - 1] === "pdf" && parts[parts.length - 3] === "invoices") {
      const tokenPart = (parts[parts.length - 4] || "").toUpperCase();
      if (
        tokenPart.includes("INVALID") ||
        tokenPart.includes("REVOKED") ||
        tokenPart.includes("EXPIRED")
      ) {
        return json({ detail: "Link pelacakan tidak valid." }, 404);
      }
      // Sim PDF bytes — DEV only; bukan Accurate production.
      const body = new TextEncoder().encode("%PDF-1.4 sim-invoice");
      return new Response(body, {
        status: 200,
        headers: {
          "Content-Type": "application/pdf",
          "Cache-Control": "private, no-store",
        },
      });
    }
    const isResolve = parts[parts.length - 1] === "design-approval";
    const tokenPart = (
      isResolve ? parts[parts.length - 2] || "" : parts[parts.length - 1] || ""
    ).toUpperCase();
    if (
      tokenPart.includes("INVALID") ||
      tokenPart.includes("REVOKED") ||
      (tokenPart.includes("EXPIRED") && !tokenPart.includes("DAPEXPIRED"))
    ) {
      return json({ detail: "Link pelacakan tidak valid." }, 404);
    }

    if (isResolve) {
      // Simulasi resolve — hanya DEV. Token dummy, bukan production bypass.
      if (
        tokenPart.includes("DAPEXPIRED") ||
        tokenPart.includes("DAPREVOKED") ||
        tokenPart.includes("DAPNOLINK") ||
        tokenPart.includes("DAPAPPR")
      ) {
        return json({ detail: "Link Approval Design tidak tersedia." }, 404);
      }
      return json({
        path: "/approval/SIMAPPROVALTOKENDUMMYXX",
        design_version: tokenPart.includes("DAPNEWVER") ? 2 : 1,
        expires_at: "2026-11-22T15:00:00Z",
      });
    }

    let design_approval = SIM_TRACKING.design_approval;
    if (tokenPart.includes("DAPNOLINK")) {
      design_approval = {
        eligible: false,
        pending_approval: false,
        design_version: null,
        expires_at: null,
        link_status: "none",
      };
    } else if (tokenPart.includes("DAPAPPR")) {
      design_approval = {
        eligible: false,
        pending_approval: false,
        design_version: 1,
        expires_at: null,
        link_status: "approved",
      };
    } else if (tokenPart.includes("DAPEXPIRED") || tokenPart.includes("DAPREVOKED")) {
      design_approval = {
        eligible: false,
        pending_approval: false,
        design_version: 1,
        expires_at: null,
        link_status: "unavailable",
      };
    } else if (tokenPart.includes("DAPNEWVER")) {
      design_approval = {
        eligible: true,
        pending_approval: true,
        design_version: 2,
        expires_at: "2026-11-22T15:00:00Z",
        link_status: "active",
      };
    }

    return json({
      ...SIM_TRACKING,
      view: "customer",
      links: undefined,
      design_approval,
      order: { ...SIM_TRACKING.order, accurate_po_id: null },
    });
  }

  // Workflow stubs
  if (
    path.includes("/api/design/") &&
    path.includes("/evidence/") &&
    path.endsWith("/content") &&
    method === "GET"
  ) {
    // Simulasi: tidak ada blob desain — empty state jujur (bukan preview palsu).
    return json({ detail: "File desain tidak tersedia di simulasi." }, 404);
  }
  if (path.startsWith("/api/design/") && method === "GET") {
    return json({
      accurate_po_id: PO_ID,
      gates: { design: { state: "open" } },
      submissions: [
        {
          accurate_po_id: PO_ID,
          po_no: PO_NO,
          version: 1,
          evidence_id: "evid:design:sim:v1",
          filename: "desain-cup.png",
          submitted_by: "designer@eternal.local",
          submitted_at: "2026-11-18T09:00:00Z",
          confirmed_at: "2026-11-18T10:00:00Z",
          confirmed_by: "designer@eternal.local",
        },
      ],
      latest: {
        accurate_po_id: PO_ID,
        po_no: PO_NO,
        version: 1,
        evidence_id: "evid:design:sim:v1",
        filename: "desain-cup.png",
        submitted_by: "designer@eternal.local",
        submitted_at: "2026-11-18T09:00:00Z",
        confirmed_at: "2026-11-18T10:00:00Z",
        confirmed_by: "designer@eternal.local",
      },
      approval: null,
    });
  }
  if (path.startsWith("/api/payment/") && method === "GET") {
    return json({
      accurate_po_id: PO_ID,
      gates: { payment: { state: "review" } },
      receipts: [],
      bypass: null,
    });
  }
  if (
    (path.startsWith("/api/design/") ||
      path.startsWith("/api/payment/") ||
      path.startsWith("/api/workflow/") ||
      path.startsWith("/api/evidence/")) &&
    method !== "GET"
  ) {
    return json({ ok: true, simulation: true });
  }
  if (path.startsWith("/api/workflow/") && method === "GET") {
    return json({
      gates: {
        design: { state: "closed" },
        payment: { state: "review" },
      },
    });
  }

  // Table preferences
  if (path.startsWith("/api/me/table-preferences/") && method === "GET") {
    return json({
      table_id: path.split("/").pop(),
      column_order: [],
      hidden_columns: [],
      filters: {},
    });
  }
  if (path.startsWith("/api/me/table-preferences/") && method === "PUT") {
    return json({
      table_id: path.split("/").pop(),
      column_order: [],
      hidden_columns: [],
      filters: {},
    });
  }
  if (path.startsWith("/api/me/table-preferences/") && method === "DELETE") {
    return json({ ok: true });
  }

  // Fallback: avoid leaking to incomplete local backend
  return json(
    {
      detail: `Simulasi API: endpoint belum dimock (${method} ${path})`,
      simulation: true,
    },
    501,
  );
}

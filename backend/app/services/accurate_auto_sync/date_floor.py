"""Global Accurate auto-sync date floor (transaksi, Asia/Jakarta).

Kontrak live GET 2026-11-20 (VPS read-only):
- ``filter.transDate.op=BETWEEN``
- ``filter.transDate.val[0]=dd/MM/yyyy`` (inklusif)
- ``filter.transDate.val[1]=31/12/2099`` (tanpa end-date tetap)
- ``GREATER_EQUAL`` + ``val`` tunggal → Accurate ``s:false`` (UNSUPPORTED)
- Kompatibel ``sp.page`` / ``sp.pageSize`` / ``id|asc`` / ``lastUpdate|desc`` / ``fields``

Filter list mengurangi histori; backend tetap memvalidasi ``transDate`` detail.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo

from app.integrations.accurate.fields import as_text

JAKARTA = ZoneInfo("Asia/Jakarta")

# Upper bound open-ended — Accurate BETWEEN membutuhkan val[1].
ACCURATE_DATE_FLOOR_UPPER = "31/12/2099"

DEFAULT_ACCURATE_SYNC_START_DATE = date(2026, 11, 1)

# Tepat YYYY-MM-DD — tolak suffix, waktu, slash, dan format lain.
_ISO_DATE_STRICT = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_iso_date_floor(raw: str | date | None) -> date:
    """Parse ketat ``YYYY-MM-DD`` (atau ``date``). Default Owner: 2026-11-01.

    Menolak karakter tambahan, datetime ISO, format dd/MM/yyyy, dan tanggal
    kalender tidak valid (mis. 2026-02-29).
    """
    if isinstance(raw, datetime):
        raise ValueError(
            "ACCURATE_SYNC_START_DATE menolak datetime; gunakan date atau YYYY-MM-DD."
        )
    if isinstance(raw, date):
        return raw
    text = (str(raw).strip() if raw is not None else "") or ""
    if not text:
        return DEFAULT_ACCURATE_SYNC_START_DATE
    if _ISO_DATE_STRICT.match(text) is None:
        raise ValueError(
            f"ACCURATE_SYNC_START_DATE tidak valid ({text!r}); "
            "gunakan tepat YYYY-MM-DD."
        )
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(
            f"ACCURATE_SYNC_START_DATE bukan tanggal kalender valid ({text!r})."
        ) from exc


def format_accurate_date(d: date) -> str:
    """Format tanggal transaksi Accurate: dd/MM/yyyy."""
    return d.strftime("%d/%m/%Y")


def parse_accurate_trans_date(value: Any) -> date | None:
    """Parse transDate Accurate (umumnya dd/MM/yyyy). None jika kosong/invalid."""
    text = as_text(value).strip()
    if not text:
        return None
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%Y/%m/%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(text[:10], fmt).date()
        except ValueError:
            continue
    return None


# Live list lastUpdate (2026-12-01 VPS): ``dd/MM/yyyy HH:MM:SS`` tanpa offset.
# Bandingkan sebagai naive wall-clock — jangan menebak konversi zona.
_LAST_UPDATE_FORMATS: tuple[str, ...] = (
    "%d/%m/%Y %H:%M:%S.%f",
    "%d/%m/%Y %H:%M:%S",
    "%d/%m/%Y %H:%M",
    "%d/%m/%Y",
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S",
    "%Y/%m/%d %H:%M:%S",
    "%Y-%m-%d",
)


def parse_accurate_last_update(value: Any) -> datetime | None:
    """Parse ``lastUpdate`` Accurate untuk guard sort kronologis.

    Returns ``None`` jika kosong/invalid. Wall-clock tanpa offset tetap naive;
    timestamp ber-offset dan epoch dinormalisasi ke UTC.
    Mendukung format live dd/MM/yyyy HH:MM:SS dan epoch digit (fixture tes).
    """
    text = as_text(value).strip()
    if not text:
        return None
    if text.isdigit():
        try:
            n = int(text)
        except ValueError:
            return None
        # Detik vs milidetik — ambang 1e12 ≈ 2001-09 dalam ms.
        if n >= 1_000_000_000_000:
            n = n / 1000.0
        elif n < 1_000_000_000:
            return None
        try:
            return datetime.fromtimestamp(n, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    cleaned = text
    try:
        if "T" in text or " " in text:
            iso = datetime.fromisoformat(text)
            if iso.tzinfo is not None:
                return iso.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        pass
    for fmt in _LAST_UPDATE_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
    return None


def last_update_timestamps_desc_ok(rows: list[dict[str, Any]]) -> bool | None:
    """Guard kronologis ``lastUpdate|desc``.

    - ``None`` — ada baris tanpa lastUpdate (kontrak lama: field absen).
    - ``False`` — invalid/unparseable, atau inversi kronologis sejati.
    - ``True`` — descending atau setara (tie diizinkan).
    """
    stamps: list[datetime] = []
    for row in rows:
        raw = row.get("lastUpdate")
        if raw is None or as_text(raw) == "":
            return None
        parsed = parse_accurate_last_update(raw)
        if parsed is None:
            return False
        stamps.append(parsed)
    if not stamps:
        return None
    for prev, cur in zip(stamps, stamps[1:]):
        # Jangan menebak zona timestamp naive untuk membandingkan dengan instant UTC.
        if (prev.tzinfo is None) != (cur.tzinfo is None):
            return False
        if prev < cur:
            return False
    return True


def sanitize_last_update_sort_break(
    rows: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Bukti sanitized untuk sort_unstable — tanpa nama pelanggan/nilai uang."""
    import hashlib

    prev_raw: str | None = None
    prev_dt: datetime | None = None
    prev_id: str | None = None
    fallback: dict[str, Any] | None = None
    for idx, row in enumerate(rows):
        raw = as_text(row.get("lastUpdate"))
        cur_id = as_text(row.get("id"))
        pseudo = (
            "id#" + hashlib.sha256(cur_id.encode()).hexdigest()[:10] if cur_id else None
        )
        parsed = parse_accurate_last_update(raw) if raw else None
        if raw and parsed is None:
            return {"pos_curr": idx, "pseudo_curr": pseudo, "reason": "invalid_timestamp"}
        if prev_raw is not None:
            lex_ok = prev_raw >= raw
            chrono_ok = (
                None
                if prev_dt is None or parsed is None
                else False
                if (prev_dt.tzinfo is None) != (parsed.tzinfo is None)
                else prev_dt >= parsed
            )
            if lex_ok is False or chrono_ok is False:
                evidence = {
                    "pos_prev": idx - 1,
                    "pos_curr": idx,
                    "pseudo_prev": (
                        "id#"
                        + hashlib.sha256((prev_id or "").encode()).hexdigest()[:10]
                        if prev_id
                        else None
                    ),
                    "pseudo_curr": pseudo,
                    "raw_prev": prev_raw,
                    "raw_curr": raw,
                    "chrono_prev": prev_dt.isoformat(sep=" ") if prev_dt else None,
                    "chrono_curr": parsed.isoformat(sep=" ") if parsed else None,
                    "lex_ok_pair": lex_ok,
                    "chrono_ok_pair": chrono_ok,
                }
                if chrono_ok is False:
                    return evidence
                if fallback is None:
                    fallback = evidence
        prev_raw = raw
        prev_dt = parsed
        prev_id = cur_id
    return fallback


def accurate_trans_date_filter_params(start: date) -> dict[str, str]:
    """Parameter list Accurate yang terbukti hidup (BETWEEN)."""
    return {
        "filter.transDate.op": "BETWEEN",
        "filter.transDate.val[0]": format_accurate_date(start),
        "filter.transDate.val[1]": ACCURATE_DATE_FLOOR_UPPER,
    }


def date_floor_scope_id(start: date) -> str:
    """Identitas scope checkpoint — berubah jika Owner mengubah floor."""
    return f"transDate>={start.isoformat()}@Asia/Jakarta"


def classify_trans_date(
    value: Any, *, start: date
) -> tuple[str, date | None]:
    """Klasifikasi tanggal transaksi vs date floor.

    Returns ``(status, parsed)``:
    - ``in_scope`` — tanggal >= start
    - ``out_of_scope`` — tanggal < start
    - ``invalid`` — tidak dapat diparse / kosong
    """
    parsed = parse_accurate_trans_date(value)
    if parsed is None:
        return "invalid", None
    if parsed < start:
        return "out_of_scope", parsed
    return "in_scope", parsed


@lru_cache(maxsize=1)
def configured_date_floor() -> date:
    """Baca floor dari settings (cache dibersihkan bersama settings cache)."""
    from app.config import get_settings

    return parse_iso_date_floor(get_settings().accurate_sync_start_date)


def clear_date_floor_cache() -> None:
    configured_date_floor.cache_clear()


def payload_trans_date(payload: dict[str, Any]) -> Any:
    """Field tanggal transaksi dokumen Accurate (bukan lastUpdate)."""
    if payload.get("transDate") not in (None, ""):
        return payload.get("transDate")
    # Kontrak list memakai transDate; jangan mengganti dengan lastUpdate/ID.
    return payload.get("transDate")


def detail_scope_outcome(
    payload: dict[str, Any],
    *,
    accurate_id: str,
    start: date | None = None,
) -> dict[str, Any] | None:
    """Validasi detail vs date floor. None = lanjut proses; dict = early outcome.

    ``excluded`` — sebelum floor (zero write).
    ``failed`` — transDate invalid/missing (fail-closed, bukan menebak).
    """
    floor = start or configured_date_floor()
    status, parsed = classify_trans_date(payload_trans_date(payload), start=floor)
    if status == "in_scope":
        return None
    if status == "out_of_scope":
        return {
            "outcome": "excluded",
            "reason": "before_date_floor",
            "accurate_id": str(accurate_id),
            "trans_date": parsed.isoformat() if parsed else None,
            "date_floor": floor.isoformat(),
            "writes": 0,
        }
    return {
        "outcome": "failed",
        "reason": "invalid_trans_date",
        "accurate_id": str(accurate_id),
        "date_floor": floor.isoformat(),
        "writes": 0,
        "code": "invalid_trans_date",
    }

"""M9.4B — Accurate SO cancel/void/closure signal classifier (advisory only).

Owner policy: MODEL = MANUAL. Cancel/Void source dictionary is NOT locked.
Until CANCEL_SOURCE_PROVEN / VOID_SOURCE_PROVEN, never emit *_VERIFIED cancel/void.

``manualClosed`` is a distinct closure observation — never treated as cancel.
List-endpoint omission alone never classifies cancellation.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Final

# Dictionary lock — flip only after Owner-proven Accurate cancel/void examples.
SOURCE_DICTIONARY_LOCKED: Final = False
CANCEL_SOURCE_PROVEN: Final = False
VOID_SOURCE_PROVEN: Final = False
MANUAL_CLOSED_FIELD_PROVEN: Final = True  # observed live on detail.do as boolean

SIGNAL_ACTIVE_OBSERVED: Final = "ACTIVE_OBSERVED"
SIGNAL_MANUAL_CLOSED_OBSERVED: Final = "MANUAL_CLOSED_OBSERVED"
SIGNAL_CANDIDATE_UNVERIFIED: Final = "CANDIDATE_UNVERIFIED"
SIGNAL_UNKNOWN: Final = "UNKNOWN"
SIGNAL_CONFLICTING_SOURCE: Final = "CONFLICTING_SOURCE"
# Reserved for post-dictionary lock — classifier must not emit while unlocked.
SIGNAL_CANCEL_VERIFIED: Final = "CANCEL_VERIFIED"
SIGNAL_VOID_VERIFIED: Final = "VOID_VERIFIED"

# Live-observed Accurate SO status values (detail.do RO evidence M9.4A/B).
_ACTIVE_STATUS_VALUES: Final[frozenset[str]] = frozenset(
    {
        "QUEUE",
        "PROCEED",
        "WAITING",
    }
)

_CANCEL_BOOL_KEYS: Final[tuple[str, ...]] = (
    "cancelled",
    "canceled",
    "isCancelled",
    "isCanceled",
)
_VOID_BOOL_KEYS: Final[tuple[str, ...]] = (
    "void",
    "voided",
    "isVoid",
)
_STATUS_KEYS: Final[tuple[str, ...]] = (
    "status",
    "statusName",
    "salesOrderStatus",
    "soStatus",
)
_CLOSE_KEYS: Final[tuple[str, ...]] = (
    "manualClosed",
    "manualClosedVisible",
    "closeReason",
    "autoCloseChecked",
    "autoCloseVisible",
    "autoCloseRange",
)

_MATERIAL_FINGERPRINT_KEYS: Final[tuple[str, ...]] = (
    "id",
    "number",
    "status",
    "statusName",
    "approvalStatus",
    "optLock",
    "manualClosed",
    "closeReason",
    "autoCloseChecked",
    "cancelled",
    "canceled",
    "isCancelled",
    "isCanceled",
    "void",
    "voided",
    "isVoid",
)


def _as_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _truthy_bool(value: Any) -> bool | None:
    """Parse Accurate bool-ish values. None = missing/unparseable."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    text = _as_str(value).lower()
    if text in {"true", "1", "yes", "y"}:
        return True
    if text in {"false", "0", "no", "n"}:
        return False
    return None


def extract_source_fields(payload: dict[str, Any] | None) -> dict[str, Any]:
    """Pull candidate cancel/void/closure fields from Accurate SO detail payload."""
    if not isinstance(payload, dict):
        return {}
    observed: dict[str, Any] = {}
    for key in _STATUS_KEYS + _CANCEL_BOOL_KEYS + _VOID_BOOL_KEYS + _CLOSE_KEYS:
        if key in payload and payload.get(key) is not None:
            observed[key] = payload.get(key)
    if "approvalStatus" in payload and payload.get("approvalStatus") is not None:
        observed["approvalStatus"] = payload.get("approvalStatus")
    if "optLock" in payload and payload.get("optLock") is not None:
        observed["optLock"] = payload.get("optLock")
    status_obj = payload.get("status")
    if isinstance(status_obj, dict):
        name = _as_str(status_obj.get("name") or status_obj.get("statusName"))
        if name:
            observed["status.name"] = name
    return observed


def compute_source_fingerprint(payload: dict[str, Any] | None) -> str:
    """Stable hash of material Accurate SO lifecycle fields (not synced_at)."""
    material: dict[str, Any] = {}
    src = payload if isinstance(payload, dict) else {}
    for key in _MATERIAL_FINGERPRINT_KEYS:
        if key in src and src.get(key) is not None:
            material[key] = src.get(key)
    # Prefer Accurate id alias used by Eternal normalize.
    if "id" not in material and src.get("accurate_id") is not None:
        material["id"] = src.get("accurate_id")
    raw = json.dumps(material, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def classify_accurate_so_cancel_signal(
    payload: dict[str, Any] | None,
    *,
    list_omission: bool = False,
    detected_at: datetime | None = None,
) -> dict[str, Any]:
    """Deterministic source signal classification — no Eternal mutation.

    ``list_omission=True`` alone never yields cancel/void verified.
    """
    now = detected_at or datetime.now(timezone.utc)
    if list_omission and not isinstance(payload, dict):
        return {
            "source_signal_type": SIGNAL_UNKNOWN,
            "verification_confidence": "none",
            "authority": "list_omission_insufficient",
            "source_fingerprint": "",
            "classification_reason": (
                "Paginated list omission alone is not cancel evidence."
            ),
            "detected_at": now,
            "observed_fields": {},
            "unresolved_fields": ["list_presence"],
            "conflicting_fields": [],
            "enforcement_active": False,
            "dictionary_locked": SOURCE_DICTIONARY_LOCKED,
            "cancel_source_proven": CANCEL_SOURCE_PROVEN,
            "void_source_proven": VOID_SOURCE_PROVEN,
        }

    observed = extract_source_fields(payload if isinstance(payload, dict) else None)
    fingerprint = compute_source_fingerprint(
        payload if isinstance(payload, dict) else observed
    )

    cancel_hits = {
        k: observed[k]
        for k in _CANCEL_BOOL_KEYS
        if k in observed and _truthy_bool(observed.get(k)) is True
    }
    void_hits = {
        k: observed[k]
        for k in _VOID_BOOL_KEYS
        if k in observed and _truthy_bool(observed.get(k)) is True
    }
    cancel_false = {
        k: observed[k]
        for k in _CANCEL_BOOL_KEYS
        if k in observed and _truthy_bool(observed.get(k)) is False
    }
    void_false = {
        k: observed[k]
        for k in _VOID_BOOL_KEYS
        if k in observed and _truthy_bool(observed.get(k)) is False
    }

    manual_closed = _truthy_bool(observed.get("manualClosed"))
    status_raw = _as_str(observed.get("status") or observed.get("status.name"))
    status_upper = status_raw.upper()

    conflicting: list[str] = []
    if cancel_hits and void_hits:
        conflicting.append("cancel_and_void_both_true")
    if (cancel_hits or void_hits) and status_upper in _ACTIVE_STATUS_VALUES:
        conflicting.append("active_status_with_cancel_or_void_true")
    if manual_closed is True and (cancel_hits or void_hits):
        conflicting.append("manualClosed_with_cancel_or_void_true")
    if cancel_hits and cancel_false:
        conflicting.append("cancel_bool_conflict")
    if void_hits and void_false:
        conflicting.append("void_bool_conflict")

    unresolved: list[str] = []
    if not observed:
        unresolved.append("no_candidate_fields")

    base = {
        "observed_fields": observed,
        "unresolved_fields": unresolved,
        "conflicting_fields": conflicting,
        "source_fingerprint": fingerprint,
        "detected_at": now,
        "enforcement_active": False,
        "dictionary_locked": SOURCE_DICTIONARY_LOCKED,
        "cancel_source_proven": CANCEL_SOURCE_PROVEN,
        "void_source_proven": VOID_SOURCE_PROVEN,
        "list_omission": bool(list_omission),
    }

    if conflicting:
        return {
            **base,
            "source_signal_type": SIGNAL_CONFLICTING_SOURCE,
            "verification_confidence": "low",
            "authority": "field_conflict",
            "classification_reason": (
                "Contradictory Accurate cancel/void/status/closure fields — "
                "requires manual review; no verified cancel."
            ),
        }

    # Cancel/void bool true → never VERIFIED while dictionary unlocked.
    if cancel_hits or void_hits:
        kind = "cancel" if cancel_hits and not void_hits else (
            "void" if void_hits and not cancel_hits else "cancel_or_void"
        )
        if SOURCE_DICTIONARY_LOCKED and (
            (kind == "cancel" and CANCEL_SOURCE_PROVEN)
            or (kind == "void" and VOID_SOURCE_PROVEN)
        ):
            signal = (
                SIGNAL_CANCEL_VERIFIED if kind == "cancel" else SIGNAL_VOID_VERIFIED
            )
            return {
                **base,
                "source_signal_type": signal,
                "verification_confidence": "high",
                "authority": "locked_source_dictionary",
                "classification_reason": (
                    f"Owner-locked Accurate {kind} dictionary matched."
                ),
            }
        return {
            **base,
            "source_signal_type": SIGNAL_CANDIDATE_UNVERIFIED,
            "verification_confidence": "low",
            "authority": "unproven_boolean_candidate",
            "classification_reason": (
                f"Accurate {kind} boolean candidate observed but "
                "CANCEL/VOID source dictionary is not Owner-proven — UNKNOWN path."
            ),
        }

    if manual_closed is True:
        return {
            **base,
            "source_signal_type": SIGNAL_MANUAL_CLOSED_OBSERVED,
            "verification_confidence": "medium",
            "authority": "manualClosed_boolean",
            "classification_reason": (
                "manualClosed=true observed as distinct closure signal; "
                "NOT classified as cancel/void."
            ),
        }

    if status_upper in _ACTIVE_STATUS_VALUES:
        return {
            **base,
            "source_signal_type": SIGNAL_ACTIVE_OBSERVED,
            "verification_confidence": "medium",
            "authority": "live_status_vocabulary",
            "classification_reason": (
                f"Accurate status={status_raw!r} matches observed active vocabulary "
                f"(QUEUE/PROCEED/WAITING)."
            ),
        }

    if status_raw:
        return {
            **base,
            "source_signal_type": SIGNAL_UNKNOWN,
            "verification_confidence": "low",
            "authority": "unmapped_status",
            "classification_reason": (
                f"Accurate status={status_raw!r} is not in proven cancel/void "
                "or active vocabulary — UNKNOWN."
            ),
        }

    if observed:
        return {
            **base,
            "source_signal_type": SIGNAL_UNKNOWN,
            "verification_confidence": "low",
            "authority": "partial_fields",
            "classification_reason": (
                "Candidate fields present without proven cancel/void mapping."
            ),
        }

    return {
        **base,
        "source_signal_type": SIGNAL_UNKNOWN,
        "verification_confidence": "none",
        "authority": "missing_fields",
        "classification_reason": "No cancel/void/status/closure fields on payload.",
    }

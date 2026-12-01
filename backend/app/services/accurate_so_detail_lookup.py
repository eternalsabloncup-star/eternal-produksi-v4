"""M9.4C1 — Accurate SO detail lookup outcome classifier (review-only).

Live RO evidence (2026-12-01):
- Success: HTTP 200, ``s: true``, ``d`` object with SO fields.
- Failure (known-bad + invented ids): HTTP 200, ``s: false``,
  ``d: ["Pesanan Penjualan tidak tepat"]``, ``notice`` path present.

The same failure notice appears for invented IDs (999999, 0, 1) and for
previously synced IDs that fail detail — therefore this is NOT proven
authoritative deletion/NOT_FOUND. Classification stays UNKNOWN /
DETAIL_UNAVAILABLE.

Never emit SOURCE_DELETED_VERIFIED from this module.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Final

from app.integrations.accurate.auth import AccurateAuthError
from app.integrations.accurate.fields import as_text

# Lookup outcome classes — never operational cancel.
OUTCOME_PRESENT: Final = "PRESENT"
OUTCOME_DETAIL_UNAVAILABLE: Final = "DETAIL_UNAVAILABLE"
OUTCOME_AUTH_FAILURE: Final = "AUTH_FAILURE"
OUTCOME_RATE_LIMITED: Final = "RATE_LIMITED"
OUTCOME_TIMEOUT: Final = "TIMEOUT"
OUTCOME_TRANSPORT_ERROR: Final = "TRANSPORT_ERROR"
OUTCOME_UNKNOWN: Final = "UNKNOWN"

# Verified deletion — reserved; not emitted while dictionary unlocked.
OUTCOME_SOURCE_DELETED_VERIFIED: Final = "SOURCE_DELETED_VERIFIED"

SOURCE_NOT_FOUND_DICTIONARY_LOCKED: Final = False
# Live observed Accurate failure notice text (not proven = deleted).
OBSERVED_FAILURE_NOTICE_ID: Final = "Pesanan Penjualan tidak tepat"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _notice_texts(payload: dict[str, Any]) -> list[str]:
    raw = payload.get("d")
    if isinstance(raw, list):
        return [as_text(x) for x in raw if as_text(x)]
    if isinstance(raw, str) and as_text(raw):
        return [as_text(raw)]
    msg = as_text(payload.get("message"))
    return [msg] if msg else []


def classify_sales_order_detail_response(
    *,
    http_status: int | None,
    payload: dict[str, Any] | None,
    error: BaseException | None = None,
) -> dict[str, Any]:
    """Classify one detail lookup attempt. Never claims verified deletion."""
    checked_at = _now()
    base = {
        "checked_at": checked_at,
        "http_status": http_status,
        "source_not_found_dictionary_locked": SOURCE_NOT_FOUND_DICTIONARY_LOCKED,
        "source_deleted_verified": False,
        "enforcement_active": False,
    }

    if error is not None:
        if isinstance(error, TimeoutError):
            return {
                **base,
                "lookup_outcome": OUTCOME_TIMEOUT,
                "classification_reason": "Accurate detail timed out — not deletion.",
                "notices": [],
                "retryable": True,
            }
        if isinstance(error, AccurateAuthError):
            code = as_text(getattr(error, "code", "") or "accurate_auth_error")
            return {
                **base,
                "lookup_outcome": OUTCOME_AUTH_FAILURE,
                "classification_reason": (
                    f"Accurate auth/permission failure ({code}) — not deletion."
                ),
                "notices": [str(error)[:240]],
                "retryable": True,
                "error_code": code,
            }
        if isinstance(error, ConnectionError):
            text = str(error)
            if "429" in text:
                return {
                    **base,
                    "lookup_outcome": OUTCOME_RATE_LIMITED,
                    "classification_reason": "Rate limited — not deletion.",
                    "notices": [text[:240]],
                    "retryable": True,
                }
            return {
                **base,
                "lookup_outcome": OUTCOME_TRANSPORT_ERROR,
                "classification_reason": "Transport/connection error — not deletion.",
                "notices": [text[:240]],
                "retryable": True,
            }
        return {
            **base,
            "lookup_outcome": OUTCOME_UNKNOWN,
            "classification_reason": (
                f"Unclassified lookup error ({type(error).__name__}) — not deletion."
            ),
            "notices": [str(error)[:240]],
            "retryable": True,
        }

    if http_status == 429:
        return {
            **base,
            "lookup_outcome": OUTCOME_RATE_LIMITED,
            "classification_reason": "HTTP 429 — not deletion.",
            "notices": [],
            "retryable": True,
        }
    if http_status in {401, 403}:
        return {
            **base,
            "lookup_outcome": OUTCOME_AUTH_FAILURE,
            "classification_reason": f"HTTP {http_status} — not deletion.",
            "notices": [],
            "retryable": True,
        }
    if http_status is not None and http_status >= 500:
        return {
            **base,
            "lookup_outcome": OUTCOME_TRANSPORT_ERROR,
            "classification_reason": f"HTTP {http_status} server error — not deletion.",
            "notices": [],
            "retryable": True,
        }

    if not isinstance(payload, dict):
        return {
            **base,
            "lookup_outcome": OUTCOME_UNKNOWN,
            "classification_reason": "Empty/non-object Accurate payload — not deletion.",
            "notices": [],
            "retryable": True,
        }

    notices = _notice_texts(payload)
    success = payload.get("s") is True or payload.get("success") is True
    failed = payload.get("s") is False or payload.get("success") is False
    detail = payload.get("d")

    if success and isinstance(detail, dict) and (
        detail.get("id") is not None or detail.get("number") is not None
    ):
        return {
            **base,
            "lookup_outcome": OUTCOME_PRESENT,
            "classification_reason": "Accurate SO detail present.",
            "notices": notices,
            "retryable": False,
            "accurate_number": as_text(detail.get("number")) or None,
            "accurate_status": as_text(detail.get("status")) or None,
        }

    if failed:
        # Same notice for invented and previously-known IDs → UNKNOWN availability.
        reason = (
            "Accurate returned s=false"
            + (f" notices={notices!r}" if notices else "")
            + ". Same pattern observed for invented IDs — NOT proven NOT_FOUND/deletion."
        )
        return {
            **base,
            "lookup_outcome": OUTCOME_DETAIL_UNAVAILABLE,
            "classification_reason": reason,
            "notices": notices,
            "retryable": False,
            "observed_failure_notice_id": (
                OBSERVED_FAILURE_NOTICE_ID
                if OBSERVED_FAILURE_NOTICE_ID in notices
                else None
            ),
        }

    return {
        **base,
        "lookup_outcome": OUTCOME_UNKNOWN,
        "classification_reason": "Unrecognized Accurate detail shape — not deletion.",
        "notices": notices,
        "retryable": True,
    }


def is_missing_candidate_signal(lookup_outcome: str) -> bool:
    """Outcomes that may open a SOURCE_MISSING_CANDIDATE review (still UNKNOWN)."""
    return lookup_outcome == OUTCOME_DETAIL_UNAVAILABLE


def blocks_missing_candidate(lookup_outcome: str) -> bool:
    """Transport/auth/rate/timeout must never open a missing candidate."""
    return lookup_outcome in {
        OUTCOME_AUTH_FAILURE,
        OUTCOME_RATE_LIMITED,
        OUTCOME_TIMEOUT,
        OUTCOME_TRANSPORT_ERROR,
        OUTCOME_UNKNOWN,
        OUTCOME_PRESENT,
    }

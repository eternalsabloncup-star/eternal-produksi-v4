"""M8.4 / M9.4B — Accurate SO lifecycle signal observation (advisory only).

Observes possible cancel/void/status/closure fields on Accurate Sales Order
payloads and persisted PO docs. Does NOT enforce cancellation side effects,
does NOT mutate production/scheduling/delivery, and does NOT invent
order_verified.

M9.4B adds manualClosed/closeReason/autoClose observation + classified
advisory projection. Cancel/Void *_VERIFIED remain locked until Owner proves
the Accurate dictionary.
"""

from __future__ import annotations

from typing import Any

from app.services.po_cancel_signal_classifier import (
    SIGNAL_UNKNOWN,
    classify_accurate_so_cancel_signal,
    extract_source_fields,
)

STATUS_INSUFFICIENT_DATA = "INSUFFICIENT_DATA"
STATUS_OBSERVED_UNMAPPED = "OBSERVED_UNMAPPED"
STATUS_NONE = "NONE"
STATUS_OK = "OK"

# Candidate Accurate keys — observation only; mapping to Eternal cancel is HOLD.
_CANCEL_BOOL_KEYS = (
    "cancelled",
    "canceled",
    "isCancelled",
    "isCanceled",
    "void",
    "voided",
    "isVoid",
)
_STATUS_KEYS = ("status", "statusName", "salesOrderStatus", "soStatus")
_CLOSE_KEYS = (
    "manualClosed",
    "manualClosedVisible",
    "closeReason",
    "autoCloseChecked",
    "autoCloseVisible",
    "autoCloseRange",
)


def _as_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def extract_accurate_so_lifecycle_signals(payload: dict[str, Any]) -> dict[str, Any]:
    """Pull candidate cancel/void/status/closure fields from an Accurate SO payload.

    Returns observational metadata for raw_sync_meta — never raises for missing
    fields; never sets Eternal cancellation state.
    """
    if not isinstance(payload, dict):
        return {
            "lifecycle_signal_status": STATUS_INSUFFICIENT_DATA,
            "observed": {},
            "enforcement_active": False,
        }

    observed: dict[str, Any] = {}
    for key in _STATUS_KEYS + _CANCEL_BOOL_KEYS + _CLOSE_KEYS:
        if key in payload and payload.get(key) is not None:
            observed[key] = payload.get(key)
    if "approvalStatus" in payload and payload.get("approvalStatus") is not None:
        observed["approvalStatus"] = payload.get("approvalStatus")
    if "optLock" in payload and payload.get("optLock") is not None:
        observed["optLock"] = payload.get("optLock")

    # Nested status objects occasionally appear in Accurate payloads.
    status_obj = payload.get("status")
    if isinstance(status_obj, dict):
        name = _as_str(status_obj.get("name") or status_obj.get("statusName"))
        if name:
            observed["status.name"] = name

    classification = classify_accurate_so_cancel_signal(payload)

    if not observed:
        return {
            "lifecycle_signal_status": STATUS_NONE,
            "observed": {},
            "enforcement_active": False,
            "source_signal_type": classification.get("source_signal_type")
            or SIGNAL_UNKNOWN,
            "source_fingerprint": classification.get("source_fingerprint") or "",
            "notes": [
                "No cancel/void/status/closure candidate fields present.",
                "Eternal does not invent PO cancellation from missing Accurate fields.",
            ],
        }

    return {
        "lifecycle_signal_status": STATUS_OBSERVED_UNMAPPED,
        "observed": observed,
        "enforcement_active": False,
        "source_signal_type": classification.get("source_signal_type"),
        "source_fingerprint": classification.get("source_fingerprint"),
        "classification_reason": classification.get("classification_reason"),
        "verification_confidence": classification.get("verification_confidence"),
        "notes": [
            "Candidate Accurate lifecycle fields observed only.",
            "No Eternal cancel/void side effects — Owner mapping required.",
            "manualClosed is distinct from cancel/void.",
        ],
    }


def po_lifecycle_advisory(po_doc: dict[str, Any] | None) -> dict[str, Any]:
    """Informational projection of PO acceptance + any stored lifecycle signals."""
    from app.services.po_acceptance import acceptance_block, is_po_accepted

    header = (po_doc or {}).get("header") if isinstance(po_doc, dict) else {}
    header = header if isinstance(header, dict) else {}
    meta = header.get("raw_sync_meta") if isinstance(header.get("raw_sync_meta"), dict) else {}
    signals = meta.get("lifecycle_signals") if isinstance(meta.get("lifecycle_signals"), dict) else {}

    # Prefer re-classifying from stored observed fields when present.
    observed = signals.get("observed") if isinstance(signals, dict) else None
    if isinstance(observed, dict) and observed:
        live = classify_accurate_so_cancel_signal(observed)
    else:
        live = {
            "source_signal_type": SIGNAL_UNKNOWN,
            "source_fingerprint": "",
            "classification_reason": "No stored observed Accurate fields",
            "enforcement_active": False,
        }

    acceptance = acceptance_block(po_doc)
    return {
        "milestone": "M9_4B_PO_CANCEL_VOID_SIGNAL_REVIEW",
        "advisory_only": True,
        "mode": "INFORMATIONAL",
        "acceptance": acceptance,
        "order_verified_source": "operational.acceptance.status=accepted",
        "order_verified_completed": is_po_accepted(po_doc),
        "accurate_lifecycle_signals": signals or {
            "lifecycle_signal_status": STATUS_INSUFFICIENT_DATA,
            "observed": {},
            "enforcement_active": False,
            "notes": ["No lifecycle_signals on PO raw_sync_meta."],
        },
        "classified_source_signal": live,
        "enforcement": {
            "auto_cancel_production": False,
            "auto_release_schedule": False,
            "auto_void_sj": False,
            "auto_reverse_delivery": False,
            "auto_reverse_inventory_cogs": False,
            "auto_delete_history": False,
            "order_verified_independent_status": False,
            "auto_freeze_accepted": False,
        },
        "policy_holds": [
            "Accurate SO cancel/void field mapping to Eternal lifecycle",
            "Side effects for cancel after acceptance/scheduling/production/loading/delivery",
            "Reimport / reopen / concurrent cancel+delivery semantics",
            "Operational freeze / obligation reduction deferred to later milestones",
        ],
        "history_preservation": {
            "hard_delete_forbidden": True,
            "allocations": "retain",
            "loading_sj": "retain",
            "delivery_evidence": "retain",
            "tracking_events": "retain",
        },
        "source_fields_helper": extract_source_fields,
    }

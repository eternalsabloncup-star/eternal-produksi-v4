#!/usr/bin/env python3
"""One-shot M9.4C1 missing-SO reconciliation worker (review-only).

Production path: scripts/vps_accurate_po_missing_recon_flock.sh
  (sets ETERNAL_V4_ACCURATE_FLOCK_HELD=1 under shared accurate-auto-sync.flock).

Defaults:
  V4_PO_MISSING_RECON_ENABLED=false → exit 0 with disabled payload (zero Accurate).
  No createIndex. Missing indexes → fail closed.
  No systemd timer. No sync date-floor / PO checkpoint mutation.

Test-only:
  --allow-without-flock  (never for production)
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="One-shot PO missing-SO recon worker.")
    p.add_argument(
        "--allow-without-flock",
        action="store_true",
        help="Test only — bypass shared Accurate flock requirement.",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    from app.config import clear_settings_cache, get_settings
    from app.db import close_client, get_db
    from app.services.index_preflight import MissingRequiredIndexError
    from app.services.po_missing_recon_service import (
        PoMissingReconDisabledError,
        PoMissingReconFlockRequiredError,
        is_po_missing_recon_enabled,
        run_po_missing_recon_cycle,
    )
    from app.services.accurate_auto_sync.locks import AutoSyncLockError

    clear_settings_cache()
    close_client()
    try:
        settings = get_settings()
        if not is_po_missing_recon_enabled():
            print(
                json.dumps(
                    {
                        "ok": True,
                        "job": "po_missing_recon",
                        "enabled": False,
                        "accurate_requests": 0,
                        "writes": 0,
                        "stopped_reason": "flag_off",
                    }
                )
            )
            return 0

        db = get_db(settings)
        # Sengaja TIDAK ensure_indexes / seed.
        result = run_po_missing_recon_cycle(
            db,
            allow_without_flock=bool(args.allow_without_flock),
        )
    except PoMissingReconDisabledError as exc:
        print(
            json.dumps(
                {
                    "ok": True,
                    "job": "po_missing_recon",
                    "enabled": False,
                    "code": getattr(exc, "code", "disabled"),
                    "accurate_requests": 0,
                    "writes": 0,
                }
            )
        )
        return 0
    except PoMissingReconFlockRequiredError as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "job": "po_missing_recon",
                    "error": type(exc).__name__,
                    "code": getattr(exc, "code", "flock_required"),
                }
            )
        )
        return 75
    except MissingRequiredIndexError as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "job": "po_missing_recon",
                    "error": type(exc).__name__,
                    "code": getattr(exc, "code", "MISSING_REQUIRED_INDEX"),
                    "missing": getattr(exc, "missing", []),
                    "indexes_auto_created": False,
                }
            )
        )
        return 3
    except AutoSyncLockError as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "job": "po_missing_recon",
                    "error": type(exc).__name__,
                    "code": getattr(exc, "code", "SYNC_IN_PROGRESS"),
                }
            )
        )
        return 4
    except Exception as exc:  # noqa: BLE001
        print(
            json.dumps(
                {
                    "ok": False,
                    "job": "po_missing_recon",
                    "error": type(exc).__name__,
                    "code": getattr(exc, "code", "worker_error"),
                }
            )
        )
        return 2
    finally:
        close_client()
        clear_settings_cache()

    safe = {
        k: result.get(k)
        for k in (
            "ok",
            "job",
            "processed",
            "cursor_accurate_id",
            "cycles_completed",
            "batch_size",
            "min_unavailable",
            "sleep_seconds",
            "enforcement_active",
            "source_deleted_verified",
            "po_sync_checkpoint_untouched",
            "date_floor_untouched",
            "indexes_auto_created",
        )
        if isinstance(result, dict)
    }
    print(json.dumps(safe, default=str))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())

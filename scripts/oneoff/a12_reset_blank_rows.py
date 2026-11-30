#!/usr/bin/env python
"""One-off: give the a12 rows blanked by the 2026-11 model outage their retries back.

Why
---
OpenRouter answered 402 (no credits) from 2026-11-24 16:16Z to 11-30 17:20Z
(and the same shape happened in September). Before the 12-01 fix, a message
whose model call failed on the "trickle path" became a blank ``needs_review``
row, and every later retry was charged an attempt against the same dead
account until the tracking document read ``attempts >= 4, retry_due=false`` —
never retried again. The fix stops new damage; this puts the existing rows
back on the existing retry path.

What it changes
---------------
Per connected user, every ``inbox_triage_messages`` document that is:

* ``status == "needs_review"`` (a blank row on the sheet),
* ``retry_due == false`` with ``attempts >= 1 + pipeline.MAX_RETRIES`` (its
  retries exhausted — not a row she deleted or a message that is gone; those
  stop with fewer attempts),
* not a sent marker,

is set to ``retry_due=true, attempts=1``. Nothing else is touched: no sheet
cell, no connection document, no counter. The next fires re-ask them through
``pipeline._retry`` — 50 a fire (``RETRIES_PER_FIRE``), after new mail — find
each row by its Message-ID on the sheet and rewrite it in place when the model
answers. A row no longer on the sheet just stops being tracked.

The tracking document cannot say WHY a row was blank: a model failure and a
reply the model got wrong twice leave the same document. So this selects every
exhausted blank row, and the dry run breaks them down by the date their last
retry was written, which is how the outage windows show. ``--since`` /
``--until`` narrow by that date. Re-asking a genuinely unreadable message
costs at most three fast-model calls and lands it back where it was.

Run it only AFTER the fix is live in production: on the old code, a model
still failing would exhaust these rows again in three fires.

Safety
------
Dry run by default: counts per connection (by its log handle, never an id or
address) and exits. ``--apply`` writes, through ``firestore_repo``'s shared a12
writer. The target project and database are printed first.

Usage (from ``backend/``, ADC or GOOGLE_APPLICATION_CREDENTIALS)::

    .venv/Scripts/python scripts/oneoff/a12_reset_blank_rows.py
    .venv/Scripts/python scripts/oneoff/a12_reset_blank_rows.py --since 2026-11-24
    .venv/Scripts/python scripts/oneoff/a12_reset_blank_rows.py --apply

Delete this file once the reset is applied and the rows are verified rewritten.
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import app  # noqa: E402,F401 — registers the agent roots on sys.path
from app.config import settings  # noqa: E402
from app.services import firestore_repo  # noqa: E402
from inbox_triage_agent import pipeline, user_label, worktree  # noqa: E402

EXHAUSTED = 1 + pipeline.MAX_RETRIES
RESET = {"retry_due": True, "attempts": 1}


def _day(value) -> date | None:
    moment = pipeline._parse_iso(value)
    return moment.date() if moment else None


def exhausted_blank_rows(
    docs: list[dict], *, since: date | None = None, until: date | None = None,
) -> list[dict]:
    """The tracking documents this script resets, out of one user's
    ``retry_due == false`` documents. Pure, so the rule is testable offline."""
    picked = []
    for doc in docs:
        if worktree.is_sent_marker(doc) or not doc.get("message_id"):
            continue
        if doc.get("status") != pipeline.STATUS_NEEDS_REVIEW or doc.get("retry_due") is not False:
            continue
        if int(doc.get("attempts") or 0) < EXHAUSTED:
            continue
        day = _day(doc.get("updated_at"))
        if since and (day is None or day < since):
            continue
        if until and (day is None or day > until):
            continue
        picked.append(doc)
    return picked


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--apply", action="store_true", help="write the reset (default: dry run)")
    parser.add_argument("--since", type=date.fromisoformat, help="last retry written on/after (YYYY-MM-DD)")
    parser.add_argument("--until", type=date.fromisoformat, help="last retry written on/before (YYYY-MM-DD)")
    args = parser.parse_args()

    print(f"project={settings.gcp_project_id!r} database={settings.firestore_database!r}")
    print(f"mode={'APPLY' if args.apply else 'dry run'} since={args.since} until={args.until}")
    print(f"rule: status=needs_review, retry_due=false, attempts>={EXHAUSTED} -> {RESET}\n")

    users = sorted(set(firestore_repo.list_connected_inbox_user_ids()))
    total = 0
    by_day: Counter[str] = Counter()
    for user_id in users:
        rows = exhausted_blank_rows(
            firestore_repo.list_inbox_messages(user_id, retry_due=False),
            since=args.since, until=args.until,
        )
        for doc in rows:
            by_day[str(_day(doc.get("updated_at")) or "unknown")] += 1
        total += len(rows)
        print(f"connection {user_label(user_id)}: {len(rows)}")
        if args.apply and rows:
            written = firestore_repo.save_inbox_messages(
                user_id, {str(doc["message_id"]): dict(RESET) for doc in rows}
            )
            print(f"  reset {written}")

    print(f"\nconnections={len(users)} total={total}")
    print("by date of the last retry written:")
    for day, count in sorted(by_day.items()):
        print(f"  {day}: {count}")
    if not args.apply:
        print("\nDry run: nothing written. --apply to reset.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

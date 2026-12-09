#!/usr/bin/env python
"""One-off: seed the permanent SEO history (``seo_history``) from what survives.

Why
---
Until the history landed, ``seo_geo/ranks-{brand}`` kept only the last 12 rank
snapshots and ``seo_geo/run-{brand}`` only the latest run, so every sweep threw
a day away. Two places still hold days the history does not:

(a) the live database's ``ranks-{brand}`` (12 days) and ``run-{brand}`` (the
    latest run) — URGENT: each nightly sweep drops another day from the
    rolling doc until this has copied it;
(b) the 2026-11-30 export, imported into a separate restore database, whose
    ``ranks-{brand}`` holds the older days and whose ``run-{brand}`` is the
    run of 2026-11-29.

What it writes
--------------
Only ``seo_history/{brand}/rank_days/{day}`` and ``seo_history/{brand}/runs/{id}``
in ``--target``, through ``firestore_repo``'s ``create_*`` writers, which never
overwrite: a day or run already there is left exactly as it is. Nothing is
ever written to either source. (a) runs before (b), so where both hold a day
the live database's copy wins.

* A rolling doc holding two checks of one day: the later one is that day.
* A run is skipped when the target already has a run of that brand on that
  day (or, for a live run that carries ``run_id``, that id) — so a re-run, or a
  run the live code already recorded, is never doubled.
* Run ids: ``{YYYYMMDD}-backfill-{source database}``; ``recorded_at`` is None
  (the moment it was recorded is not known); ``source`` says where it came from.

Idempotent: a second ``--apply`` writes nothing.

Safety
------
Dry run by default: per-brand days and runs it WOULD write, and the ones it
skips because the target has them. ``--apply`` writes. A production target
(``lsbrandkit``) additionally needs ``--production-target``; that run is
sequenced after the deploy by whoever owns the release.

Usage (from ``backend/``, ADC or GOOGLE_APPLICATION_CREDENTIALS)::

    .venv/Scripts/python scripts/oneoff/seo_history_backfill.py \\
        --live-source lsbrandkit --restore-source lsbrandkit-restore-1130 --target agentos-staging
    ... --apply

Reversal: every record it writes carries ``source: "backfill:<db>"``; delete
the ``seo_history/*/rank_days`` and ``…/runs`` docs with that source.

Delete this file once the production backfill is applied and verified.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from google.cloud import firestore  # noqa: E402

from app.services import firestore_repo  # noqa: E402

PROJECT = "helpful-charmer-498509-v5"
PRODUCTION_DB = "lsbrandkit"
_BRAND_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,99}$")
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _counts(ranks: dict) -> dict:
    """``competitors.rank_counts``, restated so the script does not import the
    agent package (and its .env loader): ``{tracked, top3, top10, unranked}``."""
    positions = [(e or {}).get("position") for e in (ranks or {}).values()]
    ranked = [p for p in positions if p]
    return {"tracked": len(positions), "top3": sum(1 for p in ranked if p <= 3),
            "top10": len(ranked), "unranked": sum(1 for p in positions if p is None)}


def read_source(db: firestore.Client) -> dict[str, dict]:
    """``{brand: {"days": {day: snapshot}, "run": run | None, "suggested": [...]}}``
    from a database's ``seo_geo`` ranks-/run- docs. Read-only."""
    out: dict[str, dict] = {}
    col = db.collection("seo_geo")
    for snap in col.stream(timeout=120):
        doc_id = snap.id
        if doc_id.startswith("ranks-"):
            brand, kind = doc_id.removeprefix("ranks-"), "ranks"
        elif doc_id.startswith("run-"):
            brand, kind = doc_id.removeprefix("run-"), "run"
        else:
            continue
        if not _BRAND_RE.fullmatch(brand):
            print(f"  ! skipped {doc_id}: not a brand id")
            continue
        entry = out.setdefault(brand, {"days": {}, "run": None, "suggested": []})
        data = snap.to_dict() or {}
        if kind == "ranks":
            entry["suggested"] = list(data.get("suggested_competitors") or [])
            for s in data.get("snapshots") or []:   # stored oldest first: later wins
                day = s.get("at") if isinstance(s, dict) else None
                if isinstance(day, str) and _DAY_RE.fullmatch(day):
                    entry["days"][day] = s
        elif isinstance(data.get("at"), str) and _DAY_RE.fullmatch(data["at"]):
            entry["run"] = data
    return out


def _target_state(target: firestore.Client, brand: str, days: list[str]) -> tuple[set, set, set]:
    """``(rank days, run days, run ids)`` the target already holds for ``brand``
    around ``days``."""
    if not days:
        return set(), set(), set()
    lo, hi = min(days), max(days)
    have_days = {r.get("day") for r in firestore_repo.list_seo_rank_days(brand, lo, hi, db=target)}
    runs = firestore_repo.list_seo_runs(brand, lo, hi, limit=firestore_repo.SEO_RUN_LIST_LIMIT + 1, db=target)
    return have_days, {r.get("day") for r in runs}, {r.get("run_id") for r in runs}


def backfill(label: str, source: dict[str, dict], target: firestore.Client, apply: bool,
             planned: dict[str, dict]) -> dict:
    """Write (or, dry, count) one source's days and run into ``target``.
    ``planned``: what earlier parts of this invocation wrote or would write,
    ``{brand: {"days": set, "run_days": set}}`` — so a dry run of (b) does not
    count the days (a) is about to write, exactly as the real run would not."""
    tag = f"backfill:{label}"
    totals = {"days_new": 0, "days_already": 0, "runs_new": 0, "runs_already": 0}
    for brand in sorted(source):
        entry = source[brand]
        run = entry["run"]
        days = sorted(entry["days"]) + ([run["at"]] if run else [])
        have_days, run_days, run_ids = _target_state(target, brand, days)
        mine = planned.setdefault(brand, {"days": set(), "run_days": set()})
        have_days |= mine["days"]
        run_days |= mine["run_days"]
        write_days = [d for d in sorted(entry["days"]) if d not in have_days]
        skip_days = [d for d in sorted(entry["days"]) if d in have_days]
        run_line = "no run"
        if run:
            day = run["at"]
            if (run.get("run_id") in run_ids) if run.get("run_id") else (day in run_days):
                run_line = f"run {day}: already in target"
                totals["runs_already"] += 1
            else:
                run_id = f"{day.replace('-', '')}-backfill-{label}"
                doc = firestore_repo.seo_run_doc(brand, run, run_id=run_id, recorded_at=None, source=tag)
                wrote = firestore_repo.create_seo_run(doc, db=target) if apply else True
                run_line = f"run {day} -> {run_id}" + ("" if wrote else " (existed)")
                totals["runs_new" if wrote else "runs_already"] += 1
                mine["run_days"].add(day)
        for day in write_days:
            snap = entry["days"][day]
            ranks = snap.get("ranks") if isinstance(snap.get("ranks"), dict) else {}
            doc = firestore_repo.seo_rank_day_doc(brand, day, ranks, counts=_counts(ranks),
                                                  suggested_competitors=None, source=tag)
            wrote = firestore_repo.create_seo_rank_day(doc, db=target) if apply else True
            totals["days_new" if wrote else "days_already"] += 1
            mine["days"].add(day)
        totals["days_already"] += len(skip_days)
        span = f"{write_days[0]}..{write_days[-1]}" if write_days else "-"
        print(f"  {brand:24s} days {'written' if apply else 'to write'}: {len(write_days):2d} ({span})"
              f"  already there: {len(skip_days):2d}  | {run_line}")
    return totals


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--live-source", required=True, help="database holding the current ranks-/run- docs (a)")
    ap.add_argument("--restore-source", help="database the 11-30 export was imported into (b)")
    ap.add_argument("--target", required=True, help="database to write seo_history into")
    ap.add_argument("--project", default=PROJECT)
    ap.add_argument("--apply", action="store_true", help="write (default: dry run)")
    ap.add_argument("--production-target", action="store_true",
                    help=f"required to --apply into {PRODUCTION_DB}")
    args = ap.parse_args(argv)

    if args.target in {args.restore_source}:
        ap.error("the target cannot be the restore source")
    if args.apply and args.target == PRODUCTION_DB and not args.production_target:
        ap.error(f"--apply into {PRODUCTION_DB} needs --production-target (run only after the deploy)")

    mode = "APPLY" if args.apply else "DRY RUN"
    print(f"[{mode}] project={args.project} target={args.target} "
          f"live-source={args.live_source} restore-source={args.restore_source or '-'}")
    target = firestore.Client(project=args.project, database=args.target)

    grand: dict[str, int] = {}
    planned: dict[str, dict] = {}
    sources = [("a", args.live_source)] + ([("b", args.restore_source)] if args.restore_source else [])
    for part, name in sources:
        db = target if name == args.target else firestore.Client(project=args.project, database=name)
        source = read_source(db)
        all_days = sorted({d for e in source.values() for d in e["days"]})
        run_days = sorted({e["run"]["at"] for e in source.values() if e["run"]})
        print(f"\n({part}) source {name}: {len(source)} brands, rank days "
              f"{all_days[0] if all_days else '-'}..{all_days[-1] if all_days else '-'} "
              f"({len(all_days)} distinct), run days {run_days}")
        totals = backfill(name, source, target, args.apply, planned)
        print(f"  totals: {totals}")
        grand = {k: grand.get(k, 0) + v for k, v in totals.items()}
    print(f"\n[{mode}] all parts: {grand}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

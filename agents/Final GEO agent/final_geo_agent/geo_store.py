"""GEO agent — the one transactional write primitive every GEO document uses.

Every GEO state doc that can be written by two overlapping callers — the spend
counters on ``geo-config-{brand}``, a day-doc of answers, the history series,
the prompt universe — goes through :func:`mutate`. Read-then-write without it is
a lost update: two overlapping poll steps both read ``used=1990`` against a
2000 cap, each fires ten paid calls, and both write 2000 — ten calls billed,
zero counted, repeatable forever.

Lives in its own module so ``geo_prompts`` (which ``geo_poll`` imports) can use
it without a circular import; ``geo_poll.mutate`` stays as a re-export for the
callers that already spell it that way.

The implementation moved to ``seo_geo_agent.state`` on 2026-09-04, unchanged.
It always transacted over a2's collection through a2's document-ref builder, and
a2's own brand registry — ``state.load("brands")``, one global document that
self-serve brand creation now writes — needed the same guarantee. Two copies of
"read-modify-write, atomically" is one copy too many, and the one that drifts is
the one that stops being atomic. This module keeps the name, the lock object and
the function-shaped seam, so every existing caller, re-export
(``geo_poll._mutate``) and monkeypatch keeps working exactly as before.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Callable

from seo_geo_agent import state

logger = logging.getLogger("agentos.geo")

#: The same lock object ``state.mutate`` takes offline — ``geo_poll._LOCAL_LOCK``
#: is an alias of this, and a second lock would guard nothing.
LOCAL_LOCK = state.LOCAL_LOCK

#: Ceiling on one id-range query. A brand's whole history for one engine is a
#: few hundred documents at most; the panel must not hang on a stalled stream.
SCAN_TIMEOUT_S = 30.0


def mutate(doc_id: str, change: Callable[[dict], tuple[dict, Any]]) -> Any:
    """Atomic read-modify-write of one state doc; returns ``change``'s result.

    ``change(current) -> (new_doc, result)`` runs INSIDE the transaction and may
    be retried on contention, so it must be a pure function of ``current``.

    A thin function rather than ``mutate = state.mutate``: the indirection is
    resolved per call, so a test that patches ``state.mutate`` (or ``state.load``
    on the offline path) still reaches callers that hold this name.
    """
    return state.mutate(doc_id, change)


def scan(lo: str, hi: str, *, keys_only: bool = False) -> dict[str, dict]:
    """Every state doc whose id falls in ``[lo, hi)``, keyed by id, in id order.

    The read that lets a caller fetch the documents that EXIST instead of
    guessing their ids. The GEO day-docs are named ``geo-poll-{brand}-{engine}-
    {YYYYMMDD}``, so one engine's whole history is one contiguous id range, and
    reading it as a range is billed per document found (minimum one per query)
    where a point-get per calendar day is billed for every day, answered or
    not. It runs on Firestore's built-in document-id index: no composite index.

    ``keys_only`` projects to the document name alone (values are ``{}``) — the
    cheap way to learn which days hold data before deciding what to hydrate.

    Lives here, beside :func:`mutate`, because it is the same seam: a GEO
    primitive over a2's ``seo_geo`` collection, reached through a2's own
    document-ref builder and offline directory so the collection name and the
    local layout stay written down once, in ``seo_geo_agent.state``.
    """
    if not state.use_cloud():
        return _scan_local(lo, hi, keys_only=keys_only)

    from google.api_core import exceptions as gexc
    from google.cloud import firestore
    from google.cloud.firestore_v1.field_path import FieldPath

    first = state._firestore_doc(lo)
    collection = first.parent
    doc_id = FieldPath.document_id()
    query = (
        collection
        .where(filter=firestore.FieldFilter(doc_id, ">=", first))
        .where(filter=firestore.FieldFilter(doc_id, "<", collection.document(hi)))
    )
    if keys_only:
        query = query.select([])
    # One retry for the transport faults that clear on their own (a cold gRPC
    # channel on a fresh revision has timed out its first stream before). A
    # bad query or a second failure propagates: a read that failed must never
    # come back as "this brand has no history".
    for attempt in (1, 2):
        try:
            return {
                snap.id: {} if keys_only else (snap.to_dict() or {})
                for snap in query.stream(timeout=SCAN_TIMEOUT_S)
            }
        except (gexc.DeadlineExceeded, gexc.ServiceUnavailable):
            if attempt == 2:
                raise
            logger.warning("geo: id-range read %s.. timed out; retrying once", lo)
    raise AssertionError("unreachable")  # pragma: no cover


def _scan_local(lo: str, hi: str, *, keys_only: bool) -> dict[str, dict]:
    """The offline twin of :func:`scan`: the JSON files whose stem is in range.

    Takes the same process lock every offline read and write takes, so a file
    half-written by a concurrent ``save`` is never parsed.
    """
    base = state._local_dir()
    out: dict[str, dict] = {}
    with LOCAL_LOCK:
        for path in sorted(base.iterdir()):
            if path.suffix != ".json" or not (lo <= path.stem < hi):
                continue
            out[path.stem] = {} if keys_only else json.loads(path.read_text(encoding="utf-8"))
    return out

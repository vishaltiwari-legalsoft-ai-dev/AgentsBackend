"""Persistence gate: Firestore in cloud mode, local JSON files when BLOG_OFFLINE=1.

Doc ids use ``-`` separators only (``run-{id}``, ``inventory-{brand}``,
``runs-index``) so the local fallback maps them 1:1 to Windows-safe filenames.
Mirror of ``seo_geo_agent.state`` with its own collection so blog runs never
collide with SEO documents.
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Callable

_COLLECTION = "blog_writer"
# Serialises update() on the offline JSON files (dev and tests: one process).
_LOCAL_LOCK = threading.Lock()


def use_cloud() -> bool:
    return os.environ.get("BLOG_OFFLINE", "0") != "1"


def _local_dir() -> Path:
    raw = os.environ.get("BLOG_LOCAL_DIR", "")
    base = Path(raw) if raw else Path(__file__).resolve().parent / "local_state"
    base.mkdir(parents=True, exist_ok=True)
    return base


def _firestore_doc(doc_id: str):
    from app.services import firestore_repo

    return firestore_repo._db().collection(_COLLECTION).document(doc_id)


def _safe(data: dict) -> dict:
    # JSON round-trip keeps payloads Firestore-safe (no dataclasses, dates, sets).
    return json.loads(json.dumps(data, default=str))


def _write_local(doc_id: str, payload: dict) -> None:
    (_local_dir() / f"{doc_id}.json").write_text(json.dumps(payload), encoding="utf-8")


def save(doc_id: str, data: dict) -> None:
    payload = _safe(data)
    if use_cloud():
        _firestore_doc(doc_id).set(payload)
    else:
        _write_local(doc_id, payload)


def update(doc_id: str, mutate: Callable[[dict | None], dict]) -> dict:
    """Atomic read-modify-write of one document; returns what was written.

    ``mutate`` gets the current content (``None`` when the doc is absent) and
    returns the new content. A ``load`` then ``save`` lets a second writer land
    in between and be overwritten; here the read and the write commit as one
    Firestore transaction (``firestore_repo._transact``), which re-runs
    ``mutate`` on the fresh document when another write got there first - so
    ``mutate`` must derive its result from its argument alone. Offline, a
    process lock serialises the same sequence.
    """
    if use_cloud():
        from app.services import firestore_repo

        ref = _firestore_doc(doc_id)

        def _in_txn(txn) -> dict:
            snap = ref.get(transaction=txn)
            payload = _safe(mutate(snap.to_dict() if snap.exists else None))
            txn.set(ref, payload)
            return payload

        return firestore_repo._transact(_in_txn)
    with _LOCAL_LOCK:
        payload = _safe(mutate(load(doc_id)))
        _write_local(doc_id, payload)
        return payload


def load(doc_id: str) -> dict | None:
    if use_cloud():
        snap = _firestore_doc(doc_id).get()
        return snap.to_dict() if snap.exists else None
    path = _local_dir() / f"{doc_id}.json"
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def delete(doc_id: str) -> None:
    if use_cloud():
        _firestore_doc(doc_id).delete()
    else:
        path = _local_dir() / f"{doc_id}.json"
        if path.is_file():
            path.unlink()

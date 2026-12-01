"""Creative-Agent run persistence + the decision log.

A Creative-Agent run is a sibling of a social-editor run (``..runs``) but models
the 4-step Creative flow and the things the spec requires of it: an autonomous
flag with an explicit acknowledgement gate, a reviewable plan, retrieved brand
precedent, the produced artifacts, and — crucially — a **decision log** recording
every choice the agent makes so the user can audit the creative rationale.

Storage mirrors ``..runs``: ``fs`` (local JSON + files, the default, used by tests)
or ``cloud`` (Firestore ``creative_runs`` + GCS artifacts) selected by the same
``GD_STORAGE_BACKEND`` env var. App-service imports stay lazy.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from .types import DOCUMENT_TYPES, STEP_KEYS

logger = logging.getLogger("graphics_designer.creative.runs")


# --------------------------------------------------------------------------- #
# Operational settings — ``app.config.Settings`` (env-only; typed and parsed
# once at startup, so a bad value stops the service with the field's name).
# Paper sizes and their defaults are document rules: ``document_rules``.
# Lazy import: the package still imports without the app.
# --------------------------------------------------------------------------- #

def _settings():
    from app.config import settings

    return settings


def stale_after() -> timedelta:
    """How long a generation's heartbeat may be silent before a new press may
    reclaim the run (``gd_generation_stale_seconds``)."""
    return timedelta(seconds=_settings().gd_generation_stale_seconds)


def default_paper_size(creative_type: str) -> str:
    """The paper size a ``creative_type`` run gets when the user picks none."""
    from . import document_rules

    return document_rules.paper_rules(creative_type)["default"]

CREATIVE_RUNS_ROOT = Path(
    os.environ.get("GD_CREATIVE_RUNS_DIR")
    or (Path(__file__).resolve().parents[2] / "creative_runs")
)

GD_STORAGE_BACKEND = (os.environ.get("GD_STORAGE_BACKEND") or "fs").strip().lower()
_GCS_PARTITION = "creative"

# State machine: one state per step, plus a terminal DONE. ``state`` names the
# step the run is *currently in / waiting on*.
STATE_FOR_STEP = {
    "intent": "INTENT",
    "strategy": "STRATEGY",
    "layout": "LAYOUT",
    "output": "OUTPUT",
}
#: ``AWAITING_ANSWERS``: the planner asked questions (``run["questions"]``) and
#: waits for the user's answers before it plans (``pipeline.answer_questions``).
STATES = list(STATE_FOR_STEP.values()) + ["AWAITING_ANSWERS", "DONE"]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _use_cloud() -> bool:
    return GD_STORAGE_BACKEND == "cloud"


def _collection():
    from app.services.firestore_repo import _db

    return _db().collection("creative_runs")


def create_run(
    user_id: str,
    creative_type: str,
    *,
    brand_id: Optional[str] = None,
    brief: str = "",
    autonomous: bool = False,
    text_mode: str = "text",
    facts: Optional[dict] = None,
    paper_size: Optional[str] = None,
    page_count: Optional[int] = None,
    brand_website: Optional[str] = None,
) -> dict:
    """A new run. For a brochure / flyer the run also holds what the user
    supplied beyond the brief — ``facts`` (``types.Facts``), ``paper_size``
    (default :func:`default_paper_size`), ``page_count`` (total printed pages
    incl. the cover; ``None`` = the agent decides) with ``count`` = the content
    pages the planner is asked for — and the brand kit's
    ``brand_website``, which the planner stamps into the contact details."""
    from .. import reference_library as rl
    from .. import registry

    pack = registry.get_pack(brand_id)
    # How a carousel renders its slides: "text" (per-slide copy overlaid) or
    # "images_only" (the on-brand image with only the brand logo, no copy). Other
    # creative types ignore this and always carry their text.
    text_mode = text_mode if text_mode in ("text", "images_only") else "text"
    run = {
        "id": uuid.uuid4().hex[:12],
        "user_id": user_id,
        "brand_id": pack.id,
        "brand_name": pack.name,
        "creative_type": creative_type,
        "output_format": rl.output_format_for(creative_type),
        "text_mode": text_mode,
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "autonomous": bool(autonomous),
        # Gate: autonomous mode may not proceed until the user acknowledges the
        # mandatory warning (spec). Manual runs don't need it.
        "autonomous_ack": False,
        "state": "INTENT",
        "brief": brief,
        "intent": {},
        "plan": None,
        "plan_approved": False,
        "references": [],
        "grounding": "",
        "decision_log": [],
        "artifacts": [],
    }
    if creative_type in DOCUMENT_TYPES:
        set_document_inputs(run, facts=facts or {}, paper_size=paper_size, page_count=page_count)
        run["brand_website"] = (brand_website or "").strip()
        run.update({"previews": [], "page_rows": [], "photos": {}, "photo_sources": {},
                    "photo_slots": [], "user_words": [],
                    # the planner's open question round, if it asked instead of planning
                    "questions": None, "question_round": 0})
    log_decision(run, "intent", "Run created",
                 f"User chose a {creative_type}"
                 + (" in autonomous mode." if autonomous else " in manual mode."),
                 source="user")
    save_run(run)
    return run


# --------------------------------------------------------------------------- #
# Decision log — the audit trail the spec requires
# --------------------------------------------------------------------------- #

def log_decision(run: dict, step: str, decision: str, rationale: str,
                 *, source: str = "agent") -> None:
    """Record one decision. ``source`` is ``"agent"`` or ``"user"``."""
    run.setdefault("decision_log", []).append({
        "step": step,
        "decision": decision,
        "rationale": rationale,
        "source": source,
        "timestamp": now_iso(),
    })


def log_decisions(run: dict, decisions: list[dict[str, Any]]) -> None:
    for d in decisions:
        log_decision(run, d.get("step", "layout"), d.get("decision", ""),
                     d.get("rationale", ""), source=d.get("source", "agent"))


def advance_to(run: dict, step: str) -> None:
    run["state"] = STATE_FOR_STEP.get(step, run.get("state", "INTENT"))


def next_step(step: str) -> Optional[str]:
    i = STEP_KEYS.index(step) if step in STEP_KEYS else -1
    if i < 0 or i + 1 >= len(STEP_KEYS):
        return None
    return STEP_KEYS[i + 1]


# --------------------------------------------------------------------------- #
# Brochure / flyer inputs
# --------------------------------------------------------------------------- #

def set_document_inputs(run: dict, *, facts: dict, paper_size: Optional[str],
                        page_count: Optional[int]) -> None:
    """Replace what a brochure/flyer run was asked for beyond the brief.
    ``page_count`` counts every printed page including the cover, so the
    planner's ``count`` (content pages) is that minus the kind's cover pages
    (``document_rules``); a kind with a fixed page count (a flyer) has neither."""
    from . import document_rules

    kind = run.get("creative_type")
    run["facts"] = dict(facts or {})
    run["paper_size"] = paper_size or run.get("paper_size") or default_paper_size(kind)
    lo, hi = document_rules.page_count_range(kind)
    if page_count and lo < hi:          # a fixed page count (a flyer) is never chosen
        run["page_count"] = int(page_count)
        run["count"] = int(page_count) - document_rules.cover_pages(kind)
    else:
        run["page_count"] = None
        run["count"] = None


# --------------------------------------------------------------------------- #
# Generation in flight — one at a time per run, reclaimable when it went quiet
# --------------------------------------------------------------------------- #

_FS_CLAIM_LOCK = threading.Lock()


def _parse_iso(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def generation_in_flight(progress: Any, now: Optional[datetime] = None) -> bool:
    """True while a generation holds the run: ``state == "generating"`` with a
    heartbeat younger than :func:`stale_after`. A ``generating`` run with no
    readable heartbeat (written before heartbeats existed) is stale — the
    request that wrote it, and its instance, are long gone."""
    if not isinstance(progress, dict) or progress.get("state") != "generating":
        return False
    beat = _parse_iso(progress.get("updated_at"))
    if beat is None:
        return False
    return (now or datetime.now(timezone.utc)) - beat < stale_after()


def claim_generation(run_id: str, *, user_id: str, progress: dict) -> tuple[bool, Optional[dict]]:
    """Atomically start a generation on a run: read it, refuse when one is in
    flight (:func:`generation_in_flight`), else write ``progress`` — in ONE
    transaction (Firestore) or under one process lock (the local-disk store).

    Returns ``(True, run as stored with the new progress)`` when claimed;
    ``(False, run as read)`` when another generation holds it; ``(False,
    None)`` when the run is gone or is not ``user_id``'s."""
    progress = dict(progress)

    def may_claim(doc: dict) -> bool:
        return not generation_in_flight(doc.get("progress"))

    if _use_cloud():
        from app.services import firestore_repo

        claimed, doc = firestore_repo.claim_creative_run(
            run_id, user_id=user_id, may_claim=may_claim,
            patch={"progress": progress, "updated_at": now_iso()})
        if doc is not None:
            doc = {**doc, "id": doc.get("id") or run_id}
        return claimed, doc
    with _FS_CLAIM_LOCK:
        run = get_run(run_id)
        if not run or run.get("user_id") != user_id:
            return False, None
        if not may_claim(run):
            return False, run
        run["progress"] = progress
        save_run(run)
        return True, run


# --------------------------------------------------------------------------- #
# Persistence (fs default, cloud seam mirrors ..runs)
# --------------------------------------------------------------------------- #

def run_dir(run_id: str) -> Path:
    return CREATIVE_RUNS_ROOT / run_id


def _run_json(run_id: str) -> Path:
    return run_dir(run_id) / "run.json"


def save_run(run: dict) -> None:
    run["updated_at"] = now_iso()
    if _use_cloud():
        _collection().document(run["id"]).set(run)
        return
    d = run_dir(run["id"])
    d.mkdir(parents=True, exist_ok=True)
    # Atomic write (temp + os.replace) so a concurrent reader — e.g. the UI polling
    # the run mid-generation while worker threads stream frames in — never sees a
    # half-written file.
    path = _run_json(run["id"])
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(run, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def get_run(run_id: str) -> Optional[dict]:
    if _use_cloud():
        doc = _collection().document(run_id).get()
        return doc.to_dict() if doc.exists else None
    path = _run_json(run_id)
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def save_artifact(run_id: str, name: str, data: bytes, content_type: str) -> str:
    """Persist one produced artifact; return an opaque reference (fs path or gs URI).

    Cloud mode writes ``generated/creative/<run_id>/<name>`` and records the
    durable ``gs://`` URI; the browser never uses it as a URL — artifacts are
    served by name through ``/api/creative/runs/<id>/artifact/<name>``, which
    any instance can answer from the run manifest in Firestore."""
    if _use_cloud():
        from app.services import storage

        return storage.put_generated(
            partition=f"{_GCS_PARTITION}/{run_id}",
            file_name=name,
            data=data,
            content_type=content_type,
        )
    rel = f"artifacts/{name}"
    abspath = run_dir(run_id) / rel
    abspath.parent.mkdir(parents=True, exist_ok=True)
    abspath.write_bytes(data)
    return rel


def _own_object_path(run_id: str, ref: str) -> str:
    # Only this run's own partition in the configured bucket — refs are
    # server-written today, and this keeps it that way if one is ever echoed
    # back from a client.
    from app.config import settings

    bucket, _, object_path = ref[len("gs://"):].partition("/")
    if not settings.gcs_bucket_name or bucket != settings.gcs_bucket_name:
        raise ValueError(f"artifact ref is not in this service's bucket (run {run_id!r})")
    parts = object_path.split("/")
    if ".." in parts or not object_path.startswith(f"generated/{_GCS_PARTITION}/{run_id}/"):
        raise ValueError(f"artifact ref does not belong to run {run_id!r}")
    return object_path


def _own_local_path(run_id: str, ref: str) -> Path:
    base = run_dir(run_id).resolve()
    target = (run_dir(run_id) / ref).resolve()
    # A path comparison, not a string prefix: ``…/abc123-x`` must not pass as
    # inside ``…/abc123``.
    if not target.is_relative_to(base):
        raise ValueError("invalid artifact path")
    return target


def read_artifact(run_id: str, ref: str) -> bytes:
    if ref.startswith("gs://"):
        from app.services import storage

        _own_object_path(run_id, ref)
        return storage.download_bytes(ref)
    return _own_local_path(run_id, ref).read_bytes()


def delete_artifact(run_id: str, ref: str) -> None:
    """Best-effort removal of a superseded file (a regeneration replaced it).
    Never raises: a leftover file is a storage cost, never a failed request."""
    try:
        if ref.startswith("gs://"):
            from app.services import storage

            storage.delete_object(_own_object_path(run_id, ref))
        else:
            _own_local_path(run_id, ref).unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        logger.warning("creative run %s: could not delete superseded file", run_id, exc_info=True)


_STORED_NAME = re.compile(r"[^A-Za-z0-9._-]+")


def stored_name(generation: str, name: str) -> str:
    """The storage file name for one generation's file. Unique per generation,
    so writing a new attempt never overwrites the last good one in storage."""
    return _STORED_NAME.sub("_", f"g{generation}-{name}")[:180]


def _artifact_meta(name: str, mime: str, ref: str, data: bytes,
                   provenance: Optional[dict] = None) -> dict:
    """One artifact's manifest entry. ``provenance`` (``{"ai", "fallback_reason"}``,
    see ``document_builder.artifact_provenance``) rides along verbatim when the
    builder supplied it, so a locally drawn stand-in is never listed as if the
    image model had made it."""
    meta = {"name": name, "mime": mime, "ref": ref, "bytes": len(data)}
    if provenance:
        meta.update(provenance)
    return meta


def record_artifacts(run: dict, run_id: str, artifacts: list[tuple[str, bytes, str]]) -> list[dict]:
    """Persist each (name, bytes, mime) and append metadata to the run."""
    from .document_builder import artifact_provenance

    out: list[dict] = []
    for art in artifacts:
        name, data, mime = art
        ref = save_artifact(run_id, name, data, mime)
        out.append(_artifact_meta(name, mime, ref, data, artifact_provenance(art)))
    run.setdefault("artifacts", [])
    run["artifacts"] = out  # latest generation replaces prior outputs
    return out


def append_artifact(run: dict, run_id: str, name: str, data: bytes, mime: str,
                    *, provenance: Optional[dict] = None) -> dict:
    """Persist ONE artifact and append its metadata to the run (incremental output).

    Used while a multi-file creative streams in — each frame is saved + recorded the
    moment it finishes, so a poller sees the set grow instead of all-or-nothing."""
    ref = save_artifact(run_id, name, data, mime)
    meta = _artifact_meta(name, mime, ref, data, provenance)
    run.setdefault("artifacts", []).append(meta)
    return meta


def store_generation_file(run_id: str, generation: str, name: str, data: bytes, mime: str,
                          *, provenance: Optional[dict] = None) -> dict:
    """Persist one file of a brochure/flyer generation under a generation-
    unique storage name and return its manifest entry (served by ``name``).
    Nothing is attached to the run here — the caller swaps the whole set in
    only once every file has landed."""
    ref = save_artifact(run_id, stored_name(generation, name), data, mime)
    return _artifact_meta(name, mime, ref, data, provenance)

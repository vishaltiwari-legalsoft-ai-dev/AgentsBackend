"""Firestore data access (the metadata "Brain").

Collections:
- brands               brand detail objects
- creatives            files linked to a brand (stores GCS URLs, not bytes)
- reference_creatives  user-uploaded reference material
- brand_references     self-serve GD brand references (one doc each)
- users                application accounts
- brand_cards          PR Writer (a13) brand cards, keyed by the seo_geo brand id
- pr_runs              PR Writer runs (+ versions / events / steps subcollections)
- creative_runs        Creative Agent runs — only the generation claim is here
- seo_history          SEO Analyst (a2) permanent history: rank_days + runs per brand

The client is created lazily so the server can boot before GCP is configured.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from google.api_core import exceptions as gexc
from google.cloud import firestore

from app.config import settings

logger = logging.getLogger("agentos.firestore")

_client: Optional[firestore.Client] = None

# Brands change rarely, so a short in-process cache keeps the opening brand
# picker instant and avoids re-hitting Firestore mid-conversation. The cache is
# keyed on ``meta/brands.version`` (re-read at most once per
# ``_BRANDS_VERSION_CHECK_SECONDS``, the GD registry's window), so a brand
# written on ANOTHER Cloud Run instance is listed here within ~10 s instead of
# after the full TTL; the TTL stays as the backstop for writers that do not bump
# the version (the enrichment CLI). (fetched_at, version_at_fetch, brands)
_BRANDS_TTL_SECONDS = 60.0
_BRANDS_VERSION_CHECK_SECONDS = 10.0
_brands_cache: tuple[float, int | None, list[dict[str, Any]]] | None = None
# (checked_at, version | None) — None when the version doc could not be read.
_brands_version_seen: tuple[float, int | None] | None = None


def _db() -> firestore.Client:
    global _client
    if _client is None:
        _client = firestore.Client(
            project=settings.require("gcp_project_id"),
            database=settings.firestore_database,
        )
    return _client


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# --------------------------------------------------------------------------- #
# Brands
# --------------------------------------------------------------------------- #

def list_brands(
    *, use_cache: bool = True, include_archived: bool = False
) -> list[dict[str, Any]]:
    """Every brand, ordered by name. Soft-archived brands (``archived_at`` set)
    are left out unless ``include_archived`` — legacy docs have no such field
    and always count as active. The cache holds the unfiltered list.

    A cached list is served only while it is inside the TTL AND was fetched at
    the brand-set version currently observed; an unreadable version degrades
    to the TTL alone."""
    global _brands_cache
    # The version is read BEFORE the list: a write landing between the two is
    # then newer than the version recorded and triggers the next refetch.
    version = _observed_brands_version()
    cached = _brands_cache
    if (use_cache and cached
            and (time.monotonic() - cached[0]) < _BRANDS_TTL_SECONDS
            and (version is None or cached[1] == version)):
        brands = cached[2]
    else:
        docs = _db().collection("brands").order_by("brand_name").stream()
        brands = [doc.to_dict() | {"id": doc.id} for doc in docs]
        _brands_cache = (time.monotonic(), version, brands)
    if include_archived:
        return brands
    return [b for b in brands if not b.get("archived_at")]


def _observed_brands_version() -> int | None:
    """``meta/brands.version`` as last read, re-read at most once per
    ``_BRANDS_VERSION_CHECK_SECONDS`` — one small doc read per window per
    instance, never one per request. ``None`` when it cannot be read."""
    global _brands_version_seen
    now = time.monotonic()
    seen = _brands_version_seen
    if seen is not None and (now - seen[0]) < _BRANDS_VERSION_CHECK_SECONDS:
        return seen[1]
    try:
        version: int | None = brands_version()
    except Exception as exc:  # noqa: BLE001 - the list still works on its TTL
        logger.warning("brand version unreadable; brand list cache falls back to its "
                       "%.0fs TTL: %s", _BRANDS_TTL_SECONDS, exc)
        version = None
    _brands_version_seen = (now, version)
    return version


def get_brand(brand_id: str) -> Optional[dict[str, Any]]:
    doc = _db().collection("brands").document(brand_id).get()
    return (doc.to_dict() | {"id": doc.id}) if doc.exists else None


def find_brand_by_name(name: str) -> Optional[dict[str, Any]]:
    query = (
        _db()
        .collection("brands")
        .where(filter=firestore.FieldFilter("brand_name_lower", "==", name.lower()))
        .limit(1)
    )
    for doc in query.stream():
        return doc.to_dict() | {"id": doc.id}
    return None


def _invalidate_brands_cache() -> None:
    """After a write on THIS instance: drop the list and the observed version,
    so the next read refetches and records the version the write produced."""
    global _brands_cache, _brands_version_seen
    _brands_cache = None
    _brands_version_seen = None


def upsert_brand(brand_name: str, brand_metadata: dict[str, Any]) -> dict[str, Any]:
    _invalidate_brands_cache()
    existing = find_brand_by_name(brand_name)
    payload = {
        "brand_name": brand_name,
        "brand_name_lower": brand_name.lower(),
        "brand_metadata": brand_metadata,
    }
    if existing:
        _db().collection("brands").document(existing["id"]).set(payload, merge=True)
        return get_brand(existing["id"]) or (existing | payload)

    brand_id = uuid.uuid4().hex
    payload["created_at"] = _now()
    _db().collection("brands").document(brand_id).set(payload)
    return payload | {"id": brand_id}


def update_brand_metadata(brand_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    """Merge ``patch`` into brand_metadata; never clobbers other metadata keys
    (Firestore merge=True does a per-key nested merge)."""
    _invalidate_brands_cache()
    _db().collection("brands").document(brand_id).set(
        {"brand_metadata": patch}, merge=True)
    return get_brand(brand_id) or {}


# --------------------------------------------------------------------------- #
# Self-serve Graphics Designer brands (company-wide; any signed-in member)
# --------------------------------------------------------------------------- #
#
# Owner decisions (2026-09-25): brands are ONE company-wide set — no per-user
# scoping, by decision, not by omission; any signed-in member may create and
# edit; archive is soft and nothing here ever hard-deletes.
#
# One string, three roles: a self-serve brand's slug is its Firestore doc id,
# its GD pack id (``brand_metadata.gd_spec.id``, forced here) and the
# ``brand_id`` on each of its ``brand_references``. It is derived ONCE, at
# create, by ``gd_spec_builder._slug`` — the helper enrichment already uses for
# pack ids — and never changes on rename. The legacy reference index keys
# brands by ``reference_library.brand_slug`` (separators dropped: ``legalsoft``);
# ``_slug_key`` compares in that compacted form so the two agree.
#
# Collections / docs:
#   brands/<slug>                     source="user" brand doc (legacy docs keep uuid ids)
#   meta/brands                       {version:int} — bumped on EVERY self-serve brand write
#   brand_references/<slug>__<hash>   one doc per uploaded reference
#   brand_reference_counts/<slug>     {active:int} — the cap counter, same txn as the ref

#: The GD packs that ship in code (``registry.py`` + ``templated_brands.py``).
#: A constant rather than an import: the GD package root imports the whole
#: pipeline. ``tests/test_dynamic_brands.py`` pins this against the registry.
BUILTIN_GD_PACK_IDS: tuple[str, ...] = ("legalsoft", "medvirtual", "remote_attorneys")

BRAND_REFERENCE_CAP = 200
_BRANDS_META_DOC = ("meta", "brands")
_REFERENCES_COLLECTION = "brand_references"
_REFERENCE_COUNTS_COLLECTION = "brand_reference_counts"
_KIT_LIST_KEYS = ("primary_colors", "secondary_colors", "accent_colors")
_KIT_KEYS = frozenset(_KIT_LIST_KEYS + ("fonts", "tone_of_voice", "enrichment", "gd_spec"))
_ENRICHMENT_FILE_KEYS = ("logo_files", "font_files", "guideline_files")
_ASSET_KIND_KEY = {"logo": "logo_files", "font": "font_files", "guidelines": "guideline_files"}
_HEX_RE = re.compile(r"^#(?:[0-9A-Fa-f]{3}|[0-9A-Fa-f]{6})$")


class BrandStoreError(Exception):
    """Base for the self-serve brand store's refusals (the router maps to 4xx)."""


class BrandExists(BrandStoreError):
    """The slug (or name) is taken by a built-in pack or an existing brand — 409."""


class BrandNotFound(BrandStoreError):
    """No brand doc (or no such reference) under that id — 404."""


class BrandNotEditable(BrandStoreError):
    """Archived, built-in, or CLI-ingested: not writable through self-serve — 409."""


class ReferenceCapReached(BrandStoreError):
    """The brand already holds ``BRAND_REFERENCE_CAP`` active references — 409."""


def brand_slug_for(name: str) -> str:
    """The canonical self-serve slug (``Acme Co`` -> ``acme-co``)."""
    from app.services.gd_spec_builder import _slug  # pure module, no GCP imports

    return _slug(name or "")


def _slug_key(value: str) -> str:
    """Separator-free comparison key: ``remote_attorneys``, ``remote-attorneys``
    and the legacy index's ``remoteattorneys`` are the same brand."""
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


def _transact(fn: Callable[[Any], Any]) -> Any:
    """Run ``fn(txn)`` in a Firestore transaction (retried on contention, so
    ``fn`` reads before it writes and is safe to re-run). The one seam the
    tests replace — every self-serve write goes through here."""
    return firestore.transactional(fn)(_db().transaction())


def _meta_ref():
    return _db().collection(_BRANDS_META_DOC[0]).document(_BRANDS_META_DOC[1])


def _bump_brands_version(txn, now: str) -> None:
    """Every self-serve brand write bumps ``meta/brands.version`` in the SAME
    transaction, so an instance compares one small doc instead of racing a TTL."""
    txn.set(_meta_ref(), {"version": firestore.Increment(1), "updated_at": now}, merge=True)


def brands_version() -> int:
    """Current brand-set version (0 before the first self-serve write)."""
    snap = _meta_ref().get()
    return int((snap.to_dict() or {}).get("version", 0)) if snap.exists else 0


def _clean_hex_list(key: str, value: Any) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(f"{key} must be a list of hex colour strings")
    bad = [v for v in value if not _HEX_RE.match(v.strip())]
    if bad:
        raise ValueError(f"{key} has values that are not #RGB/#RRGGBB hex: {bad}")
    return [v.strip().upper() for v in value]


def _clean_kit(kit: dict[str, Any] | None) -> dict[str, Any]:
    """Validate a kit / patch into the ``brand_metadata`` shape the GD pipeline
    reads. Unknown keys are refused rather than silently stored."""
    kit = dict(kit or {})
    unknown = sorted(set(kit) - _KIT_KEYS)
    if unknown:
        raise ValueError(f"unknown brand kit fields: {unknown}")
    out: dict[str, Any] = {}
    for key in _KIT_LIST_KEYS:
        if key in kit:
            out[key] = _clean_hex_list(key, kit[key])
    if "fonts" in kit:
        fonts = kit["fonts"]
        if not isinstance(fonts, list) or not all(isinstance(f, str) and f.strip() for f in fonts):
            raise ValueError("fonts must be a list of non-empty strings")
        out["fonts"] = [f.strip() for f in fonts]
    if "tone_of_voice" in kit:
        tone = kit["tone_of_voice"]
        if tone is not None and not isinstance(tone, str):
            raise ValueError("tone_of_voice must be a string")
        out["tone_of_voice"] = tone
    if "enrichment" in kit:
        enr = kit["enrichment"]
        if not isinstance(enr, dict):
            raise ValueError("enrichment must be an object")
        out["enrichment"] = dict(enr)
    if "gd_spec" in kit:
        spec = kit["gd_spec"]
        if spec is not None and not isinstance(spec, dict):
            raise ValueError("gd_spec must be an object")
        out["gd_spec"] = dict(spec) if spec else None
    return out


def _pin_gd_spec(meta: dict[str, Any], slug: str, name: str) -> None:
    """A self-serve brand's pack id IS its slug — whatever the caller sent."""
    spec = meta.get("gd_spec")
    if spec:
        meta["gd_spec"] = dict(spec) | {"id": slug, "firestore_brand_id": slug, "name": name}


def create_brand(name: str, kit: dict[str, Any] | None, *, created_by: str) -> dict[str, Any]:
    """Create a company-wide brand; its slug is derived here, once.

    Raises ``BrandExists`` if the slug (compared separator-free) matches a
    built-in pack, or a brand doc with that id or that exact name exists — the
    latter two checked inside the transaction that writes, so two people
    creating "Acme" at once get one brand and one 409, never two brands.
    """
    display = (name or "").strip()
    slug = brand_slug_for(display)
    if not display or not slug:
        raise ValueError("a brand name needs at least one letter or digit")
    if _slug_key(slug) in {_slug_key(b) for b in BUILTIN_GD_PACK_IDS}:
        raise BrandExists(f"{display!r} collides with a built-in brand pack")

    meta = _clean_kit(kit)
    enrichment = {"palette": {}} | (meta.get("enrichment") or {})
    for key in _ENRICHMENT_FILE_KEYS:
        enrichment[key] = list(enrichment.get(key) or [])
    meta["enrichment"] = enrichment
    for key in _KIT_LIST_KEYS + ("fonts",):
        meta.setdefault(key, [])
    meta.setdefault("tone_of_voice", None)
    meta.setdefault("gd_spec", None)
    _pin_gd_spec(meta, slug, display)

    ref = _db().collection("brands").document(slug)
    same_name = (
        _db().collection("brands")
        .where(filter=firestore.FieldFilter("brand_name_lower", "==", display.lower()))
        .limit(1)
    )

    def _apply(txn) -> dict[str, Any]:
        if ref.get(transaction=txn).exists:
            raise BrandExists(f"a brand with id {slug!r} already exists")
        if any(True for _ in same_name.stream(transaction=txn)):
            raise BrandExists(f"a brand named {display!r} already exists")
        now = _now()
        doc = {
            "name": display,
            "slug": slug,
            # The legacy readers order/look up by these two; without
            # ``brand_name``, ``order_by("brand_name")`` silently drops the doc.
            "brand_name": display,
            "brand_name_lower": display.lower(),
            "created_at": now,
            "updated_at": now,
            "created_by": (created_by or "").lower(),
            "archived_at": None,
            "source": "user",
            "logo_uri": None,
            "brand_metadata": meta,
        }
        txn.set(ref, doc)
        _bump_brands_version(txn, now)
        return doc | {"id": slug}

    result = _transact(_apply)
    _invalidate_brands_cache()
    return result


def _require_user_brand(snap, brand_id: str) -> dict[str, Any]:
    if not snap.exists:
        raise BrandNotFound(f"no brand {brand_id!r}")
    doc = snap.to_dict() or {}
    if brand_id in BUILTIN_GD_PACK_IDS or doc.get("source") != "user":
        raise BrandNotEditable(f"{brand_id!r} is not a self-serve brand")
    if doc.get("archived_at"):
        raise BrandNotEditable(f"{brand_id!r} is archived")
    return doc


def _merge_meta(current: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Top-level kit keys replace; ``enrichment`` merges key-by-key."""
    merged = dict(current)
    for key, value in patch.items():
        if key == "enrichment":
            merged["enrichment"] = dict(current.get("enrichment") or {}) | value
        else:
            merged[key] = value
    return merged


def update_brand(brand_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    """Merge a kit patch (and optionally a new display ``name``) into a
    self-serve brand. The slug/id never changes. Refuses archived, built-in and
    CLI-ingested brands with ``BrandNotEditable``."""
    patch = dict(patch or {})
    new_name = patch.pop("name", None)
    if new_name is not None and not str(new_name).strip():
        raise ValueError("a brand name cannot be blank")
    meta_patch = _clean_kit(patch)
    ref = _db().collection("brands").document(brand_id)

    def _apply(txn) -> dict[str, Any]:
        doc = _require_user_brand(ref.get(transaction=txn), brand_id)
        name = str(new_name).strip() if new_name is not None else doc.get("name")
        meta = _merge_meta(doc.get("brand_metadata") or {}, meta_patch)
        _pin_gd_spec(meta, brand_id, name)
        now = _now()
        fields: dict[str, Any] = {"brand_metadata": meta, "updated_at": now}
        if new_name is not None:
            fields |= {"name": name, "brand_name": name, "brand_name_lower": name.lower()}
        txn.update(ref, fields)
        _bump_brands_version(txn, now)
        return doc | fields | {"id": brand_id}

    result = _transact(_apply)
    _invalidate_brands_cache()
    return result


def archive_brand(brand_id: str) -> dict[str, Any]:
    """Soft-archive: sets ``archived_at``. The doc, its assets and references
    all stay; ``list_brands`` stops returning it. Never hard-deletes."""
    ref = _db().collection("brands").document(brand_id)

    def _apply(txn) -> dict[str, Any]:
        doc = _require_user_brand(ref.get(transaction=txn), brand_id)
        now = _now()
        fields = {"archived_at": now, "updated_at": now}
        txn.update(ref, fields)
        _bump_brands_version(txn, now)
        return doc | fields | {"id": brand_id}

    result = _transact(_apply)
    _invalidate_brands_cache()
    return result


@dataclass(frozen=True)
class StoredUpload:
    """A file a direct upload's finalize step has ALREADY placed in GCS: the
    working copy GD reads (``working_uri`` — what every existing consumer of
    ``logo_uri`` / ``*_files`` / a reference's ``gs_uri`` resolves to) and the
    untouched original it was derived from. For fonts and PDFs, which are not
    derived, the working copy IS the original.

    ``content_id`` is the GCS MD5 of the original (hex) — measured by GCS, so
    finalizing the same upload twice lands on the same ids."""

    content_id: str
    working_uri: str
    working_object_path: str
    working_content_type: str
    original_uri: str
    original_bytes: int
    working_width: int | None = None
    working_height: int | None = None
    original_width: int | None = None
    original_height: int | None = None
    flags: tuple[str, ...] = ()
    pages_used: str | None = None
    pages: int | None = None

    def original_fields(self) -> dict[str, Any]:
        """The optional fields a stored record carries (read with defaults)."""
        return {
            "working_uri": self.working_uri,
            "original_uri": self.original_uri,
            "original_bytes": self.original_bytes,
            "original_width": self.original_width,
            "original_height": self.original_height,
            "flags": list(self.flags),
            "pages_used": self.pages_used,
            "pages": self.pages,
        }


#: ``brand_metadata.enrichment.originals``: one record per directly-uploaded
#: kit file, keyed by ``working_uri`` — the ``*_files`` lists stay plain URI
#: strings because every existing reader iterates them as such.
_ENRICHMENT_ORIGINALS_KEY = "originals"


def add_brand_asset(brand_id: str, kind: str, data: bytes | None = None, ext: str | None = None,
                    *, stored: StoredUpload | None = None) -> dict[str, Any]:
    """Record a kit file (``logo`` | ``font`` | ``guidelines``) under
    ``brand_metadata.enrichment.{logo,font,guideline}_files``; a logo also
    becomes ``logo_uri``. The same file twice is one entry.

    Two sources, one transaction:
    - ``data`` + ``ext`` (multipart route): uploaded here to
      ``brands/<id>/<kind>s/<sha256[:16]>.<ext>``;
    - ``stored`` (direct upload, already in GCS): its ``working_uri`` is the
      URI recorded, and its original's facts are appended to
      ``enrichment.originals``.

    Font caveat for whoever builds ``gd_spec``: ``gd_brand_source`` matches
    ``font_variants[].file`` to these URIs by BASENAME, i.e. the hash name.
    """
    from app.services import storage

    if kind not in _ASSET_KIND_KEY:
        raise ValueError(f"unknown brand asset kind {kind!r}")
    if (stored is None) == (data is None):
        raise ValueError("pass either the file bytes or a stored upload")
    ref = _db().collection("brands").document(brand_id)
    _require_user_brand(ref.get(), brand_id)  # refuse before any bytes move
    uri = stored.working_uri if stored else storage.put_brand_asset(brand_id, kind, data, ext or "")
    list_key = _ASSET_KIND_KEY[kind]

    def _apply(txn) -> dict[str, Any]:
        doc = _require_user_brand(ref.get(transaction=txn), brand_id)
        meta = dict(doc.get("brand_metadata") or {})
        enrichment = dict(meta.get("enrichment") or {})
        files = list(enrichment.get(list_key) or [])
        already = uri in files
        if not already:
            files.append(uri)
        enrichment[list_key] = files
        if stored is not None:
            originals = [r for r in (enrichment.get(_ENRICHMENT_ORIGINALS_KEY) or [])
                         if isinstance(r, dict) and r.get("working_uri") != uri]
            originals.append({"kind": kind, **stored.original_fields()})
            enrichment[_ENRICHMENT_ORIGINALS_KEY] = originals
        meta["enrichment"] = enrichment
        now = _now()
        fields: dict[str, Any] = {"brand_metadata": meta, "updated_at": now}
        if kind == "logo":
            fields["logo_uri"] = uri
        txn.update(ref, fields)
        _bump_brands_version(txn, now)
        return {"brand_id": brand_id, "kind": kind, "uri": uri, "already_recorded": already}

    result = _transact(_apply)
    _invalidate_brands_cache()
    return result


def brand_asset_originals(brand: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """``{working_uri: original record}`` for a brand doc (``{}`` for kits
    uploaded before direct uploads existed — read with a default)."""
    enrichment = (brand.get("brand_metadata") or {}).get("enrichment") or {}
    return {r["working_uri"]: r for r in enrichment.get(_ENRICHMENT_ORIGINALS_KEY) or []
            if isinstance(r, dict) and r.get("working_uri")}


def list_brand_assets(brand_id: str) -> dict[str, Any]:
    """The brand's recorded kit files, read from its Firestore doc (1 read —
    the doc is the record; a bucket listing would also show orphans)."""
    brand = get_brand(brand_id)
    if brand is None:
        raise BrandNotFound(f"no brand {brand_id!r}")
    enrichment = (brand.get("brand_metadata") or {}).get("enrichment") or {}
    return {
        "brand_id": brand_id,
        "logo_uri": brand.get("logo_uri"),
        **{key: list(enrichment.get(key) or []) for key in _ENRICHMENT_FILE_KEYS},
    }


# --- References: one doc per reference ---------------------------------------

def _reference_doc_id(brand_id: str, ref_id: str) -> str:
    return f"{brand_id}__{ref_id}"


def _require_reference_target(brand_id: str, snap) -> None:
    """References attach to a built-in pack id or an active self-serve brand."""
    if brand_id in BUILTIN_GD_PACK_IDS:
        return
    _require_user_brand(snap, brand_id)


def _active_count(snap) -> int:
    return int(((snap.to_dict() or {}) if snap.exists else {}).get("active", 0))


def add_reference(
    brand_id: str,
    *,
    data: bytes | None = None,
    ext: str | None = None,
    kind: str,
    uploaded_by: str,
    width: int | None = None,
    height: int | None = None,
    note: str = "",
    creative_type: str | None = None,
    stored: StoredUpload | None = None,
) -> dict[str, Any]:
    """Store one reference file and its doc; returns the doc.

    ``ref_id`` is the content hash, so the same bytes uploaded twice are one
    reference (re-adding a soft-deleted one revives it). Raises
    ``ReferenceCapReached`` at ``BRAND_REFERENCE_CAP`` active references —
    enforced on a counter doc written in the same transaction as the
    reference, so parallel uploads cannot overshoot. Legacy Drive-synced
    references do not count toward the cap.

    ``stored`` (a direct upload already in GCS) replaces ``data``/``ext``:
    nothing is uploaded here, ``ref_id`` is the original's GCS MD5, the doc's
    ``gs_uri``/``object_path`` are the WORKING copy's (what generation reads)
    and the original's facts ride along as optional fields.
    """
    from app.services import storage

    if kind not in ("creative", "reference"):
        raise ValueError("kind must be 'creative' or 'reference'")
    if (stored is None) == (data is None):
        raise ValueError("pass either the file bytes or a stored upload")
    if stored is not None:
        ref_id = stored.content_id
        object_path = stored.working_object_path
        content_type = stored.working_content_type
    else:
        ref_id = storage.content_hash(data)
        object_path = storage.reference_object_path(brand_id, data, ext or "")  # validates ext
        content_type = storage.content_type_for_ext(ext or "")
    brand_ref = _db().collection("brands").document(brand_id)
    counter_ref = _db().collection(_REFERENCE_COUNTS_COLLECTION).document(brand_id)
    doc_ref = _db().collection(_REFERENCES_COLLECTION).document(_reference_doc_id(brand_id, ref_id))

    def _refuse_if_full(existing_snap, count_snap) -> dict[str, Any] | None:
        current = (existing_snap.to_dict() or {}) if existing_snap.exists else None
        if current is not None and not current.get("deleted_at"):
            return current  # same bytes, already active
        if _active_count(count_snap) >= BRAND_REFERENCE_CAP:
            raise ReferenceCapReached(
                f"{brand_id!r} already has {BRAND_REFERENCE_CAP} references — remove one first")
        return None

    # Pre-flight (non-transactional) so an unknown or full brand never uploads.
    if brand_id not in BUILTIN_GD_PACK_IDS:
        _require_reference_target(brand_id, brand_ref.get())
    _refuse_if_full(doc_ref.get(), counter_ref.get())
    gs_uri = stored.working_uri if stored else storage.put_reference_file(brand_id, data, ext or "")

    def _apply(txn) -> dict[str, Any]:
        if brand_id not in BUILTIN_GD_PACK_IDS:
            _require_reference_target(brand_id, brand_ref.get(transaction=txn))
        active = _refuse_if_full(doc_ref.get(transaction=txn), counter_ref.get(transaction=txn))
        if active is not None:
            return active | {"id": doc_ref.id}
        now = _now()
        doc = {
            "brand_id": brand_id,
            "ref_id": ref_id,
            "kind": kind,
            "creative_type": creative_type,
            "object_path": object_path,
            "gs_uri": gs_uri,
            "content_type": content_type,
            "width": width,
            "height": height,
            "note": note or "",
            "uploaded_by": (uploaded_by or "").lower(),
            "created_at": now,
            "deleted_at": None,
        }
        if stored is not None:
            doc |= stored.original_fields()
        txn.set(doc_ref, doc)
        txn.set(counter_ref, {"active": firestore.Increment(1), "updated_at": now}, merge=True)
        return doc | {"id": doc_ref.id}

    return _transact(_apply)


#: Same back-off as the runs index fallback: once refused, don't retry the
#: ordered read for ``_RUNS_INDEX_RETRY_SECONDS``.
_references_index_missing_at: float | None = None


def list_references(brand_id: str, limit: int = BRAND_REFERENCE_CAP) -> list[dict[str, Any]]:
    """Active references for one brand, newest first.

    Needs the composite ``brand_references (brand_id ASC, deleted_at ASC,
    created_at DESC)`` recorded in ``firestore.indexes.json``. Until it is
    built, the refused query falls back to ``brand_id ==`` alone, filtered and
    sorted here — correct, but it also reads the soft-deleted docs.
    """
    global _references_index_missing_at
    scoped = _db().collection(_REFERENCES_COLLECTION).where(
        filter=firestore.FieldFilter("brand_id", "==", brand_id))
    now = time.monotonic()
    known_missing = (
        _references_index_missing_at is not None
        and (now - _references_index_missing_at) < _RUNS_INDEX_RETRY_SECONDS
    )
    if not known_missing:
        try:
            docs = (
                scoped.where(filter=firestore.FieldFilter("deleted_at", "==", None))
                .order_by("created_at", direction=firestore.Query.DESCENDING)
                .limit(limit)
                .stream()
            )
            rows = [doc.to_dict() | {"id": doc.id} for doc in docs]
            _references_index_missing_at = None
            return rows
        except Exception:
            _references_index_missing_at = now
            logger.warning(
                "brand_references: ordered read refused — build the composite "
                "(brand_id ASC, deleted_at ASC, created_at DESC). Filtering in process.",
                exc_info=True,
            )
    rows = [
        data | {"id": doc.id}
        for doc in scoped.stream()
        if not (data := doc.to_dict() or {}).get("deleted_at")
    ]
    rows.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    return rows[:limit]


def reference_counts(brand_ids: list[str]) -> dict[str, int]:
    """Active (uploaded) reference count per brand, in ONE batched read of the
    counter docs — the brand picker lists every brand and must not pay a
    query per row. A brand with no counter doc counts 0."""
    ids = [b for b in dict.fromkeys(brand_ids) if b]
    if not ids:
        return {}
    refs = [_db().collection(_REFERENCE_COUNTS_COLLECTION).document(b) for b in ids]
    out = {b: 0 for b in ids}
    for snap in _db().get_all(refs):
        if snap.exists:
            out[snap.id] = _active_count(snap)
    return out


def soft_delete_reference(brand_id: str, ref_id: str) -> dict[str, Any]:
    """Mark one reference deleted and release its cap slot. The GCS object
    and the doc stay. Deleting an already-deleted reference is a no-op."""
    doc_ref = _db().collection(_REFERENCES_COLLECTION).document(_reference_doc_id(brand_id, ref_id))
    counter_ref = _db().collection(_REFERENCE_COUNTS_COLLECTION).document(brand_id)

    def _apply(txn) -> dict[str, Any]:
        snap = doc_ref.get(transaction=txn)
        doc = (snap.to_dict() or {}) if snap.exists else None
        if doc is None or doc.get("brand_id") != brand_id:
            raise BrandNotFound(f"no reference {ref_id!r} for brand {brand_id!r}")
        if doc.get("deleted_at"):
            return doc | {"id": doc_ref.id}
        now = _now()
        txn.update(doc_ref, {"deleted_at": now})
        txn.set(counter_ref, {"active": firestore.Increment(-1), "updated_at": now}, merge=True)
        return doc | {"deleted_at": now, "id": doc_ref.id}

    return _transact(_apply)


def _legacy_reference_records() -> list[dict[str, Any]]:
    """The Drive-synced ``reference_library/reference_index.json`` records
    (GCS copy). ``[]`` when GCS is unconfigured or the index is absent."""
    from app.services import storage

    if not storage.is_configured():
        return []
    try:
        raw = storage.read_reference_index()
        return list(json.loads(raw.decode("utf-8")).get("records", [])) if raw else []
    except Exception:  # noqa: BLE001 - legacy refs are additive; Firestore refs still serve
        logger.warning("could not read the legacy reference index", exc_info=True)
        return []


def references_for_brand(
    brand_id: str, *, legacy_records: list[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """Every reference generation may use for one brand: its Firestore docs
    (newest first), then the legacy index's records for the same brand.

    Firestore docs also carry the legacy record keys (``file_name``,
    ``creative_type``, ``tags``, ``palette``, ``ingested_at``,
    ``source="upload"``, plus ``gs_uri``) so ``reference_library.retrieve`` and
    ``load_reference_bytes`` accept both. Legacy records pass through untouched,
    matched separator-free (``remote_attorneys`` == ``remoteattorneys``).

    ``legacy_records``: pass ``reference_library.load_index(...)`` to include
    a local-disk index (dev); omitted, the GCS copy is read.
    """
    key = _slug_key(brand_id)
    uploaded = []
    for doc in list_references(brand_id):
        uploaded.append(doc | {
            "file_name": (doc.get("object_path") or "").rsplit("/", 1)[-1],
            "creative_type": doc.get("creative_type") or doc.get("kind"),
            "tags": [t for t in re.split(r"[^a-z0-9]+", (doc.get("note") or "").lower())
                     if len(t) > 2],
            "palette": [],
            "ingested_at": doc.get("created_at"),
            "source": "upload",
        })
    seen = {r["gs_uri"] for r in uploaded if r.get("gs_uri")}
    legacy = legacy_records if legacy_records is not None else _legacy_reference_records()
    return uploaded + [
        r for r in legacy
        if _slug_key(str(r.get("brand_id", ""))) == key and r.get("gs_uri") not in seen
    ]


# --------------------------------------------------------------------------- #
# Creatives
# --------------------------------------------------------------------------- #

def list_creatives_by_brand(brand_id: str, limit: int = 50) -> list[dict[str, Any]]:
    docs = (
        _db()
        .collection("creatives")
        .where(filter=firestore.FieldFilter("brand_id", "==", brand_id))
        .limit(limit)
        .stream()
    )
    return [doc.to_dict() | {"id": doc.id} for doc in docs]


_LOGO_IMAGE_EXTS = (".png", ".svg", ".jpg", ".jpeg", ".webp")


def find_brand_logo(brand_id: str) -> Optional[dict[str, Any]]:
    """Best-guess the brand's logo from its ingested creatives (None if unknown).

    Logos aren't explicitly tagged, so rank the human-curated (non-AgentOS) image
    assets: a "logo" in the file name wins, then SVG, then PNG (usually
    transparent), then any other image. Returns the creative record (carrying the
    ``gs://`` ``file_url``) so callers can sign it or download the bytes.
    """
    if not brand_id:
        return None
    candidates = [
        c
        for c in list_creatives_by_brand(brand_id, limit=500)
        if str(c.get("file_url", "")).startswith("gs://")
        and (c.get("creative_metadata") or {}).get("author", "") != "AgentOS"
        and _is_image_asset(c)
    ]
    if not candidates:
        return None
    return max(candidates, key=_logo_score)


def _is_image_asset(creative: dict[str, Any]) -> bool:
    name = (creative.get("file_name") or "").lower()
    ftype = (creative.get("file_type") or "").lower()
    return ftype.startswith("image/") or name.endswith(_LOGO_IMAGE_EXTS)


def _logo_score(creative: dict[str, Any]) -> int:
    name = (creative.get("file_name") or "").lower()
    ftype = (creative.get("file_type") or "").lower()
    score = 0
    if "logo" in name:
        score += 100
    if name.endswith(".svg") or ftype == "image/svg+xml":
        score += 20
    elif name.endswith(".png") or ftype == "image/png":
        score += 10
    return score


def count_creatives_by_brand(brand_id: str) -> int:
    """Return the real total of creatives for a brand (no limit)."""
    query = (
        _db()
        .collection("creatives")
        .where(filter=firestore.FieldFilter("brand_id", "==", brand_id))
        .count()
    )
    result = query.get()
    # `count()` returns a list of aggregation results; value is on the first.
    return int(result[0][0].value) if result and result[0] else 0


def _delete_collection(collection_name: str) -> int:
    """Delete every document in a Firestore collection. Returns deleted count."""
    deleted = 0
    batch = _db().batch()
    batch_size = 0
    for doc in _db().collection(collection_name).stream():
        batch.delete(doc.reference)
        batch_size += 1
        deleted += 1
        if batch_size >= 400:
            batch.commit()
            batch = _db().batch()
            batch_size = 0
    if batch_size > 0:
        batch.commit()
    return deleted


def delete_all_brands() -> int:
    """Wipe the entire brands collection."""
    _invalidate_brands_cache()
    return _delete_collection("brands")


def delete_all_creatives() -> int:
    """Wipe the entire creatives collection."""
    return _delete_collection("creatives")


def delete_ingested_creatives(brand_id: str) -> int:
    """Delete creatives previously written by the ingestion script (Marketing
    Team author), preserving AI-generated ones. Returns deleted count.
    Used to make re-running `python -m app.ingest` idempotent."""
    query = (
        _db()
        .collection("creatives")
        .where(filter=firestore.FieldFilter("brand_id", "==", brand_id))
        .where(
            filter=firestore.FieldFilter(
                "creative_metadata.author", "==", "Marketing Team"
            )
        )
    )
    deleted = 0
    batch = _db().batch()
    batch_size = 0
    for doc in query.stream():
        batch.delete(doc.reference)
        batch_size += 1
        deleted += 1
        if batch_size >= 400:
            batch.commit()
            batch = _db().batch()
            batch_size = 0
    if batch_size > 0:
        batch.commit()
    return deleted


def create_creative(
    brand_id: str,
    file_name: str,
    file_type: str,
    file_url: str,
    creative_metadata: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    creative_id = uuid.uuid4().hex
    payload = {
        "brand_id": brand_id,
        "file_name": file_name,
        "file_type": file_type,
        "file_url": file_url,
        "creative_metadata": creative_metadata or {},
        "created_at": _now(),
    }
    _db().collection("creatives").document(creative_id).set(payload)
    return payload | {"id": creative_id}


# --------------------------------------------------------------------------- #
# Reference creatives (user uploads)
# --------------------------------------------------------------------------- #

def create_reference(user_id: str, file_name: str, file_url: str) -> dict[str, Any]:
    asset_id = uuid.uuid4().hex
    payload = {
        "user_id": user_id,
        "file_name": file_name,
        "file_url": file_url,
        "upload_timestamp": _now(),
    }
    _db().collection("reference_creatives").document(asset_id).set(payload)
    return payload | {"asset_id": asset_id}


def list_references_by_user(user_id: str) -> list[dict[str, Any]]:
    docs = (
        _db()
        .collection("reference_creatives")
        .where(filter=firestore.FieldFilter("user_id", "==", user_id))
        .stream()
    )
    return [doc.to_dict() | {"asset_id": doc.id} for doc in docs]


# --------------------------------------------------------------------------- #
# Users (Google sign-in)
# --------------------------------------------------------------------------- #

def get_user_by_email(email: str) -> Optional[dict[str, Any]]:
    query = (
        _db()
        .collection("users")
        .where(filter=firestore.FieldFilter("email", "==", email.lower()))
        .limit(1)
    )
    for doc in query.stream():
        return doc.to_dict() | {"id": doc.id}
    return None


def get_users_by_ids(user_ids: list[str]) -> dict[str, dict[str, Any]]:
    """The user documents for ``user_ids``, keyed by id, in ONE batched read.

    An id with no document (the user was deleted) is simply absent from the
    result — callers treat absence as "no such account", so a missing key
    must mean exactly that and never "the read failed": a failed read raises.
    """
    ids = [uid for uid in dict.fromkeys(str(u) for u in user_ids) if uid]
    if not ids:
        return {}
    users = _db().collection("users")
    out: dict[str, dict[str, Any]] = {}
    for snap in _db().get_all([users.document(uid) for uid in ids]):
        if snap.exists:
            out[snap.id] = (snap.to_dict() or {}) | {"id": snap.id}
    return out


def get_or_create_google_user(
    email: str, name: str, picture: str, google_sub: str
) -> dict[str, Any]:
    """Look up a user by email, creating one on first Google sign-in.

    Always refreshes last_login so the admin directory shows recency.
    """
    existing = get_user_by_email(email)
    if existing:
        _db().collection("users").document(existing["id"]).set(
            {"last_login": _now(), "name": name, "picture": picture}, merge=True
        )
        return existing | {"name": name, "picture": picture}

    user_id = uuid.uuid4().hex
    payload = {
        "email": email.lower(),
        "name": name,
        "picture": picture,
        "google_sub": google_sub,
        "provider": "google",
        "created_at": _now(),
        "last_login": _now(),
    }
    _db().collection("users").document(user_id).set(payload)
    return payload | {"id": user_id}


def list_users(*, timeout: float | None = None) -> list[dict[str, Any]]:
    """Every user document, newest account first.

    ``timeout`` bounds the read for a caller that can do without the result —
    a list that only labels its rows with author names should give up quickly
    rather than wait out Firestore's default deadline. Unset keeps the default.
    """
    users_ref = _db().collection("users")
    docs = users_ref.stream() if timeout is None else users_ref.stream(timeout=timeout)
    users = [doc.to_dict() | {"id": doc.id} for doc in docs]
    users.sort(key=lambda u: u.get("created_at", ""), reverse=True)
    return users


# --------------------------------------------------------------------------- #
# Asks — what people type into the console's "Submit feedback", "Report a
# problem" and "Request a new agent" forms. One document each; the admins'
# inbox on the console is the delivery (this backend sends no e-mail).
# --------------------------------------------------------------------------- #

ASKS_COLLECTION = "asks"
ASK_KINDS = ("feedback", "issue", "agent")
ASK_STATUSES = ("new", "seen", "done")

#: Ceiling on any single Firestore call made for an ask. A form submit or the
#: admin inbox must fail loudly, not hang a request on a cold channel.
_ASKS_IO_TIMEOUT_S = 20.0

#: How many asks a status-filtered read will pull before sorting. There is no
#: ``(status, created_at)`` composite index, so "the newest N unseen" cannot
#: be asked of Firestore directly: a ``limit`` on the filtered query would cut
#: in document-id order and hand back N arbitrary unseen asks. The filtered
#: read therefore pulls the whole status up to this cap and slices after
#: sorting; at the cap it reports a failed read rather than a wrong page.
_ASKS_SCAN_CAP = 2000


def _ask_sort_key(row: dict[str, Any]) -> tuple[str, str]:
    return (str(row.get("created_at") or ""), str(row.get("id") or ""))


class AskExists(Exception):
    """``create_ask`` with an ``ask_id`` found that ask already filed — a retry
    or a double tap of the same report. ``doc`` is the ask as stored (``{"id"}``
    alone when it could not be read back), so the caller answers with the
    ticket that already exists and says nothing a second time."""

    def __init__(self, doc: dict[str, Any]):
        super().__init__(f"ask {doc.get('id')} is already filed")
        self.doc = doc


def ask_doc(
    *, ask_id: str, kind: str, fields: dict[str, str], sender: dict[str, str], page: str,
    now: str, extra: Optional[dict[str, Any]] = None, expire_at: Optional[datetime] = None,
) -> dict[str, Any]:
    """One ask as stored. Pure, so the a12 fake store files exactly this.
    ``extra`` adds top-level keys (``source``, ``turn_id``…) and can never
    overwrite the ones the admins' inbox reads. ``expire_at`` is a datetime,
    stored as a Timestamp for the ``asks.expire_at`` TTL policy."""
    doc: dict[str, Any] = {
        **dict(extra or {}),
        "id": ask_id,
        "kind": kind,
        "fields": dict(fields),
        "from": dict(sender),
        "page": page,
        "status": "new",
        "created_at": now,
        "updated_at": now,
    }
    if expire_at is not None:
        doc["expire_at"] = expire_at
    return doc


def create_ask(
    *, kind: str, fields: dict[str, str], sender: dict[str, str], page: str,
    ask_id: Optional[str] = None, extra: Optional[dict[str, Any]] = None,
    expire_at: Optional[datetime] = None,
) -> dict[str, Any]:
    """File one ask. Raises when the write did not land — the caller answers
    honestly rather than telling the person it was filed.

    With ``ask_id`` (the caller derived it from what makes the ask unique, so
    a retry names the same one) the write is ``create()``: of two attempts
    exactly one files it, and the other raises :class:`AskExists` carrying
    the ask as stored. Without it, a fresh id and a plain ``set``, as the
    console's forms have always filed."""
    doc = ask_doc(ask_id=ask_id or uuid.uuid4().hex, kind=kind, fields=fields, sender=sender,
                  page=page, now=_now(), extra=extra, expire_at=expire_at)
    ref = _db().collection(ASKS_COLLECTION).document(doc["id"])
    if ask_id is None:
        ref.set(doc, timeout=_ASKS_IO_TIMEOUT_S)
        return doc
    try:
        ref.create(doc, timeout=_ASKS_IO_TIMEOUT_S)
    except gexc.AlreadyExists as exc:
        try:
            snap = ref.get(timeout=_ASKS_IO_TIMEOUT_S)
            stored = ((snap.to_dict() or {}) | {"id": snap.id}) if snap.exists else {"id": doc["id"]}
        except Exception:  # noqa: BLE001 — it IS filed; only the read-back failed
            logger.warning("asks: %s is filed but could not be read back", doc["id"], exc_info=True)
            stored = {"id": doc["id"]}
        raise AskExists(stored) from exc
    return doc


def list_asks(status: Optional[str] = None, limit: int = 200) -> list[dict[str, Any]] | None:
    """Asks newest first, optionally only those in one ``status``.

    ``[]`` means the inbox is genuinely empty; ``None`` means the read failed
    (the :func:`count_collection` contract). No composite index exists for
    ``asks``: the unfiltered read orders on the single ``created_at`` field
    and limits server-side; the filtered one is one equality filter pulled up
    to :data:`_ASKS_SCAN_CAP`, sorted in process and sliced to ``limit`` —
    both served by Firestore's automatic indexes.
    """
    try:
        col = _db().collection(ASKS_COLLECTION)
        if status:
            query = (col.where(filter=firestore.FieldFilter("status", "==", status))
                     .limit(_ASKS_SCAN_CAP))
        else:
            query = (col.order_by("created_at", direction=firestore.Query.DESCENDING)
                     .limit(limit))
        docs = query.stream(timeout=_ASKS_IO_TIMEOUT_S)
        rows = [(doc.to_dict() or {}) | {"id": doc.id} for doc in docs]
    except Exception:
        logger.warning("could not read the asks inbox", exc_info=True)
        return None
    if status and len(rows) >= _ASKS_SCAN_CAP:
        logger.warning("asks: %s+ rows in status %r; the filtered read is capped and "
                       "reports failure rather than a wrong page", _ASKS_SCAN_CAP, status)
        return None
    rows.sort(key=_ask_sort_key, reverse=True)
    return rows[:limit]


def count_asks(status: str) -> int | None:
    """How many asks sit in ``status`` — server-side, so the number is right
    even when the listing is capped. ``None`` when it could not be read."""
    try:
        result = (
            _db()
            .collection(ASKS_COLLECTION)
            .where(filter=firestore.FieldFilter("status", "==", status))
            .count()
            .get(timeout=_ASKS_IO_TIMEOUT_S)
        )
        return int(result[0][0].value) if result and result[0] else 0
    except Exception:
        logger.warning("could not count asks", exc_info=True)
        return None


def set_ask_status(ask_id: str, status: str) -> Optional[dict[str, Any]]:
    """Move one ask to ``status`` and return it as it now stands. ``None`` when
    no such ask exists; a failed read or write raises."""
    if status not in ASK_STATUSES:
        raise ValueError(f"unknown ask status: {status!r}")
    ref = _db().collection(ASKS_COLLECTION).document(ask_id)
    snap = ref.get(timeout=_ASKS_IO_TIMEOUT_S)
    if not snap.exists:
        return None
    patch = {"status": status, "updated_at": _now()}
    ref.update(patch, timeout=_ASKS_IO_TIMEOUT_S)
    return (snap.to_dict() or {}) | {"id": snap.id} | patch


# NOTE: The chat-agent "conversations" collection lost its last writer when the
# V1 chat rail was removed; its accessors are gone too. The collection name
# stays in TELEMETRY_COLLECTIONS so the admin purge can still clear old docs.


# --------------------------------------------------------------------------- #
# Analytics (creative request events)
# --------------------------------------------------------------------------- #

def log_usage_event(
    user_id: str,
    email: str,
    agent_id: str,
    category: str,
    action: str,
    *,
    count: int = 1,
    brand: Optional[str] = None,
    engine: Optional[str] = None,
) -> None:
    """Record one usage event for the per-user Home dashboard + admin analytics.

    ``action`` is "session" (a run/conversation was started — the per-agent tile
    count) or "generate" (creatives were produced — ``count`` is how many). One
    document per event keeps the model flexible; the dashboard reads a per-user,
    date-windowed slice and aggregates in Python. Logging must never break the
    request it accompanies, so Firestore errors are swallowed.
    """
    now = datetime.now(timezone.utc)
    event_id = uuid.uuid4().hex
    try:
        _db().collection("creative_events").document(event_id).set(
            {
                "user_id": user_id,
                "email": email,
                "agent_id": agent_id,
                "category": category,
                "action": action,
                "count": int(count),
                "brand": brand,
                "engine": engine,
                "created_at": now.isoformat(),
                "day": now.strftime("%Y-%m-%d"),
                "year_month": now.strftime("%Y-%m"),
            }
        )
    except Exception:  # analytics is best-effort — never fail the user's action
        pass


def list_creative_events(limit: int = 5000) -> list[dict[str, Any]]:
    docs = _db().collection("creative_events").limit(limit).stream()
    return [doc.to_dict() for doc in docs]


# --------------------------------------------------------------------------- #
# Run tracking — Table 1 (per-agent) + Table 2 (master "runs")
# --------------------------------------------------------------------------- #
# Two complementary records the admin Database panel renders:
#   Table 1  agent_runs__<agent_id>  — one row per run for THAT agent, carrying
#            the per-stage status (A/B/C/D…) and a creative summary. A new
#            collection is created automatically the first time a new agent runs.
#   Table 2  runs                    — one master row per run across ALL agents:
#            overall run status, brand, summary and the produced assets.
# Both rows share the run id and are updated as the run progresses. All writes
# are best-effort so tracking never breaks a generation.

# Status slots for Table 1 (GD uses A–D; longer pipelines extend into e/f/…).
STAGE_SLOTS = ("a", "b", "c", "d", "e", "f", "g", "h")

# Superseded telemetry the admin "purge" clears. Operational collections
# (users, app_config, brands, creatives, gd_runs, reference_creatives) are never
# touched here.
TELEMETRY_COLLECTIONS = ("creative_events", "sessions", "requests", "conversations")


def new_session_id() -> str:
    """A fresh session id, baked into the JWT at login and referenced by runs."""
    return uuid.uuid4().hex


def agent_runs_collection(agent_id: str) -> str:
    """Table-1 collection name for an agent (one collection per agent)."""
    return f"agent_runs__{agent_id}"


def list_agent_run_collections() -> list[str] | None:
    """Discover the per-agent Table-1 collections that currently exist.

    Returns ``[]`` when the database genuinely holds none, or ``None`` when the
    listing could not be read (Firestore unreachable/unconfigured) — same
    contract as :func:`count_collection`, so "couldn't connect" is never
    disguised as "there are no agent tables".
    """
    try:
        return sorted(c.id for c in _db().collections() if c.id.startswith("agent_runs__"))
    except Exception:
        logger.warning("could not list agent_runs__ collections", exc_info=True)
        return None


def start_run(
    *,
    run_id: str,
    agent_id: str,
    agent_name: str,
    user_id: str,
    user: str,
    session_id: str = "",
    timezone: str = "UTC",
    brand: Optional[str] = None,
    brand_id: Optional[str] = None,
    stages: Optional[list[str]] = None,
) -> None:
    """Create the Table-1 (per-agent) and Table-2 (master) rows for a new run."""
    now = _now()
    stages = stages or []
    status = {STAGE_SLOTS[i]: "pending" for i in range(min(len(stages), len(STAGE_SLOTS)))}
    base = {
        "run_id": run_id,
        "date": now[:10],
        # The same calendar keys ``run_tracking.record_activity`` stamps, so
        # both kinds of row can be bucketed alike (team usage reads either).
        "day": now[:10],
        "year_month": now[:7],
        "timezone": timezone,
        "created_at": now,
        "session_id": session_id,
        "user_id": user_id,
        "user": user,
        "agent_id": agent_id,
        "agent_name": agent_name,
        "brand": brand,
        "brand_id": brand_id,
        "updated_at": now,
    }
    try:
        _db().collection(agent_runs_collection(agent_id)).document(run_id).set(
            {**base, "stages": stages, "status": status, "creative_summary": ""}
        )
    except Exception:
        pass
    try:
        _db().collection("runs").document(run_id).set(
            {**base, "run_status": "in_progress", "run_summary": "", "assets": []}
        )
    except Exception:
        pass


def update_run(
    *,
    run_id: str,
    agent_id: str,
    stage_index: Optional[int] = None,
    stage_status: Optional[str] = None,
    asset: Optional[dict[str, Any]] = None,
    summary: Optional[str] = None,
    run_status: Optional[str] = None,
) -> None:
    """Advance a run: set one stage's status (Table 1) and append an asset / set
    the overall status + summary (Table 2)."""
    now = _now()
    slot = (
        STAGE_SLOTS[stage_index]
        if stage_index is not None and 0 <= stage_index < len(STAGE_SLOTS)
        else None
    )
    try:
        upd: dict[str, Any] = {"updated_at": now}
        if slot and stage_status:
            upd[f"status.{slot}"] = stage_status
        if summary is not None:
            upd["creative_summary"] = summary
        _db().collection(agent_runs_collection(agent_id)).document(run_id).update(upd)
    except Exception:
        pass
    try:
        upd2: dict[str, Any] = {"updated_at": now}
        if run_status:
            upd2["run_status"] = run_status
        if summary is not None:
            upd2["run_summary"] = summary
        if asset:
            upd2["assets"] = firestore.ArrayUnion([asset])
        _db().collection("runs").document(run_id).update(upd2)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# Image library (admin-only gallery of completed Graphics Designer runs)
# --------------------------------------------------------------------------- #
# One document per COMPLETED run (doc id = run id, so a re-approved Stage 4
# simply refreshes the same entry). The final creative's bytes live in GCS
# (``generated/gallery/…``); this collection stores only the pointer + context
# the admin gallery renders. Writes are best-effort — archiving must never
# break the user's approval request.

def upsert_gallery_image(item: dict[str, Any]) -> None:
    """Create/refresh the image-library entry for a completed run."""
    run_id = str(item.get("run_id") or "")
    if not run_id:
        return
    try:
        _db().collection("image_library").document(run_id).set(
            {**item, "updated_at": _now()}, merge=True
        )
    except Exception:  # archiving is best-effort — never fail the approval
        pass


def list_gallery_images(limit: int = 200) -> list[dict[str, Any]] | None:
    """Image-library entries, newest completion first.

    ``[]`` means the library is genuinely empty; ``None`` means the read failed
    (see :func:`count_collection` for why the two are kept apart)."""
    try:
        docs = (
            _db()
            .collection("image_library")
            .order_by("completed_at", direction=firestore.Query.DESCENDING)
            .limit(limit)
            .stream()
        )
        return [doc.to_dict() | {"id": doc.id} for doc in docs]
    except Exception:
        logger.warning("could not read the image library", exc_info=True)
        return None


def get_gallery_image(run_id: str) -> Optional[dict[str, Any]]:
    try:
        doc = _db().collection("image_library").document(run_id).get()
        return (doc.to_dict() | {"id": doc.id}) if doc.exists else None
    except Exception:
        return None


def purge_telemetry() -> dict[str, int]:
    """Delete the superseded telemetry collections (Tables 1/2 replace them).
    Operational collections are never touched. Returns {collection: deleted}
    (-1 on error)."""
    result: dict[str, int] = {}
    for name in TELEMETRY_COLLECTIONS:
        try:
            result[name] = _delete_collection(name)
        except Exception:
            result[name] = -1
    return result


def list_usage_events(
    user_id: Optional[str], since_iso: str, limit: int = 10000
) -> list[dict[str, Any]] | None:
    """Usage events at/after ``since_iso``. Pass ``user_id`` for one user's data
    (the per-user dashboard) or ``None`` for everyone (creator all-users view).

    The ``user_id``-filtered query needs a composite index on
    ``(user_id ASC, created_at ASC)`` — Firestore prints a one-click link to
    create it the first time the query runs.
    """
    try:
        col = _db().collection("creative_events")
        query = col.where(
            filter=firestore.FieldFilter("created_at", ">=", since_iso)
        )
        if user_id is not None:
            query = col.where(
                filter=firestore.FieldFilter("user_id", "==", user_id)
            ).where(filter=firestore.FieldFilter("created_at", ">=", since_iso))
        return [doc.to_dict() for doc in query.limit(limit).stream()]
    except Exception:
        # ``[]`` here rendered a Firestore outage (or a missing composite index)
        # as "you did nothing this week". ``None`` = could not read; the caller
        # answers honestly. Same contract as :func:`count_collection`.
        logger.warning("could not read usage events", exc_info=True)
        return None


# --------------------------------------------------------------------------- #
# The record — one caller's runs across every agent
# --------------------------------------------------------------------------- #
# ``runs`` is written by two shapes of the same trail (see run_tracking): an
# append-only row per unit of work, and one row per Graphics Designer run
# updated in place. Both carry ``user_id``, so the record reads the same way for
# either. The admin Database panel browses this collection raw; this pair is the
# *product* read — scoped to the caller, newest first.

def count_runs_for_user(user_id: str) -> int | None:
    """How many runs this caller has ever filed.

    ``None`` when the count could not be read — same contract as
    :func:`count_collection`, so the console can say "we never found out"
    instead of printing a zero that reads as "you have never run anything".
    """
    if not user_id:
        return 0
    try:
        result = (
            _db()
            .collection("runs")
            .where(filter=firestore.FieldFilter("user_id", "==", user_id))
            .count()
            .get()
        )
        return int(result[0][0].value) if result and result[0] else 0
    except Exception:
        logger.warning("could not count runs for a user", exc_info=True)
        return None


#: Ceiling on any single ``runs`` read made for the team-usage panel. Firestore
#: retries transient faults on its own; what it will not do unasked is stop
#: waiting, and the Home panel must not hang on a reportee's row.
_RUNS_READ_TIMEOUT_S = 20.0

#: Fields the team-usage panel needs per row. Projected so a reportee's month
#: of rows (one per unit of work) travels as a few bytes each, not the full
#: task text and summary.
TEAM_RUN_FIELDS: tuple[str, ...] = ("agent_id", "day", "date", "year_month", "created_at")

#: Ceiling on one user's projected rows in a team-usage read. Far above any
#: real account today; hitting it means the figure would be a floor, not a
#: count, so the read reports failure rather than a number that is quietly
#: short.
_TEAM_ROWS_CAP = 10000


def run_row_month(row: dict[str, Any]) -> str:
    """The ``YYYY-MM`` a ``runs`` row belongs to.

    Two writers fill the collection: ``run_tracking.record_activity`` stamps
    ``year_month``/``day``; ``create_run`` (the staged GD / Blog / Creative
    runs — most of what people actually do) historically stamped only ``date``
    and ``created_at``. Reading the month off whichever field a row carries is
    what makes both kinds count; filtering on ``year_month`` alone counted
    nearly nothing (2026-10-08).
    """
    ym = str(row.get("year_month") or "")
    if len(ym) == 7:
        return ym
    return str(row.get("date") or row.get("day") or row.get("created_at") or "")[:7]


def _is_transient_read_failure(exc: BaseException) -> bool:
    """A deadline or availability fault from the Firestore transport — the kind
    that clears on its own — as opposed to a bad query, which does not."""
    try:
        from google.api_core import exceptions as gexc
    except Exception:  # noqa: BLE001
        return False
    return isinstance(exc, (gexc.DeadlineExceeded, gexc.ServiceUnavailable, gexc.Aborted))


def _user_run_rows(user_id: str, fields: tuple[str, ...]) -> list[dict[str, Any]] | None:
    """Every row one user filed, projected to ``fields`` — one equality filter,
    no ``order_by`` (the ``(user_id, created_at DESC)`` index is not built in
    production) and no second filter (rows disagree on which date field they
    carry, see :func:`run_row_month`). ``None`` on a failed read or when the
    cap is hit; ``[]`` when the user filed nothing."""
    if not user_id:
        return []
    want = list(dict.fromkeys([*fields, "date", "year_month", "created_at"]))
    rows: list[dict[str, Any]] | None = None
    # The first streams on a cold Cloud Run instance have timed out at the gRPC
    # layer (DeadlineExceeded, 2026-10-08, eight at once on a fresh revision)
    # and then answered in under a second. One retry covers that; a second
    # failure is reported as a failed read, never as an empty one.
    for attempt in (1, 2):
        try:
            query = (
                _db().collection("runs")
                .where(filter=firestore.FieldFilter("user_id", "==", user_id))
                .select(want)
                .limit(_TEAM_ROWS_CAP)
            )
            rows = [doc.to_dict() or {} for doc in query.stream(timeout=_RUNS_READ_TIMEOUT_S)]
            break
        except Exception as exc:  # noqa: BLE001 — classified below
            if attempt == 1 and _is_transient_read_failure(exc):
                logger.warning("runs: a user's read timed out on a cold channel; retrying once")
                continue
            logger.warning("could not read a user's runs", exc_info=True)
            return None
    if rows is None:
        return None
    if len(rows) >= _TEAM_ROWS_CAP:
        logger.warning("runs: a user has %s+ rows; the team-usage read is capped "
                       "and reports failure rather than a short count", _TEAM_ROWS_CAP)
        return None
    return rows


def list_runs_for_user_months(
    user_id: str, year_months: list[str], fields: tuple[str, ...] = TEAM_RUN_FIELDS
) -> list[dict[str, Any]] | None:
    """One user's rows for the given ``YYYY-MM`` months, projected to ``fields``.

    ``None`` means the read failed; ``[]`` means the user filed nothing in
    those months. Same contract as :func:`count_runs_for_user`.
    """
    rows = _user_run_rows(user_id, fields)
    if rows is None:
        return None
    wanted = set(year_months)
    return [r for r in rows if run_row_month(r) in wanted]


def run_row_day(row: dict[str, Any], tz: Any = None) -> str:
    """The ``YYYY-MM-DD`` a ``runs`` row belongs to, on ``tz``'s calendar.

    ``created_at`` (UTC ISO, both writers stamp it) is converted when it
    parses; otherwise the stamped ``day`` / ``date`` (UTC) is used as is.
    """
    created = str(row.get("created_at") or "")
    if created:
        try:
            when = datetime.fromisoformat(created)
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            return when.astimezone(tz or timezone.utc).date().isoformat()
        except ValueError:
            pass
    return str(row.get("day") or row.get("date") or "")[:10]


def run_rollup_for_user(user_id: str, tz: Any = None) -> dict[str, Any] | None:
    """One user's rows rolled up two ways from ONE projected read:
    ``by_month`` — ``{"2026-10": {"a1": 12, "a2": 3}}`` (the rows' own UTC
    month, see :func:`run_row_month`) — and ``by_day`` — ``{"2026-10-07": 4}``
    on ``tz``'s calendar.

    ``None`` when the read failed, never an empty rollup that would read as
    "did nothing". A row without an agent counts as "unknown".
    """
    if not user_id:
        return {"by_month": {}, "by_day": {}}
    rows = _user_run_rows(user_id, ("date", "day", "agent_id"))
    if rows is None:
        return None
    by_month: dict[str, dict[str, int]] = {}
    by_day: dict[str, int] = {}
    for r in rows:
        ym = run_row_month(r)
        if ym:
            agent = str(r.get("agent_id") or "unknown")
            month = by_month.setdefault(ym, {})
            month[agent] = month.get(agent, 0) + 1
        day = run_row_day(r, tz)
        if day:
            by_day[day] = by_day.get(day, 0) + 1
    return {"by_month": by_month, "by_day": by_day}


def runs_for_user_by_month_and_agent(user_id: str) -> dict[str, dict[str, int]] | None:
    """One user's rows, per ``YYYY-MM`` and per agent — one read per user.

    ``{"2026-10": {"a1": 12, "a2": 3}}``. ``None`` when the read failed, never
    an empty map that would read as "did nothing". A month absent from the
    map is a month with no rows; a row without an agent counts as "unknown".
    """
    rollup = run_rollup_for_user(user_id)
    return None if rollup is None else rollup["by_month"]


def count_runs_for_user_by_month(user_id: str) -> dict[str, int] | None:
    """How many rows one user filed, per ``YYYY-MM`` — one read per user.

    ``None`` when the read failed, never a zero map that would read as "did
    nothing". A month absent from the map is a month with no rows.
    """
    by_agent = runs_for_user_by_month_and_agent(user_id)
    if by_agent is None:
        return None
    return {ym: sum(agents.values()) for ym, agents in by_agent.items()}


#: How many of one caller's rows the unordered fallback will pull before it
#: gives up on being complete. Well above today's whole-collection size, and low
#: enough that a runaway agent cannot turn one page load into a full scan.
_RUNS_SCAN_CAP = 3000

#: When the ordered read was last refused for want of an index, as a monotonic
#: clock reading. Firestore rejects the query *before* running it, so an
#: un-memoised fallback pays a guaranteed failed round-trip on every single page
#: load — measured at ~1s of the 2.3s this endpoint took. Remembering the
#: refusal skips it; re-trying after the interval means creating the index
#: brings the fast path back without a redeploy.
_runs_index_missing_at: float | None = None
_RUNS_INDEX_RETRY_SECONDS = 600.0


def list_runs_for_user(user_id: str, limit: int = 200) -> list[dict[str, Any]] | None:
    """This caller's runs, newest first.

    The ordered form needs a composite index on ``(user_id ASC, created_at
    DESC)``. Until that index exists Firestore refuses the query outright, and
    refusing to show anybody their own record because an index is missing is a
    worse answer than reading the rows and sorting them here — so a refused
    ordered query falls back to an unordered read of the same filter, sorted in
    process. The fallback is capped and logs loudly, because it stops being
    acceptable the moment one caller has more runs than the cap.

    ``None`` means the read itself failed. ``[]`` means this caller has no runs.
    """
    global _runs_index_missing_at
    if not user_id:
        return []
    col = _db().collection("runs")
    scoped = col.where(filter=firestore.FieldFilter("user_id", "==", user_id))

    now = time.monotonic()
    index_known_missing = (
        _runs_index_missing_at is not None
        and (now - _runs_index_missing_at) < _RUNS_INDEX_RETRY_SECONDS
    )
    if not index_known_missing:
        try:
            docs = scoped.order_by(
                "created_at", direction=firestore.Query.DESCENDING
            ).limit(limit).stream()
            rows = [doc.to_dict() | {"id": doc.id} for doc in docs]
            _runs_index_missing_at = None
            return rows
        except Exception:
            _runs_index_missing_at = now
            logger.warning(
                "runs: the ordered read was refused — create the composite index "
                "(user_id ASC, created_at DESC) on `runs`. Sorting in process "
                "meanwhile; not retrying the ordered read for %ss.",
                int(_RUNS_INDEX_RETRY_SECONDS),
                exc_info=True,
            )

    try:
        rows = [doc.to_dict() | {"id": doc.id} for doc in scoped.limit(_RUNS_SCAN_CAP).stream()]
    except Exception:
        logger.warning("could not read the runs record", exc_info=True)
        return None
    rows.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
    return rows[:limit]


# --- keyset pages: the filter in the query, never read-500-then-filter ------
# ``list_runs_for_user`` reads a caller's newest rows and the router used to
# filter THAT by agent. Cron files ~220 rows a day, so a 500-row window held
# about two days of anybody's activity, and an agent the caller used last month
# simply had no rows on the page. A page here asks Firestore for exactly the
# rows that match — by user, by agent, both or neither — newest first, and
# resumes from an opaque cursor.
#
# Index map (all in ``firestore.indexes.json``; ``__name__`` DESC is implicit):
#   user_id ==            + created_at DESC   (user_id, created_at DESC)  READY
#   user_id == agent_id == + created_at DESC  (user_id, agent_id, created_at DESC)
#   agent_id ==           + created_at DESC   (agent_id, created_at DESC)
#   (no filter)           + created_at DESC   single-field, automatic
#
# Unlike ``list_runs_for_user`` there is NO unordered fallback. A missing index
# raises :class:`RunsIndexMissing` and the route answers 503 with a stable code:
# an unordered read capped at N rows is exactly the partial-window answer this
# exists to retire, and a silent empty list would read as "never ran".

#: Most rows one page may request. The router asks for ``limit + 1`` to learn
#: whether another page exists, so this bounds a request's reads.
RUNS_PAGE_MAX = 501

#: The fields a run row needs to be listed (``runs._shape``) — projected so a
#: page does not ship each row's usage block, session id and timezone.
RUN_LIST_FIELDS: tuple[str, ...] = (
    "id", "run_id", "user_id", "user", "agent_id", "agent_name", "brand", "brand_id",
    "action", "task", "run_summary", "creative_summary", "status", "run_status",
    "created_at", "updated_at", "day", "date", "assets",
)

#: A ``runs`` doc id as a cursor may carry it. Ids come from several writers
#: (trail event ids, staged GD/Blog run ids), so this is Firestore's own rule —
#: one path segment — rather than any one writer's alphabet.
_RUN_CURSOR_ID_RE = re.compile(r"^[^/]{1,512}$")


class RunsIndexMissing(RuntimeError):
    """Firestore refused an ordered ``runs`` page because the composite index
    it needs is not built yet (or is still building). ``needed`` names it."""

    def __init__(self, needed: str) -> None:
        super().__init__(f"runs: composite index missing: {needed}")
        self.needed = needed


def runs_index_needed(*, by_user: bool, by_agent: bool) -> str:
    """The composite a page shaped like this needs, in words an operator can
    paste into ``gcloud firestore indexes composite create``."""
    if by_user and by_agent:
        return "runs (user_id ASC, agent_id ASC, created_at DESC)"
    if by_agent:
        return "runs (agent_id ASC, created_at DESC)"
    if by_user:
        return "runs (user_id ASC, created_at DESC)"
    return "runs (created_at DESC) single-field (automatic)"


def encode_runs_cursor(created_at: str, run_id: str) -> str:
    raw = json.dumps([str(created_at or ""), str(run_id or "")])
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")


def decode_runs_cursor(cursor: str) -> tuple[str, str]:
    """``(created_at, doc id)`` from an opaque page cursor. ``ValueError`` when
    it is not one this module minted — the route answers 422."""
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode("utf-8")
        created_at, run_id = json.loads(raw)
    except Exception as exc:
        raise ValueError("bad cursor") from exc
    if (not isinstance(created_at, str) or not isinstance(run_id, str)
            or not _RUN_CURSOR_ID_RE.match(run_id) or len(created_at) > 64):
        raise ValueError("bad cursor")
    return created_at, run_id


def _is_missing_index(exc: BaseException) -> bool:
    return isinstance(exc, gexc.FailedPrecondition) and "index" in str(exc).lower()


def list_runs_page(
    *,
    user_id: str | None,
    agent_id: str | None,
    size: int,
    after: tuple[str, str] | None = None,
) -> tuple[list[dict[str, Any]], bool] | None:
    """Up to ``size`` ``runs`` rows, newest first, filtered IN THE QUERY.

    ``user_id=None`` reads every user's rows (``cron`` included) — the admin
    team view; the caller decides who may ask for that. ``agent_id=None`` reads
    every agent. ``after`` is a decoded cursor: the page resumes strictly after
    that ``(created_at, doc id)``.

    Returns ``(rows, more)`` — ``more`` is whether at least one further row
    exists. ``None`` means the read failed. Raises :class:`RunsIndexMissing`
    when Firestore refuses the ordering for want of its index. Cost: ``size +
    1`` document reads, one round trip (one retry on a cold-channel timeout).
    """
    size = max(1, min(int(size), RUNS_PAGE_MAX - 1))
    if user_id is not None and not user_id:
        return [], False
    doc_id = "__name__"  # FieldPath.document_id(); a str cursor value becomes a doc reference

    def _query():
        query = _db().collection("runs")
        if user_id is not None:
            query = query.where(filter=firestore.FieldFilter("user_id", "==", user_id))
        if agent_id is not None:
            query = query.where(filter=firestore.FieldFilter("agent_id", "==", agent_id))
        query = (query.order_by("created_at", direction=firestore.Query.DESCENDING)
                 .order_by(doc_id, direction=firestore.Query.DESCENDING))
        if after:
            query = query.start_after({"created_at": after[0], doc_id: after[1]})
        return query.select(list(RUN_LIST_FIELDS)).limit(size + 1)

    for attempt in (1, 2):
        try:
            rows = [(doc.to_dict() or {}) | {"id": doc.id}
                    for doc in _query().stream(timeout=_RUNS_READ_TIMEOUT_S)]
            return rows[:size], len(rows) > size
        except Exception as exc:  # noqa: BLE001 — classified below
            if _is_missing_index(exc):
                needed = runs_index_needed(by_user=user_id is not None,
                                           by_agent=agent_id is not None)
                # The exception text carries the console's one-click link
                # (project id included): it goes to the log, never to a client.
                logger.error("runs: page refused for want of the composite index %s — "
                             "build it (firestore.indexes.json): %s", needed, exc)
                raise RunsIndexMissing(needed) from exc
            if attempt == 1 and _is_transient_read_failure(exc):
                logger.warning("runs: a page read timed out on a cold channel; retrying once")
                continue
            logger.warning("could not read a runs page", exc_info=True)
            return None
    return None  # pragma: no cover — the loop always returns


# --------------------------------------------------------------------------- #
# Admin database viewer (read-only inspection of raw collections)
# --------------------------------------------------------------------------- #
# A whitelist the admin "Database" panel may read so the team can *see* the data
# really living in Firestore (visual proof), without needing GCP console access.
# Order here is the order shown in the UI; anything not listed is unreachable.

VIEWABLE_COLLECTIONS: list[dict[str, str]] = [
    {"name": "runs", "label": "Runs (all agents)",
     "description": "Master table: one row per run across every agent — status, brand, summary, assets."},
    {"name": "users", "label": "Users",
     "description": "Registered application accounts (Google sign-in)."},
    {"name": "brands", "label": "Brands",
     "description": "Brand profiles and their metadata."},
    {"name": "creatives", "label": "Creatives",
     "description": "Generated & ingested assets (stores GCS links, not bytes)."},
    {"name": "gd_runs", "label": "Designer runs",
     "description": "Graphics Designer run manifests / live state (cloud storage mode)."},
    {"name": "reference_creatives", "label": "Reference uploads",
     "description": "User-uploaded reference material."},
    {"name": "image_library", "label": "Image library",
     "description": "Final creatives of completed Graphics Designer runs (admin gallery)."},
    {"name": "app_config", "label": "App config",
     "description": "Runtime settings (single global document; secrets masked)."},
]
# Per-agent Table-1 collections (``agent_runs__<id>``) are created on demand and
# discovered dynamically by the viewer — see ``list_agent_run_collections``.
# NOTE: "conversations" is deliberately NOT viewable — chat history is private to
# each user and must not be browsable. The superseded telemetry collections
# (creative_events, sessions, requests) are likewise dropped from the viewer.

_VIEWABLE_NAMES = {c["name"] for c in VIEWABLE_COLLECTIONS}


def is_viewable_collection(name: str) -> bool:
    """Whether ``name`` is on the admin-viewer whitelist (incl. per-agent run tables)."""
    return name in _VIEWABLE_NAMES or name.startswith("agent_runs__")


def count_collection(name: str) -> int | None:
    """Total document count for a collection (server-side aggregation).

    Returns 0 for a genuinely empty collection, or ``None`` when the count could
    not be read (Firestore unreachable/unconfigured). The viewer relies on this
    distinction so "can't connect" is never disguised as "empty".
    """
    try:
        result = _db().collection(name).count().get()
        return int(result[0][0].value) if result and result[0] else 0
    except Exception:
        return None


def list_collection_documents(name: str, limit: int = 50) -> list[dict[str, Any]]:
    """Return up to ``limit`` raw documents from a collection, each carrying its
    document id under ``id``. The caller is responsible for sanitising values."""
    docs = _db().collection(name).limit(limit).stream()
    return [doc.to_dict() | {"id": doc.id} for doc in docs]


# --------------------------------------------------------------------------- #
# App config (admin-editable runtime settings — single document)
# --------------------------------------------------------------------------- #
# A single ``app_config/global`` doc holds admin-set overrides for sensitive
# runtime config (the OpenRouter key + model ids). It lets the Super Admin manage
# these from the UI instead of Cloud Run env vars. Read through a short cache so
# the hot path (every LLM/image call) doesn't hit Firestore each time; writes
# invalidate it. Firestore failures fall back to {} so the app still boots off
# the environment.

_APP_CONFIG_TTL_SECONDS = 30.0
_app_config_cache: tuple[float, dict[str, Any]] | None = None


def get_app_config(*, use_cache: bool = True) -> dict[str, Any]:
    global _app_config_cache
    if (
        use_cache
        and _app_config_cache
        and (time.monotonic() - _app_config_cache[0]) < _APP_CONFIG_TTL_SECONDS
    ):
        return _app_config_cache[1]
    try:
        doc = _db().collection("app_config").document("global").get()
        data = doc.to_dict() if doc.exists else {}
    except Exception:  # Firestore unavailable/unconfigured — fall back to env.
        data = {}
    data = data or {}
    _app_config_cache = (time.monotonic(), data)
    return data


def set_app_config(patch: dict[str, Any]) -> dict[str, Any]:
    """Merge a patch into the global app-config doc and return the fresh state."""
    global _app_config_cache
    _db().collection("app_config").document("global").set(
        {**patch, "updated_at": _now()}, merge=True
    )
    _app_config_cache = None
    return get_app_config(use_cache=False)


def set_agent_config(agent_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    """Set per-agent model overrides under ``agents.{agent_id}`` and return the
    fresh global config.

    The merge is done explicitly in Python (read → merge → write the whole
    ``agents`` map) rather than relying on Firestore's nested-merge semantics, so
    the behaviour is identical whether or not Firestore is reachable in tests. An
    empty-string value clears that field's override so it reverts to the global /
    environment default.
    """
    current = get_app_config(use_cache=False)
    agents: dict[str, Any] = dict(current.get("agents") or {})
    agent_cfg: dict[str, Any] = dict(agents.get(agent_id) or {})
    for field, value in patch.items():
        if value == "" or value is None:
            agent_cfg.pop(field, None)
        else:
            agent_cfg[field] = value
    agents[agent_id] = agent_cfg
    return set_app_config({"agents": agents})


# --------------------------------------------------------------------------- #
# SEO Analyst (a2) — one Search Console grant per brand
# --------------------------------------------------------------------------- #
# ``seo_gsc_grants/{brand_id}`` holds the brand's Search Console connection:
# the property it reads, the refresh token SEALED by ``seo_geo_agent.gsc_oauth``
# (nothing here ever receives plaintext from a new connect), and who connected
# it and when. One document per brand, so the SEO overview reads every brand's
# grant in ONE batched ``get_all`` — no query, no index.
#
# Before 2026-10-14 a grant was written by ``seo_geo_agent.state`` to
# ``seo_geo/gsc-auth-{brand_id}`` with the token in the clear. That flow never
# completed in any deployment, but the read still looks there as a fallback so
# a stray legacy grant is honoured rather than silently ignored, and every save
# or delete removes it — a plaintext copy does not outlive the next connect.

SEO_GSC_GRANTS = "seo_gsc_grants"
_SEO_LEGACY_COLLECTION = "seo_geo"
_SEO_LEGACY_PREFIX = "gsc-auth-"
#: Bounded on purpose: the overview is a page load, and a Firestore stall must
#: not hold a worker thread for the client library's default minute.
_GSC_GRANTS_TIMEOUT_S = 15.0


def _legacy_gsc_ref(brand_id: str):
    return _db().collection(_SEO_LEGACY_COLLECTION).document(f"{_SEO_LEGACY_PREFIX}{brand_id}")


def get_gsc_grants(brand_ids: list[str]) -> dict[str, dict[str, Any]]:
    """``{brand_id: grant}`` for the brands that have one, in one round trip.

    A grant in ``seo_gsc_grants`` wins; a legacy ``seo_geo/gsc-auth-*`` doc is
    returned only when there is no current one, marked ``legacy: True`` so the
    caller knows its token is the plaintext ``refresh_token`` field."""
    ids = [b for b in dict.fromkeys(brand_ids) if b]
    if not ids:
        return {}
    current = _db().collection(SEO_GSC_GRANTS)
    refs = [current.document(b) for b in ids] + [_legacy_gsc_ref(b) for b in ids]
    found: dict[str, dict[str, Any]] = {}
    legacy: dict[str, dict[str, Any]] = {}
    for snap in _db().get_all(refs, timeout=_GSC_GRANTS_TIMEOUT_S):
        if not snap.exists:
            continue
        if snap.reference.parent.id == _SEO_LEGACY_COLLECTION:
            legacy[snap.id.removeprefix(_SEO_LEGACY_PREFIX)] = {
                **(snap.to_dict() or {}), "legacy": True,
            }
        else:
            found[snap.id] = snap.to_dict() or {}
    return {b: found.get(b) or legacy[b] for b in ids if b in found or b in legacy}


def save_gsc_grant(brand_id: str, grant: dict[str, Any]) -> None:
    """Replace the brand's grant with ``grant`` (already sealed by the caller)
    and drop any legacy plaintext copy, in one batch."""
    batch = _db().batch()
    batch.set(_db().collection(SEO_GSC_GRANTS).document(brand_id),
              {**grant, "brand_id": brand_id, "updated_at": _now()})
    batch.delete(_legacy_gsc_ref(brand_id))
    batch.commit(timeout=_GSC_GRANTS_TIMEOUT_S)


def delete_gsc_grant(brand_id: str) -> None:
    """Forget the brand's grant — current and legacy — in one batch."""
    batch = _db().batch()
    batch.delete(_db().collection(SEO_GSC_GRANTS).document(brand_id))
    batch.delete(_legacy_gsc_ref(brand_id))
    batch.commit(timeout=_GSC_GRANTS_TIMEOUT_S)


# --------------------------------------------------------------------------- #
# SEO Analyst (a2) — permanent rank + run history
# --------------------------------------------------------------------------- #
# ``seo_geo/ranks-{brand}`` keeps the last 12 rank snapshots and
# ``seo_geo/run-{brand}`` only the latest run, by design since 2026-07-22, so
# every sweep threw a day of history away. This is the permanent record beside
# them; both legacy docs stay as they are for their current readers.
#
#   seo_history/{brand_id}/rank_days/{YYYY-MM-DD}   one per brand per day
#   seo_history/{brand_id}/runs/{run_id}            one per run (cron or manual)
#
# Tenancy: the seo_geo brand id — the key every ``seo_geo`` doc uses
# (WORKSPACE_SHARED in the route ledger) — is the parent document's id AND a
# field on every record, and every function here takes it first. There is no
# way to name a history record without naming its brand. The parent
# ``seo_history/{brand_id}`` is never written; it exists only as a path.
#
# A rank day holds the LAST check of that day: a manual "track now" after the
# night sweep replaces that day's figures, it does not add a second row. A run
# record is written once, as the run produced it, and never edited — later
# re-folds of the Fix list (``insights.fold_site_review``) change the live
# ``run-{brand}`` doc only.
#
# Retention: kept indefinitely, no TTL. A rank day is ~2 KB and a run ~6-25 KB;
# at 12 brands and one sweep a night that is ~10 MB of rank days and ~70 MB of
# runs a year — cents a month — and the history is what the insights are built
# on. Revisit if the collection passes 1 GB.
#
# Indexes: none beyond Firestore's automatic single-field ones. Each read is
# a range on ``day`` inside ONE brand's subcollection, ordered by ``day``.

SEO_HISTORY = "seo_history"
SEO_RANK_DAYS = "rank_days"
SEO_RUNS = "runs"
SEO_HISTORY_SCHEMA = 1
#: Widest window one read may ask for (a year, leap-day inclusive).
SEO_HISTORY_MAX_DAYS = 366
#: Most run records one list returns, newest first.
SEO_RUN_LIST_LIMIT = 100
#: Fields a run list projects — the full run (to-dos, topics, GA) stays on the
#: record and is not shipped for a list.
SEO_RUN_LIST_FIELDS = (
    "run_id", "brand_id", "day", "recorded_at", "source", "trigger", "status",
    "degraded_reasons", "degraded", "summary", "insights", "todo_count",
    "todos_not_shown", "gsc_rows",
)
_SEO_HISTORY_TIMEOUT_S = 15.0
_SEO_BRAND_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,99}$")
_SEO_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SEO_RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,100}$")


def _seo_brand(brand_id: Any) -> str:
    if not isinstance(brand_id, str) or not _SEO_BRAND_ID_RE.fullmatch(brand_id):
        raise ValueError(f"not an SEO brand id: {brand_id!r}")
    return brand_id


def _seo_day(day: Any) -> str:
    if not isinstance(day, str) or not _SEO_DAY_RE.fullmatch(day):
        raise ValueError(f"not a YYYY-MM-DD day: {day!r}")
    datetime.strptime(day, "%Y-%m-%d")  # a real calendar date, not 2026-13-40
    return day


def _seo_history_col(brand_id: str, sub: str, db: Any = None):
    return ((db or _db()).collection(SEO_HISTORY).document(_seo_brand(brand_id))
            .collection(sub))


def seo_rank_day_doc(brand_id: str, day: str, ranks: dict[str, Any], *,
                     counts: dict[str, Any], suggested_competitors: list[str] | None = None,
                     checked_at: str | None = None, source: str = "live") -> dict[str, Any]:
    """The stored shape of one rank day — the one definition the live writer
    and the backfill share. ``ranks``: ``{keyword: {position, top}}`` as a
    rank snapshot takes it; ``counts``: its ``{tracked, top3, top10, unranked}``."""
    doc = {
        "brand_id": _seo_brand(brand_id),
        "day": _seo_day(day),
        "ranks": ranks or {},
        "counts": counts or {},
        "suggested_competitors": list(suggested_competitors or []),
        "checked_at": checked_at,
        "source": source,
        "schema": SEO_HISTORY_SCHEMA,
    }
    # same JSON round-trip the seo_geo docs get: no dates/sets/dataclasses
    return json.loads(json.dumps(doc, default=str))


def save_seo_rank_day(brand_id: str, day: str, ranks: dict[str, Any], *,
                      counts: dict[str, Any], suggested_competitors: list[str] | None = None) -> dict[str, Any]:
    """Record today's check as ``day``'s figures — replacing an earlier check
    of the same day (last check of the day wins). Returns the stored doc."""
    doc = seo_rank_day_doc(brand_id, day, ranks, counts=counts,
                           suggested_competitors=suggested_competitors, checked_at=_now())
    _seo_history_col(brand_id, SEO_RANK_DAYS).document(doc["day"]).set(
        doc, timeout=_SEO_HISTORY_TIMEOUT_S)
    return doc


def create_seo_rank_day(doc: dict[str, Any], *, db: Any = None) -> bool:
    """Write ``doc`` (from :func:`seo_rank_day_doc`) only if that day has no
    record yet. True when written, False when the day already existed — an
    existing day is never touched. ``db``: another database's client (the
    backfill writes to the database it is told to)."""
    ref = _seo_history_col(doc["brand_id"], SEO_RANK_DAYS, db).document(_seo_day(doc["day"]))
    try:
        ref.create(doc, timeout=_SEO_HISTORY_TIMEOUT_S)
    except gexc.AlreadyExists:
        return False
    return True


def new_seo_run_id(recorded_at: datetime | None = None) -> str:
    """Sortable and unique: ``20261208T033012Z-1a2b3c``."""
    moment = (recorded_at or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return f"{moment:%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:6]}"


def seo_run_doc(brand_id: str, run: dict[str, Any], *, run_id: str,
                recorded_at: str | None, source: str = "live") -> dict[str, Any]:
    """The stored shape of one run: the run as ``insights.run_brand`` saved it,
    plus its id, day, when it was recorded, and ``todo_count`` for lists."""
    if not isinstance(run_id, str) or not _SEO_RUN_ID_RE.fullmatch(run_id):
        raise ValueError(f"not an SEO run id: {run_id!r}")
    doc = {
        **(run or {}),
        "run_id": run_id,
        "brand_id": _seo_brand(brand_id),
        "day": _seo_day(str((run or {}).get("at") or "")),
        "recorded_at": recorded_at,
        "todo_count": len((run or {}).get("todos") or []),
        "source": source,
        "schema": SEO_HISTORY_SCHEMA,
    }
    return json.loads(json.dumps(doc, default=str))


def create_seo_run(doc: dict[str, Any], *, db: Any = None) -> bool:
    """Write one run record (from :func:`seo_run_doc`) if its id is new. True
    when written, False when that id already exists — never overwritten."""
    ref = _seo_history_col(doc["brand_id"], SEO_RUNS, db).document(doc["run_id"])
    try:
        ref.create(doc, timeout=_SEO_HISTORY_TIMEOUT_S)
    except gexc.AlreadyExists:
        return False
    return True


def record_seo_run(brand_id: str, run: dict[str, Any]) -> str:
    """Append ``run`` to the brand's run history; returns its ``run_id``.

    The id is ``run["run_id"]`` when the run already carries one (the live
    ``run-{brand}`` doc is saved with it, so a reader can tell whether the
    latest run is in history), else a fresh one."""
    now = datetime.now(timezone.utc)
    run_id = run.get("run_id") or new_seo_run_id(now)
    if not create_seo_run(seo_run_doc(brand_id, run, run_id=run_id, recorded_at=now.isoformat())):
        raise RuntimeError(f"SEO run {run_id} for {brand_id} is already recorded")
    return run_id


def seo_history_window(start: str, end: str) -> tuple[str, str]:
    """``(start, end)`` checked: real YYYY-MM-DD days, in order, at most
    :data:`SEO_HISTORY_MAX_DAYS` apart (inclusive). Raises ``ValueError``."""
    start, end = _seo_day(start), _seo_day(end)
    if start > end:
        raise ValueError(f"window starts after it ends: {start} > {end}")
    span = (datetime.strptime(end, "%Y-%m-%d") - datetime.strptime(start, "%Y-%m-%d")).days + 1
    if span > SEO_HISTORY_MAX_DAYS:
        raise ValueError(f"window is {span} days; at most {SEO_HISTORY_MAX_DAYS}")
    return start, end


def list_seo_rank_days(brand_id: str, start: str, end: str, *, db: Any = None) -> list[dict[str, Any]]:
    """Every stored rank day of the brand with ``start <= day <= end``, oldest
    first. One read per day returned (one when there are none)."""
    start, end = seo_history_window(start, end)
    query = (_seo_history_col(brand_id, SEO_RANK_DAYS, db)
             .where(filter=firestore.FieldFilter("day", ">=", start))
             .where(filter=firestore.FieldFilter("day", "<=", end))
             .order_by("day"))
    rows = [snap.to_dict() or {} for snap in query.stream(timeout=_SEO_HISTORY_TIMEOUT_S)]
    return [r for r in rows if r.get("brand_id") == brand_id]


def list_seo_runs(brand_id: str, start: str, end: str, *, limit: int = SEO_RUN_LIST_LIMIT,
                  db: Any = None) -> list[dict[str, Any]]:
    """The brand's run records with ``start <= day <= end``, newest first, at
    most ``limit``, projected to :data:`SEO_RUN_LIST_FIELDS`. One read per run
    returned (one when there are none). ``limit`` may be one past
    :data:`SEO_RUN_LIST_LIMIT`, so a caller can learn the window held more."""
    start, end = seo_history_window(start, end)
    limit = max(1, min(int(limit), SEO_RUN_LIST_LIMIT + 1))
    query = (_seo_history_col(brand_id, SEO_RUNS, db)
             .where(filter=firestore.FieldFilter("day", ">=", start))
             .where(filter=firestore.FieldFilter("day", "<=", end))
             .order_by("day", direction=firestore.Query.DESCENDING)
             .select(list(SEO_RUN_LIST_FIELDS))
             .limit(limit))
    rows = [snap.to_dict() or {} for snap in query.stream(timeout=_SEO_HISTORY_TIMEOUT_S)]
    rows = [r for r in rows if r.get("brand_id") == brand_id]
    rows.sort(key=lambda r: (str(r.get("day") or ""), str(r.get("recorded_at") or "")), reverse=True)
    return rows


# --------------------------------------------------------------------------- #
# Creative Agent runs (a1) — the generation claim
# --------------------------------------------------------------------------- #
# ``creative_runs/{run_id}`` is otherwise read and written whole by the agent's
# own store (``graphics_designer_agent.creative.runs``). The one write that
# must not race is STARTING a generation: two presses read "idle" and both pay
# for the images. That read-then-write happens here, in one transaction.

CREATIVE_RUNS = "creative_runs"


def claim_creative_run(
    run_id: str, *, user_id: str, may_claim: Callable[[dict[str, Any]], bool],
    patch: dict[str, Any],
) -> tuple[bool, Optional[dict[str, Any]]]:
    """Atomically claim ``creative_runs/{run_id}`` for one generation: read it
    and write ``patch`` inside ONE transaction, only when it is ``user_id``'s
    and ``may_claim(doc)`` says no other generation holds it (the freshness
    rule lives with the run store, ``creative.runs.generation_in_flight``).

    Returns ``(True, doc with patch applied)`` when claimed, ``(False, doc as
    read)`` when another generation holds it, ``(False, None)`` when the run is
    missing or not the caller's (indistinguishable on purpose). Firestore
    retries the function on contention; the loser re-reads and sees the
    winner's claim. Same transaction shape as :func:`take_inbox_lease`, with
    the same caveat: not emulator-tested; the offline tests pin the rule
    through the local-disk store."""
    ref = _db().collection(CREATIVE_RUNS).document(run_id)

    def _apply(txn) -> tuple[bool, Optional[dict[str, Any]]]:
        snap = ref.get(transaction=txn)
        if not snap.exists:
            return False, None
        current = snap.to_dict() or {}
        if str(current.get("user_id") or "") != str(user_id or "") or not user_id:
            return False, None
        if not may_claim(current):
            return False, current
        txn.update(ref, patch)
        return True, {**current, **patch}

    return _transact(_apply)


# --------------------------------------------------------------------------- #
# Inbox Triage (a12) — one connection document per user, one tracking
# document per message
# --------------------------------------------------------------------------- #
# ``inbox_triage/{user_id}`` is the record and the checkpoint for one person's
# Gmail connection: the sealed refresh token, the history checkpoint, the
# backfill cursor, the sheet reference and every number the panel shows
# (counters and a rolling day of fires). One document, keyed by the user id,
# so status is ONE read with no query and no index — and no doc id string is
# ever assembled anywhere but here.
#
# ``inbox_triage_messages/{user_id}__{message_id}`` tracks a message only for
# retries: a row the model could not read is written as ``needs_review`` and
# re-asked on later fires until ``retry_due`` goes false. Every read here is
# equality-only (``user_id ==``, ``retry_due ==``) on purpose: Firestore
# serves that from single-field indexes, so nothing in this section needs an
# entry in ``firestore.indexes.json``. No mail body is ever stored.
#
# ``inbox_triage_thread_index/{user_id}__{NN}`` (NN = 00..31) is the
# **thread index** (2026-12-01): the four tracking fields the Worktree reads
# (``thread_id``, ``kind``, ``received_at``, ``gone``) for EVERY tracking row
# of one user, spread over :data:`INBOX_THREAD_INDEX_SHARDS` documents by a
# hash of the message id. Before it, every Worktree rebuild streamed all of a
# user's tracking rows — 34,436 reads per rebuild for the largest inbox, most
# of the project's daily reads. Now a rebuild is 32 reads by id, whatever the
# history size. Access patterns:
#
#   * rebuild:  get_all of the user's 32 shard ids    (32 reads, no query)
#   * write:    every :func:`save_inbox_messages` batch also merges the
#               projected fields into the shards its rows hash to, IN THE
#               SAME BATCH — so a tracking row and its index entry commit
#               together or not at all (no read, no transaction needed:
#               merges of distinct keys commute)
#   * build:    the first rebuild after this shipped (or after a reconnect)
#               finds no complete index, streams the tracking rows once, and
#               MERGES them into the 32 shards (:func:`save_inbox_thread_index`)
#               — a merge, so a row some other fire wrote while the read ran
#               (one that overran its lease and still records its rows) is
#               kept, not erased. The caller holds the a12 lease.
#
# A shard counts only when it carries ``v`` == :data:`INBOX_THREAD_INDEX_VERSION`
# AND the ``epoch`` the reader asks for — both written ONLY by the full build.
# The epoch is the connection's ``gmail.connected_at``: a disconnect deletes
# the rows, and the next connect starts a new epoch, so an index written by a
# fire that was still running across a disconnect (or a shard re-created by
# its merge) is never mistaken for the new connection's. Doc ids are
# assembled only here.
#
# ``inbox_triage_routes/{user_id}__{NN}`` (NN = 00..31) holds the **routes**
# (2026-12-08, v2 slice S2): what the Sorter, a rule or the user decided
# about each conversation, sharded by a digest of the Gmail thread id. Read
# as 32 gets by id; written in a transaction that reads only the shards it
# touches, which is where a ``user`` decision is protected and where silent
# conversations are pruned. No query anywhere, so no composite index. See
# the block at :data:`INBOX_ROUTES` for the fields and the rules.
#
# ``inbox_chat/{user_id}`` (2026-12-09, chat P1) is her chat with the agent:
# the day's counts, the in-flight holds and the turns, one document read and
# written by id. See the block at :data:`INBOX_CHAT`.
#
# ``inbox_triage_system/model_breaker`` is the ONE document that is not per
# user: the global model breaker (2026-12-01). When OpenRouter refuses the
# a12 account itself (401/402/403), every user's fire would get the same
# answer, so one refusal pauses them all; the cron probes once per cool-off.
# A fixed doc id, read by id, so no query and no index. It holds a status
# code, a reason sentence and timestamps — never a key, never a user id.

INBOX_CONNECTIONS = "inbox_triage"
INBOX_MESSAGES = "inbox_triage_messages"
INBOX_SYSTEM = "inbox_triage_system"
_INBOX_MODEL_BREAKER_DOC = "model_breaker"

#: The three states :func:`inbox_model_breaker_state` answers.
MODEL_BREAKER_CLOSED = "closed"
MODEL_BREAKER_OPEN = "open"
MODEL_BREAKER_PROBE_DUE = "probe_due"


def get_inbox_connection(user_id: str) -> Optional[dict[str, Any]]:
    doc = _db().collection(INBOX_CONNECTIONS).document(user_id).get()
    return doc.to_dict() if doc.exists else None


def save_inbox_connection(
    user_id: str, patch: dict[str, Any], *, clear: tuple[str, ...] = ()
) -> dict[str, Any]:
    """Merge ``patch`` into the user's connection document and return the fresh
    state. Fields named in ``clear`` are deleted — that is how a disconnect
    removes the sealed token without the caller importing a Firestore sentinel.
    Firestore's merge is per key and nests, so callers write whole sub-maps
    (``gmail``, ``backfill``, ``last_poll``) rather than single leaves."""
    payload: dict[str, Any] = dict(patch)
    for field in clear:
        payload[field] = firestore.DELETE_FIELD
    payload["user_id"] = user_id
    payload["updated_at"] = _now()
    _db().collection(INBOX_CONNECTIONS).document(user_id).set(payload, merge=True)
    return get_inbox_connection(user_id) or {}


def delete_inbox_connection(user_id: str) -> None:
    _db().collection(INBOX_CONNECTIONS).document(user_id).delete()


def change_inbox_connection(
    user_id: str, change: Callable[[Optional[dict[str, Any]]], Optional[dict[str, Any]]],
) -> Optional[dict[str, Any]]:
    """Read ``inbox_triage/{user_id}`` and merge ``change(doc)`` into it in ONE
    transaction — for the panel's writes that depend on what is stored (her
    work tabs, the day's count of fresh suggestions), so a fire or a second
    tab writing in between is not overwritten by a stale read.

    ``change`` is handed the document as stored, ``None`` when there is none,
    and returns the patch to merge (whole sub-maps, as for
    :func:`save_inbox_connection`; a list is replaced whole) or ``None`` to
    write nothing. An exception it raises writes nothing and reaches the
    caller. Firestore re-runs it on contention, so it must not act on
    anything but its argument. Returns the document as it stands after,
    ``None`` when there is none. Same caveat as :func:`take_inbox_lease`:
    not emulator-tested; the offline tests drive it through the in-memory
    transaction."""
    _require_inbox_user(user_id)
    ref = _db().collection(INBOX_CONNECTIONS).document(user_id)

    def _apply(txn) -> bool:
        snaps = [snap for snap in txn.get_all([ref]) if snap.exists]
        patch = change((snaps[0].to_dict() or {}) if snaps else None)
        if not patch:
            return False
        txn.set(ref, {**patch, "user_id": user_id, "updated_at": _now()}, merge=True)
        return True

    _transact(_apply)
    return get_inbox_connection(user_id)


def list_connected_inbox_user_ids() -> list[str]:
    """User ids whose connection document says Gmail is connected — i.e. the
    documents that can hold a sealed token (a revoke or a disconnect clears
    the token and ``gmail.connected`` together). One equality filter on a map
    subfield: served by the automatic single-field index, no composite entry
    needed. The cron polls exactly these, and disconnects the ones whose user
    no longer has platform access."""
    query = _db().collection(INBOX_CONNECTIONS).where(
        filter=firestore.FieldFilter("gmail.connected", "==", True)
    )
    return [str((doc.to_dict() or {}).get("user_id") or doc.id) for doc in query.stream()]


#: The most revoked connections one report reads. A revoked connection is
#: rare and is ended by a reconnect or a disconnect, so this is a ceiling on
#: one query's cost, not a page size.
INBOX_REVOKED_REPORT_LIMIT = 200


def list_revoked_inbox_connections(limit: int = INBOX_REVOKED_REPORT_LIMIT) -> list[dict[str, Any]]:
    """``[{"user_id", "revoked_at"}]`` for connections whose Gmail grant was
    revoked and never reconnected: ``gmail.connected`` is ``False`` exactly
    there — a fire that finds the grant gone writes it with ``revoked_at``,
    a reconnect writes ``True``, and a disconnect removes the ``gmail`` map
    altogether, so a user who left on purpose does not match.

    The mirror of :func:`list_connected_inbox_user_ids`, which is why the
    cron cannot see these users: one equality filter on a map subfield, served
    by the automatic single-field index, bounded by ``limit``. Only the two
    fields are returned — never an address, a token or a sheet."""
    query = _db().collection(INBOX_CONNECTIONS).where(
        filter=firestore.FieldFilter("gmail.connected", "==", False)
    ).limit(int(limit))
    out: list[dict[str, Any]] = []
    for doc in query.stream():
        data = doc.to_dict() or {}
        out.append({
            "user_id": str(data.get("user_id") or doc.id),
            "revoked_at": (data.get("gmail") or {}).get("revoked_at"),
        })
    return out


def inbox_lease_free(current: Optional[dict[str, Any]], now: datetime) -> bool:
    """The lease rule, pure so the fake store in the a12 tests applies the SAME
    rule the transaction does: free when no document, no ``lease_until``, an
    unparseable one, or one at or before ``now``."""
    raw = (current or {}).get("lease_until")
    if not raw:
        return True
    try:
        until = datetime.fromisoformat(str(raw))
    except ValueError:
        return True
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    return until <= now


def inbox_lease_held_by(current: Optional[dict[str, Any]], owner: str, held: str) -> bool:
    """Is the lease still this fire's? Pure, like :func:`inbox_lease_free`, so
    the fake store applies the same rule: the fire's token is on it, AND the
    time on it is the one that fire last wrote (``held``, as stored).

    Both, because a lease can change hands without the token changing: a
    fire of a revision from before ``lease_owner`` existed takes the lease by
    writing the time alone. A document with no token is held by no fire that
    asks."""
    doc = current or {}
    return (
        bool(owner) and bool(held)
        and str(doc.get("lease_owner") or "") == owner
        and str(doc.get("lease_until") or "") == held
    )


def take_inbox_lease(
    user_id: str, *, now: datetime, until: datetime, owner: str = ""
) -> Optional[dict[str, Any]]:
    """Atomically take the fire lease on ``inbox_triage/{user_id}``: read and
    write ``lease_until`` inside ONE transaction, so two overlapping fires
    cannot both read "free" and both proceed (a read-then-``set`` could).

    ``owner`` is the taking fire's own token, stored beside the time as
    ``lease_owner``: a lease is extended or cleared only by the fire whose
    token is on it (:func:`renew_inbox_lease`, :func:`release_inbox_lease`).

    Returns the document as read inside the transaction, with the new lease,
    when the lease was taken; ``None`` when another fire holds it or there is
    no document. Firestore retries the function on contention, and the loser
    of a race re-reads and sees the winner's lease.

    Semantics against real Firestore were not emulator-tested; the offline
    tests pin the rule (:func:`inbox_lease_free`) through the a12 fake store."""
    ref = _db().collection(INBOX_CONNECTIONS).document(user_id)
    transaction = _db().transaction()

    @firestore.transactional
    def _apply(txn) -> Optional[dict[str, Any]]:
        snap = ref.get(transaction=txn)
        if not snap.exists:
            return None
        current = snap.to_dict() or {}
        if not inbox_lease_free(current, now):
            return None
        stamp = {"lease_until": until.isoformat(), "lease_owner": owner, "updated_at": _now()}
        txn.update(ref, stamp)
        return {**current, **stamp}

    return _apply(transaction)


def renew_inbox_lease(user_id: str, *, owner: str, held: str, until: datetime) -> bool:
    """Extend the fire lease to ``until`` — only if it is still ``owner``'s
    and still reads ``held``, read and written in ONE transaction. ``False``
    when the lease is another fire's, was cleared (a disconnect), or the
    document is gone: the caller no longer holds it and must stop writing.

    A lease that ran out but that nobody took is still its owner's to extend.
    The same transaction shape as :func:`take_inbox_lease`, with the same
    caveat about emulator testing."""
    ref = _db().collection(INBOX_CONNECTIONS).document(user_id)
    transaction = _db().transaction()

    @firestore.transactional
    def _apply(txn) -> bool:
        snap = ref.get(transaction=txn)
        if not snap.exists or not inbox_lease_held_by(snap.to_dict() or {}, owner, held):
            return False
        txn.update(ref, {"lease_until": until.isoformat(), "updated_at": _now()})
        return True

    return _apply(transaction)


def release_inbox_lease(user_id: str, *, owner: str, held: str) -> bool:
    """Clear the fire lease — only if it is still ``owner``'s and still reads
    ``held``, in ONE transaction. ``False``, and nothing written, when it is
    not: a fire that overran must not free the inbox under the fire that
    replaced it."""
    ref = _db().collection(INBOX_CONNECTIONS).document(user_id)
    transaction = _db().transaction()

    @firestore.transactional
    def _apply(txn) -> bool:
        snap = ref.get(transaction=txn)
        if not snap.exists or not inbox_lease_held_by(snap.to_dict() or {}, owner, held):
            return False
        txn.update(ref, {"lease_until": None, "lease_owner": None, "updated_at": _now()})
        return True

    return _apply(transaction)


def _parse_moment(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    try:
        moment = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def inbox_model_breaker_state(current: Optional[dict[str, Any]], now: datetime) -> str:
    """The breaker rule, pure so the a12 fake store applies the SAME rule the
    transactions do. ``closed`` when there is no document or it is not open;
    ``open`` while ``open_until`` is in the future; ``probe_due`` once it has
    passed (or is unreadable) and nobody has yet claimed the probe — the
    breaker stays shut until a probe proves the account works."""
    doc = current or {}
    if not doc.get("open"):
        return MODEL_BREAKER_CLOSED
    until = _parse_moment(doc.get("open_until"))
    if until is not None and until > now:
        return MODEL_BREAKER_OPEN
    return MODEL_BREAKER_PROBE_DUE


def _inbox_model_breaker_ref():
    return _db().collection(INBOX_SYSTEM).document(_INBOX_MODEL_BREAKER_DOC)


def get_inbox_model_breaker() -> Optional[dict[str, Any]]:
    doc = _inbox_model_breaker_ref().get()
    return doc.to_dict() if doc.exists else None


def opened_inbox_model_breaker(
    current: Optional[dict[str, Any]], *, now: datetime, until: datetime, reason: str,
    status: Optional[int], probe_result: Optional[str] = None,
) -> dict[str, Any]:
    """The document an open (or a re-arm) writes, pure for the same reason as
    :func:`inbox_model_breaker_state`. ``since`` is the start of the episode:
    kept when the breaker was already open, so a re-armed breaker still says
    when the outage began."""
    doc = current or {}
    since = doc.get("since") if doc.get("open") and doc.get("since") else now.isoformat()
    return {
        "open": True,
        "open_until": until.isoformat(),
        "since": since,
        "reason": reason,
        "status": status,
        "last_refusal_at": now.isoformat() if probe_result is None else doc.get("last_refusal_at"),
        "probe_at": doc.get("probe_at"),
        "probe_result": probe_result,
        "closed_at": None,
    }


def open_inbox_model_breaker(
    *, now: datetime, until: datetime, reason: str, status: Optional[int],
    probe_result: Optional[str] = None,
) -> dict[str, Any]:
    """Open the global a12 model breaker until ``until`` — or re-arm it, keeping
    the episode's ``since`` — read and written in ONE transaction so two fires
    refused at once agree on when it began. Returns the document written.
    ``probe_result`` is set when a probe re-arms it without a new refusal (an
    inconclusive probe), and then the stored reason is what the caller passes
    back. The same emulator caveat as :func:`take_inbox_lease`."""
    ref = _inbox_model_breaker_ref()
    transaction = _db().transaction()

    @firestore.transactional
    def _apply(txn) -> dict[str, Any]:
        snap = ref.get(transaction=txn)
        written = opened_inbox_model_breaker(
            snap.to_dict() if snap.exists else None, now=now, until=until, reason=reason,
            status=status, probe_result=probe_result,
        )
        txn.set(ref, {**written, "updated_at": _now()})
        return written

    return _apply(transaction)


def claim_inbox_model_probe(*, now: datetime, until: datetime) -> bool:
    """Take the one probe of this cool-off: only when the breaker reads
    ``probe_due``, push ``open_until`` to ``until`` and stamp ``probe_at`` —
    in ONE transaction, so of two cron fires that both find it due exactly one
    probes. ``False`` when the breaker is closed, still cooling off, or another
    fire claimed it first. A claimer that dies leaves the breaker open until
    ``until``: fail-shut, and the next cool-off probes again."""
    ref = _inbox_model_breaker_ref()
    transaction = _db().transaction()

    @firestore.transactional
    def _apply(txn) -> bool:
        snap = ref.get(transaction=txn)
        current = snap.to_dict() if snap.exists else None
        if inbox_model_breaker_state(current, now) != MODEL_BREAKER_PROBE_DUE:
            return False
        txn.update(ref, {
            "open_until": until.isoformat(), "probe_at": now.isoformat(),
            "probe_result": None, "updated_at": _now(),
        })
        return True

    return _apply(transaction)


def inbox_model_probe_still_ours(
    current: Optional[dict[str, Any]], *, probe_at: str, open_until: str,
) -> bool:
    """Is the breaker still exactly as this probe's claim left it — open, with
    the claim's ``probe_at`` and ``open_until``? A refusal that re-armed it
    meanwhile moved ``open_until``; a later claim moved ``probe_at``. Pure,
    so the a12 fake store applies the same rule."""
    doc = current or {}
    return (
        bool(doc.get("open"))
        and str(doc.get("probe_at") or "") == probe_at
        and str(doc.get("open_until") or "") == open_until
    )


def close_inbox_model_breaker(
    *, now: datetime, probe_at: datetime, open_until: datetime, probe_result: str = "ok",
) -> bool:
    """The probe got an answer: close the breaker for every user — only if it
    is still the state the probe claimed (:func:`claim_inbox_model_probe`
    stamped ``probe_at`` and ``open_until``), read and written in ONE
    transaction. ``False``, and nothing written, when a refusal re-armed it
    while the probe ran: that refusal is newer than the probe's answer. On a
    close, ``since`` and ``reason`` are cleared so the panel shows nothing;
    ``closed_at`` (which starts the per-message window, ``pipeline``) and
    ``status`` stay for the record. Same emulator caveat as the lease."""
    ref = _inbox_model_breaker_ref()
    transaction = _db().transaction()

    @firestore.transactional
    def _apply(txn) -> bool:
        snap = ref.get(transaction=txn)
        if not inbox_model_probe_still_ours(
            snap.to_dict() if snap.exists else None,
            probe_at=probe_at.isoformat(), open_until=open_until.isoformat(),
        ):
            return False
        txn.update(ref, {
            "open": False, "open_until": None, "since": None, "reason": None,
            "closed_at": now.isoformat(), "probe_result": probe_result, "updated_at": _now(),
        })
        return True

    return _apply(transaction)


def inbox_message_doc_id(user_id: str, message_id: str) -> str:
    return f"{user_id}__{message_id}"


def list_inbox_messages(
    user_id: str, *, retry_due: Optional[bool] = None
) -> list[dict[str, Any]]:
    """The user's per-message tracking rows, optionally only the ones a later
    fire should re-ask. Equality filters only — see the section note."""
    query = _db().collection(INBOX_MESSAGES).where(
        filter=firestore.FieldFilter("user_id", "==", user_id)
    )
    if retry_due is not None:
        query = query.where(filter=firestore.FieldFilter("retry_due", "==", retry_due))
    return [doc.to_dict() for doc in query.stream()]


def save_inbox_messages(user_id: str, docs: dict[str, dict[str, Any]]) -> int:
    """Upsert ``{message_id: fields}`` in batches of 400. Every doc is stamped
    with the user id and the message id so the equality reads above hold.

    Each batch also merges those rows' thread-index entries
    (:func:`inbox_thread_index_patches`) into the shards they hash to, in the
    same commit, so the index can never lag the rows it mirrors. Rows are
    written shard by shard, so a batch touches few shards and a shard is
    written about once per save rather than once per batch: 400 rows plus at
    most :data:`INBOX_THREAD_INDEX_SHARDS` shard merges stays well under
    Firestore's 500 writes a batch."""
    written = 0
    collection = _db().collection(INBOX_MESSAGES)
    ordered = sorted(docs.items(), key=lambda item: (inbox_thread_index_shard(item[0]), item[0]))
    for start in range(0, len(ordered), 400):
        chunk = dict(ordered[start:start + 400])
        batch = _db().batch()
        for message_id, fields in chunk.items():
            payload = {**fields, "user_id": user_id, "message_id": message_id, "updated_at": _now()}
            batch.set(collection.document(inbox_message_doc_id(user_id, message_id)), payload, merge=True)
            written += 1
        for shard, patch in inbox_thread_index_patches(chunk).items():
            batch.set(_inbox_thread_index_ref(user_id, shard), {"user_id": user_id, **patch}, merge=True)
        batch.commit()
    return written


def delete_inbox_messages(user_id: str) -> int:
    """Delete every tracking row of one user (a disconnect). Returns the count.

    The thread index is deleted before the rows and again after them, one
    batch each time: an entry a still-running fire merged while the rows were
    being deleted goes with them. Whatever such a fire writes after that is a
    row and its entry together, and a shard it re-creates has no ``v``, so
    it is never read as a built index.

    The routes go the same way, before and after (:func:`delete_inbox_routes`),
    the user's own corrections included: they are Gmail-derived (thread ids,
    message times) like the rows, and this one delete also serves loss of
    access. A shard a late fire re-creates carries the old epoch and is never
    read by the next connection.

    So does her chat history (:func:`delete_inbox_chat`): its answers quote
    her mail, and the disconnect promises the agent forgets what it read. A
    question still being answered finds the document gone and does not
    write it back (:func:`inbox_chat_finished`). Problems she reported stay
    with the team: those are rows in ``asks``, not here."""
    delete_inbox_chat(user_id)
    _delete_inbox_thread_index(user_id)
    delete_inbox_routes(user_id)
    query = _db().collection(INBOX_MESSAGES).where(
        filter=firestore.FieldFilter("user_id", "==", user_id)
    )
    deleted = 0
    batch = _db().batch()
    batch_size = 0
    for doc in query.stream():
        batch.delete(doc.reference)
        batch_size += 1
        deleted += 1
        if batch_size >= 400:
            batch.commit()
            batch = _db().batch()
            batch_size = 0
    if batch_size > 0:
        batch.commit()
    _delete_inbox_thread_index(user_id)
    delete_inbox_routes(user_id)
    return deleted


def _delete_inbox_thread_index(user_id: str) -> None:
    batch = _db().batch()
    for shard in range(INBOX_THREAD_INDEX_SHARDS):
        batch.delete(_inbox_thread_index_ref(user_id, shard))
    batch.commit()


# ---- the thread index: what a Worktree rebuild reads instead of every row ----

INBOX_THREAD_INDEX = "inbox_triage_thread_index"
#: Bumped when the projection changes: every user's next rebuild then reads
#: the rows once and builds the index again. The build MERGES (see
#: :func:`save_inbox_thread_index`), so a bump that changes the encoding of
#: an entry must also move the shards to new doc ids.
INBOX_THREAD_INDEX_VERSION = 1
#: 34,436 rows (the largest inbox, 2026-12-01) is ~71k index fields — about
#: 2.2k per shard, 11% of Firestore's 20,000-fields-a-document limit and
#: ~85 KB of its 1 MiB. At ~200 rows a day that is years of headroom; the
#: read logs a warning at :data:`_THREAD_INDEX_WARN_FIELDS` so a re-shard
#: (bump both constants) is planned long before a write could be refused.
INBOX_THREAD_INDEX_SHARDS = 32
_FIRESTORE_FIELDS_PER_DOC = 20_000
_THREAD_INDEX_WARN_FIELDS = int(_FIRESTORE_FIELDS_PER_DOC * 0.6)
#: Shards one build commit carries: ~1 MB of entries and field paths for the
#: largest inbox today, against Firestore's 10 MiB request limit.
_THREAD_INDEX_BUILD_SHARDS_PER_BATCH = 8
#: tracking field -> its map on a shard. One map per field, keyed by message
#: id, so a merge of one field of one message is one leaf and the partial
#: updates (a thread id found later, a stamp, ``gone``) merge exactly as they
#: do on the tracking row.
_THREAD_INDEX_FIELDS: tuple[tuple[str, str], ...] = (
    ("thread_id", "t"), ("kind", "k"), ("received_at", "r"), ("gone", "g"),
)
#: Presence for a row written with none of those fields (a retry write), so
#: "is this message tracked at all?" — which decides whether sent mail may
#: become a marker — is answered the way the rows answer it.
_THREAD_INDEX_PRESENT = "p"
_THREAD_INDEX_MAPS = tuple(short for _field, short in _THREAD_INDEX_FIELDS) + (_THREAD_INDEX_PRESENT,)


def _stable_shard(key: str, shards: int) -> int:
    """A shard number for ``key`` that is the same in every process and
    revision (a digest, never Python's salted ``hash``)."""
    digest = hashlib.sha1(str(key).encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") % shards


def inbox_thread_index_shard(message_id: str) -> int:
    """Which shard a message's entry lives on. Stable across processes and
    revisions (a digest, never Python's salted ``hash``)."""
    return _stable_shard(message_id, INBOX_THREAD_INDEX_SHARDS)


def _inbox_thread_index_ref(user_id: str, shard: int):
    return _db().collection(INBOX_THREAD_INDEX).document(f"{user_id}__{shard:02d}")


def inbox_thread_index_patches(docs: dict[str, dict[str, Any]]) -> dict[int, dict[str, Any]]:
    """``{message_id: tracking fields}`` -> ``{shard: merge patch}``. Pure, so
    the a12 fake store applies the SAME patches the real batch merges.

    A field is in the patch exactly when it is in the row's payload, value
    verbatim (``None`` included), so the shard holds what a merge leaves on
    the row. A payload with none of the four still marks the message present.
    No patch ever carries an empty map: a merge writes an empty map as a leaf
    and would wipe the whole map."""
    patches: dict[int, dict[str, Any]] = {}
    for message_id, fields in docs.items():
        patch = patches.setdefault(inbox_thread_index_shard(message_id), {})
        hit = False
        for field, short in _THREAD_INDEX_FIELDS:
            if field in fields:
                patch.setdefault(short, {})[message_id] = fields[field]
                hit = True
        if not hit:
            patch.setdefault(_THREAD_INDEX_PRESENT, {})[message_id] = True
    return patches


def inbox_thread_index_project(doc: dict[str, Any], user_id: str) -> dict[str, Any]:
    """One tracking row reduced to what the index answers with, row for row:
    the four fields, each only when it holds something. An empty thread id,
    an unstamped ``received_at`` and a ``gone`` of ``False`` are left out —
    every reader treats them exactly as absent (``or ""``, falsy checks), and
    leaving them out is what lets a build never write a weaker value over a
    stronger one (:func:`inbox_thread_index_built`)."""
    row: dict[str, Any] = {"user_id": user_id, "message_id": str(doc.get("message_id") or "")}
    for field, _short in _THREAD_INDEX_FIELDS:
        if doc.get(field):
            row[field] = doc[field]
    return row


def inbox_thread_index_built(
    tracked: list[dict[str, Any]], user_id: str, *, epoch: str
) -> dict[int, dict[str, Any]]:
    """The build's merge patch for every shard, from ``tracked`` (whole
    tracking rows, as :func:`list_inbox_messages` reads them): each row's
    non-empty fields (:func:`inbox_thread_index_project`), presence for a row
    with none, and the ``v`` and ``epoch`` that mark the shard built. Pure,
    like the patches.

    A patch, not a whole document, so the build is merged in: an entry a
    concurrent write put in a shard after ``tracked`` was read survives it,
    and because empty values are never written, a value the read saw empty
    (a thread id not found yet, a marker not stamped yet) cannot erase the
    one that write filled in. Never an empty map: merged, it would wipe the
    whole map."""
    shards: dict[int, dict[str, Any]] = {
        shard: {"user_id": user_id, "shard": shard, "v": INBOX_THREAD_INDEX_VERSION,
                "epoch": str(epoch or "")}
        for shard in range(INBOX_THREAD_INDEX_SHARDS)
    }
    for doc in tracked:
        message_id = str(doc.get("message_id") or "")
        if not message_id:
            continue
        kept = inbox_thread_index_project(doc, user_id)
        fields = {field: kept[field] for field, _short in _THREAD_INDEX_FIELDS if field in kept}
        for shard, patch in inbox_thread_index_patches({message_id: fields}).items():
            for name, entries in patch.items():
                shards[shard].setdefault(name, {}).update(entries)
    return shards


def inbox_thread_index_rows(
    shards: dict[int, Optional[dict[str, Any]]], user_id: str, *, epoch: str
) -> Optional[list[dict[str, Any]]]:
    """The index read back as tracking rows — ``{user_id, message_id}`` plus
    whichever of the four fields hold something
    (:func:`inbox_thread_index_project`) — in message-id order, the order a
    full read streams them in (doc ids are ``{user_id}__{id}``).
    ``None`` unless every shard is there and was written by a full build of
    this version for this ``epoch``: the caller must then build it. Pure."""
    rows: dict[str, dict[str, Any]] = {}
    for shard in range(INBOX_THREAD_INDEX_SHARDS):
        doc = shards.get(shard)
        if (
            not doc or doc.get("v") != INBOX_THREAD_INDEX_VERSION
            or str(doc.get("epoch") or "") != str(epoch or "")
        ):
            return None
        for field, short in _THREAD_INDEX_FIELDS:
            for message_id, value in (doc.get(short) or {}).items():
                row = rows.setdefault(message_id, {"user_id": user_id, "message_id": message_id})
                if value:
                    row[field] = value
        for message_id in doc.get(_THREAD_INDEX_PRESENT) or {}:
            rows.setdefault(message_id, {"user_id": user_id, "message_id": message_id})
    return [rows[message_id] for message_id in sorted(rows)]


def inbox_thread_index_fields(doc: Optional[dict[str, Any]]) -> int:
    """How many index fields one shard holds: what the 20,000 limit counts."""
    return sum(len((doc or {}).get(name) or {}) for name in _THREAD_INDEX_MAPS)


def get_inbox_thread_index(user_id: str, *, epoch: str) -> Optional[list[dict[str, Any]]]:
    """The user's thread index as tracking rows (:func:`inbox_thread_index_rows`),
    or ``None`` when it has not been built for this ``epoch`` (the
    connection's ``gmail.connected_at``). :data:`INBOX_THREAD_INDEX_SHARDS`
    reads by id in one round trip, whatever the history size."""
    refs = [_inbox_thread_index_ref(user_id, shard) for shard in range(INBOX_THREAD_INDEX_SHARDS)]
    by_id = {ref.id: shard for shard, ref in enumerate(refs)}
    shards: dict[int, Optional[dict[str, Any]]] = {}
    for snap in _db().get_all(refs):
        if snap.exists and snap.id in by_id:
            shards[by_id[snap.id]] = snap.to_dict() or {}
    fullest = max((inbox_thread_index_fields(doc) for doc in shards.values()), default=0)
    if fullest >= _THREAD_INDEX_WARN_FIELDS:
        logger.warning(
            "a12 thread index: a shard holds %d fields (Firestore's limit is %d): re-shard "
            "(bump INBOX_THREAD_INDEX_SHARDS and INBOX_THREAD_INDEX_VERSION) before it fills",
            fullest, _FIRESTORE_FIELDS_PER_DOC,
        )
    return inbox_thread_index_rows(shards, user_id, epoch=epoch)


def save_inbox_thread_index(
    user_id: str, tracked: list[dict[str, Any]], *, epoch: str
) -> list[dict[str, Any]]:
    """Build the user's thread index from ``tracked`` — every tracking row,
    as just read by :func:`list_inbox_messages` — merged into the shards
    (:func:`inbox_thread_index_built` says why a merge), and return ``tracked``
    as index rows: what this rebuild uses, exactly as the full read saw it.

    :data:`_THREAD_INDEX_BUILD_SHARDS_PER_BATCH` shards a commit, so a merge
    of a large inbox (every entry is a field path in the request) stays far
    under Firestore's 10 MiB request limit. The commits are not atomic
    together and need not be: a build cut short leaves some shards without
    this epoch, the index reads as not built, and the next rebuild builds it
    again. The caller holds the a12 lease."""
    shards = inbox_thread_index_built(tracked, user_id, epoch=epoch)
    order = sorted(shards)
    for start in range(0, len(order), _THREAD_INDEX_BUILD_SHARDS_PER_BATCH):
        batch = _db().batch()
        for shard in order[start:start + _THREAD_INDEX_BUILD_SHARDS_PER_BATCH]:
            batch.set(
                _inbox_thread_index_ref(user_id, shard), {**shards[shard], "built_at": _now()},
                merge=True,
            )
        batch.commit()
    return inbox_thread_index_rows(shards, user_id, epoch=epoch) or []


# ---- the routes (S2): what was decided about each conversation, per user ----
#
# One shard document:
#   {user_id, shard, v, epoch, updated_at, expire_at,
#    routes: {thread_id: {w, r, wv, ws, t, tv, ts, at, seen, h, n, wn}}}
# The when group — what the Sorter, a rule or she decided:
#   w     "now" | "later" | "optional"; null while not sorted yet
#   r     the reason code that came with ``w`` (the Sorter's enum), or null
#   wv    the version of whatever decided ``w`` (int or short text), or null
#   n     how many fires the model left it out — only while there is no ``w``
#   wn    how many RE-ASKS of the reading that stands (``w``) have been
#         charged — only beside a ``w``, and never on her own correction. A
#         re-ask that fails or is deferred never displaces the reading: the
#         caller sends the same reading again with ``wn`` raised (or, for a
#         deferral, with ``wn`` as it was, 0 at first — the mark that says
#         "ask this one alone"). A new reading is a when-group write without
#         ``wn`` and so clears it, as does anything written for new facts
#         (another ``h``). ``sorter.needs_sort`` stops re-asking a standing
#         reading at ``MAX_SORT_ATTEMPTS`` of them. The name is the
#         Sorter's (``sorter.REASK_FIELD``), pinned by a test.
#   ws    who decided the group: "model" | "rule" | "user" (a correction)
#   at    when the group was decided (UTC, seconds)
#   h     12-hex fingerprint of the conversation's texts at that moment
# The tab group (S4; stored and returned untouched today):
#   t     a work-tab id, or null;   tv  its version;   ts  who chose it
# The entry:
#   seen  the newest message time any accepted write carried: the prune
#         window and the stale-write rule are judged by it
#
# A write names a group by giving it a value: the when group by a non-null
# ``w`` (``r``/``wv`` with it, null when not given) or a non-null ``n``; the
# tab group by a non-null ``t`` or ``ts`` (``t`` null with a ``ts`` clears
# the tab). A null field is "not named", so every entry
# :func:`get_inbox_routes` returns is itself a valid write that changes
# nothing. A named group needs a decider: its own ``ws``/``ts``, or ``s`` as
# shorthand for every group the write names (what
# ``sorter.Reading.as_route()`` gives). A group the write does not name is
# carried over whole; a when-group write replaces ``w r wv n wn ws at h``
# together, so ``n`` and ``w`` never coexist and a write without ``h``
# leaves none. ``seen`` is required on every write. A when decision of HERS
# (``ws``/``s`` = ``user`` with a ``w``) must carry ``h``: a correction with
# no fingerprint would pin the conversation for good, whatever mail came
# after it, and is refused (``user_without_h``).
#
# Access patterns — the only ones:
#   * read:    get_all of the user's 32 shard ids (32 reads, no query)
#   * write:   one transaction per 8 shards touched: read them, apply
#              :func:`inbox_routes_merged`, write back only shards that
#              changed (1 read + at most 1 write per shard touched)
#   * delete:  32 deletes by id, inside :func:`delete_inbox_messages`
#
# Rules, all in the pure :func:`inbox_routes_merged` so the a12 fake store
# applies the same ones, and enforced at write time against the stored
# shard (not the caller's earlier read):
#   * a when group she decided is replaced by any write of hers. A
#     model/rule write (a reading or a "not sorted yet" note) replaces it
#     only when both carry ``h``, the two differ (new mail: she corrected
#     the old facts) and the write's ``seen`` is not older. Stored without
#     ``h``, it is never replaced by a model/rule write;
#   * a when group decided by a model/rule is not replaced by a write whose
#     ``seen`` is older — a reading or a note, both ways;
#   * a tab she chose is replaced only by her; otherwise the latest write
#     wins (no tab time is kept yet; S4 adds one if it needs the rule);
#   * the same when group sent again changes nothing, unless the stored
#     ``at`` is more than :data:`INBOX_ROUTES_REFRESH_AFTER` older than the
#     write's: then ``at`` alone is refreshed, so a reading confirmed at its
#     recheck is not due again on the next fire;
#   * a conversation silent more than :data:`INBOX_ROUTES_KEEP_DAYS` (by
#     ``seen``) is dropped from every shard written, and is never returned;
#   * a shard is capped at :data:`INBOX_ROUTES_MAX_PER_SHARD` entries, the
#     oldest without any group of hers dropped first, with a warning.
# A shard counts only with ``v`` == :data:`INBOX_ROUTES_VERSION`, the
# caller's ``epoch`` (the connection's ``gmail.connected_at``) and the
# caller's ``user_id``. A shard of an older epoch is started afresh by the
# next write; one of a newer ``v`` is neither read nor written. A shard whose
# ``routes`` is not a map (no write here produces one) is read as EMPTY,
# with a warning carrying the code ``routes_not_a_map`` — one damaged shard
# must not make every read of the user's routes fail — and the next write to
# it puts a map back.
#
# Every shard written carries ``expire_at``, a Timestamp: the write time plus
# :data:`INBOX_ROUTES_TTL_DAYS`, for a Firestore TTL policy that removes the
# shards nobody writes any more (one a late fire re-created after a
# disconnect, the orphans of a rollback). A shard untouched that long holds
# only conversations silent past the keep window, so its deletion hides
# nothing; each write moves the time on, so a shard in use never expires.

INBOX_ROUTES = "inbox_triage_routes"
INBOX_ROUTES_VERSION = 1
INBOX_ROUTES_SHARDS = 32
INBOX_ROUTES_KEEP_DAYS = 90
INBOX_ROUTES_TTL_DAYS = 120
INBOX_ROUTES_REFRESH_AFTER = timedelta(days=1)
#: ~175 bytes an entry with every field: 1,200 is ~210 KB of the 1 MiB
#: document limit, ~13.2k of the 20,000 fields, and ~24k of the 40,000 index
#: entries even if the ``routes`` exemption were never applied. A real shard
#: holds ~150-200 (5,000 routed conversations in 90 days, the planning ceiling).
INBOX_ROUTES_MAX_PER_SHARD = 1200
_ROUTES_SHARDS_PER_TXN = 8

ROUTE_WHEN_NOW, ROUTE_WHEN_LATER, ROUTE_WHEN_OPTIONAL = "now", "later", "optional"
ROUTE_WHEN = (ROUTE_WHEN_NOW, ROUTE_WHEN_LATER, ROUTE_WHEN_OPTIONAL)
ROUTE_BY_MODEL, ROUTE_BY_RULE, ROUTE_BY_USER = "model", "rule", "user"
ROUTE_BY = (ROUTE_BY_MODEL, ROUTE_BY_RULE, ROUTE_BY_USER)
#: What a read returns for every entry (absent ones as ``None``).
_ROUTE_FIELDS = ("w", "r", "wv", "ws", "t", "tv", "ts", "at", "seen", "h", "n", "wn")
#: What a write may carry: the stored fields, plus ``s`` (decider shorthand).
_ROUTE_WRITE_FIELDS = frozenset(_ROUTE_FIELDS) | {"s"}
_ROUTE_WHEN_GROUP = ("w", "r", "wv", "n", "wn", "ws", "at", "h")
_ROUTE_TAB_GROUP = ("t", "tv", "ts")
_ROUTE_THREAD_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_ROUTE_REASON = re.compile(r"[a-z0-9_]{1,32}")
_ROUTE_FINGERPRINT = re.compile(r"[0-9a-f]{12}")
_ROUTE_TEXT_MAX = 64
#: ``n`` counts fires; the Sorter stops asking after a few (``MAX_SORT_ATTEMPTS``).
_ROUTE_N_MAX = 1000


def inbox_route_shard(thread_id: str) -> int:
    """Which routes shard a conversation lives on (a stable digest)."""
    return _stable_shard(thread_id, INBOX_ROUTES_SHARDS)


def _require_inbox_user(user_id: Any) -> str:
    """The caller's user id, refused when it is empty or would make a path."""
    if not isinstance(user_id, str) or not user_id or "/" in user_id:
        raise ValueError("a12: a user id is required and cannot contain '/'")
    return user_id


def _inbox_route_ref(user_id: str, shard: int):
    # The suffix is fixed-width, so two different user ids never share an id.
    return _db().collection(INBOX_ROUTES).document(f"{user_id}__{shard:02d}")


def _route_moment(value: Any) -> Optional[str]:
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()
    if isinstance(value, str) and len(value) <= 40 and _parse_moment(value) is not None:
        return value
    return None


def _route_version_ok(value: Any) -> bool:
    if value is None or (isinstance(value, str) and 0 < len(value) <= _ROUTE_TEXT_MAX):
        return True
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 2**31


def _route_decider(entry: dict[str, Any], own: str) -> tuple[Optional[str], Optional[str]]:
    """(decider, problem code) of one named group: its own field, or ``s``."""
    mine, shorthand = entry.get(own), entry.get("s")
    if mine is not None and shorthand is not None and mine != shorthand:
        return None, "decider_conflict"
    decider = mine if mine is not None else shorthand
    return (decider, None) if decider is not None else (None, "no_decider")


def _route_clean(
    thread_id: Any, entry: Any, decided: str,
) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """One write entry normalised for storage, or the code of its first
    problem. Pure. The normalised entry carries ``ws`` exactly when it names
    the when group and ``ts`` exactly when it names the tab group."""
    if not isinstance(thread_id, str) or not _ROUTE_THREAD_ID.fullmatch(thread_id):
        return None, "bad_thread_id"
    if not isinstance(entry, dict):
        return None, "not_a_dict"
    if set(entry) - _ROUTE_WRITE_FIELDS:
        return None, "unknown_field"
    given = {key: value for key, value in entry.items() if value is not None}
    names_when = "w" in given or "n" in given
    names_tab = "t" in given or "ts" in given
    if not names_when and not names_tab:
        return None, "names_nothing"
    if any(given.get(field) not in (None, *ROUTE_BY) for field in ("s", "ws", "ts")):
        return None, "bad_decider"
    clean: dict[str, Any] = {}
    if names_when:
        decider, problem = _route_decider(given, "ws")
        if problem:
            return None, problem
        if "w" in given:
            if "n" in given:
                return None, "n_with_w"
            if given["w"] not in ROUTE_WHEN:
                return None, "bad_when"
            reason = given.get("r")
            if reason is not None and not (isinstance(reason, str) and _ROUTE_REASON.fullmatch(reason)):
                return None, "bad_reason"
            if not _route_version_ok(given.get("wv")):
                return None, "bad_version"
            clean.update(w=given["w"], r=reason, wv=given.get("wv"))
            if "wn" in given:
                reasks = given["wn"]
                if decider == ROUTE_BY_USER:
                    return None, "wn_by_user"
                if not (isinstance(reasks, int) and not isinstance(reasks, bool) and 0 <= reasks <= _ROUTE_N_MAX):
                    return None, "bad_wn"
                clean["wn"] = reasks
        else:
            count = given["n"]
            if "r" in given or "wv" in given or "wn" in given:
                return None, "when_field_without_w"
            if decider == ROUTE_BY_USER:
                return None, "n_by_user"
            if not (isinstance(count, int) and not isinstance(count, bool) and 0 <= count <= _ROUTE_N_MAX):
                return None, "bad_n"
            clean["n"] = count
        clean["ws"] = decider
    elif any(field in given for field in ("r", "wv", "ws", "wn")):
        return None, "when_field_without_w"
    if names_tab:
        decider, problem = _route_decider(given, "ts")
        if problem:
            return None, problem
        tab = given.get("t")
        if tab is not None and not (isinstance(tab, str) and 0 < len(tab) <= _ROUTE_TEXT_MAX):
            return None, "bad_tab"
        if not _route_version_ok(given.get("tv")):
            return None, "bad_version"
        clean.update(t=tab, tv=given.get("tv"), ts=decider)
    elif "tv" in given:
        return None, "tab_field_without_t"
    if "h" in given:
        if not (isinstance(given["h"], str) and _ROUTE_FINGERPRINT.fullmatch(given["h"])):
            return None, "bad_fingerprint"
        clean["h"] = given["h"]
    if clean.get("ws") == ROUTE_BY_USER and "w" in clean and "h" not in clean:
        return None, "user_without_h"
    seen = _route_moment(given.get("seen"))
    if seen is None:
        return None, "bad_seen"
    clean["seen"] = seen
    if "at" in given:
        at = _route_moment(given["at"])
        if at is None:
            return None, "bad_at"
        clean["at"] = at
    else:
        clean["at"] = decided
    return clean, None


def inbox_route_problem(thread_id: Any, entry: Any) -> Optional[str]:
    """``None`` when ``entry`` is a valid write for ``thread_id``, else a short
    code (``bad_when``, ``n_by_user``, ``no_decider``, ...). Pure. The caller
    runs it per entry to drop and log a bad one, because
    :func:`save_inbox_routes` refuses the whole write on any bad entry."""
    return _route_clean(thread_id, entry, "")[1]


def inbox_route_entries(routes: Any, *, now: datetime) -> dict[str, dict[str, Any]]:
    """Validate ``{thread_id: entry}`` and return it normalised for storage.
    Pure. Raises ``ValueError`` naming the code (:func:`inbox_route_problem`)
    of the first malformed entry, so a bad write fails loudly before
    anything is read or written."""
    if not isinstance(routes, dict):
        raise ValueError("a12 routes: expected {thread_id: entry}")
    decided = now.astimezone(timezone.utc).isoformat(timespec="seconds")
    out: dict[str, dict[str, Any]] = {}
    for thread_id, entry in routes.items():
        clean, problem = _route_clean(thread_id, entry, decided)
        if problem:
            raise ValueError(f"a12 route {str(thread_id)[:64]!r}: {problem}")
        out[thread_id] = clean
    return out


def _route_seen(entry: dict[str, Any]) -> Optional[datetime]:
    return _parse_moment(entry.get("seen")) or _parse_moment(entry.get("at"))


def _route_silent(entry: Any, floor: datetime) -> bool:
    """Silent past the keep window — or unreadable, which no write produces."""
    if not isinstance(entry, dict):
        return True
    seen = _route_seen(entry)
    return seen is None or seen < floor


def _route_older(incoming: dict[str, Any], stored: dict[str, Any]) -> bool:
    before, after = _route_seen(stored), _route_seen(incoming)
    return bool(before and after and after < before)


def _route_when_may_replace(stored: dict[str, Any], incoming: dict[str, Any]) -> bool:
    if incoming["ws"] == ROUTE_BY_USER:
        return True
    if stored.get("w") is None and stored.get("n") is None:
        return True  # no when decision stored: nothing to protect
    if stored.get("ws") == ROUTE_BY_USER:
        return (
            bool(stored.get("h")) and bool(incoming.get("h")) and incoming["h"] != stored["h"]
            and not _route_older(incoming, stored)
        )
    return not _route_older(incoming, stored)


def _route_tab_may_replace(stored: dict[str, Any], incoming: dict[str, Any]) -> bool:
    return incoming["ts"] == ROUTE_BY_USER or stored.get("ts") != ROUTE_BY_USER


def _route_applied(
    stored: Optional[dict[str, Any]], incoming: dict[str, Any],
) -> Optional[dict[str, Any]]:
    """The entry after ``incoming`` (normalised) lands on ``stored``, or
    ``None`` when no group of it lands."""
    if stored is None:
        return dict(incoming)
    out = dict(stored)
    when = "ws" in incoming and _route_when_may_replace(stored, incoming)
    tab = "ts" in incoming and _route_tab_may_replace(stored, incoming)
    if not when and not tab:
        return None
    if when:
        for field in _ROUTE_WHEN_GROUP:
            out.pop(field, None)
        out.update({f: incoming[f] for f in _ROUTE_WHEN_GROUP if f in incoming})
    if tab:
        for field in _ROUTE_TAB_GROUP:
            out.pop(field, None)
        out.update({f: incoming[f] for f in _ROUTE_TAB_GROUP if f in incoming})
    if not _route_older(incoming, stored):
        out["seen"] = incoming["seen"]
    if {k: v for k, v in out.items() if k != "at"} != {k: v for k, v in stored.items() if k != "at"}:
        return out
    # The same decision again: only a stale ``at`` is worth a write.
    stored_at, incoming_at = _parse_moment(stored.get("at")), _parse_moment(incoming.get("at"))
    if when and stored_at and incoming_at and incoming_at - stored_at > INBOX_ROUTES_REFRESH_AFTER:
        return {**stored, "at": incoming["at"]}
    return stored


def _route_has_hers(entry: dict[str, Any]) -> bool:
    return entry.get("ws") == ROUTE_BY_USER or entry.get("ts") == ROUTE_BY_USER


def inbox_routes_merged(
    current: Optional[dict[str, Any]], incoming: dict[str, dict[str, Any]], *, now: datetime,
) -> tuple[dict[str, dict[str, Any]], int]:
    """One shard's routes after a write: ``current`` (as stored) with
    ``incoming`` (normalised by :func:`inbox_route_entries`) applied by the
    rules in the block note, then pruned and capped. Returns the new routes
    and how many incoming entries landed and are still held. Pure; never
    mutates its inputs."""
    routes = {tid: dict(e) for tid, e in (current or {}).items() if isinstance(e, dict)}
    landed: set[str] = set()
    for thread_id, entry in incoming.items():
        applied = _route_applied(routes.get(thread_id), entry)
        if applied is None:
            continue
        routes[thread_id] = applied
        landed.add(thread_id)
    floor = now - timedelta(days=INBOX_ROUTES_KEEP_DAYS)
    routes = {tid: e for tid, e in routes.items() if not _route_silent(e, floor)}
    over = len(routes) - INBOX_ROUTES_MAX_PER_SHARD
    if over > 0:
        oldest_first = sorted(routes, key=lambda tid: (
            _route_has_hers(routes[tid]), _route_seen(routes[tid]) or floor, tid))
        for thread_id in oldest_first[:over]:
            del routes[thread_id]
        logger.warning(
            "a12 routes: a shard passed its cap of %d entries; dropped the %d oldest "
            "(raise INBOX_ROUTES_SHARDS with INBOX_ROUTES_VERSION before this recurs)",
            INBOX_ROUTES_MAX_PER_SHARD, over,
        )
    return routes, len(landed & set(routes))


def _route_shard_is_ours(doc: Optional[dict[str, Any]], user_id: str, epoch: str) -> bool:
    return (
        bool(doc) and doc.get("v") == INBOX_ROUTES_VERSION
        and doc.get("user_id") == user_id and str(doc.get("epoch") or "") == str(epoch or "")
    )


def _route_shard_is_newer(doc: Optional[dict[str, Any]]) -> bool:
    version = (doc or {}).get("v")
    return isinstance(version, int) and version > INBOX_ROUTES_VERSION


def inbox_routes_shard_written(
    doc: Optional[dict[str, Any]], user_id: str, shard: int,
    incoming: dict[str, dict[str, Any]], *, epoch: str, now: datetime,
) -> tuple[Optional[dict[str, Any]], int]:
    """The document a write leaves on one shard, from the shard as read
    (``doc``, ``None`` when missing) — or ``None`` when nothing needs
    writing — and how many incoming entries it holds. Pure, so the fake
    store writes exactly what the transaction writes."""
    if _route_shard_is_newer(doc):
        logger.warning(
            "a12 routes: shard %02d of user %s was written by a newer version (v=%s); left as it is",
            shard, user_id[:12], (doc or {}).get("v"),
        )
        return None, 0
    ours = _route_shard_is_ours(doc, user_id, epoch)
    current = (doc or {}).get("routes") or {} if ours else {}
    if not isinstance(current, dict):
        logger.warning(
            "a12 routes: code=routes_not_a_map shard=%02d user=%s; written afresh", shard, user_id[:12])
        current = {}
    routes, stored = inbox_routes_merged(current, incoming, now=now)
    if (ours and routes == current) or (not doc and not routes):
        return None, stored
    return {
        "user_id": user_id, "shard": shard, "v": INBOX_ROUTES_VERSION,
        "epoch": str(epoch or ""), "routes": routes,
        "expire_at": now.astimezone(timezone.utc) + timedelta(days=INBOX_ROUTES_TTL_DAYS),
    }, stored


def inbox_routes_from_shards(
    shards: dict[int, Optional[dict[str, Any]]], user_id: str, *, epoch: str, now: datetime,
) -> dict[str, dict[str, Any]]:
    """``{thread_id: entry}`` from the shards as read, every entry with all
    twelve fields (absent ones as ``None``). Only shards that are ours
    (version, owner, epoch) count; conversations silent past the keep
    window are left out. Pure."""
    floor = now - timedelta(days=INBOX_ROUTES_KEEP_DAYS)
    out: dict[str, dict[str, Any]] = {}
    newer = 0
    damaged: list[int] = []
    for shard in range(INBOX_ROUTES_SHARDS):
        doc = shards.get(shard)
        if _route_shard_is_newer(doc):
            newer += 1
        if not _route_shard_is_ours(doc, user_id, epoch):
            continue
        routes = (doc or {}).get("routes") or {}
        if not isinstance(routes, dict):
            damaged.append(shard)
            continue
        for thread_id, entry in routes.items():
            if _route_silent(entry, floor) or inbox_route_shard(thread_id) != shard:
                continue
            out[thread_id] = {field: entry.get(field) for field in _ROUTE_FIELDS}
    if damaged:
        logger.warning(
            "a12 routes: code=routes_not_a_map shards=%s user=%s; read as empty",
            ",".join(f"{shard:02d}" for shard in damaged), user_id[:12])
    if newer:
        logger.warning("a12 routes: %d shard(s) of user %s are from a newer version; not read",
                       newer, user_id[:12])
    return out


def get_inbox_routes(
    user_id: str, *, epoch: str, now: Optional[datetime] = None,
) -> dict[str, dict[str, Any]]:
    """Every live route of the user (:func:`inbox_routes_from_shards`):
    :data:`INBOX_ROUTES_SHARDS` reads by id in one round trip; a missing
    shard is empty."""
    _require_inbox_user(user_id)
    refs = [_inbox_route_ref(user_id, shard) for shard in range(INBOX_ROUTES_SHARDS)]
    by_id = {ref.id: shard for shard, ref in enumerate(refs)}
    shards: dict[int, Optional[dict[str, Any]]] = {}
    for snap in _db().get_all(refs):
        if snap.exists and snap.id in by_id:
            shards[by_id[snap.id]] = snap.to_dict() or {}
    return inbox_routes_from_shards(
        shards, user_id, epoch=epoch, now=now or datetime.now(timezone.utc))


def save_inbox_routes(
    user_id: str, routes: dict[str, dict[str, Any]], *, epoch: str,
    now: Optional[datetime] = None,
) -> int:
    """Merge ``{thread_id: entry}`` into the user's routes and return how many
    of them are stored (refused ones — over a ``user`` entry, older than the
    stored decision, already silent past the window — are not counted).

    Everything is validated first (:func:`inbox_route_entries`); then each
    group of up to :data:`_ROUTES_SHARDS_PER_TXN` touched shards is one
    transaction that reads them and writes back only the ones that changed,
    so the rules hold against what is stored at commit time, whatever the
    caller read earlier. Groups commit separately; entries are independent,
    so a group that fails leaves the others written."""
    _require_inbox_user(user_id)
    when = now or datetime.now(timezone.utc)
    by_shard: dict[int, dict[str, dict[str, Any]]] = {}
    for thread_id, entry in inbox_route_entries(routes, now=when).items():
        by_shard.setdefault(inbox_route_shard(thread_id), {})[thread_id] = entry
    order = sorted(by_shard)
    stored = 0
    for start in range(0, len(order), _ROUTES_SHARDS_PER_TXN):
        chunk = order[start:start + _ROUTES_SHARDS_PER_TXN]
        refs = {shard: _inbox_route_ref(user_id, shard) for shard in chunk}

        def _apply(txn, chunk=chunk, refs=refs) -> int:
            by_id = {ref.id: shard for shard, ref in refs.items()}
            read: dict[int, dict[str, Any]] = {}
            for snap in txn.get_all(list(refs.values())):
                if snap.exists and snap.id in by_id:
                    read[by_id[snap.id]] = snap.to_dict() or {}
            count = 0
            for shard in chunk:
                doc, landed = inbox_routes_shard_written(
                    read.get(shard), user_id, shard, by_shard[shard], epoch=epoch, now=when)
                if doc is not None:
                    txn.set(refs[shard], {**doc, "updated_at": _now()})
                count += landed
            return count

        stored += _transact(_apply)
    return stored


def delete_inbox_routes(user_id: str) -> None:
    """Delete all 32 route shards of one user, by id, in one batch."""
    _require_inbox_user(user_id)
    batch = _db().batch()
    for shard in range(INBOX_ROUTES_SHARDS):
        batch.delete(_inbox_route_ref(user_id, shard))
    batch.commit()


# ---- the chat (P1): her questions, the answers, and her problem reports ----
#
# ``inbox_chat/{user_id}`` — ONE document per user, keyed by the token's id:
#   {user_id, day, used, tickets_today, reads_today, in_flight,
#    report_in_flight, cooloff, turns, expire_at, updated_at}
#   day               "YYYY-MM-DD" in Asia/Kolkata: the day the counts are for
#   used              questions charged that day (an answer, or a failed answer
#                     that spent a model call)
#   tickets_today     problem reports filed that day
#   reads_today       questions that reached her sheet that day, however they
#                     ended: the shared service account's Sheets read quota is
#                     every a12 user's and Marketing Research's, so a read that
#                     failed is spent all the same (security review F3,
#                     2026-12-09). Its own budget, so honest failures never
#                     eat her answers
#   cooloff           {code, until} or None: the last read failed in a way a
#                     retry inside ``until`` cannot fix (a changed Inbox
#                     header, an unreadable sheet); a question before then is
#                     refused with ``code`` and reads nothing. Not per day
#   in_flight         {client_id, until}: a question being answered right now;
#                     ``until`` is when the hold lapses on its own
#   report_in_flight  the same for a report, so a report never waits on a question
#   turns             [turn], oldest first: at most INBOX_CHAT_MAX_TURNS, none
#                     older than INBOX_CHAT_KEEP_DAYS. A turn is
#                     {id, kind: "question"|"report", client_id, at, ...}; the
#                     rest of it is the pipeline's (``pipeline.chat_*``) and
#                     this section never looks inside it but for those keys
#   expire_at         Timestamp: the last write + INBOX_CHAT_TTL_DAYS, for the
#                     ``inbox_chat.expire_at`` TTL policy — a history nobody
#                     touches for a month goes, with everything it quotes
#
# Access patterns — the only ones, all by id, no query, no composite index:
#   * open the panel:   one read (:func:`get_inbox_chat`)
#   * ask / report:     one transaction to begin (replay, lock, caps, cool-off)
#                       and one to finish (append, count, release)
#   * clear:            one transaction; the day's counts stay
#   * disconnect:       one delete, inside :func:`delete_inbox_messages`
# ``turns`` holds mail-derived text and nothing queries it: it wants a
# single-field index exemption so its entries are never indexed.
#
# The rules are pure (:func:`inbox_chat_begun`, :func:`inbox_chat_finished`,
# :func:`inbox_chat_cleared`) so the a12 fake store applies the very same
# ones; the transactions only read, apply and write the document back whole.

INBOX_CHAT = "inbox_chat"
INBOX_CHAT_ZONE = ZoneInfo("Asia/Kolkata")
INBOX_CHAT_MAX_TURNS = 50
INBOX_CHAT_KEEP_DAYS = 30
INBOX_CHAT_TTL_DAYS = 30
INBOX_CHAT_LOCK_SECONDS = 60
#: Ceiling on a plain read or delete of the chat document: a request that
#: answers inside 28 s must not hang on a cold channel.
_CHAT_IO_TIMEOUT_S = 10.0

CHAT_QUESTION = "question"
CHAT_REPORT = "report"
_CHAT_LOCKS = {CHAT_QUESTION: "in_flight", CHAT_REPORT: "report_in_flight"}
_CHAT_COUNTS = {CHAT_QUESTION: "used", CHAT_REPORT: "tickets_today"}

#: What :func:`begin_inbox_chat_turn` found.
CHAT_GO = "go"            # the hold is taken: do the work, then finish
CHAT_REPLAY = "replay"    # this client_id has a stored turn: answer with it
CHAT_BUSY = "busy"        # another of hers of this kind is in flight
CHAT_CAP = "cap"          # the day's count of this kind is at the cap
CHAT_READ_CAP = "read_cap"  # a question: the day's sheet reads are at their cap
CHAT_COOLOFF = "cooloff"  # a question: the last read's cool-off is still running


@dataclass(frozen=True)
class ChatBegin:
    outcome: str
    #: The stored turn, on a replay.
    turn: Optional[dict[str, Any]]
    used: int
    tickets_today: int
    reads_today: int = 0
    #: ``{code, until}``, on :data:`CHAT_COOLOFF`.
    cooloff: Optional[dict[str, Any]] = None


def inbox_chat_day(now: datetime) -> str:
    return now.astimezone(INBOX_CHAT_ZONE).date().isoformat()


def inbox_chat_resets_at(now: datetime) -> datetime:
    """The next midnight in Asia/Kolkata, in UTC: when the day's counts start over."""
    local = now.astimezone(INBOX_CHAT_ZONE)
    midnight = datetime.combine(local.date() + timedelta(days=1), datetime.min.time(), INBOX_CHAT_ZONE)
    return midnight.astimezone(timezone.utc)


def _chat_count(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def inbox_chat_turns(current: Optional[dict[str, Any]]) -> list[dict[str, Any]]:
    """The stored turns that are turns at all: a map with an ``id`` and a
    ``client_id``. A malformed document reads as an empty history (with a
    warning), never as an error that takes the panel down."""
    raw = (current or {}).get("turns")
    if raw is None:
        return []
    if not isinstance(raw, list):
        logger.warning("a12 chat: a stored history is not a list; read as empty")
        return []
    return [dict(t) for t in raw if isinstance(t, dict) and t.get("id") and t.get("client_id")]


def inbox_chat_rolled(current: Optional[dict[str, Any]], now: datetime) -> dict[str, Any]:
    """The document as it reads on ``now``'s day: the counts start over on a
    new Asia/Kolkata day. Pure; a copy."""
    doc = dict(current or {})
    doc["turns"] = inbox_chat_turns(doc)
    today = inbox_chat_day(now)
    if doc.get("day") != today:
        doc.update(day=today, used=0, tickets_today=0, reads_today=0)
    doc["used"] = _chat_count(doc.get("used"))
    doc["tickets_today"] = _chat_count(doc.get("tickets_today"))
    doc["reads_today"] = _chat_count(doc.get("reads_today"))
    return doc


def _chat_lock_live(lock: Any, now: datetime) -> bool:
    if not isinstance(lock, dict):
        return False
    until = _parse_moment(lock.get("until"))
    return until is not None and until > now


def _chat_cooloff_live(cooloff: Any, now: datetime) -> Optional[dict[str, Any]]:
    """The stored cool-off as ``{code, until}`` while it runs, else ``None``.
    One whose time or code cannot be read is not running: it never refuses
    on a guess (the read budget still bounds her)."""
    if not isinstance(cooloff, dict) or not cooloff.get("code"):
        return None
    until = _parse_moment(cooloff.get("until"))
    if until is None or until <= now:
        return None
    return {"code": str(cooloff["code"]), "until": until.isoformat()}


def inbox_chat_begun(
    current: Optional[dict[str, Any]], *, client_id: str, now: datetime, cap: int,
    lock_s: int = INBOX_CHAT_LOCK_SECONDS, kind: str = CHAT_QUESTION, read_cap: Optional[int] = None,
) -> tuple[Optional[dict[str, Any]], ChatBegin]:
    """``(document to write or None, what was found)``, in this order: a turn
    with this ``client_id`` → replay (nothing written); another hold of this
    kind still live → busy; the day's count of this kind at ``cap`` → cap;
    for a question, the day's sheet reads at ``read_cap`` (when given) →
    read_cap, and a cool-off still running → cooloff; else the hold
    ``{client_id, until: now + lock_s}`` is taken. A hold of the same
    ``client_id`` still live is busy too: that request is still running, and
    a second model call would answer the same message twice. Every refusal
    is decided before the hold, so it costs her sheet nothing."""
    if kind not in _CHAT_LOCKS:
        raise ValueError(f"a12 chat: unknown turn kind {kind!r}")
    doc = inbox_chat_rolled(current, now)
    used, tickets, reads = doc["used"], doc["tickets_today"], doc["reads_today"]
    for turn in doc["turns"]:
        if turn.get("client_id") == client_id:
            return None, ChatBegin(CHAT_REPLAY, dict(turn), used, tickets, reads)
    lock_key = _CHAT_LOCKS[kind]
    if _chat_lock_live(doc.get(lock_key), now):
        return None, ChatBegin(CHAT_BUSY, None, used, tickets, reads)
    if doc[_CHAT_COUNTS[kind]] >= cap:
        return None, ChatBegin(CHAT_CAP, None, used, tickets, reads)
    if kind == CHAT_QUESTION:
        if read_cap is not None and reads >= read_cap:
            return None, ChatBegin(CHAT_READ_CAP, None, used, tickets, reads)
        cooloff = _chat_cooloff_live(doc.get("cooloff"), now)
        if cooloff is not None:
            return None, ChatBegin(CHAT_COOLOFF, None, used, tickets, reads, cooloff)
    doc[lock_key] = {"client_id": client_id, "until": (now + timedelta(seconds=lock_s)).isoformat()}
    doc["expire_at"] = now + timedelta(days=INBOX_CHAT_TTL_DAYS)
    return doc, ChatBegin(CHAT_GO, None, used, tickets, reads)


def _chat_pruned(turns: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """At most :data:`INBOX_CHAT_MAX_TURNS`, the newest kept, none older than
    :data:`INBOX_CHAT_KEEP_DAYS` (a turn whose time cannot be read goes too)."""
    floor = now - timedelta(days=INBOX_CHAT_KEEP_DAYS)
    kept = [t for t in turns if (_parse_moment(t.get("at")) or floor - timedelta(seconds=1)) >= floor]
    return kept[-INBOX_CHAT_MAX_TURNS:]


def inbox_chat_finished(
    current: Optional[dict[str, Any]], *, client_id: str, turn: Optional[dict[str, Any]],
    counted: bool, now: datetime, kind: str = CHAT_QUESTION, read: bool = False,
    cooloff: Optional[dict[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    """The document after a turn of ``kind`` ends, or ``None`` — write
    nothing — when there is no document (a disconnect deleted it while the
    work ran: it is not brought back). ``turn`` is appended unless a turn with
    its ``client_id`` is already there (``None``: a failure, nothing stored);
    the history is pruned; the day's count of this kind goes up by one when
    ``counted``; ``read`` — the turn reached her sheet — adds one to the
    day's reads and sets the cool-off to ``cooloff`` (``None`` ends any);
    the hold is released only if it is still this ``client_id``'s."""
    if kind not in _CHAT_LOCKS:
        raise ValueError(f"a12 chat: unknown turn kind {kind!r}")
    if current is None:
        return None
    doc = inbox_chat_rolled(current, now)
    turns = doc["turns"]
    if turn is not None and not any(t.get("client_id") == client_id for t in turns):
        turns.append(dict(turn))
    doc["turns"] = _chat_pruned(turns, now)
    if counted:
        doc[_CHAT_COUNTS[kind]] += 1
    if read:
        doc["reads_today"] += 1
        doc["cooloff"] = dict(cooloff) if cooloff else None
    lock_key = _CHAT_LOCKS[kind]
    if isinstance(doc.get(lock_key), dict) and doc[lock_key].get("client_id") == client_id:
        doc[lock_key] = None
    doc["expire_at"] = now + timedelta(days=INBOX_CHAT_TTL_DAYS)
    return doc


def inbox_chat_cleared(
    current: Optional[dict[str, Any]], *, now: datetime,
) -> tuple[Optional[dict[str, Any]], int]:
    """``(document to write or None, how many turns went)``: every turn goes;
    the day, the counts, the cool-off and any hold stay — clearing never
    resets a cap."""
    if current is None:
        return None, 0
    doc = inbox_chat_rolled(current, now)
    cleared = len(doc["turns"])
    doc["turns"] = []
    doc["expire_at"] = now + timedelta(days=INBOX_CHAT_TTL_DAYS)
    return doc, cleared


def _inbox_chat_ref(user_id: str):
    return _db().collection(INBOX_CHAT).document(_require_inbox_user(user_id))


def _inbox_chat_read(txn, ref) -> Optional[dict[str, Any]]:
    snaps = [snap for snap in txn.get_all([ref]) if snap.exists]
    return (snaps[0].to_dict() or {}) if snaps else None


def _inbox_chat_write(txn, ref, user_id: str, doc: dict[str, Any]) -> None:
    # Whole, not merged: the history is replaced as one list, and a field the
    # rules dropped must not survive in the stored document.
    txn.set(ref, {**doc, "user_id": user_id, "updated_at": _now()})


def get_inbox_chat(user_id: str) -> Optional[dict[str, Any]]:
    """Her chat document as stored, ``None`` when she never chatted. One read."""
    snap = _inbox_chat_ref(user_id).get(timeout=_CHAT_IO_TIMEOUT_S)
    return (snap.to_dict() or {}) if snap.exists else None


def begin_inbox_chat_turn(
    user_id: str, *, client_id: str, now: datetime, cap: int,
    lock_s: int = INBOX_CHAT_LOCK_SECONDS, kind: str = CHAT_QUESTION, read_cap: Optional[int] = None,
) -> ChatBegin:
    """Begin a question or a report in ONE transaction — roll the day, replay,
    busy, cap, read cap, cool-off, take the hold — by :func:`inbox_chat_begun`,
    against what is stored at commit time. Same caveat as :func:`take_inbox_lease`: not
    emulator-tested; the offline tests drive it through the in-memory
    transaction."""
    ref = _inbox_chat_ref(user_id)

    def _apply(txn) -> ChatBegin:
        doc, result = inbox_chat_begun(
            _inbox_chat_read(txn, ref), client_id=client_id, now=now, cap=cap, lock_s=lock_s, kind=kind,
            read_cap=read_cap)
        if doc is not None:
            _inbox_chat_write(txn, ref, user_id, doc)
        return result

    return _transact(_apply)


def finish_inbox_chat_turn(
    user_id: str, *, client_id: str, turn: Optional[dict[str, Any]], counted: bool,
    now: datetime, kind: str = CHAT_QUESTION, read: bool = False, cooloff: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """End a question or a report in ONE transaction (:func:`inbox_chat_finished`).
    Returns the document as written — ``{}`` when there was none to write to."""
    ref = _inbox_chat_ref(user_id)

    def _apply(txn) -> dict[str, Any]:
        doc = inbox_chat_finished(
            _inbox_chat_read(txn, ref), client_id=client_id, turn=turn, counted=counted, now=now, kind=kind,
            read=read, cooloff=cooloff)
        if doc is None:
            return {}
        _inbox_chat_write(txn, ref, user_id, doc)
        return doc

    return _transact(_apply)


def clear_inbox_chat(user_id: str, *, now: datetime) -> tuple[dict[str, Any], int]:
    """Clear her turns in ONE transaction (:func:`inbox_chat_cleared`).
    Returns ``(the document as it then reads, how many turns went)``; with no
    document nothing is written and the day's empty reading comes back."""
    ref = _inbox_chat_ref(user_id)

    def _apply(txn) -> tuple[dict[str, Any], int]:
        doc, cleared = inbox_chat_cleared(_inbox_chat_read(txn, ref), now=now)
        if doc is None:
            return inbox_chat_rolled(None, now), 0
        _inbox_chat_write(txn, ref, user_id, doc)
        return doc, cleared

    return _transact(_apply)


def delete_inbox_chat(user_id: str) -> None:
    """Delete her chat document, by id. Nothing there is not an error."""
    _inbox_chat_ref(user_id).delete(timeout=_CHAT_IO_TIMEOUT_S)


# --------------------------------------------------------------------------- #
# PR Writer (a13): brand cards and PR runs
# --------------------------------------------------------------------------- #
# Access patterns — the only reads this section issues:
#
#   brand_cards/{brand_id}                get by id (each run start, card editor)
#   brand_cards/{brand_id}/history/{rev}  newest first on ``revision``
#   pr_runs/{run_id}                      get by id, then the participant check
#   pr_runs  where participants array-contains <uid>
#            order by updated_at DESC, __name__ DESC, limit, start_after
#                                         THE one composite (firestore.indexes.json)
#   pr_runs/{id}/versions/{0001..}        get by id; list ordered on ``version``
#   pr_runs/{id}/events/{000001..}        list ordered on ``seq``
#   pr_runs/{id}/steps/{v001_<step>}      get by id
#
# Subcollection orderings are single-field and served by automatic indexes.
#
# Tenancy: ``brand_cards`` is shared workspace config (one card per seo_geo
# brand id; who may edit is the router's role check). A run's tenant key is
# ``participants`` — owner + the card's reviewers at creation + people added
# explicitly. Every read and write here takes the caller's user id and a
# non-participant is answered exactly as if the run did not exist (``None``
# from reads, :class:`PrNotFound` from writes; the router says 404). Admins are
# NOT participants by default (owner decision 2026-10-27).
#
# Human-only: a run reaches ``approved`` in exactly one place,
# :func:`record_pr_signoff`, which takes a human participant's id. The writes
# the pipeline makes (:func:`create_pr_run`, :func:`complete_pr_step`,
# :func:`create_pr_version`) cannot set that status, sign-offs, quote
# approvals, escalation clearance or participants.
#
# Denormalised on the run doc, each with ONE writer:
#   open_verify_count, quotes, latest_version  <- create_pr_version
#   quotes[].status / attested_by              <- attest_pr_quote
#   event_count                                <- _append_pr_event (same txn)

BRAND_CARDS = "brand_cards"
PR_RUNS = "pr_runs"
_BRAND_CARD_HISTORY = "history"
_PR_VERSIONS = "versions"
_PR_EVENTS = "events"
_PR_STEP_DOCS = "steps"

#: Exactly the AI core's ids (``pr_writer_agent.content_types.CONTENT_TYPES``),
#: in its order. A literal, not an import: the shared store must not load an
#: agent package. ``tests/test_pr_writer_store.py`` pins the two equal.
PR_CONTENT_TYPES = (
    "press_release", "media_advisory", "product_launch", "partnership",
    "milestone", "award", "event", "thought_leadership",
)
PR_STEPS = ("intake", "research", "angle", "draft", "fact_check", "seo", "distribution", "qa")
PR_BRIEF_SOURCES = ("stated", "extracted", "missing")
PR_FACT_STATUSES = ("verified", "needs_confirmation", "removed")
PR_QUOTE_STATUSES = ("pending", "approved", "rejected")
PR_REVIEW_ROLES = ("editorial", "brand", "compliance")
PR_SIGNOFF_ROLES = PR_REVIEW_ROLES + ("final",)
#: Statuses the pipeline may set. ``approved`` and ``changes_requested`` are
#: NOT here — only a human sign-off reaches them.
PR_PIPELINE_STATUSES = ("intake", "in_progress", "needs_input", "escalated", "in_review", "failed")
_RUN_APPROVED = "approved"
_RUN_CHANGES_REQUESTED = "changes_requested"
#: The identity the pipeline writes under. Never accepted as a human actor.
PR_AGENT_ACTOR = "agent:a13"
_NON_HUMAN_ACTORS = frozenset({"a13", "agent", "system", "cron", "pr_writer", "pr-writer"})
_NON_HUMAN_PREFIXES = ("agent:", "system:", "cron:", "service:")

#: Evidence rows kept on the run doc. One research round reads 8 pages
#: (Blog Writer's READS_PER_ROUND) at ~3-5 claims each; two rounds is ~60,
#: about twice what a 400-700-word release needs for its fact-check table.
#: Each row's text fields are clipped (below), so 60 rows stay under ~250 KB
#: and the run doc keeps headroom under Firestore's 1 MiB with brief, quotes
#: and sign-offs beside it. Rows past the cap are dropped deterministically
#: (first 60 kept) and counted in ``evidence_dropped`` — never silently.
PR_EVIDENCE_CAP = 60
_PR_EVIDENCE_TEXT_CHARS = 1000
_PR_EVIDENCE_URL_CHARS = 2048
_PR_EVIDENCE_KEYS_CAP = 12
PR_PARTICIPANTS_CAP = 25
PR_QUOTES_CAP = 20
PR_FACT_ROWS_CAP = 200
PR_VERSIONS_CAP = 50
PR_EVENTS_CAP = 2000
PR_LIST_PAGE_MAX = 50
_PR_BRIEF_FIELDS_CAP = 40
_PR_TEXT_CHARS = 4000
_PR_TITLE_CHARS = 300
#: Firestore refuses documents over 1 MiB; refuse ours a little earlier with
#: an error that says which document, instead of an opaque INVALID_ARGUMENT.
_PR_DOC_BYTES_CAP = 900_000
_BRAND_CARD_BYTES_CAP = 200_000
#: The unordered fallback's ceiling (index not built yet). At the cap the read
#: reports failure rather than a wrong page — the ``asks`` rule.
_PR_LIST_SCAN_CAP = 1000
_PR_IO_TIMEOUT_S = 20.0
_PR_LIST_FIELDS = (
    "user_id", "brand_id", "content_type", "title", "status",
    "latest_version", "open_verify_count", "created_at", "updated_at",
)
_PR_BRAND_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,99}$")
_PR_RUN_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_PR_QUOTE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
#: Same shape as the AI core's qa.VERIFY: ``[VERIFY]`` or ``[VERIFY: what]``.
_PR_VERIFY_RE = re.compile(r"\[VERIFY(?::[^\]]*)?\]")
_PR_STEP_PATCH_KEYS = frozenset({"title", "content_type", "brief", "evidence", "angle", "status",
                                 "escalation_reason"})

_pr_runs_index_missing_at: float | None = None


class PrStoreError(Exception):
    """Base for the PR Writer store. Router mapping: :class:`PrNotFound` 404,
    :class:`PrConflict` (and subclasses) 409, :class:`PrActorRefused` 403,
    :class:`PrCapReached` 413, ``ValueError`` 422."""


class PrNotFound(PrStoreError):
    """No such run — or the caller is not one of its participants."""


class PrConflict(PrStoreError):
    """The write was refused because the stored state moved or forbids it."""


class BrandCardConflict(PrConflict):
    def __init__(self, brand_id: str, current_revision: int, expected_revision: int):
        self.brand_id = brand_id
        self.current_revision = current_revision
        self.expected_revision = expected_revision
        super().__init__(
            f"brand card {brand_id!r} is at revision {current_revision}, "
            f"not {expected_revision} — reload and re-apply the edit")


class PrAlreadyExists(PrConflict):
    """A create-only document (version, event, step output, card history) is
    already written; it is never overwritten."""


class PrStaleVersion(PrConflict):
    """The write named a version (or quote text) that is no longer current."""


class PrRunLocked(PrConflict):
    """The run is approved; its locked version is never edited."""


class PrStepAlreadyDone(PrConflict):
    """The step is already checkpointed for this round."""


class PrSignoffBlocked(PrConflict):
    def __init__(self, blockers: list[str]):
        self.blockers = list(blockers)
        super().__init__("final sign-off blocked: " + "; ".join(self.blockers))


class PrActorRefused(PrStoreError):
    """The actor is missing or is not a person."""


class PrCapReached(PrStoreError):
    """A size or count cap on the run was reached."""


# --- small pure helpers ------------------------------------------------------

def _pr_json_bytes(value: Any) -> int:
    return len(json.dumps(value, default=str, separators=(",", ":")).encode("utf-8"))


def _pr_check_size(what: str, value: Any, cap: int) -> None:
    size = _pr_json_bytes(value)
    if size > cap:
        raise PrCapReached(f"{what} is {size} bytes; the cap is {cap}")


def _pr_clip(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _pr_require_human(actor_id: Any) -> str:
    """The id of a signed-in person, or :class:`PrActorRefused`. The pipeline's
    own identity and any service-ish sentinel are refused by name."""
    actor = str(actor_id or "").strip()
    lowered = actor.lower()
    if not actor or lowered in _NON_HUMAN_ACTORS or lowered.startswith(_NON_HUMAN_PREFIXES):
        raise PrActorRefused("this action needs a signed-in person's id")
    return actor


def _pr_clean_user_ids(values: Any, what: str) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, (list, tuple)):
        raise ValueError(f"{what} must be a list of user ids")
    out: list[str] = []
    for value in values:
        uid = str(value or "").strip()
        if not uid or "/" in uid or len(uid) > 128:
            raise ValueError(f"{what}: not a user id: {value!r}")
        if uid not in out:
            out.append(uid)
    return out


def _pr_content_type(value: Any) -> str:
    if value not in PR_CONTENT_TYPES:
        raise ValueError(f"content_type must be one of {PR_CONTENT_TYPES}")
    return value


def _pr_printed(value: Any) -> Any:
    """``value`` without what is never printed: ``blocks[].last_comment`` (a
    reviewer's comment on a block). Headline/subhead alternates stay — they
    are handed to reviewers as part of the package."""
    if isinstance(value, dict):
        return {k: ([{bk: bv for bk, bv in b.items() if bk != "last_comment"} if isinstance(b, dict) else b
                     for b in v] if k == "blocks" and isinstance(v, list) else _pr_printed(v))
                for k, v in value.items()}
    if isinstance(value, list):
        return [_pr_printed(v) for v in value]
    return value


def _pr_brand_id(brand_id: Any) -> str:
    if not isinstance(brand_id, str) or not _PR_BRAND_ID_RE.match(brand_id):
        raise ValueError(f"not a brand id: {brand_id!r}")
    return brand_id


def quote_text_hash(text: str) -> str:
    """sha256 of the quote with whitespace collapsed. Whitespace is the only
    thing normalised: a changed word, letter case or comma is an edit, and an
    edited quote goes back to pending (blueprint §7, §11)."""
    return hashlib.sha256(" ".join(str(text or "").split()).encode("utf-8")).hexdigest()


def normalize_pr_brief(brief: Any) -> dict[str, dict[str, Any]]:
    """``{field: {"value", "source"}}`` with ``source`` one of
    :data:`PR_BRIEF_SOURCES`. A stated/extracted field with an empty value is
    stored as ``missing`` — a blank is not an answer."""
    if brief is None:
        return {}
    if not isinstance(brief, dict):
        raise ValueError("brief must be a mapping of field -> {value, source}")
    if len(brief) > _PR_BRIEF_FIELDS_CAP:
        raise ValueError(f"brief has more than {_PR_BRIEF_FIELDS_CAP} fields")
    out: dict[str, dict[str, Any]] = {}
    for key, entry in brief.items():
        if not isinstance(key, str) or not re.match(r"^[a-z][a-z0-9_]{0,63}$", key):
            raise ValueError(f"brief field name not allowed: {key!r}")
        if not isinstance(entry, dict) or entry.get("source") not in PR_BRIEF_SOURCES:
            raise ValueError(f"brief.{key} needs a source in {PR_BRIEF_SOURCES}")
        source = entry["source"]
        value = None if source == "missing" else entry.get("value")
        if value is None or value == "" or value == [] or value == {}:
            source, value = "missing", None
        out[key] = {"value": value, "source": source}
    return out


def merge_pr_brief(current: Any, incoming: Any) -> dict[str, dict[str, Any]]:
    """Fold ``incoming`` into ``current``. A field the user STATED is a hard
    requirement: only another stated value replaces it, never an extracted
    guess or a "missing"."""
    merged = {k: dict(v) for k, v in (current or {}).items()}
    for key, entry in normalize_pr_brief(incoming).items():
        held = merged.get(key) or {}
        if held.get("source") == "stated" and entry["source"] != "stated":
            continue
        merged[key] = entry
    return merged


def normalize_pr_evidence(items: Any) -> tuple[list[dict[str, Any]], int]:
    """Clip each row and keep the first :data:`PR_EVIDENCE_CAP`. Returns
    ``(rows, dropped)``; the caller stores ``dropped`` so the cap is visible."""
    if items is None:
        return [], 0
    if not isinstance(items, list):
        raise ValueError("evidence must be a list")
    rows: list[dict[str, Any]] = []
    for item in items[:PR_EVIDENCE_CAP]:
        if not isinstance(item, dict):
            raise ValueError("each evidence row must be a mapping")
        row: dict[str, Any] = {}
        for key in list(item)[:_PR_EVIDENCE_KEYS_CAP]:
            value = item[key]
            limit = _PR_EVIDENCE_URL_CHARS if key == "url" else _PR_EVIDENCE_TEXT_CHARS
            row[str(key)[:64]] = value[:limit] if isinstance(value, str) else (
                value if isinstance(value, (int, float, bool)) or value is None else str(value)[:limit])
        rows.append(row)
    return rows, max(0, len(items) - PR_EVIDENCE_CAP)


def normalize_pr_fact_checks(rows: Any) -> list[dict[str, Any]]:
    """Fact-check rows with ``status`` folded onto :data:`PR_FACT_STATUSES`.
    Anything unrecognised becomes ``needs_confirmation`` — fail closed, so an
    odd label can never clear a flag."""
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise ValueError("fact_checks must be a list")
    if len(rows) > PR_FACT_ROWS_CAP:
        raise PrCapReached(f"more than {PR_FACT_ROWS_CAP} fact-check rows")
    out = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("each fact-check row must be a mapping")
        status = re.sub(r"[\s-]+", "_", str(row.get("status") or "").strip().lower())
        out.append(dict(row) | {"status": status if status in PR_FACT_STATUSES else "needs_confirmation"})
    return out


def count_open_verify(package: Any, fact_checks: list[dict[str, Any]]) -> int:
    """Open ``[VERIFY]`` flags: the larger of the rows still needing
    confirmation and the DISTINCT ``[VERIFY…]`` markers left anywhere in the
    package. Distinct, because a package carries the same draft more than
    once (markdown and blocks); a verified row never clears a marker still
    printed in the draft, and any marker at all keeps the count above 0.
    A reviewer's ``blocks[].last_comment`` is not printed and is not scanned."""
    open_rows = sum(1 for r in fact_checks if r.get("status") == "needs_confirmation")
    text = json.dumps(_pr_printed(package), default=str, ensure_ascii=False)
    markers = set(_PR_VERIFY_RE.findall(text))
    if "[VERIFY" in text and not markers:
        markers = {"[VERIFY"}  # malformed marker: still open
    return max(open_rows, len(markers))


def _pr_normalize_incoming_quotes(quotes: Any) -> list[dict[str, Any]]:
    if quotes is None:
        return []
    if not isinstance(quotes, list):
        raise ValueError("quotes must be a list")
    if len(quotes) > PR_QUOTES_CAP:
        raise PrCapReached(f"more than {PR_QUOTES_CAP} quotes")
    out, seen = [], set()
    for q in quotes:
        if not isinstance(q, dict):
            raise ValueError("each quote must be a mapping")
        qid = str(q.get("quote_id") or "")
        if not _PR_QUOTE_ID_RE.match(qid):
            raise ValueError(f"quote_id not allowed: {qid!r}")
        if qid in seen:
            raise ValueError(f"duplicate quote_id {qid!r}")
        seen.add(qid)
        text = str(q.get("text") or "").strip()
        if not text:
            raise ValueError(f"quote {qid!r} has no text")
        out.append({
            "quote_id": qid,
            "speaker": _pr_clip(q.get("speaker"), 200),
            "title": _pr_clip(q.get("title"), 200),
            "organization": _pr_clip(q.get("organization"), 200),
            "text": text[:_PR_TEXT_CHARS],
            "text_hash": quote_text_hash(text[:_PR_TEXT_CHARS]),
        })
    return out


def reset_changed_quotes(previous: Any, incoming: Any) -> list[dict[str, Any]]:
    """The quote states for a new version. Deterministic and hash-based: a
    quote keeps its status/attestation only when the previous state has the
    same ``quote_id`` AND the same ``text_hash``, speaker, title and
    organization. Anything else — new quote, edited text, re-attributed — is
    ``pending`` with no attestation. Quotes absent from ``incoming`` drop."""
    prev = {str(q.get("quote_id")): q for q in (previous or []) if isinstance(q, dict)}
    out = []
    for q in _pr_normalize_incoming_quotes(incoming):
        old = prev.get(q["quote_id"]) or {}
        same = old and all(old.get(k) == q[k] for k in ("text_hash", "speaker", "title", "organization"))
        if same and old.get("status") in PR_QUOTE_STATUSES:
            carried = {k: old.get(k) for k in ("status", "attested_by", "attested_at", "note")}
        else:
            carried = {"status": "pending", "attested_by": None, "attested_at": None, "note": ""}
        out.append(q | carried)
    return out


def pr_build_round(run: dict[str, Any]) -> int:
    """The version the pipeline is currently building (latest + 1)."""
    return int(run.get("latest_version") or 0) + 1


def pr_step_done(run: dict[str, Any], step: str) -> bool:
    """Is ``step`` already checkpointed for the round being built? The pipeline
    asks this before spending a model call."""
    return ((run.get("steps") or {}).get(step) or {}).get("round") == pr_build_round(run)


def pr_final_blockers(run: dict[str, Any]) -> list[str]:
    """Why the final sign-off would be refused right now (empty = allowed).
    Pure, so the UI can show the same list the transaction enforces."""
    latest = int(run.get("latest_version") or 0)
    if latest == 0:
        return ["there is no draft version yet"]
    blockers = []
    open_verify = int(run.get("open_verify_count") or 0)
    if open_verify:
        blockers.append(f"{open_verify} [VERIFY] flag(s) still open on v{latest}")
    unapproved = [q.get("quote_id") for q in run.get("quotes") or [] if q.get("status") != "approved"]
    if unapproved:
        blockers.append("quote(s) not approved: " + ", ".join(map(str, unapproved)))
    esc = run.get("escalation") or {}
    if esc.get("flagged") and not esc.get("cleared_by"):
        blockers.append("escalation not cleared")
    signoffs = run.get("signoffs") or {}
    for role in PR_REVIEW_ROLES:
        s = signoffs.get(role) or {}
        if s.get("decision") != "approve" or s.get("version") != latest:
            blockers.append(f"{role} sign-off missing on v{latest}")
    return blockers


def _pr_encode_cursor(row: dict[str, Any]) -> str:
    raw = json.dumps([str(row.get("updated_at") or ""), str(row.get("id") or "")])
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")


def _pr_decode_cursor(cursor: str) -> tuple[str, str]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode("utf-8")
        updated_at, run_id = json.loads(raw)
    except Exception as exc:
        raise ValueError("bad cursor") from exc
    if not isinstance(updated_at, str) or not isinstance(run_id, str) or not _PR_RUN_ID_RE.match(run_id):
        raise ValueError("bad cursor")
    return updated_at, run_id


# --- brand cards ---------------------------------------------------------------

def _brand_card_ref(brand_id: str):
    return _db().collection(BRAND_CARDS).document(_pr_brand_id(brand_id))


def get_brand_card(brand_id: str) -> Optional[dict[str, Any]]:
    """``{brand_id, revision, card, created_at, updated_at, updated_by}`` or
    ``None`` when the brand has no card yet (revision 0). One read."""
    snap = _brand_card_ref(brand_id).get()
    return ((snap.to_dict() or {}) | {"brand_id": brand_id}) if snap.exists else None


def save_brand_card(
    brand_id: str, card: dict[str, Any], *, expected_revision: int, actor_id: str
) -> dict[str, Any]:
    """Replace the card IF it is still at ``expected_revision`` (0 = create).

    Optimistic concurrency in one transaction: a stale revision raises
    :class:`BrandCardConflict` (router: 409) and nothing is written or merged.
    On success the prior revision is copied, create-only, to
    ``brand_cards/{id}/history/{rev:06d}`` and the card becomes
    ``revision + 1``. ``card["reviewers"]`` (user ids) is who a new run adds
    as participants. Validating ``brand_id`` against the seo_geo registry is
    the caller's job. 1 read + 2 writes (1 on create)."""
    actor = _pr_require_human(actor_id)
    if not isinstance(card, dict):
        raise ValueError("card must be a mapping")
    if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 0:
        raise ValueError("expected_revision must be a non-negative integer")
    card = dict(card) | {"reviewers": _pr_clean_user_ids(card.get("reviewers"), "reviewers")}
    _pr_check_size("brand card", card, _BRAND_CARD_BYTES_CAP)
    ref = _brand_card_ref(brand_id)

    def _apply(txn) -> dict[str, Any]:
        snap = ref.get(transaction=txn)
        current = (snap.to_dict() or {}) if snap.exists else None
        current_rev = int((current or {}).get("revision") or 0)
        if current_rev != expected_revision:
            raise BrandCardConflict(brand_id, current_rev, expected_revision)
        now = _now()
        if current is not None:
            txn.create(ref.collection(_BRAND_CARD_HISTORY).document(f"{current_rev:06d}"),
                       current | {"superseded_at": now, "superseded_by": actor})
        doc = {
            "brand_id": brand_id,
            "revision": current_rev + 1,
            "card": card,
            "created_at": (current or {}).get("created_at") or now,
            "updated_at": now,
            "updated_by": actor,
        }
        txn.set(ref, doc)
        return doc

    return _transact(_apply)


def list_brand_card_history(brand_id: str, limit: int = 20) -> list[dict[str, Any]]:
    """Prior revisions, newest first (single-field order on ``revision``)."""
    docs = (_brand_card_ref(brand_id).collection(_BRAND_CARD_HISTORY)
            .order_by("revision", direction=firestore.Query.DESCENDING)
            .limit(max(1, min(int(limit), 100))).stream())
    return [doc.to_dict() or {} for doc in docs]


# --- runs ------------------------------------------------------------------------

def _pr_run_ref(run_id: str):
    if not isinstance(run_id, str) or not _PR_RUN_ID_RE.match(run_id):
        raise PrNotFound("no such run")
    return _db().collection(PR_RUNS).document(run_id)


def _pr_participant_run(txn, ref, user_id: str) -> dict[str, Any]:
    """The run as read inside ``txn`` — :class:`PrNotFound` when it does not
    exist OR ``user_id`` is not a participant (indistinguishable on purpose)."""
    snap = ref.get(transaction=txn)
    run = (snap.to_dict() or {}) if snap.exists else None
    if run is None or not user_id or user_id not in (run.get("participants") or []):
        raise PrNotFound("no such run")
    return run | {"id": ref.id}


def _pr_refuse_locked(run: dict[str, Any]) -> None:
    if run.get("status") == _RUN_APPROVED:
        raise PrRunLocked(f"run is approved (v{run.get('approved_version')}); it is locked")


def _pr_refuse_escalated(run: dict[str, Any]) -> None:
    """Blueprint §8: an escalated topic pauses drafting until a person clears it."""
    esc = run.get("escalation") or {}
    if esc.get("flagged") and not esc.get("cleared_by"):
        raise PrConflict("run is escalated; a person must clear it before drafting continues")


def _append_pr_event(txn, run_ref, run: dict[str, Any], kind: str, actor: str, now: str,
                     **data: Any) -> dict[str, Any]:
    """Create-only event ``pr_runs/{id}/events/{seq:06d}`` in ``txn``. ``seq``
    comes from the run's ``event_count`` read in the same transaction, so two
    racing writers cannot share one. Returns the run patch to merge."""
    seq = int(run.get("event_count") or 0) + 1
    if seq > PR_EVENTS_CAP:
        raise PrCapReached(f"run has {PR_EVENTS_CAP} events")
    txn.create(run_ref.collection(_PR_EVENTS).document(f"{seq:06d}"),
               {"seq": seq, "kind": kind, "actor_id": actor, "at": now, **data})
    return {"event_count": seq}


def _pr_commit(fn: Callable[[Any], Any]) -> Any:
    """``_transact`` with a create that lost a race reported as the store's own
    conflict rather than a raw API error."""
    try:
        return _transact(fn)
    except gexc.AlreadyExists as exc:
        raise PrAlreadyExists(str(exc)) from exc


def create_pr_run(
    *, owner_id: str, brand_id: str, content_type: str, title: str,
    brief: dict[str, Any] | None = None, participants: list[str] | tuple = (),
) -> dict[str, Any]:
    """Start a run. ``participants`` = owner + the brand card's ``reviewers``
    as they stand now + ``participants`` given here. Records which card
    revision the run started from (0 = no card yet). 1 read + 2 writes."""
    owner = _pr_require_human(owner_id)
    _pr_content_type(content_type)
    title = _pr_clip(title, _PR_TITLE_CHARS)
    if not title:
        raise ValueError("a run needs a title (the news in one sentence)")
    card = get_brand_card(brand_id)
    reviewers = _pr_clean_user_ids(((card or {}).get("card") or {}).get("reviewers"), "reviewers")
    members = _pr_clean_user_ids([owner, *reviewers, *list(participants or ())], "participants")
    if len(members) > PR_PARTICIPANTS_CAP:
        raise PrCapReached(f"more than {PR_PARTICIPANTS_CAP} participants")
    run_id = uuid.uuid4().hex
    ref = _db().collection(PR_RUNS).document(run_id)
    now = _now()
    doc: dict[str, Any] = {
        "user_id": owner,
        "participants": members,
        "brand_id": brand_id,
        "brand_card_revision": int((card or {}).get("revision") or 0),
        "content_type": content_type,
        "title": title,
        "status": "intake",
        "brief": normalize_pr_brief(brief),
        "evidence": [],
        "evidence_dropped": 0,
        "angle": "",
        "quotes": [],
        "signoffs": {},
        "latest_version": 0,
        "open_verify_count": 0,
        "escalation": {"flagged": False, "reason": "", "flagged_at": None,
                       "cleared_by": None, "cleared_at": None, "note": ""},
        "steps": {},
        "event_count": 0,
        "created_at": now,
        "updated_at": now,
    }
    _pr_check_size("run", doc, _PR_DOC_BYTES_CAP)

    def _apply(txn) -> dict[str, Any]:
        created = doc | _append_pr_event(txn, ref, doc, "run_created", owner, now)
        txn.create(ref, created)
        return created | {"id": run_id}

    return _pr_commit(_apply)


def get_pr_run(run_id: str, user_id: str) -> Optional[dict[str, Any]]:
    """The run, or ``None`` when it does not exist or ``user_id`` is not a
    participant (router: 404 either way). One read."""
    if not user_id or not isinstance(run_id, str) or not _PR_RUN_ID_RE.match(run_id):
        return None
    snap = _db().collection(PR_RUNS).document(run_id).get()
    run = (snap.to_dict() or {}) if snap.exists else None
    if run is None or user_id not in (run.get("participants") or []):
        return None
    return run | {"id": run_id}


def list_pr_runs(
    user_id: str, *, limit: int = 20, cursor: str | None = None
) -> Optional[dict[str, Any]]:
    """The caller's runs (any they participate in), most recently updated
    first: ``{"runs": [...], "next_cursor": str | None}``. Rows carry only
    :data:`_PR_LIST_FIELDS` + ``id``. ``None`` means the read failed.

    One query, ``participants array-contains`` + ``updated_at DESC`` (+ the
    doc id as tie-break) — needs the ``pr_runs`` composite in
    ``firestore.indexes.json``. Until it is built the refused query falls back
    to the array-contains filter alone (automatic index), sorted here and
    capped at :data:`_PR_LIST_SCAN_CAP`. Cost: ``limit + 1`` reads per page
    (fallback: every one of the caller's runs)."""
    global _pr_runs_index_missing_at
    if not user_id:
        return {"runs": [], "next_cursor": None}
    limit = max(1, min(int(limit), PR_LIST_PAGE_MAX))
    after = _pr_decode_cursor(cursor) if cursor else None
    doc_id = "__name__"  # FieldPath.document_id(); a str cursor value becomes a doc reference
    scoped = _db().collection(PR_RUNS).where(
        filter=firestore.FieldFilter("participants", "array_contains", user_id))

    def _page(rows: list[dict[str, Any]]) -> dict[str, Any]:
        more = len(rows) > limit
        rows = rows[:limit]
        return {"runs": rows, "next_cursor": _pr_encode_cursor(rows[-1]) if more and rows else None}

    now = time.monotonic()
    known_missing = (_pr_runs_index_missing_at is not None
                     and (now - _pr_runs_index_missing_at) < _RUNS_INDEX_RETRY_SECONDS)
    if not known_missing:
        try:
            query = (scoped.order_by("updated_at", direction=firestore.Query.DESCENDING)
                     .order_by(doc_id, direction=firestore.Query.DESCENDING))
            if after:
                query = query.start_after({"updated_at": after[0], doc_id: after[1]})
            docs = query.select(list(_PR_LIST_FIELDS)).limit(limit + 1).stream(timeout=_PR_IO_TIMEOUT_S)
            rows = [(doc.to_dict() or {}) | {"id": doc.id} for doc in docs]
            _pr_runs_index_missing_at = None
            return _page(rows)
        except Exception:
            _pr_runs_index_missing_at = now
            logger.warning(
                "pr_runs: the ordered read was refused — build the composite "
                "(participants CONTAINS, updated_at DESC). Sorting in process.",
                exc_info=True)
    try:
        docs = scoped.select(list(_PR_LIST_FIELDS)).limit(_PR_LIST_SCAN_CAP).stream(timeout=_PR_IO_TIMEOUT_S)
        rows = [(doc.to_dict() or {}) | {"id": doc.id} for doc in docs]
    except Exception:
        logger.warning("could not read pr_runs", exc_info=True)
        return None
    if len(rows) >= _PR_LIST_SCAN_CAP:
        logger.warning("pr_runs: %s+ runs for one caller; the unordered read reports "
                       "failure rather than a wrong page — build the index", _PR_LIST_SCAN_CAP)
        return None
    key = lambda r: (str(r.get("updated_at") or ""), str(r.get("id") or ""))  # noqa: E731
    rows.sort(key=key, reverse=True)
    if after:
        rows = [r for r in rows if key(r) < after]
    return _page(rows)


def add_pr_participant(run_id: str, *, actor_id: str, user_id: str) -> dict[str, Any]:
    """A participant adds someone (a quoted executive, a second reviewer).
    1 read + 2 writes."""
    actor = _pr_require_human(actor_id)
    new_uid = _pr_clean_user_ids([user_id], "user_id")[0]
    ref = _pr_run_ref(run_id)

    def _apply(txn) -> dict[str, Any]:
        run = _pr_participant_run(txn, ref, actor)
        members = list(run.get("participants") or [])
        if new_uid in members:
            return run
        if len(members) >= PR_PARTICIPANTS_CAP:
            raise PrCapReached(f"run already has {PR_PARTICIPANTS_CAP} participants")
        now = _now()
        patch = {"participants": members + [new_uid], "updated_at": now}
        patch |= _append_pr_event(txn, ref, run, "participant_added", actor, now, user_id=new_uid)
        txn.update(ref, patch)
        return run | patch

    return _pr_commit(_apply)


# --- pipeline writes (the agent's ONLY write paths) ------------------------------

def _pr_apply_step_patch(run: dict[str, Any], patch: dict[str, Any], now: str) -> dict[str, Any]:
    unknown = set(patch) - _PR_STEP_PATCH_KEYS
    if unknown:
        raise ValueError(f"the pipeline cannot write {sorted(unknown)}")
    out: dict[str, Any] = {}
    if "title" in patch:
        title = _pr_clip(patch["title"], _PR_TITLE_CHARS)
        if not title:
            raise ValueError("title cannot be blank")
        out["title"] = title
    if "brief" in patch:
        out["brief"] = merge_pr_brief(run.get("brief"), patch["brief"])
    if "evidence" in patch:
        out["evidence"], out["evidence_dropped"] = normalize_pr_evidence(patch["evidence"])
    if "content_type" in patch:
        out["content_type"] = _pr_content_type(patch["content_type"])
    if "angle" in patch:
        out["angle"] = _pr_clip(patch["angle"], _PR_TEXT_CHARS)
    if "status" in patch:
        if patch["status"] not in PR_PIPELINE_STATUSES:
            raise ValueError(f"the pipeline may only set status to one of {PR_PIPELINE_STATUSES}")
        out["status"] = patch["status"]
    if patch.get("escalation_reason"):
        out["escalation"] = {"flagged": True, "reason": _pr_clip(patch["escalation_reason"], _PR_TEXT_CHARS),
                             "flagged_at": now, "cleared_by": None, "cleared_at": None, "note": ""}
        out["status"] = "escalated"
    return out


def complete_pr_step(
    run_id: str, step: str, *, user_id: str, output: Any = None,
    patch: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Checkpoint ``step`` for the round being built, once.

    In one transaction: if the step is already done this round, nothing is
    written and ``(run, False)`` comes back — a retried request never re-runs
    or re-writes it. Otherwise ``output`` (if any) is created at
    ``steps/v{round:03d}_{step}``, the allow-listed ``patch`` fields
    (title, brief, evidence, angle, pipeline status, escalation_reason) land on
    the run, and ``(run, True)`` returns. ``user_id`` is the participant whose
    request drives the pipeline. 1 read + 1-2 writes."""
    if step not in PR_STEPS:
        raise ValueError(f"step must be one of {PR_STEPS}")
    if output is not None:
        _pr_check_size(f"{step} output", output, _PR_DOC_BYTES_CAP)
    ref = _pr_run_ref(run_id)

    def _apply(txn) -> tuple[dict[str, Any], bool]:
        run = _pr_participant_run(txn, ref, user_id)
        _pr_refuse_locked(run)
        if pr_step_done(run, step):
            return run, False
        _pr_refuse_escalated(run)
        now = _now()
        rnd = pr_build_round(run)
        update = _pr_apply_step_patch(run, patch or {}, now)
        update["steps"] = dict(run.get("steps") or {}) | {step: {"round": rnd, "at": now}}
        update["updated_at"] = now
        _pr_check_size("run", run | update, _PR_DOC_BYTES_CAP)
        if output is not None:
            txn.create(ref.collection(_PR_STEP_DOCS).document(f"v{rnd:03d}_{step}"),
                       {"step": step, "round": rnd, "output": output, "at": now})
        txn.update(ref, update)
        return run | update, True

    return _pr_commit(_apply)


def get_pr_step_output(
    run_id: str, step: str, *, user_id: str, round: int | None = None
) -> Optional[dict[str, Any]]:
    """A checkpointed step's stored output (default: the round being built).
    ``None`` when absent or the caller is not a participant. 2 reads."""
    run = get_pr_run(run_id, user_id)
    if run is None or step not in PR_STEPS:
        return None
    rnd = int(round or pr_build_round(run))
    snap = (_db().collection(PR_RUNS).document(run_id).collection(_PR_STEP_DOCS)
            .document(f"v{rnd:03d}_{step}").get())
    return (snap.to_dict() or {}) if snap.exists else None


def create_pr_version(
    run_id: str, *, user_id: str, version: int, package: dict[str, Any],
    fact_checks: list[dict[str, Any]], qa: Any, changes: list[Any],
    quotes: list[dict[str, Any]], created_by: str = PR_AGENT_ACTOR,
    label: str = "", close_step: str | None = None,
) -> dict[str, Any]:
    """Write ``pr_runs/{id}/versions/{version:04d}`` — create-only.

    ``version`` must be exactly ``latest_version + 1`` (else
    :class:`PrStaleVersion`); a version doc that already exists raises
    :class:`PrAlreadyExists` and is never overwritten. In the same transaction
    the run gets ``latest_version``, ``open_verify_count`` (computed here from
    the rows and the package's ``[VERIFY`` markers — never trusted from the
    caller), the quote states from :func:`reset_changed_quotes`, sign-offs
    cleared (they were for the previous version), status ``in_review``, and
    ``close_step`` checkpointed. Refused on an approved run. ``label`` is the
    blueprint's display version (``v1.1``); the integer is the identity.
    1-2 reads + 3 writes."""
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise ValueError("version must be a positive integer")
    if version > PR_VERSIONS_CAP:
        raise PrCapReached(f"a run holds at most {PR_VERSIONS_CAP} versions")
    if not isinstance(package, dict):
        raise ValueError("package must be a mapping")
    if close_step is not None and close_step not in PR_STEPS:
        raise ValueError(f"close_step must be one of {PR_STEPS}")
    rows = normalize_pr_fact_checks(fact_checks)
    incoming_quotes = _pr_normalize_incoming_quotes(quotes)
    if not isinstance(changes, list):
        raise ValueError("changes must be a list")
    open_verify = count_open_verify(package, rows)
    ref = _pr_run_ref(run_id)
    version_ref = ref.collection(_PR_VERSIONS).document(f"{version:04d}")
    created_by = _pr_clip(created_by, 128) or PR_AGENT_ACTOR

    def _apply(txn) -> dict[str, Any]:
        run = _pr_participant_run(txn, ref, user_id)
        _pr_refuse_locked(run)
        _pr_refuse_escalated(run)
        latest = int(run.get("latest_version") or 0)
        if version != latest + 1:
            raise PrStaleVersion(f"run is at v{latest}; the next version is {latest + 1}, not {version}")
        if version_ref.get(transaction=txn).exists:
            raise PrAlreadyExists(f"version {version} already exists")
        if close_step and pr_step_done(run, close_step):
            raise PrStepAlreadyDone(f"{close_step} is already done for v{version}")
        now = _now()
        doc = {
            "run_id": run_id, "version": version, "label": _pr_clip(label, 40) or f"v{version}",
            "package": package, "fact_checks": rows, "open_verify_count": open_verify,
            "qa": qa, "changes": changes, "quotes": incoming_quotes,
            "created_by": created_by, "created_at": now,
        }
        _pr_check_size(f"version {version}", doc, _PR_DOC_BYTES_CAP)
        update: dict[str, Any] = {
            "latest_version": version,
            "open_verify_count": open_verify,
            "quotes": reset_changed_quotes(run.get("quotes"), quotes),
            "signoffs": {},
            "status": "in_review",
            "updated_at": now,
        }
        if close_step:
            update["steps"] = dict(run.get("steps") or {}) | {close_step: {"round": version, "at": now}}
        txn.create(version_ref, doc)
        update |= _append_pr_event(txn, ref, run, "version_created", created_by, now,
                                   version=version, open_verify_count=open_verify)
        txn.update(ref, update)
        return doc

    return _pr_commit(_apply)


def get_pr_version(run_id: str, version: int, *, user_id: str) -> Optional[dict[str, Any]]:
    """One version, participant-scoped. 2 reads."""
    if get_pr_run(run_id, user_id) is None or not isinstance(version, int) or version < 1:
        return None
    snap = (_db().collection(PR_RUNS).document(run_id).collection(_PR_VERSIONS)
            .document(f"{version:04d}").get())
    return (snap.to_dict() or {}) if snap.exists else None


def list_pr_versions(run_id: str, *, user_id: str) -> Optional[list[dict[str, Any]]]:
    """Version summaries oldest first (no package bodies). 1 + N reads."""
    if get_pr_run(run_id, user_id) is None:
        return None
    docs = (_db().collection(PR_RUNS).document(run_id).collection(_PR_VERSIONS)
            .order_by("version").select(["version", "label", "open_verify_count", "created_by", "created_at"])
            .limit(PR_VERSIONS_CAP).stream())
    return [doc.to_dict() or {} for doc in docs]


# --- human actions -----------------------------------------------------------------

def list_pr_events(
    run_id: str, *, user_id: str, after_seq: int = 0, limit: int = 200
) -> Optional[list[dict[str, Any]]]:
    """The run's event trail in order, participant-scoped. 1 + N reads."""
    if get_pr_run(run_id, user_id) is None:
        return None
    docs = (_db().collection(PR_RUNS).document(run_id).collection(_PR_EVENTS)
            .order_by("seq").start_after({"seq": int(after_seq)})
            .limit(max(1, min(int(limit), 500))).stream())
    return [doc.to_dict() or {} for doc in docs]


def add_pr_comment(
    run_id: str, *, actor_id: str, text: str, version: int | None = None
) -> dict[str, Any]:
    """Append a comment event. 1 read + 2 writes."""
    actor = _pr_require_human(actor_id)
    body = _pr_clip(text, _PR_TEXT_CHARS)
    if not body:
        raise ValueError("a comment needs text")
    ref = _pr_run_ref(run_id)

    def _apply(txn) -> dict[str, Any]:
        run = _pr_participant_run(txn, ref, actor)
        now = _now()
        patch = _append_pr_event(txn, ref, run, "comment", actor, now, text=body, version=version)
        patch["updated_at"] = now
        txn.update(ref, patch)
        return {"seq": patch["event_count"], "kind": "comment", "actor_id": actor,
                "at": now, "text": body, "version": version}

    return _pr_commit(_apply)


def attest_pr_quote(
    run_id: str, quote_id: str, *, actor_id: str, text_hash: str,
    decision: str = "approved", note: str = "",
) -> dict[str, Any]:
    """A person records a quote's approval or rejection (e.g. "approved by
    email 11-02"). ``text_hash`` is the hash the person was shown: if the quote
    changed since, :class:`PrStaleVersion` — nobody approves text they did not
    see. 1 read + 2 writes."""
    actor = _pr_require_human(actor_id)
    if decision not in ("approved", "rejected"):
        raise ValueError("decision must be 'approved' or 'rejected'")
    ref = _pr_run_ref(run_id)

    def _apply(txn) -> dict[str, Any]:
        run = _pr_participant_run(txn, ref, actor)
        _pr_refuse_locked(run)
        quotes = [dict(q) for q in run.get("quotes") or []]
        target = next((q for q in quotes if q.get("quote_id") == quote_id), None)
        if target is None:
            raise PrNotFound(f"no quote {quote_id!r} on the current version")
        if target.get("text_hash") != text_hash:
            raise PrStaleVersion(f"quote {quote_id!r} changed since it was shown")
        now = _now()
        target.update(status=decision, attested_by=actor, attested_at=now, note=_pr_clip(note, 1000))
        patch = {"quotes": quotes, "updated_at": now}
        patch |= _append_pr_event(txn, ref, run, f"quote_{decision}", actor, now,
                                  quote_id=quote_id, text_hash=text_hash,
                                  version=run.get("latest_version"), note=target["note"])
        txn.update(ref, patch)
        return run | patch

    return _pr_commit(_apply)


def clear_pr_escalation(run_id: str, *, actor_id: str, note: str) -> dict[str, Any]:
    """A person (comms lead / legal) clears a flagged escalation so drafting
    may continue. 1 read + 2 writes."""
    actor = _pr_require_human(actor_id)
    note = _pr_clip(note, _PR_TEXT_CHARS)
    if not note:
        raise ValueError("clearing an escalation needs a note")
    ref = _pr_run_ref(run_id)

    def _apply(txn) -> dict[str, Any]:
        run = _pr_participant_run(txn, ref, actor)
        _pr_refuse_locked(run)
        esc = dict(run.get("escalation") or {})
        if not esc.get("flagged") or esc.get("cleared_by"):
            raise PrConflict("there is no open escalation on this run")
        now = _now()
        esc.update(cleared_by=actor, cleared_at=now, note=note)
        patch = {"escalation": esc, "updated_at": now,
                 "status": "in_review" if run.get("latest_version") else "in_progress"}
        patch |= _append_pr_event(txn, ref, run, "escalation_cleared", actor, now, note=note)
        txn.update(ref, patch)
        return run | patch

    return _pr_commit(_apply)


def record_pr_signoff(
    run_id: str, *, role: str, actor_id: str, version: int,
    decision: str = "approve", note: str = "",
) -> dict[str, Any]:
    """Record one human sign-off on the CURRENT version, transactionally.

    ``version`` must be ``latest_version`` (else :class:`PrStaleVersion`).
    ``reject`` records the rejection and moves the run to
    ``changes_requested``. ``approve`` on a review role records it; on
    ``final`` it runs :func:`pr_final_blockers` inside the transaction — open
    ``[VERIFY]`` flags, any quote not approved, an uncleared escalation, or a
    review role not approved on this version raises
    :class:`PrSignoffBlocked` and nothing is written. Otherwise the run is
    ``approved`` and locked. This is the ONLY writer of ``approved``; it
    requires a human participant's id. 1 read + 2 writes."""
    actor = _pr_require_human(actor_id)
    if role not in PR_SIGNOFF_ROLES:
        raise ValueError(f"role must be one of {PR_SIGNOFF_ROLES}")
    if decision not in ("approve", "reject"):
        raise ValueError("decision must be 'approve' or 'reject'")
    note = _pr_clip(note, _PR_TEXT_CHARS)
    ref = _pr_run_ref(run_id)

    def _apply(txn) -> dict[str, Any]:
        run = _pr_participant_run(txn, ref, actor)
        _pr_refuse_locked(run)
        latest = int(run.get("latest_version") or 0)
        if latest == 0:
            raise PrSignoffBlocked(["there is no draft version yet"])
        if version != latest:
            raise PrStaleVersion(f"sign-off names v{version}; the current version is v{latest}")
        now = _now()
        entry = {"decision": decision, "actor_id": actor, "version": version, "at": now, "note": note}
        patch: dict[str, Any] = {"signoffs": dict(run.get("signoffs") or {}) | {role: entry},
                                 "updated_at": now}
        if decision == "reject":
            patch["status"] = _RUN_CHANGES_REQUESTED
            kind = "rejection"
        else:
            kind = "signoff"
            if role == "final":
                blockers = pr_final_blockers(run)
                if blockers:
                    raise PrSignoffBlocked(blockers)
                patch.update(status=_RUN_APPROVED, approved_version=version,
                             approved_by=actor, approved_at=now)
        patch |= _append_pr_event(txn, ref, run, kind, actor, now,
                                  role=role, version=version, note=note)
        txn.update(ref, patch)
        return run | patch

    return _pr_commit(_apply)


# --------------------------------------------------------------------------- #
# PR Writer (a13): the router's flow state — step leases and the run's ``flow``
# --------------------------------------------------------------------------- #
# Added by senior-python-backend for the HTTP contract (docs/pr-writer-api.md).
# Everything here writes ONE field the section above never reads or writes:
# ``pr_runs/{id}.flow`` — the step lease/failure table, the clarify card, the
# escalation record (category, excerpt, notes, close/withdraw), the reviewer
# snapshot by role, the package sections and the version metadata the UI
# lists. Status, sign-offs, quote approvals, the escalation flag/clearance,
# evidence, versions and participants stay with the functions above, so the
# human-only invariants there are untouched: nothing here can approve,
# attest, sign off or clear.

_PR_FLOW_BYTES_CAP = 400_000


def _pr_flow_of(run: dict[str, Any]) -> dict[str, Any]:
    return json.loads(json.dumps(run.get("flow") or {}, default=str))


def _pr_iso_after(seconds: float) -> str:
    return datetime.fromtimestamp(time.time() + seconds, timezone.utc).isoformat()


def lease_pr_step(run_id: str, step: str, *, user_id: str, lease_s: float) -> dict[str, Any]:
    """Take the lease on ``step`` so only ONE request spends model calls on it.

    In one transaction, against ``flow.steps[step]``:

    * ``done`` already                        -> ``{"done": True}``, nothing written;
    * ``running`` with a lease still in force -> ``{"acquired": False,
      "retry_after_s": n}``, nothing written;
    * anything else (pending, failed, partial, an expired lease) -> the lease
      is taken: ``state="running"``, ``lease_until`` = now + ``lease_s``, the
      previous error cleared.

    Returns ``{"run", "acquired", "done", "retry_after_s"}``. ``lease_s`` must
    cover the step's whole server deadline, so a lease never expires under a
    request that is still working. 1 read + 0-1 write."""
    if not step or not re.match(r"^[a-z_]{1,32}$", step):
        raise ValueError(f"not a step id: {step!r}")
    if lease_s <= 0:
        raise ValueError("lease_s must be positive")
    ref = _pr_run_ref(run_id)

    def _apply(txn) -> dict[str, Any]:
        run = _pr_participant_run(txn, ref, user_id)
        flow = _pr_flow_of(run)
        entry = dict((flow.get("steps") or {}).get(step) or {})
        now = _now()
        if entry.get("state") == "done":
            return {"run": run, "acquired": False, "done": True, "retry_after_s": 0}
        lease_until = str(entry.get("lease_until") or "")
        if entry.get("state") == "running" and lease_until > now:
            left = datetime.fromisoformat(lease_until) - datetime.fromisoformat(now)
            return {"run": run, "acquired": False, "done": False,
                    "retry_after_s": max(1, int(left.total_seconds()) + 1)}
        entry.update(state="running", lease_until=_pr_iso_after(lease_s), started_at=now,
                     holder=user_id, error=None)
        flow.setdefault("steps", {})[step] = entry
        patch = {"flow": flow, "updated_at": now}
        txn.update(ref, patch)
        return {"run": run | patch, "acquired": True, "done": False, "retry_after_s": 0}

    return _pr_commit(_apply)


def finish_pr_step(
    run_id: str, step: str, *, user_id: str, state: str, result: Any = None,
    error: dict[str, Any] | None = None, flow_patch: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Release the lease on ``step`` with its outcome (``done``, ``partial`` or
    ``failed``) and merge ``flow_patch`` (top-level keys of ``flow``, never
    ``steps``) in the same write. 1 read + 1 write."""
    if state not in ("done", "partial", "failed", "pending"):
        raise ValueError("state must be done, partial, failed or pending")
    if flow_patch and "steps" in flow_patch:
        raise ValueError("flow_patch cannot replace the step table")
    ref = _pr_run_ref(run_id)

    def _apply(txn) -> dict[str, Any]:
        run = _pr_participant_run(txn, ref, user_id)
        flow = _pr_flow_of(run)
        entry = dict((flow.get("steps") or {}).get(step) or {})
        now = _now()
        entry.update(state=state, lease_until=None, holder=None,
                     finished_at=now if state in ("done", "partial") else entry.get("finished_at"),
                     result=result if result is not None else entry.get("result"),
                     error=error)
        flow.setdefault("steps", {})[step] = entry
        flow.update(flow_patch or {})
        _pr_check_size("run flow", flow, _PR_FLOW_BYTES_CAP)
        patch = {"flow": flow, "updated_at": now}
        txn.update(ref, patch)
        return run | patch

    return _pr_commit(_apply)


def update_pr_flow(
    run_id: str, *, actor_id: str, mutate: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]],
    event_kind: str | None = None, event_data: dict[str, Any] | None = None,
    require_human: bool = True,
) -> dict[str, Any]:
    """Read-modify-write ``flow`` in one transaction. ``mutate(run, flow)``
    returns the new flow (it may raise to refuse; nothing is written then).
    ``actor_id`` must be a participant and, unless ``require_human`` is
    False (the router's own bookkeeping after a pipeline write), a person.
    ``event_kind`` appends one create-only event in the same transaction.
    When the new flow names a ``content_type`` the run doc's ``content_type``
    is set to it in the SAME write (unknown id -> ``ValueError``, nothing
    written), so the run doc and ``flow`` never disagree. 1 read + 1-2 writes."""
    actor = _pr_require_human(actor_id) if require_human else str(actor_id or "")
    if event_kind is not None and not re.match(r"^[a-z_]{1,48}$", event_kind):
        raise ValueError(f"event kind not allowed: {event_kind!r}")
    ref = _pr_run_ref(run_id)

    def _apply(txn) -> dict[str, Any]:
        run = _pr_participant_run(txn, ref, actor)
        flow = mutate(run, _pr_flow_of(run))
        if not isinstance(flow, dict):
            raise ValueError("mutate must return the flow mapping")
        _pr_check_size("run flow", flow, _PR_FLOW_BYTES_CAP)
        now = _now()
        patch: dict[str, Any] = {"flow": flow, "updated_at": now}
        if flow.get("content_type") is not None:
            patch["content_type"] = _pr_content_type(flow["content_type"])
        if event_kind is not None:
            patch |= _append_pr_event(txn, ref, run, event_kind, actor, now, **(event_data or {}))
        txn.update(ref, patch)
        return run | patch

    return _pr_commit(_apply)


# --- per-brand task leases (card suggestions) ---------------------------------
# ``pr_leases/{task}__{brand_id}``: one small doc per (task, brand) so that only
# ONE request at a time spends search and model calls on a brand-level job that
# has no run to carry its lease. Never touches ``brand_cards``: a suggestion is
# read-only on the card, and the card's revision must not move when nobody
# saved anything. Access: get by id only.

PR_LEASES = "pr_leases"
_PR_LEASE_TASK_RE = re.compile(r"^[a-z_]{1,32}$")


def _pr_lease_ref(brand_id: str, task: str):
    if not _PR_LEASE_TASK_RE.match(task or ""):
        raise ValueError(f"not a lease task: {task!r}")
    return _db().collection(PR_LEASES).document(f"{task}__{_pr_brand_id(brand_id)}")


def lease_pr_brand_task(brand_id: str, task: str, *, user_id: str, lease_s: float) -> dict[str, Any]:
    """Take the per-brand lease on ``task`` (e.g. ``card_suggest``).

    In one transaction: a lease still in force -> ``{"acquired": False,
    "retry_after_s": n}`` and nothing written; otherwise (free, released or
    expired) it is taken for ``lease_s`` seconds by ``user_id``, a person.
    ``lease_s`` must cover the request's whole server deadline. 1 read + 0-1 write."""
    holder = _pr_require_human(user_id)
    if lease_s <= 0:
        raise ValueError("lease_s must be positive")
    ref = _pr_lease_ref(brand_id, task)

    def _apply(txn) -> dict[str, Any]:
        snap = ref.get(transaction=txn)
        current = (snap.to_dict() or {}) if snap.exists else {}
        now = _now()
        until = str(current.get("lease_until") or "")
        if current.get("holder") and until > now:
            left = datetime.fromisoformat(until) - datetime.fromisoformat(now)
            return {"acquired": False, "retry_after_s": max(1, int(left.total_seconds()) + 1)}
        txn.set(ref, {"brand_id": brand_id, "task": task, "holder": holder, "started_at": now,
                      "lease_until": _pr_iso_after(lease_s), "updated_at": now})
        return {"acquired": True, "retry_after_s": 0}

    return _transact(_apply)


def release_pr_brand_task(brand_id: str, task: str, *, user_id: str) -> bool:
    """Release the lease IF ``user_id`` still holds it (an expired lease taken
    over by someone else is left alone). Returns whether it was released."""
    holder = _pr_require_human(user_id)
    ref = _pr_lease_ref(brand_id, task)

    def _apply(txn) -> bool:
        snap = ref.get(transaction=txn)
        current = (snap.to_dict() or {}) if snap.exists else {}
        if current.get("holder") != holder:
            return False
        now = _now()
        txn.set(ref, {**current, "holder": None, "lease_until": None, "released_at": now, "updated_at": now})
        return True

    return _transact(_apply)


def get_pr_runs_by_ids(run_ids: list[str], *, user_id: str) -> list[dict[str, Any]]:
    """The full run docs for ``run_ids`` in ONE batched read, keeping only the
    ones ``user_id`` participates in, in the order asked. Absent = no access.
    Used after :func:`list_pr_runs` (whose rows carry list fields only)."""
    ids = [rid for rid in dict.fromkeys(run_ids) if isinstance(rid, str) and _PR_RUN_ID_RE.match(rid)]
    if not ids or not user_id:
        return []
    col = _db().collection(PR_RUNS)
    found: dict[str, dict[str, Any]] = {}
    for snap in _db().get_all([col.document(rid) for rid in ids]):
        data = (snap.to_dict() or {}) if snap.exists else None
        if data is not None and user_id in (data.get("participants") or []):
            found[snap.id] = data | {"id": snap.id}
    return [found[rid] for rid in ids if rid in found]


def flag_pr_escalation(run_id: str, *, actor_id: str, reason: str) -> dict[str, Any]:
    """Pause a run for comms and legal AFTER intake — when the owner's clarify
    answers screen as sensitive. :func:`complete_pr_step` can only raise the
    flag with a step that is not yet done, and by then the intake step is.

    Raise-only: it sets ``escalation.flagged`` (and status ``escalated``) and
    can never clear, approve or sign anything — clearing stays
    :func:`clear_pr_escalation`'s, by a person. An escalation that is already
    open is left as it is. Refused on an approved run. 1 read + 2 writes."""
    actor = _pr_require_human(actor_id)
    reason = _pr_clip(reason, _PR_TEXT_CHARS) or "escalated"
    ref = _pr_run_ref(run_id)

    def _apply(txn) -> dict[str, Any]:
        run = _pr_participant_run(txn, ref, actor)
        _pr_refuse_locked(run)
        esc = run.get("escalation") or {}
        if esc.get("flagged") and not esc.get("cleared_by"):
            return run
        now = _now()
        patch: dict[str, Any] = {
            "escalation": {"flagged": True, "reason": reason, "flagged_at": now, "cleared_by": None,
                           "cleared_at": None, "note": ""},
            "status": "escalated", "updated_at": now,
        }
        patch |= _append_pr_event(txn, ref, run, "escalation_flagged", actor, now, reason=reason)
        txn.update(ref, patch)
        return run | patch

    return _pr_commit(_apply)

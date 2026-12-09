"""``firestore.indexes.json`` must stay in step with the queries in the code.

Every composite index in this project was created by hand from the link
Firestore prints on first failure, and nothing recorded which ones the code
depends on. This file is that record; this test is what stops it going stale.

Static only — it parses JSON and greps source. Nothing here touches Firestore.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
INDEX_FILE = BACKEND / "firestore.indexes.json"


@pytest.fixture(scope="module")
def spec() -> dict:
    return json.loads(INDEX_FILE.read_text(encoding="utf-8"))


def test_the_index_file_exists_and_parses(spec):
    assert isinstance(spec.get("indexes"), list) and spec["indexes"]


def test_every_index_names_a_collection_and_at_least_two_fields(spec):
    for index in spec["indexes"]:
        assert index.get("collectionGroup"), index
        fields = index.get("fields") or []
        assert len(fields) >= 2, f"a single-field index needs no entry: {index}"
        for field in fields:
            assert field.get("fieldPath")
            # An array-contains field carries arrayConfig instead of an order.
            if "arrayConfig" in field:
                assert field["arrayConfig"] == "CONTAINS" and "order" not in field, field
            else:
                assert field.get("order") in ("ASCENDING", "DESCENDING"), field


def test_every_index_says_which_query_needs_it(spec):
    """An index nobody can tie back to a query is one nobody dares delete."""
    for index in spec["indexes"]:
        assert index.get("_why"), f"undocumented index: {index}"


def _has(spec: dict, collection: str, *paths: str) -> bool:
    for index in spec["indexes"]:
        if index["collectionGroup"] != collection:
            continue
        if tuple(f["fieldPath"] for f in index["fields"]) == paths:
            return True
    return False


def test_the_composites_the_code_requires_today_are_recorded(spec):
    assert _has(spec, "creative_events", "user_id", "created_at"), (
        "firestore_repo.list_usage_events needs this one — it is an equality "
        "plus an inequality, which Firestore cannot serve without a composite")
    assert _has(spec, "creatives", "brand_id", "creative_metadata.author"), (
        "firestore_repo.delete_ingested_creatives needs this one")
    assert _has(spec, "runs", "user_id", "created_at"), (
        "firestore_repo.list_runs_for_user needs this one — an equality filter "
        "plus an ordering on a different field. Without it the console's Runs "
        "panel falls back to reading unordered and sorting in process, which is "
        "correct but capped at 3000 rows per caller")
    assert _has(spec, "brand_references", "brand_id", "deleted_at", "created_at"), (
        "firestore_repo.list_references needs this one - two equality filters "
        "(brand_id, deleted_at == null) plus an ordering on created_at")
    assert _has(spec, "pr_runs", "participants", "updated_at"), (
        "firestore_repo.list_pr_runs needs this one - participants "
        "array-contains plus an ordering on updated_at DESC")
    pr = next(i for i in spec["indexes"] if i["collectionGroup"] == "pr_runs")
    assert pr["fields"][0].get("arrayConfig") == "CONTAINS"
    assert pr["fields"][1].get("order") == "DESCENDING"


def test_the_runs_keyset_pages_have_their_composites_recorded(spec):
    """``firestore_repo.list_runs_page`` filters by agent IN the query and has
    no unordered fallback, so its two composites must exist before it ships —
    and the shapes here must be the shapes the code builds."""
    assert _has(spec, "runs", "user_id", "agent_id", "created_at"), (
        "GET /api/runs?agent= needs (user_id, agent_id, created_at DESC)")
    assert _has(spec, "runs", "agent_id", "created_at"), (
        "GET /api/runs/team?agent= needs (agent_id, created_at DESC)")
    for index in spec["indexes"]:
        if index["collectionGroup"] == "runs" and index["fields"][-1]["fieldPath"] == "created_at":
            assert index["fields"][-1]["order"] == "DESCENDING", index
    src = (BACKEND / "app" / "services" / "firestore_repo.py").read_text(encoding="utf-8")
    page = src.split("def list_runs_page")[1].split("\ndef ")[0]
    assert 'FieldFilter("agent_id", "=="' in page and 'FieldFilter("user_id", "=="' in page
    assert '.order_by("created_at", direction=firestore.Query.DESCENDING)' in page


def test_the_mr_read_path_queries_stayed_index_free():
    """The MR cost fix used equality-only filters on purpose, so it needed no
    index build to ship. If an ``order_by`` or a ``limit`` appears in those
    query builders, the equality-only assumption is gone and the mr_runs
    composites in the index file must be BUILT before that ships.
    """
    runs_src = (BACKEND / "agents" / "Marketing Research agent"
                / "marketing_research_agent" / "runs.py").read_text(encoding="utf-8")
    snaps_src = (BACKEND / "agents" / "Marketing Research agent"
                 / "marketing_research_agent" / "snapshots.py").read_text(encoding="utf-8")
    builder = runs_src.split("def _cloud_query")[1].split(chr(10) + "def ")[0]
    assert ".order_by(" not in builder and ".limit(" not in builder, (
        "mr_runs query now orders/limits server-side - build the "
        "(user_id, generated_at DESC) composite from firestore.indexes.json first")
    assert 'FieldFilter("user_id", "=="' in builder, (
        "the mr_runs query stopped filtering by workspace server-side")
    cloud_list = snaps_src.split("def _cloud_list")[1].split(chr(10) + "def ")[0]
    assert ".order_by(" not in cloud_list and ".limit(" not in cloud_list, (
        "mr_snapshots query now orders/limits server-side - it needs a composite")


def test_the_live_single_field_exemptions_are_recorded(spec):
    """Nine single-field index exemptions are live in production: four since
    before 2026-12-01, the five a12 thread-index maps applied to lsbrandkit on
    2026-12-01. Recorded here so a restored or recreated database comes back
    without those indexes instead of silently re-indexing every nested leaf on
    each write. Each entry says it is applied, so none can read as pending."""
    exempt = {(o["collectionGroup"], o["fieldPath"]): o for o in spec["fieldOverrides"]}
    live = {("mr_snapshots", "raw"), ("mr_snapshots", "prev_month_raw"),
            ("mr_snapshots", "canonical"), ("seo_geo", "answers"),
            *(("inbox_triage_thread_index", field) for field in ("t", "k", "r", "g", "p"))}
    assert set(exempt) - PENDING_EXEMPTIONS == live
    for key, override in exempt.items():
        assert override["indexes"] == [], f"{key} must have its indexes disabled"
        assert override.get("_why"), f"undocumented exemption: {key}"
        if key in PENDING_EXEMPTIONS:
            continue
        assert "as applied to lsbrandkit" in override["_why"], key
        assert "NOT YET APPLIED" not in override["_why"], key


#: Recorded in the file but not yet applied to any database. Each says so in
#: its ``_why``; once applied, move it to ``live`` above and reword the text.
PENDING_EXEMPTIONS = {("inbox_triage_routes", "routes"), ("inbox_triage_routes", "expire_at")}


def test_the_pending_exemptions_say_they_are_not_applied(spec):
    exempt = {(o["collectionGroup"], o["fieldPath"]): o for o in spec["fieldOverrides"]}
    for key in PENDING_EXEMPTIONS:
        assert key in exempt, f"pending exemption missing from the file: {key}"
        assert exempt[key]["indexes"] == []
        assert "NOT YET APPLIED" in exempt[key]["_why"], key
        assert "as applied to lsbrandkit" not in exempt[key]["_why"], key


def test_the_a12_routes_ttl_is_recorded_on_the_field_the_store_writes(spec):
    """The TTL policy and the code must name the same field, or the policy
    silently deletes nothing."""
    ttl = [o for o in spec["fieldOverrides"] if o.get("ttl")]
    assert [(o["collectionGroup"], o["fieldPath"]) for o in ttl] == [("inbox_triage_routes", "expire_at")]
    src = (BACKEND / "app" / "services" / "firestore_repo.py").read_text(encoding="utf-8")
    assert '"expire_at": now.astimezone(timezone.utc) + timedelta(days=INBOX_ROUTES_TTL_DAYS)' in src


def test_the_a12_routes_are_read_and_written_by_id_only():
    """The routes need no composite index because the store never queries
    them: every access is a document id assembled from the caller's user id.
    A ``.where(`` / ``.stream(`` / ``.order_by(`` in that block means a query
    shape the index file does not cover, and a tenancy review."""
    src = (BACKEND / "app" / "services" / "firestore_repo.py").read_text(encoding="utf-8")
    block = src.split("# ---- the routes (S2)")[1].split("\n# ------")[0]
    assert "def get_inbox_routes" in block and "def save_inbox_routes" in block
    for call in (".where(", ".stream(", ".order_by(", ".collection_group("):
        assert call not in block, f"the routes block now queries ({call})"

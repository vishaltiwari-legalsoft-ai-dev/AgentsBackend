"""Creative Agent rail — offline tests.

Covers routing/taxonomy, the planner's reviewable-plan shapes, the run lifecycle
+ decision log, the autonomous acknowledgement gate + one-click override, the
always-on Pillow builders (carousel/blog), the optional engines (PDF/PPTX, gated
on the deps being installed), and document (PDF) ingestion into the reference
library (gated on PyMuPDF).
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

import pytest

from graphics_designer_agent import reference_library as rl
from graphics_designer_agent import registry
from graphics_designer_agent.creative import document_builder as db
from graphics_designer_agent.creative import document_rules
from graphics_designer_agent.creative import pipeline
from graphics_designer_agent.creative import planner
from graphics_designer_agent.creative import runs as cruns
from graphics_designer_agent.creative import types as ctypes


@pytest.fixture(autouse=True)
def _sandbox_runs(monkeypatch, tmp_path):
    """Isolate creative-run storage per test."""
    monkeypatch.setattr(cruns, "CREATIVE_RUNS_ROOT", tmp_path / "creative_runs")


PACK = registry.get_pack("legalsoft")


# --------------------------------------------------------------------------- #
# Taxonomy + routing
# --------------------------------------------------------------------------- #

def test_routing_splits_social_from_creative_agent():
    # Standard social posts stay on the studio editor.
    assert rl.routes_to_creative_agent("social_story") is False
    assert ctypes.is_creative_agent_type("social_story") is False
    # The document and multi-frame jobs route to the Creative Agent.
    for t in ("carousel", "brochure", "flyer", "presentation", "blog"):
        assert rl.routes_to_creative_agent(t) is True
        assert ctypes.is_creative_agent_type(t) is True


def test_output_formats():
    assert rl.output_format_for("brochure") == "pdf"
    assert rl.output_format_for("flyer") == "pdf"
    assert rl.output_format_for("presentation") == "pptx"
    assert rl.output_format_for("carousel") == "image_set"
    assert rl.output_format_for("blog") == "image_set"


def test_agent_types_listing_and_steps():
    listing = {t["key"]: t for t in ctypes.creative_agent_types()}
    assert set(listing) == {"carousel", "brochure", "flyer", "presentation", "blog"}
    assert ctypes.STEP_KEYS == ["intent", "strategy", "layout", "output"]
    assert "autonomous" in ctypes.AUTONOMOUS_WARNING.lower()
    # The flyer is listed for real, and both paper pieces offer the two sizes.
    assert listing["flyer"]["label"] == "Flyer" and listing["flyer"]["output_format"] == "pdf"
    assert listing["flyer"]["min_count"] == listing["flyer"]["max_count"] == 1
    for key in ("brochure", "flyer"):
        rules = document_rules.paper_rules(key)
        assert listing[key]["paper_sizes"] == rules["offered"]
        assert listing[key]["default_paper_size"] == rules["default"]
    assert "paper_sizes" not in listing["carousel"]


def test_paper_rules_are_the_renderers_capability_narrowed_by_the_settings(monkeypatch):
    """``document_rules.paper_rules``: offered = setting ∩ what the renderer
    makes; the default = the setting when offered, else the renderer's own
    default for the kind when offered; nothing valid is a startup error.
    Changing a setting changes the behaviour everywhere that reads it."""
    from datetime import datetime, timedelta, timezone

    from app.config import settings

    monkeypatch.setattr(settings, "gd_paper_sizes", "a4, legacy, tabloid")   # unknown size dropped
    monkeypatch.setattr(settings, "gd_default_paper_size", "a4")
    assert document_rules.paper_rules("brochure")["offered"] == ["a4", "legacy"]
    listing = {t["key"]: t for t in ctypes.creative_agent_types()}
    assert listing["brochure"]["paper_sizes"] == ["a4", "legacy"]
    assert cruns.create_run("u1", "brochure", brand_id="legalsoft")["paper_size"] == "a4"
    # A default the settings do not offer falls back to the renderer's own
    # default for that kind — when THAT is offered.
    monkeypatch.setattr(settings, "gd_default_paper_size", "letter")
    renderer_default = document_rules.capability("brochure")["default"]
    assert document_rules.paper_rules("brochure")["default"] == renderer_default
    monkeypatch.setattr(settings, "gd_paper_sizes", "a4")
    if renderer_default != "a4":
        with pytest.raises(document_rules.DocumentRulesError, match="No default paper size"):
            document_rules.check_settings()
    monkeypatch.setattr(settings, "gd_paper_sizes", "tabloid")
    with pytest.raises(document_rules.DocumentRulesError, match="names no page size"):
        document_rules.paper_rules("flyer")

    two_minutes_ago = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
    beat = {"state": "generating", "updated_at": two_minutes_ago}
    monkeypatch.setattr(settings, "gd_generation_stale_seconds", 600)
    assert cruns.generation_in_flight(beat) is True
    monkeypatch.setattr(settings, "gd_generation_stale_seconds", 60)
    assert cruns.generation_in_flight(beat) is False


def test_document_rules_are_one_source_for_every_reader(monkeypatch, tmp_path):
    """THE consistency check. Shapes: the planner's validation, the slot
    editor's spare slots, PLAN_HINTS and the layout's page ceiling all equal
    ``document_rules``. Paper: the API's /types rows, the run store, the build
    and the reference library agree. Images: what the plan view says a build
    will spend equals what the builder really spends, for a brochure and a
    flyer."""
    from graphics_designer_agent.creative import brochure_layout

    lists = document_rules.shape_limits("brochure")
    # -- shapes: the planner refuses one past each cap and accepts the cap ----
    def card_page(n_cards, n_bullets=1):
        return {"template": "card_grid", "heading": "H", "highlight": "", "bg": "",
                "cards": [{"title": f"C{i}", "initials": "C",
                           "bullets": [f"b{j}" for j in range(n_bullets)]} for i in range(n_cards)]}

    closing = {"template": "cta_contact", "heading": "Go", "highlight": "", "body": "Act.", "bg": ""}
    cover = {"title": "T", "highlight": "", "subtitle": "", "bg": ""}

    def card_errors(**kw):
        _body, errors = planner.validate_brochure(
            {"cover": cover, "pages": [card_page(**kw), closing], "needs": []},
            n=2, facts={}, brand_website="")
        return [e for e in errors if "cards" in e and "bullets" not in e]

    assert card_errors(n_cards=lists["cards"][1]) == []
    assert card_errors(n_cards=lists["cards"][1] + 1)
    _b, errs = planner.validate_brochure(
        {"cover": cover, "pages": [card_page(1, lists["card_bullets"][1] + 1), closing],
         "needs": []}, n=2, facts={}, brand_website="")
    assert any("bullets" in e for e in errs)
    # -- shapes: the slot editor never offers a spare past a cap --------------
    full = {"source": "llm", "cover": cover, "needs": [],
            "pages": [card_page(lists["cards"][1], lists["card_bullets"][1]), closing]}
    keys = {s["key"] for p in plan_slots.slot_view("brochure", full, paper_size="letter")["slot_pages"]
            for s in p["slots"]}
    assert f"cards.{lists['cards'][1]}.title" not in keys
    assert f"cards.0.bullets.{lists['card_bullets'][1]}" not in keys
    # -- shapes: page counts ---------------------------------------------------
    for kind in ("brochure", "flyer"):
        lo, hi = document_rules.shape_limits(kind)["content_pages"]
        assert (ctypes.PLAN_HINTS[kind]["min"], ctypes.PLAN_HINTS[kind]["max"]) == (lo, hi)
        assert hi + document_rules.cover_pages(kind) <= document_rules.paper_rules(kind)["max_pages"]
    assert brochure_layout.MAX_PAGES == document_rules.paper_rules("brochure")["max_pages"]
    # -- paper: every reader agrees -------------------------------------------
    listing = {t["key"]: t for t in ctypes.creative_agent_types()}
    for kind in ("brochure", "flyer"):
        rules = document_rules.paper_rules(kind)
        assert listing[kind]["paper_sizes"] == rules["offered"] == rl.CREATIVE_TYPES[kind]["page_sizes"]
        assert listing[kind]["default_paper_size"] == rules["default"]
        assert rl.CREATIVE_TYPES[kind]["default_page_size"] == rules["default"]
        assert cruns.create_run("u1", kind, brand_id="legalsoft")["paper_size"] == rules["default"]
        assert set(rules["offered"]) <= set(brochure_render_sizes())
    # -- images: the plan view's count is what the builder really spends -----
    _assert_image_count_matches_the_build(monkeypatch, tmp_path)


def brochure_render_sizes() -> list[str]:
    from graphics_designer_agent.creative import brochure_render

    return [k for k in brochure_render.SPEC["page_sizes"] if not k.startswith("_")]


def _assert_image_count_matches_the_build(monkeypatch, tmp_path):
    """A real build of a brochure and a flyer, with the image backbone
    counted (each ``establish_base`` call is one image-model call)."""
    pytest.importorskip("reportlab")
    from graphics_designer_agent import pipeline as gd_pipeline

    calls = {"n": 0}
    png = _PNG_SOLID()

    def counted(*_a, **_k):
        calls["n"] += 1
        return {"id": "gd-run", "stages": {}}

    monkeypatch.setattr(gd_pipeline, "establish_base", counted)
    monkeypatch.setattr(gd_pipeline, "approved_foundation_png", lambda run: png)
    monkeypatch.setattr(gd_pipeline, "approved_base_png", lambda run: png)
    monkeypatch.setattr(gd_pipeline, "approved_attempt", lambda run, stage: {}, raising=False)
    monkeypatch.setattr(db, "_study_brand_brochures", lambda brand_id: "")
    owner = {"user_id": "u1", "brand_id": PACK.id}
    brochure = {**_BROCHURE_PLAN}
    flyer = {**_FLYER_PLAN}
    for kind, plan in (("brochure", brochure), ("flyer", flyer)):
        calls["n"] = 0
        art = db.build(kind, plan, PACK, page_size="letter", owner=owner)[0]
        spent = calls["n"]
        assert db.artifact_provenance(art)["photo_calls"] == spent
        assert plan_slots.image_count(kind, plan) == spent, kind
        assert spent <= document_rules.paper_rules(kind)["image_calls"]


def _PNG_SOLID() -> bytes:
    from io import BytesIO

    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (64, 80), (30, 70, 160)).save(buf, "PNG")
    return buf.getvalue()


def test_require_known_rejects_social_and_unknown():
    with pytest.raises(ValueError):
        ctypes.require_known("social_story")
    with pytest.raises(ValueError):
        ctypes.require_known("nope")
    ctypes.require_known("carousel")  # no raise


# --------------------------------------------------------------------------- #
# Planner — reviewable plan shapes (deterministic, offline)
# --------------------------------------------------------------------------- #

def test_carousel_plan_shape():
    p = planner.plan("carousel", "remote hiring drive", brand_name="Legal Soft",
                     count=5, use_llm=False)
    assert p["creative_type"] == "carousel" and p["count"] == 5
    frames = p["frames"]
    assert len(frames) == 5
    assert frames[0]["role"] == "hook" and frames[-1]["role"] == "cta"
    assert all({"index", "role", "headline", "body", "visual"} <= set(f) for f in frames)
    assert p["decisions"]  # decision rationale recorded


def test_presentation_and_brochure_and_blog_shapes():
    deck = planner.plan("presentation", "q3 results", brand_name="Legal Soft",
                        count=4, use_llm=False)
    assert len(deck["slides"]) == 4 and deck["slides"][0]["title"]
    assert all("bullets" in s for s in deck["slides"])

    # Without the model a brochure is an honest empty skeleton, never canned copy.
    br = planner.plan("brochure", "practice areas", brand_name="Legal Soft",
                      count=3, use_llm=False)
    assert br["source"] == "manual" and br["cover"]["title"] == "" and len(br["pages"]) == 3
    templates = [pg["template"] for pg in br["pages"]]
    assert "card_grid" in templates and templates[-1] == "cta_contact"
    assert deck["source"] == "template"

    blog = planner.plan("blog", "legal tech trends", brand_name="Legal Soft",
                        count=3, use_llm=False)
    assert blog["cover"]["title"]
    assert len(blog["inline"]) == 2  # cover + 2 inline = 3


def test_plan_count_is_clamped_to_type_bounds():
    p = planner.plan("carousel", "x", brand_name="B", count=99, use_llm=False)
    assert p["count"] == ctypes.PLAN_HINTS["carousel"]["max"]


# --------------------------------------------------------------------------- #
# Run lifecycle + decision log
# --------------------------------------------------------------------------- #

def test_manual_lifecycle_and_decision_log():
    run = cruns.create_run("u1", "carousel", brand_id="legalsoft", brief="hiring")
    assert run["state"] == "INTENT" and run["output_format"] == "image_set"

    pipeline.gather_intent(run, brief="hiring drive")
    assert run["state"] == "STRATEGY"

    pipeline.make_plan(run, count=3, use_llm=False)
    assert run["state"] == "LAYOUT" and run["plan"] and run["plan_approved"] is False

    # Cannot generate before approval.
    with pytest.raises(ValueError):
        pipeline.produce(run)

    pipeline.approve_plan(run)
    assert run["state"] == "OUTPUT" and run["plan_approved"] is True

    pipeline.produce(run)
    assert run["state"] == "DONE"
    names = {a["name"] for a in run["artifacts"]}
    assert any(n.endswith(".png") for n in names)
    assert any(n.endswith(".zip") for n in names)  # multi-file → zipped

    # Decision log captured every step, with sources.
    steps = {d["step"] for d in run["decision_log"]}
    assert {"intent", "strategy", "layout", "output"} <= steps
    assert any(d["source"] == "user" for d in run["decision_log"])

    # Persisted + reloadable.
    assert cruns.get_run(run["id"])["state"] == "DONE"


def test_grounding_retrieved_before_planning(monkeypatch, tmp_path):
    # Empty reference dir → graceful "no precedent" grounding, still plans.
    monkeypatch.setenv("GD_REFERENCE_DIR", str(tmp_path))
    run = cruns.create_run("u1", "blog", brand_id="legalsoft", brief="tips")
    pipeline.make_plan(run, use_llm=False)
    assert "grounding" in run and run["plan"]
    assert any(d["step"] == "strategy" for d in run["decision_log"])


# --------------------------------------------------------------------------- #
# Autonomous mode — acknowledgement gate + override
# --------------------------------------------------------------------------- #

def _stub_planner_llm(monkeypatch, reply: dict) -> None:
    """A stubbed model (no network) that answers every planner call with ``reply``."""
    import json
    from types import SimpleNamespace

    class _LLM:
        def bind(self, **_kw):
            return self

        def invoke(self, _prompt):
            return SimpleNamespace(content=json.dumps(reply))

    monkeypatch.setattr(planner, "_get_llm", lambda **_kw: _LLM())


_CAROUSEL_REPLY = {"frames": [
    {"index": i, "role": role, "headline": h, "highlight": h.split()[-1], "body": "b",
     "subject": "a professional at a desk", "visual": "brand gradient"}
    for i, (role, h) in enumerate([("hook", "Hire faster"), ("body", "Vetted staff"),
                                   ("cta", "Get started")], 1)]}
_BLOG_REPLY = {"cover": {"title": "Tips", "subtitle": "s", "visual": "a desk"},
               "inline": [{"caption": "c", "visual": "a laptop"}]}


def test_autonomous_requires_acknowledgement(monkeypatch, tmp_path):
    monkeypatch.setenv("GD_REFERENCE_DIR", str(tmp_path))
    _stub_planner_llm(monkeypatch, _CAROUSEL_REPLY)
    run = cruns.create_run("u1", "carousel", brand_id="legalsoft",
                           brief="promo", autonomous=True)
    assert run["autonomous"] is True and run["autonomous_ack"] is False
    with pytest.raises(pipeline.AutonomyError):
        pipeline.run_autonomous(run)

    pipeline.acknowledge(run)
    assert run["autonomous_ack"] is True
    pipeline.run_autonomous(run, count=3)
    assert run["state"] == "DONE" and run["plan_approved"] is True
    assert run["plan"]["source"] == "llm"
    assert run["artifacts"]
    # Agent logged its own decisions across all steps.
    assert any(d["source"] == "agent" for d in run["decision_log"])


def test_take_manual_control_is_one_click(monkeypatch, tmp_path):
    monkeypatch.setenv("GD_REFERENCE_DIR", str(tmp_path))
    run = cruns.create_run("u1", "brochure", brand_id="legalsoft", autonomous=True)
    pipeline.take_manual_control(run)
    assert run["autonomous"] is False
    assert any(d["decision"] == "Manual control taken" for d in run["decision_log"])


# --------------------------------------------------------------------------- #
# Document builders
# --------------------------------------------------------------------------- #

def test_carousel_and_blog_builders_produce_pngs():
    cp = planner.plan("carousel", "hiring", brand_name=PACK.name, use_llm=False)
    arts = db.build("carousel", cp, PACK)
    assert len(arts) == cp["count"]
    assert all(mime == "image/png" and data[:8] == b"\x89PNG\r\n\x1a\n"
               for _n, data, mime in arts)

    bp = planner.plan("blog", "trends", brand_name=PACK.name, use_llm=False)
    barts = db.build("blog", bp, PACK)
    assert barts[0][0] == "cover.png"

    bundle = db.zip_artifacts(arts, "legalsoft-carousel")
    assert bundle[0].endswith(".zip") and bundle[2] == "application/zip"


def test_engine_status_reports_pillow_always():
    status = db.engine_status()
    assert status["carousel"] is True and status["blog"] is True
    assert set(status) == {"carousel", "blog", "brochure", "flyer", "presentation"}
    assert status["flyer"] == status["brochure"]          # the same PDF engine


def test_brochure_pdf_builder():
    pytest.importorskip("reportlab")
    p = planner.plan("brochure", "practice areas", brand_name=PACK.name, use_llm=False)
    # The no-model plan is an empty skeleton. The renderer never invents copy,
    # so there is nothing to print until the user fills it in — and it says so
    # (a ValueError → HTTP 400) instead of shipping blank pages.
    with pytest.raises(ValueError, match="cover has no title"):
        db.build("brochure", p, PACK)

    p["cover"]["title"] = "Practice Areas"
    for page in p["pages"]:
        if page["template"] == "card_grid":
            page["heading"] = "What We Do"
            page["cards"] = [{"title": "Family Law", "initials": "FL",
                              "bullets": ["Divorce, custody and support"]}]
        elif page["template"] == "cta_contact":
            page["heading"] = "Talk to us"
    arts = db.build("brochure", p, PACK, owner={"user_id": "user-1", "brand_id": PACK.id})
    assert len(arts) == 1
    name, data, mime = arts[0]
    assert name.endswith(".pdf") and mime == "application/pdf"
    assert data[:5] == b"%PDF-"
    # Words the user typed are never credited to a model.
    assert db.artifact_provenance(arts[0])["copy_source"] == "manual"
    assert db.artifact_provenance(arts[0])["ai"] is False


def test_presentation_pptx_builder():
    pytest.importorskip("pptx")
    p = planner.plan("presentation", "q3", brand_name=PACK.name, use_llm=False)
    arts = db.build("presentation", p, PACK)
    assert len(arts) == 1
    name, data, mime = arts[0]
    assert name.endswith(".pptx")
    assert data[:2] == b"PK"  # zip-based OOXML container


# --------------------------------------------------------------------------- #
# Document ingestion into the reference library
# --------------------------------------------------------------------------- #

def test_pdf_reference_ingestion():
    fitz = pytest.importorskip("fitz")  # PyMuPDF
    base = Path(tempfile.mkdtemp(prefix="cre_refs_"))
    brochure_dir = base / "Legal Soft" / "brochure"
    brochure_dir.mkdir(parents=True)
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)  # portrait
    page.draw_rect(fitz.Rect(0, 0, 595, 300), color=(0.09, 0.27, 0.64),
                   fill=(0.09, 0.27, 0.64))
    doc.save(str(brochure_dir / "services_overview.pdf"))
    doc.close()

    records = rl.ingest_all(base)
    assert len(records) == 1
    rec = records[0]
    assert rec.creative_type == "brochure"
    assert rec.extra.get("is_document") is True and rec.extra.get("kind") == "pdf"
    assert rec.extra.get("pages") == 1
    assert rec.orientation == "portrait" and rec.palette  # rendered → real palette
    assert "document" in rec.tags


# --------------------------------------------------------------------------- #
# B4 — no fake success: stand-ins are marked on the artifacts the UI receives
# --------------------------------------------------------------------------- #

class _ModelProvider:
    """A real-looking (non-mock) image provider; ``fail`` makes every call raise."""

    name = "openrouter"
    supports_negative = False

    def __init__(self, fail: bool = False):
        self.fail = fail

    def generate(self, prompt, *, width=1080, height=1080, **_kw):
        if self.fail:
            raise RuntimeError("OpenRouter image generation failed (502): upstream")
        from io import BytesIO

        from PIL import Image

        buf = BytesIO()
        Image.new("RGB", (max(1, width // 8), max(1, height // 8)), (30, 70, 160)).save(buf, "PNG")
        return buf.getvalue(), "image/png"


def _produced(monkeypatch, tmp_path, ctype: str, provider) -> dict:
    monkeypatch.setenv("GD_REFERENCE_DIR", str(tmp_path))
    monkeypatch.setattr(db.providers, "get_provider", lambda *a, **k: provider)
    run = cruns.create_run("u1", ctype, brand_id="legalsoft", brief="hiring")
    pipeline.make_plan(run, count=3, use_llm=False)
    pipeline.approve_plan(run)
    pipeline.produce(run)
    return cruns.get_run(run["id"])   # what a poller on any instance reads back


def test_failed_generations_are_marked_stand_ins_on_the_run(monkeypatch, tmp_path):
    run = _produced(monkeypatch, tmp_path, "blog", _ModelProvider(fail=True))
    images = [a for a in run["artifacts"] if a["mime"] == "image/png"]
    assert images and all(a["ai"] is False for a in images)
    assert all("stand-in" in a["fallback_reason"] for a in images)
    # The upstream error text never reaches the client-facing reason.
    assert not any("502" in a["fallback_reason"] for a in images)
    bundle = next(a for a in run["artifacts"] if a["name"].endswith(".zip"))
    assert bundle["ai"] is False and "cover.png" in bundle["fallback_reason"]
    assert any(d["decision"].endswith("is a stand-in, not an AI image")
               for d in run["decision_log"])


def test_model_made_artifacts_are_marked_ai(monkeypatch, tmp_path):
    run = _produced(monkeypatch, tmp_path, "blog", _ModelProvider())
    assert run["artifacts"]
    assert all(a["ai"] is True and a["fallback_reason"] is None for a in run["artifacts"])


def test_one_failed_carousel_slide_is_the_only_stand_in(monkeypatch, tmp_path):
    from graphics_designer_agent import pipeline as gd_pipeline

    real_base = gd_pipeline.establish_base

    def flaky_base(*a, **k):
        if k.get("subject") == "BREAK":
            raise RuntimeError("image model timed out")
        return real_base(*a, **k)

    monkeypatch.setattr(gd_pipeline, "establish_base", flaky_base)
    plan = planner.plan("carousel", "hiring", brand_name=PACK.name, count=3, use_llm=False)
    plan["frames"][1]["subject"] = "BREAK"
    monkeypatch.setattr(db.providers, "get_provider", lambda *a, **k: _ModelProvider())
    arts = db.build("carousel", plan, PACK)
    provs = {name: db.artifact_provenance(art) for art in arts for name in [art[0]]}
    broken = f"frame-{plan['frames'][1]['index']:02d}.png"
    assert provs[broken]["ai"] is False and "slide" in provs[broken]["fallback_reason"]
    assert all(p["ai"] is True for n, p in provs.items() if n != broken)


def test_a_carousel_runs_image_pipeline_under_its_owner_not_a_placeholder(monkeypatch, tmp_path):
    """The old defect: the Creative rail built carousels with no owner, so every
    backbone run behind them was recorded under a shared placeholder. The run's
    owner (the caller, once the router's ownership check passed) is passed now."""
    from graphics_designer_agent import pipeline as gd_pipeline

    monkeypatch.setenv("GD_REFERENCE_DIR", str(tmp_path))
    owners = []
    real = gd_pipeline.establish_base

    def spy(*a, **k):
        owners.append(k.get("user_id"))
        return real(*a, **k)

    monkeypatch.setattr(gd_pipeline, "establish_base", spy)
    monkeypatch.setattr(db.providers, "get_provider", lambda *a, **k: _ModelProvider())
    run = cruns.create_run("user-41", "carousel", brand_id="legalsoft", brief="hiring")
    pipeline.make_plan(run, count=3, use_llm=False)
    pipeline.approve_plan(run)
    pipeline.produce(run)
    assert owners and set(owners) == {"user-41"}


def test_carousel_without_an_image_model_names_the_reason(monkeypatch):
    from graphics_designer_agent import providers

    def unavailable(*a, **k):
        raise providers.ImageProviderUnavailable("OPENROUTER_API_KEY is not configured")

    monkeypatch.setattr(db.providers, "get_provider", unavailable)
    plan = planner.plan("carousel", "hiring", brand_name=PACK.name, count=3, use_llm=False)
    arts = db.build("carousel", plan, PACK)
    assert len(arts) == 3
    for art in arts:
        prov = db.artifact_provenance(art)
        assert prov["ai"] is False
        assert "OPENROUTER_API_KEY is not configured" in prov["fallback_reason"]


def test_mock_provider_output_is_never_badged_ai(monkeypatch, tmp_path):
    from graphics_designer_agent.providers import MockImageProvider

    run = _produced(monkeypatch, tmp_path, "blog", MockImageProvider())
    assert all(a["ai"] is False for a in run["artifacts"])
    images = [a for a in run["artifacts"] if a["mime"] == "image/png"]
    assert images and all("mock" in a["fallback_reason"] for a in images)


def test_a_file_that_cannot_be_stored_fails_the_run_instead_of_vanishing(monkeypatch, tmp_path):
    """The streamed per-file save is best-effort mid-build; a file whose save
    keeps failing (GCS down in cloud mode) must fail the request, not leave a
    run marked DONE with that file silently missing."""
    def storage_down(*_a, **_k):
        raise RuntimeError("503 storage unavailable")

    monkeypatch.setenv("GD_REFERENCE_DIR", str(tmp_path))
    monkeypatch.setattr(db.providers, "get_provider", lambda *a, **k: _ModelProvider())
    run = cruns.create_run("u1", "blog", brand_id="legalsoft", brief="tips")
    pipeline.make_plan(run, count=2, use_llm=False)
    pipeline.approve_plan(run)
    monkeypatch.setattr(cruns, "save_artifact", storage_down)
    with pytest.raises(pipeline.ArtifactStoreUnavailable) as caught:
        pipeline.produce(run)
    assert "503" not in str(caught.value)              # safe message for the client
    stored = cruns.get_run(run["id"])
    assert stored["state"] != "DONE" and stored["progress"]["state"] == "failed"
    assert stored["progress"]["reason"] == str(caught.value)


def test_carousel_leaves_each_stage_its_own_image_model(monkeypatch):
    """The up-front availability check must not pin one provider into the
    slide bases: Stage 1 runs the gradient model, Stage 2 the image model."""
    from graphics_designer_agent import pipeline as gd_pipeline

    stages: list = []

    def per_stage(name=None, *, agent_id=None, stage=None):
        stages.append(stage)
        return _ModelProvider()

    monkeypatch.setattr(gd_pipeline, "get_provider", per_stage)
    monkeypatch.setattr(db.providers, "get_provider", lambda *a, **k: _ModelProvider())
    plan = planner.plan("carousel", "hiring", brand_name=PACK.name, count=3, use_llm=False)
    db.build("carousel", plan, PACK)
    slides = len(plan["frames"])
    assert stages.count(1) == slides and stages.count(2) == slides


# --------------------------------------------------------------------------- #
# A run that dies mid-generation says so (progress.state "failed"), whatever
# killed it — a client watching it past the relay cut stops on that state.
# --------------------------------------------------------------------------- #

_UPSTREAM = 'OpenRouter image generation failed (502): {"error": "upstream secret body"}'


def _approved_blog(monkeypatch, tmp_path) -> dict:
    monkeypatch.setenv("GD_REFERENCE_DIR", str(tmp_path))
    run = cruns.create_run("u1", "blog", brand_id="legalsoft", brief="tips")
    pipeline.make_plan(run, count=2, use_llm=False)
    pipeline.approve_plan(run)
    return run


def _crash(*_a, **_k):
    raise RuntimeError(_UPSTREAM)


def _failure_entries(run: dict) -> list:
    return [d for d in run["decision_log"] if d["decision"] == "Generation failed"]


def test_any_crash_mid_generation_marks_the_run_failed_with_a_safe_reason(monkeypatch, tmp_path):
    run = _approved_blog(monkeypatch, tmp_path)
    monkeypatch.setattr(db, "build", _crash)
    with pytest.raises(RuntimeError) as caught:
        pipeline.produce(run)
    assert str(caught.value) == _UPSTREAM                 # the original error, re-raised
    stored = cruns.get_run(run["id"])                     # what a poller on any instance sees
    assert stored["state"] != "DONE"
    assert stored["progress"]["state"] == "failed"
    reason = stored["progress"]["reason"]
    assert reason == pipeline._GENERIC_FAILURE
    assert "502" not in reason and "upstream" not in reason
    [entry] = _failure_entries(stored)
    assert entry["step"] == "output" and entry["rationale"] == reason


def test_autonomous_failure_before_generation_marks_the_run_failed(monkeypatch, tmp_path):
    monkeypatch.setenv("GD_REFERENCE_DIR", str(tmp_path))
    run = cruns.create_run("u1", "carousel", brand_id="legalsoft", brief="promo", autonomous=True)
    pipeline.acknowledge(run)
    monkeypatch.setattr(pipeline, "make_plan", _crash)
    with pytest.raises(RuntimeError, match="upstream secret body"):
        pipeline.run_autonomous(run, use_llm=False)
    stored = cruns.get_run(run["id"])
    progress = dict(stored["progress"])
    assert progress.pop("updated_at")            # the heartbeat a client reads
    assert progress == {"done": 0, "total": 0, "state": "failed",
                        "reason": pipeline._GENERIC_FAILURE}
    [entry] = _failure_entries(stored)
    assert entry["step"] == "strategy"


def test_autonomous_failure_during_generation_is_recorded_once(monkeypatch, tmp_path):
    monkeypatch.setenv("GD_REFERENCE_DIR", str(tmp_path))
    _stub_planner_llm(monkeypatch, _BLOG_REPLY)
    run = cruns.create_run("u1", "blog", brand_id="legalsoft", brief="tips", autonomous=True)
    pipeline.acknowledge(run)
    monkeypatch.setattr(db, "build", _crash)
    with pytest.raises(RuntimeError, match="upstream secret body"):
        pipeline.run_autonomous(run)
    stored = cruns.get_run(run["id"])
    assert stored["progress"]["state"] == "failed"
    assert len(_failure_entries(stored)) == 1


def test_a_failure_that_cannot_be_recorded_never_masks_the_original_error(monkeypatch, tmp_path):
    run = _approved_blog(monkeypatch, tmp_path)

    class _BuildCrash(Exception):
        pass

    def crash(*_a, **_k):
        raise _BuildCrash("builder fell over")

    real_save = cruns.save_run
    saves = {"n": 0}

    def flaky_save(r):
        saves["n"] += 1
        if saves["n"] > 1:                    # the "generating" save lands; the next does not
            raise RuntimeError("firestore down")
        real_save(r)

    monkeypatch.setattr(db, "build", crash)
    monkeypatch.setattr(cruns, "save_run", flaky_save)
    with pytest.raises(_BuildCrash):
        pipeline.produce(run)
    assert run["progress"]["state"] == "failed"   # set in memory even though it could not be saved


def test_a_refused_precondition_is_not_a_failed_generation(monkeypatch, tmp_path):
    """Nothing started, so nothing failed: the 400 is the answer and the run is
    left exactly as it was."""
    monkeypatch.setenv("GD_REFERENCE_DIR", str(tmp_path))
    run = cruns.create_run("u1", "blog", brand_id="legalsoft", brief="tips")
    pipeline.make_plan(run, count=2, use_llm=False)
    with pytest.raises(ValueError):
        pipeline.produce(run)                     # plan not approved
    assert "progress" not in cruns.get_run(run["id"])
    assert not _failure_entries(cruns.get_run(run["id"]))


# =========================================================================== #
# Brochure / flyer — the API pass: slot view, save, fit refusal, generation
# claim, last-good swap, page re-render. The document builder is a STUB that
# speaks the builder seam (build / check_fit / artifact_pages / _previews /
# _photos); it counts image calls so "0 image calls" is a measured fact.
# =========================================================================== #

from datetime import datetime, timedelta, timezone

from graphics_designer_agent.creative import plan_slots
from graphics_designer_agent.creative.brochure_layout import BrochureFitError, BrochurePlanError

_PNG = b"\x89PNG\r\n\x1a\n" + b"stub-photo"

_FACTS = {"contact": {"phone": "555 0100"}}
_FLYER_FACTS = {"event": {"date": "June 5", "time": "6 pm"}, "contact": {"phone": "555 0100"}}

# Plans in the planner's contract shape (``types.BrochurePlan`` / ``FlyerPlan``),
# as the planner hands them over — facts already placed by its code. The API
# pass is tested against the CONTRACT, not against how the planner gets there.
_BROCHURE_PLAN = {
    "status": "ready", "type": "brochure", "creative_type": "brochure", "source": "llm",
    "count": 2, "grounded": False, "rationale": "r", "decisions": [], "round": 0,
    "left_out": [], "dropped_copy": [], "unplaced_copy": [],
    "needs": [{"key": "contact.email", "label": "Contact email"},
              {"key": "testimonial", "label": "Client testimonial"}],
    "cover": {"title": "Hire vetted remote staff", "highlight": "vetted",
              "subtitle": "Remote teams for law firms", "bg": "a calm office"},
    "pages": [
        {"template": "card_grid", "heading": "What we do", "highlight": "", "bg": "a desk",
         "cards": [{"title": "Intake", "bullets": ["Answer every call"], "initials": "IN"}]},
        {"template": "cta_contact", "heading": "Talk to us", "highlight": "",
         "body": "Book a call with our team today.", "bg": "a handshake",
         "contact": {"phone": "555 0100", "website": "https://legalsoft.com"}},
    ],
}
_FLYER_PLAN = {
    "status": "ready", "type": "flyer", "creative_type": "flyer", "source": "llm",
    "count": 1, "grounded": False, "rationale": "r", "decisions": [], "round": 0,
    "left_out": [], "dropped_copy": [], "unplaced_copy": [], "needs": [],
    "variant": "event", "headline": "Free legal clinic", "highlight": "Free",
    "subhead": "Ask a lawyer anything",
    "details": [{"label": "Date", "value": "June 5"}, {"label": "Time", "value": "6 pm"},
                {"label": "Format", "value": "Walk-in"}],
    "bullets": ["No appointment needed"], "price_line": "",
    "cta": {"label": "Reserve a seat", "url": ""}, "contact": {"phone": "555 0100"},
    "bg": "a bright community hall",
}


def _fake_planner(monkeypatch, *answers) -> list[dict]:
    """``planner.plan`` replaced: each call records its keyword arguments and
    returns the next answer (a contract-shaped plan; an exception is raised).
    The last answer repeats."""
    import copy as _copy

    calls: list[dict] = []
    queue = list(answers)

    def fake(creative_type, brief, **kwargs):
        calls.append({"creative_type": creative_type, "brief": brief, **kwargs})
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, Exception):
            raise answer
        return _copy.deepcopy(answer)

    monkeypatch.setattr(planner, "plan", fake)
    return calls


class _Art(tuple):
    """A built PDF as the seam returns it: the artifact tuple + its extras."""


class _StubDoc:
    """The document builder seam, offline. ``photo_slots`` are the photo slots
    the piece has; a slot not handed in ``photos`` costs one image call."""

    def __init__(self, *, photo_slots=("cover", "closing"), fail=False, report=None,
                 fit_exc=None, copy_source="llm", photos_ai=True):
        self.photo_slots = photo_slots
        self.fail = fail
        self.report = report
        self.fit_exc = fit_exc
        self.copy_source = copy_source
        self.photos_ai = photos_ai
        self.image_calls = 0
        self.builds: list[dict] = []
        self.fit_calls = 0

    @staticmethod
    def _n(kind, plan):
        return 1 if kind == "flyer" else 1 + len(plan.get("pages") or [])

    def check_fit(self, kind, plan, pack, *, page_size=None):
        self.fit_calls += 1
        if self.fit_exc is not None:
            raise self.fit_exc
        if self.report is not None:
            return self.report
        n = self._n(kind, plan)
        return {"ok": True, "page_size": page_size, "errors": [],
                "pages": [{"index": i + 1, "plan_index": i, "title": f"Page {i + 1}",
                           "status": "fits", "slots": []} for i in range(n)]}

    def build(self, kind, plan, pack, *, page_size=None, photos=None, owner=None, on_page=None,
              photo_sources=None):
        self.builds.append({"kind": kind, "page_size": page_size, "owner": owner,
                            "photos": dict(photos) if photos is not None else None,
                            "photo_sources": photo_sources, "plan": plan})
        used = {}
        for slot in self.photo_slots:
            if photos and slot in photos:
                used[slot] = photos[slot]
            else:
                self.image_calls += 1
                used[slot] = _PNG
        n = self._n(kind, plan)
        for i in range(n):
            on_page(i + 1, n)
        if self.fail:
            raise RuntimeError(_UPSTREAM)
        art = _Art((f"{kind}.pdf", b"%PDF-stub-" + str(len(self.builds)).encode(),
                    "application/pdf"))
        art.provenance = {"ai": self.copy_source == "llm" and self.photos_ai,
                          "fallback_reason": None if self.photos_ai else "1 of 2 photos failed.",
                          "copy_source": self.copy_source, "photos_ai": self.photos_ai,
                          "photo_calls": len(self.photo_slots) - len(photos or {}),
                          "page_size": page_size, "page_count": n, "dpi": 300}
        art.pages = [{"index": i + 1, "plan_index": i, "title": f"Page {i + 1}",
                      "flags": [{"code": "text_shrunk", "message": "Set smaller."}] if i == 1 else [],
                      "photo_slot": (self.photo_slots[0] if i == 0 else
                                     self.photo_slots[-1] if i == n - 1 and len(self.photo_slots) > 1
                                     else None)}
                     for i in range(n)]
        art.previews = [b"\xff\xd8\xff-preview-" + bytes([i]) for i in range(n)]
        art.photos = used
        art.photo_sources = {slot: {"kind": "photo", "gd_run_id": "gd1", "stage": 2}
                             for slot in used}
        return [art]


@pytest.fixture()
def stub_doc(monkeypatch, tmp_path):
    monkeypatch.setenv("GD_REFERENCE_DIR", str(tmp_path))
    stub = _StubDoc()
    monkeypatch.setattr(db, "build", stub.build)
    monkeypatch.setattr(db, "check_fit", stub.check_fit, raising=False)
    monkeypatch.setattr(db, "artifact_pages", lambda art: list(getattr(art, "pages", [])))
    monkeypatch.setattr(db, "artifact_previews", lambda art: list(getattr(art, "previews", [])))
    monkeypatch.setattr(db, "artifact_photos", lambda art: dict(getattr(art, "photos", {})),
                        raising=False)
    monkeypatch.setattr(db, "artifact_photo_sources",
                        lambda art: dict(getattr(art, "photo_sources", {})), raising=False)
    return stub


def _brochure_run(monkeypatch, *, facts=_FACTS, page_count=3, approve=True,
                  plan=None) -> dict:
    _fake_planner(monkeypatch, plan or _BROCHURE_PLAN)
    run = cruns.create_run("u1", "brochure", brand_id="legalsoft",
                           brief="remote staffing for law firms", facts=facts,
                           page_count=page_count, brand_website="https://legalsoft.com")
    pipeline.make_plan(run)
    if approve:
        pipeline.approve_plan(run)
    return run


def _flyer_run(monkeypatch, *, facts=None, kind=None, approve=True, variant="event") -> dict:
    _fake_planner(monkeypatch, {**_FLYER_PLAN, "variant": variant})
    run = cruns.create_run("u1", "flyer", brand_id="legalsoft", brief="a free legal clinic",
                           facts=facts or _FLYER_FACTS)
    pipeline.make_plan(run, flyer_kind=kind)
    if approve:
        pipeline.approve_plan(run)
    return run


def _slots(view: dict, index: int) -> dict:
    page = next(p for p in view["slot_pages"] if p["index"] == index)
    return {s["key"]: s for s in page["slots"]}


# --- create / intent inputs --------------------------------------------------- #

def test_a_brochure_run_holds_its_facts_paper_and_page_count():
    run = cruns.create_run("u1", "brochure", brand_id="legalsoft", facts=_FACTS,
                           paper_size="a4", page_count=4, brand_website="https://legalsoft.com")
    stored = cruns.get_run(run["id"])
    assert stored["facts"] == _FACTS and stored["paper_size"] == "a4"
    # page_count counts every printed page, cover included; the planner gets the rest.
    assert stored["page_count"] == 4 and stored["count"] == 3
    assert stored["brand_website"] == "https://legalsoft.com"

    cruns.set_document_inputs(stored, facts={}, paper_size=None, page_count=None)
    assert stored["facts"] == {} and stored["paper_size"] == "a4"    # kept when not sent
    assert stored["page_count"] is None and stored["count"] is None  # the agent decides

    flyer = cruns.create_run("u1", "flyer", brand_id="legalsoft", page_count=4)
    assert flyer["paper_size"] == cruns.default_paper_size("flyer") and flyer["count"] is None   # one page
    assert "facts" not in cruns.create_run("u1", "carousel", brand_id="legalsoft")


def test_the_planner_gets_the_runs_inputs(monkeypatch, stub_doc):
    """What the user supplied reaches the planner: the content pages for their
    page count, the facts, the brand kit website and the flyer kind."""
    calls = _fake_planner(monkeypatch, _BROCHURE_PLAN)
    run = cruns.create_run("u1", "brochure", brand_id="legalsoft", brief="staffing",
                           facts=_FACTS, page_count=3, brand_website="https://legalsoft.com")
    pipeline.make_plan(run)
    [call] = calls
    assert call["count"] == 2 and call["facts"] == _FACTS
    assert call["brand_website"] == "https://legalsoft.com" and call["flyer_kind"] is None
    assert call["question_round"] == 0 and call["proceed_with_gaps"] is False
    calls = _fake_planner(monkeypatch, _FLYER_PLAN)
    flyer = cruns.create_run("u1", "flyer", brand_id="legalsoft", facts=_FLYER_FACTS)
    pipeline.make_plan(flyer, flyer_kind="promo")
    assert calls[0]["flyer_kind"] == "promo" and calls[0]["count"] is None


def _asking(status="needs_input", round_=1, **more):
    key = next(iter(planner.load_spec()["answer_keys"]))
    return {"status": status, "type": "brochure", "creative_type": "brochure",
            "questions": [{"key": key, "question": "Who is it for?", "why": "w", "example": "e"},
                          {"key": "event.date", "question": "When is it?", "why": "w",
                           "example": "e"}],
            "understood": [], "count": 2, "round": round_, **more}


def test_planner_questions_are_kept_as_questions_never_as_the_plan(monkeypatch, stub_doc):
    """The planner may ask instead of planning. Its answer is the run's open
    question round (``run.questions``), the run waits for answers, and the
    plan made for an earlier brief is gone — nothing can be edited or made."""
    run = _brochure_run(monkeypatch)                      # a plan exists …
    _fake_planner(monkeypatch, _asking())
    pipeline.make_plan(run)                               # … then the brief changed
    stored = cruns.get_run(run["id"])
    assert stored["questions"]["status"] == "needs_input" and stored["plan"] is None
    assert stored["state"] == pipeline.AWAITING_ANSWERS and stored["question_round"] == 1
    assert stored["plan_approved"] is False
    assert pipeline.client_plan(stored) is None
    for attempt in (lambda: pipeline.save_document_plan(stored, pages=[], facts={}),
                    lambda: pipeline.generate_document(stored, require_approval=False)):
        with pytest.raises(ValueError):
            attempt()
    assert stub_doc.builds == [] and "failed" not in str(stored.get("progress"))


def test_not_enough_material_is_an_answer_for_the_user_not_a_failure(monkeypatch, stub_doc):
    reason = "There is nothing yet to build a brochure from — tell us what it is about."
    _fake_planner(monkeypatch, _asking("not_enough_material", reason=reason))
    run = cruns.create_run("u1", "brochure", brand_id="legalsoft", facts={})
    with pytest.raises(pipeline.NotEnoughMaterial) as caught:
        pipeline.make_plan(run)
    assert str(caught.value) == reason and caught.value.result["questions"]
    stored = cruns.get_run(run["id"])
    assert stored["questions"]["reason"] == reason and stored["state"] == pipeline.AWAITING_ANSWERS
    assert (stored.get("progress") or {}).get("state") != "failed"


def test_answers_merge_into_facts_and_intent_then_plan_again(monkeypatch, stub_doc):
    calls = _fake_planner(monkeypatch, _asking(round_=1), _BROCHURE_PLAN)
    run = cruns.create_run("u1", "brochure", brand_id="legalsoft", brief="clinic", facts=_FACTS)
    pipeline.make_plan(run)
    key = next(iter(planner.load_spec()["answer_keys"]))
    pipeline.answer_questions(run, {key: "Small-firm partners", "event.date": "June 5"},
                              proceed_with_gaps=True)
    stored = cruns.get_run(run["id"])
    # A facts-path answer is a fact (placed by code); a spec answer is material.
    assert stored["facts"]["event"] == {"date": "June 5"}
    assert stored["facts"]["contact"] == _FACTS["contact"]          # kept
    assert stored["intent"][key] == "Small-firm partners"
    # The re-plan carries the round so far and "make it with what I gave".
    assert calls[-1]["question_round"] == 1 and calls[-1]["proceed_with_gaps"] is True
    assert calls[-1]["answers"][key] == "Small-firm partners"
    assert stored["plan"]["status"] == "ready" and stored["questions"] is None
    assert any(d["decision"] == "Answered the agent's questions" and d["source"] == "user"
               for d in stored["decision_log"])
    with pytest.raises(ValueError, match="does not answer"):
        pipeline.answer_questions(stored, {"favourite_colour": "blue"})


def test_answers_on_a_planned_run_fill_what_was_left_out(monkeypatch, stub_doc):
    """After "make it with what I gave", the plan's ``left_out`` / ``needs``
    are what the user may now supply — on a run with no open questions."""
    planned = {**_BROCHURE_PLAN, "left_out": [{"key": "testimonial", "label": "Client testimonial"}],
               "needs": [{"key": "final_copy", "label": "Your own copy"}]}
    calls = _fake_planner(monkeypatch, planned, _BROCHURE_PLAN)
    run = cruns.create_run("u1", "brochure", brand_id="legalsoft", brief="b", facts=_FACTS)
    pipeline.make_plan(run, proceed_with_gaps=True)
    assert run["questions"] is None and run["plan"]["left_out"]
    pipeline.answer_questions(run, {"testimonial": "They answered every call — Jo, Partner",
                                    "final_copy": "Hire faster.\n\nVetted staff."})
    stored = cruns.get_run(run["id"])
    assert stored["intent"]["testimonial"] == "They answered every call — Jo, Partner"
    assert stored["facts"]["final_copy"] == ["Hire faster.", "Vetted staff."]
    assert len(calls) == 2 and calls[-1]["answers"]["testimonial"].startswith("They answered")
    with pytest.raises(ValueError, match="does not answer"):
        pipeline.answer_questions(stored, {"favourite_colour": "blue"})
    stored["progress"] = {"state": "generating", "updated_at": cruns.now_iso()}
    with pytest.raises(pipeline.GenerationInProgress):
        pipeline.answer_questions(stored, {"testimonial": "x"})


def test_an_explicitly_cleared_website_stays_off(monkeypatch, stub_doc):
    """``contact.website: ""`` (or clearing the website slot) means "leave it
    off": the brand kit's website is not put back. Only an ABSENT website
    falls back to the kit's."""
    run = _brochure_run(monkeypatch)
    assert pipeline.brand_website(run) == "https://legalsoft.com"
    pipeline.save_document_plan(run, pages=[], facts={"contact": {"phone": "555 0100"}},
                                omit_website=True)
    stored = cruns.get_run(run["id"])
    assert stored["website_omitted"] is True and pipeline.brand_website(stored) == ""
    assert "website" not in stored["plan"]["pages"][1]["contact"]
    closing = _slots(pipeline.client_plan(stored), 2)
    assert closing["contact.website"]["value"] == ""
    # Absent again → the kit's website stands.
    pipeline.save_document_plan(stored, pages=[], facts=_FACTS, omit_website=False)
    assert cruns.get_run(run["id"])["plan"]["pages"][1]["contact"]["website"] == "https://legalsoft.com"
    # Clearing the slot says the same as clearing the fact.
    again = cruns.get_run(run["id"])
    pipeline.save_document_plan(again, pages=[{"index": 2, "slots": [
        {"key": "contact.website", "value": ""}]}], facts=None)
    assert "website" not in cruns.get_run(run["id"])["plan"]["pages"][1]["contact"]


_CTA = {"label": "Book a free assessment", "url": "https://northwind.example/book"}


def _cta_plan(subtitle="Remote teams for law firms"):
    """A plan as the planner hands it over with a supplied CTA: the label
    placed as the closing heading, the link as the closing body."""
    import copy as _copy

    plan = _copy.deepcopy(_BROCHURE_PLAN)
    plan["cover"]["subtitle"] = subtitle
    plan["pages"][1].update(heading=_CTA["label"], body=_CTA["url"])
    return plan


def test_supplied_facts_placed_by_code_are_the_users_words(monkeypatch, stub_doc):
    """A value made only of supplied facts is the user's, whatever the brief
    quoted: the CTA label and link on the closing page, an event date / price
    line as the cover subtitle. A subtitle that mixes agent words with them is
    the agent's."""
    facts = {**_FACTS, "cta": dict(_CTA), "event": {"date": "June 5"},
             "price_line": "From $1,450 a month"}
    run = _brochure_run(monkeypatch, facts=facts,
                        plan=_cta_plan(subtitle="June 5 · From $1,450 a month"))
    view = pipeline.client_plan(run)
    closing, cover = _slots(view, 2), _slots(view, 0)
    assert (closing["heading"]["origin"], closing["body"]["origin"]) == ("user", "user")
    assert cover["subtitle"]["origin"] == "user"
    run["plan"]["cover"]["subtitle"] = "A calm, expert team · June 5"
    assert _slots(pipeline.client_plan(run), 0)["subtitle"]["origin"] == "agent"


def test_the_closing_heading_is_the_cta_fact_while_the_label_is_on_it(monkeypatch, stub_doc):
    """With a supplied CTA label placed as the closing heading, the heading
    slot IS that fact: an edit updates ``facts.cta.label`` and survives the
    code re-placing the label. Once it is not the label, it is plain copy."""
    facts = {**_FACTS, "cta": dict(_CTA)}
    run = _brochure_run(monkeypatch, facts=facts, plan=_cta_plan())
    edits = [{"index": 2, "slots": [{"key": "heading", "value": "Talk to us today"},
                                    {"key": "contact.email", "value": "hello@northwind.example"},
                                    {"key": "body", "value": "Book now."}]}]
    assert [(e["slot_key"], e["fact"]) for e in
            plan_slots.fact_edits("brochure", run["plan"], run["facts"], edits)] == \
        [("heading", "cta.label"), ("contact.email", "contact.email")]
    pipeline.save_document_plan(
        run, pages=[{"index": 2, "slots": [{"key": "heading", "value": "Talk to us today"}]}],
        facts=facts)
    stored = cruns.get_run(run["id"])
    assert stored["facts"]["cta"]["label"] == "Talk to us today"
    assert stored["plan"]["pages"][1]["heading"] == "Talk to us today"
    plain = {**_FACTS}                                  # no CTA supplied: plain copy
    other = _brochure_run(monkeypatch, facts=plain, plan=_cta_plan())
    assert plan_slots.fact_edits("brochure", other["plan"], other["facts"],
                                 [{"index": 2, "slots": [{"key": "heading", "value": "x"}]}]) == []


def test_required_copy_from_any_outcome_is_carried_into_every_later_plan(monkeypatch, stub_doc):
    """A "must appear" line the planner found (in a question round or a
    plan) is kept on the run and passed back on every later call — a
    re-plan can never lose it."""
    line = "Not legal advice. Results vary."
    asking = {**_asking(), "required_copy": [line], "known_from_brand": []}
    planned = {**_BROCHURE_PLAN, "required_copy": [line], "placed_by_code": [line],
               "known_from_brand": ["Same-day repairs"]}
    calls = _fake_planner(monkeypatch, asking, planned, planned)
    run = cruns.create_run("u1", "brochure", brand_id="legalsoft", brief=f"b — '{line}'",
                           facts=_FACTS)
    pipeline.make_plan(run)
    assert cruns.get_run(run["id"])["required_copy"] == [line] and calls[0]["required_copy"] is None
    pipeline.answer_questions(run, {"points": "Same-day repairs\nToner delivery"})
    assert calls[1]["required_copy"] == [line]
    pipeline.make_plan(cruns.get_run(run["id"]))
    assert calls[2]["required_copy"] == [line]
    view = pipeline.client_plan(cruns.get_run(run["id"]))
    assert view["required_copy"] == [line] and view["placed_by_code"] == [line]
    assert view["known_from_brand"] == ["Same-day repairs"]


def test_the_brands_stored_facts_go_to_the_planner_never_studio_placeholders(monkeypatch, stub_doc):
    """The pack's stored fields and the kit's (e.g. its services), merged,
    reach every plan through the spec's ``brand_material`` map. The studio's
    Stage-3 placeholder lines (a default headline, the same "Book a Free
    Consultation" for every brand) are NOT brand facts: the map names none of
    them, so no built-in pack contributes one."""
    spec_fields = {f for k, fields in planner.load_spec()["brand_material"].items()
                   if not k.startswith("_") for f in fields}
    assert not spec_fields & {"default_headline", "default_subtext_1", "default_cta"}
    for brand in ("legalsoft", "medvirtual", "remote_attorneys"):
        pack = registry.get_pack(brand)
        facts = planner.brand_facts_from_pack(pack)
        assert pack.default_cta not in json.dumps(facts), brand
        assert pack.default_headline not in json.dumps(facts), brand
    calls = _fake_planner(monkeypatch, _BROCHURE_PLAN, _BROCHURE_PLAN)
    run = cruns.create_run("u1", "brochure", brand_id="legalsoft", brief="b", facts=_FACTS)
    pipeline.make_plan(run)
    assert calls[0]["brand_facts"] == (planner.brand_facts_from_pack(PACK) or None)
    run["brand_kit_facts"] = {"points": ["Overnight document review"]}
    pipeline.make_plan(run)
    sent = calls[1]["brand_facts"]
    assert "Overnight document review" in sent["points"]
    for kind, items in planner.brand_facts_from_pack(PACK).items():   # pack + kit, merged
        assert set(items) <= set(sent[kind])


def test_a_facts_only_answer_patches_the_plan_without_a_model_call(monkeypatch, stub_doc):
    """Answering only contact / event / price / CTA / testimonial questions
    places them into the EXISTING plan by code — no planner call, no copy
    rewritten. A material answer re-plans."""
    planned = {**_BROCHURE_PLAN, "left_out": [{"key": "contact.email", "label": "Email"},
                                              {"key": "testimonial", "label": "Testimonial"}]}
    calls = _fake_planner(monkeypatch, planned)
    run = cruns.create_run("u1", "brochure", brand_id="legalsoft", brief="b", facts=_FACTS,
                           brand_website="https://legalsoft.com")
    pipeline.make_plan(run, proceed_with_gaps=True)
    before = cruns.get_run(run["id"])["plan"]
    pipeline.answer_questions(run, {"contact.email": "hello@legalsoft.com",
                                    "testimonial.quote": "They never miss a call.",
                                    "testimonial.author": "Jo Rivera"})
    stored = cruns.get_run(run["id"])
    assert len(calls) == 1                                  # no second planner call
    assert stored["plan"]["pages"][1]["contact"]["email"] == "hello@legalsoft.com"
    assert stored["facts"]["testimonial"] == {"quote": "They never miss a call.",
                                              "author": "Jo Rivera", "role": ""}
    assert stored["plan"]["cover"] == before["cover"]              # nothing else rewritten
    assert stored["plan"]["pages"][0] == before["pages"][0]
    assert not any(n["key"] == "contact.email" for n in stored["plan"]["left_out"])
    assert any(d["decision"] == "Added the details you gave" for d in stored["decision_log"])
    pipeline.answer_questions(stored, {"points": "Same-day repairs"})
    assert len(calls) == 2                                  # material → a re-plan


def test_a_failed_build_records_the_image_calls_it_spent(monkeypatch, stub_doc):
    run = _brochure_run(monkeypatch)

    def spent_then_failed(*_a, **_k):
        exc = RuntimeError("stage 2 failed")
        exc.image_calls = 1
        raise exc

    monkeypatch.setattr(db, "build", spent_then_failed)
    with pytest.raises(RuntimeError):
        pipeline.generate_document(run)
    assert cruns.get_run(run["id"])["progress"]["spend"]["image_calls"] == 1


# --- the slot view, both ways ------------------------------------------------- #

def test_slot_view_of_a_brochure_lists_every_page_in_print_order(monkeypatch, stub_doc):
    run = _brochure_run(monkeypatch)
    view = pipeline.client_plan(run)
    assert [p["index"] for p in view["slot_pages"]] == [0, 1, 2]
    assert [p["template"] for p in view["slot_pages"]] == ["cover", "card_grid", "cta_contact"]
    cover, cards, closing = (_slots(view, i) for i in (0, 1, 2))
    assert cover["title"]["value"] == "Hire vetted remote staff"
    assert cover["title"]["origin"] == "agent" and cover["subtitle"]["multiline"] is True
    assert cards["cards.0.title"]["value"] == "Intake"
    assert cards["cards.0.bullets.0"]["value"] == "Answer every call"
    # One spare slot past the last item, so a card / a point can be added.
    assert cards["cards.0.bullets.1"]["value"] == "" and cards["cards.0.bullets.1"]["optional"]
    assert cards["cards.1.title"]["value"] == "" and cards["cards.1.title"]["optional"]
    # Facts are printed as given and are the user's words.
    assert closing["contact.phone"]["value"] == "555 0100"
    assert closing["contact.phone"]["origin"] == "user"
    assert closing["contact.website"]["value"] == "https://legalsoft.com"
    assert closing["contact.website"]["origin"] == "brand"                 # the brand kit's
    assert view["left_out"] == [] and view["dropped_copy"] == []
    assert all(isinstance(s["max_chars"], int) for s in closing.values())
    # Pictures: a generated photo on the cover only; the closing band shows the
    # brand's generated background and the inner pages the brand background.
    images = [p["image"] for p in view["slot_pages"]]
    assert images[0] == {"kind": "photo", "scene": "a calm office"}
    assert images[1]["kind"] == images[2]["kind"] == "brand_background"
    # One foundation + one photo on the backbone — the paid calls, not one per page.
    assert view["image_count"] == db.planned_image_calls("brochure", run["plan"])
    assert view["paper_size"] == cruns.default_paper_size("brochure")
    # The template-shaped plan the renderer reads is untouched.
    assert view["pages"] == run["plan"]["pages"]
    assert "slot_pages" not in cruns.get_run(run["id"])["plan"]


def test_needs_rows_say_where_they_land_and_whether_they_are_filled(monkeypatch, stub_doc):
    run = _brochure_run(monkeypatch)
    rows = {n["key"]: n for n in pipeline.client_plan(run)["needs"]}
    assert rows["contact.email"] == {"key": "contact.email", "label": "Contact email",
                                     "page_index": 2, "slot_keys": ["contact.email"],
                                     "status": "open"}
    assert rows["testimonial"]["page_index"] is None and rows["testimonial"]["status"] == "open"
    run["facts"] = {"contact": {"phone": "555 0100", "email": "hello@legalsoft.com"}}
    assert {n["key"]: n for n in pipeline.client_plan(run)["needs"]}["contact.email"]["status"] == "filled"


def test_slot_edits_round_trip_back_onto_the_plan(monkeypatch, stub_doc):
    run = _brochure_run(monkeypatch)
    plan, facts, typed = plan_slots.apply_slot_edits(
        "brochure", run["plan"], run["facts"],
        [{"index": 1, "slots": [{"key": "cards.0.title", "value": "Call intake"},
                                {"key": "cards.0.bullets.1", "value": "Book consultations"},
                                {"key": "cards.1.title", "value": "Billing"},
                                {"key": "cards.1.bullets.0", "value": "Chase late invoices"}]},
         {"index": 2, "slots": [{"key": "contact.phone", "value": "555 0199"}]}],
        brand_website=run["brand_website"])
    cards = plan["pages"][0]["cards"]
    assert [c["title"] for c in cards] == ["Call intake", "Billing"]
    assert cards[0]["bullets"] == ["Answer every call", "Book consultations"]
    assert cards[0]["initials"] == "CI" and cards[1]["initials"] == "B"   # re-derived
    # A fact slot writes the FACT; code places it back on the page.
    assert facts["contact"]["phone"] == "555 0199"
    assert plan["pages"][1]["contact"]["phone"] == "555 0199"
    assert run["plan"]["pages"][0]["cards"][0]["title"] == "Intake"     # original untouched
    assert "Call intake" in typed

    run.update(plan=plan, facts=facts, user_words=[plan_slots.word_key(t) for t in typed])
    view = pipeline.client_plan(run)
    cards_view = _slots(view, 1)
    assert cards_view["cards.0.title"]["origin"] == "user"          # an edited agent slot
    assert cards_view["heading"]["origin"] == "agent"               # left alone
    assert cards_view["cards.2.title"]["value"] == ""               # the new spare

    # Emptying an item removes it; the indices close up.
    plan2, _f, _t = plan_slots.apply_slot_edits(
        "brochure", plan, facts,
        [{"index": 1, "slots": [{"key": "cards.0.title", "value": ""},
                                {"key": "cards.0.bullets.0", "value": ""},
                                {"key": "cards.0.bullets.1", "value": "  "}]}])
    assert [c["title"] for c in plan2["pages"][0]["cards"]] == ["Billing"]


def test_a_slot_or_page_the_view_does_not_offer_is_refused(monkeypatch, stub_doc):
    run = _brochure_run(monkeypatch)
    for edit in ({"index": 9, "slots": []},
                 {"index": 1, "slots": [{"key": "template", "value": "steps"}]},
                 {"index": 1, "slots": [{"key": "cards.5.title", "value": "x"}]},
                 {"index": 0, "slots": [{"key": "bg", "value": "a beach"}]}):
        with pytest.raises(plan_slots.SlotEditError):
            plan_slots.apply_slot_edits("brochure", run["plan"], run["facts"], [edit])


def test_flyer_slot_view_and_edits(monkeypatch, stub_doc):
    run = _flyer_run(monkeypatch, kind="promo", variant="promo")
    view = pipeline.client_plan(run)
    assert [p["index"] for p in view["slot_pages"]] == [0]
    assert view["variant"] == "promo"
    assert view["image_count"] == db.planned_image_calls("flyer", run["plan"])
    assert view["slot_pages"][0]["image"] == {"kind": "photo", "scene": "a bright community hall"}
    slots = _slots(view, 0)
    # Event rows the code placed are the user's facts, edited as facts.
    assert slots["details.0.value"]["label"] == "Date" and slots["details.0.value"]["origin"] == "user"
    assert "details.0.label" not in slots
    assert slots["details.2.label"]["value"] == "Format"            # the model's own row
    assert slots["cta.label"]["value"] == "Reserve a seat" and slots["cta.label"]["origin"] == "agent"

    plan, facts, _t = plan_slots.apply_slot_edits(
        "flyer", run["plan"], run["facts"],
        [{"index": 0, "slots": [{"key": "details.0.value", "value": "June 12"},
                                {"key": "cta.url", "value": "https://legalsoft.com/clinic"},
                                {"key": "headline", "value": "Free legal clinic night"}]}])
    assert facts["event"]["date"] == "June 12" and facts["cta"]["url"] == "https://legalsoft.com/clinic"
    assert plan["details"][0] == {"label": "Date", "value": "June 12"}
    assert plan["details"][2] == {"label": "Format", "value": "Walk-in"}   # kept
    assert plan["cta"] == {"label": "Reserve a seat", "url": "https://legalsoft.com/clinic"}
    assert plan["highlight"] == "Free" and plan["headline"] == "Free legal clinic night"


# --- save ----------------------------------------------------------------------- #

def test_save_applies_only_the_changed_slots_and_the_full_facts(monkeypatch, stub_doc):
    run = _brochure_run(monkeypatch)
    new_facts = {"contact": {"phone": "555 0100", "email": "hello@legalsoft.com"},
                 "price_line": "From $1,450 a month"}
    pipeline.save_document_plan(
        run, pages=[{"index": 0, "slots": [{"key": "title", "value": "Vetted remote staff"}]}],
        facts=new_facts, paper_size="a4")
    stored = cruns.get_run(run["id"])
    assert stored["plan"]["cover"]["title"] == "Vetted remote staff"
    assert stored["plan"]["pages"][0]["heading"] == "What we do"          # not sent, not touched
    assert stored["facts"]["contact"]["email"] == "hello@legalsoft.com"
    assert stored["plan"]["pages"][1]["contact"]["email"] == "hello@legalsoft.com"
    # The price line the copy left out is placed by code on the cover subtitle.
    assert "From $1,450 a month" in stored["plan"]["cover"]["subtitle"]
    assert stored["paper_size"] == "a4" and stored["plan_approved"] is False
    # Whose words: a fingerprint per typed value, not the copy itself.
    assert plan_slots.word_key("Vetted remote staff") in stored["user_words"]
    assert "Vetted remote staff" not in stored["user_words"]
    title = next(s for s in pipeline.client_plan(stored)["slot_pages"][0]["slots"]
                 if s["key"] == "title")
    assert title["origin"] == "user"
    assert any(d["decision"] == "Edited the copy" and d["source"] == "user"
               for d in stored["decision_log"])


def test_save_refuses_text_that_cannot_fit_and_changes_nothing(monkeypatch, stub_doc):
    run = _brochure_run(monkeypatch)
    before = cruns.get_run(run["id"])
    stub_doc.report = {"ok": False, "pages": [
        {"index": 1, "plan_index": 0, "status": "fits", "slots": []},
        {"index": 2, "plan_index": 1, "status": "overflow", "slots": []}],
        "errors": [{"page": 2, "plan_slot": "pages[0]", "slot": "pages[0].cards[0].title",
                    "chars_over": 12, "message": "Page 2: too long."}]}
    with pytest.raises(pipeline.TextCannotFit) as caught:
        pipeline.save_document_plan(
            run, pages=[{"index": 1, "slots": [{"key": "cards.0.title", "value": "x" * 39}]}],
            facts=_FACTS)
    assert [{k: e[k] for k in ("page_index", "slot_key", "chars_over")} for e in caught.value.errors] \
        == [{"page_index": 1, "slot_key": "cards.0.title", "chars_over": 12}]
    after = cruns.get_run(run["id"])
    assert after["plan"] == before["plan"] and after["updated_at"] == before["updated_at"]

    # The renderer's own fit error (new seam names) maps the same way.
    exc = BrochureFitError("too long", page={"_index": 2}, slot="pages[1].body", chars_over=7)
    exc.page_index, exc.slot_key = 2, "body"
    stub_doc.report, stub_doc.fit_exc = None, exc
    with pytest.raises(pipeline.TextCannotFit) as caught:
        pipeline.save_document_plan(run, pages=[], facts=_FACTS)
    assert caught.value.errors[0]["page_index"] == 2 and caught.value.errors[0]["slot_key"] == "body"


def test_a_save_of_partly_filled_pages_is_allowed(monkeypatch, stub_doc):
    """An empty page is a save in progress; only generation refuses it."""
    run = _brochure_run(monkeypatch)
    stub_doc.fit_exc = BrochurePlanError("Page 2 has nothing to show yet. Add a heading.")
    pipeline.save_document_plan(run, pages=[], facts=_FACTS)
    assert run["plan_approved"] is False             # an edited plan is approved again
    pipeline.approve_plan(run)
    with pytest.raises(BrochurePlanError, match="nothing to show"):
        pipeline.generate_document(run)
    assert stub_doc.builds == [] and cruns.get_run(run["id"]).get("progress", {}).get("state") != "generating"


def test_generate_refuses_an_unfilled_skeleton_with_the_renderers_sentence(monkeypatch, stub_doc):
    run = cruns.create_run("u1", "brochure", brand_id="legalsoft", facts=_FACTS)
    pipeline.make_plan(run, use_llm=False)
    pipeline.approve_plan(run)
    stub_doc.report = {"ok": False, "pages": [{"index": 1, "plan_index": 0, "status": "invalid"}],
                       "errors": [{"page": 1, "plan_slot": "cover", "slot": "", "chars_over": 0,
                                   "message": "The cover has no title yet. Add one."}]}
    with pytest.raises(BrochurePlanError, match="The cover has no title yet"):
        pipeline.generate_document(run)
    assert stub_doc.builds == [] and stub_doc.image_calls == 0
    assert "progress" not in cruns.get_run(run["id"])          # a refusal, not a failure


# --- generation: progress, claim, swap ------------------------------------------ #

def test_flyer_end_to_end_with_a_stub_builder(monkeypatch, stub_doc):
    stub_doc.photo_slots = ("flyer",)
    run = _flyer_run(monkeypatch)
    pipeline.generate_document(run, press_id="press-1")
    stored = cruns.get_run(run["id"])
    [build] = stub_doc.builds
    assert build["kind"] == "flyer" and build["page_size"] == cruns.default_paper_size("flyer")
    assert build["photos"] is None
    assert build["owner"] == {"user_id": "u1", "brand_id": "legalsoft"}
    [pdf] = stored["artifacts"]
    assert pdf["mime"] == "application/pdf" and pdf["paper_size"] == cruns.default_paper_size("flyer")
    assert pdf["page_count"] == 1 and pdf["copy_source"] == "llm" and pdf["ai"] is True
    assert "fallback_reason" in pdf
    assert stored["progress"]["state"] == "done" and stored["progress"]["press_id"] == "press-1"
    assert stored["progress"]["updated_at"] and stored["state"] == "DONE"
    assert set(stored["photos"]) == {"flyer"} and stored["photo_slots"] == ["flyer"]
    pages = pipeline.client_pages(stored, lambda n: f"/a/{n}")
    assert pages == [{"index": 1, "plan_index": 0, "title": "Page 1", "status": "done",
                      "preview_url": f"/a/{stored['previews'][0]['name']}", "flags": []}]
    assert cruns.read_artifact(run["id"], stored["previews"][0]["ref"]).startswith(b"\xff\xd8\xff")


def test_progress_total_is_the_page_count_and_done_counts_up(monkeypatch, stub_doc):
    run = _brochure_run(monkeypatch)
    seen: list[dict] = []
    real_save = cruns.save_run

    def spy(r):
        if (r.get("progress") or {}).get("state") == "generating":
            seen.append(dict(r["progress"]))
        real_save(r)

    monkeypatch.setattr(cruns, "save_run", spy)
    pipeline.generate_document(run)
    assert {p["total"] for p in seen} == {3}
    assert [p["done"] for p in seen if p["done"]] == [1, 2, 3]
    assert all(p["updated_at"] for p in seen)
    mid = dict(run, progress={"state": "generating", "done": 1, "total": 3},
               pending_pages=[{"index": i, "plan_index": i - 1, "title": ""} for i in (1, 2, 3)])
    assert [p["status"] for p in pipeline.client_pages(mid, str)] == ["done", "making", "waiting"]


def test_a_second_generate_while_one_is_running_is_refused(monkeypatch, stub_doc):
    run = _brochure_run(monkeypatch)
    run["progress"] = {"state": "generating", "done": 1, "total": 3, "press_id": "press-1",
                       "updated_at": cruns.now_iso()}
    cruns.save_run(run)
    with pytest.raises(pipeline.GenerationInProgress) as caught:
        pipeline.generate_document(run, press_id="press-2")
    assert caught.value.progress["press_id"] == "press-1"
    assert stub_doc.builds == [] and stub_doc.image_calls == 0
    # The claim itself is the guard, not only the early check.
    claimed, doc = cruns.claim_generation(run["id"], user_id="u1", progress={"state": "generating"})
    assert claimed is False and doc["progress"]["press_id"] == "press-1"
    assert cruns.claim_generation(run["id"], user_id="someone-else", progress={}) == (False, None)
    # Edits wait too: a save or a re-plan would be overwritten by the running build.
    with pytest.raises(pipeline.GenerationInProgress):
        pipeline.save_document_plan(run, pages=[], facts=_FACTS)
    with pytest.raises(pipeline.GenerationInProgress):
        pipeline.make_plan(run)


def test_a_generation_whose_heartbeat_went_quiet_may_be_reclaimed(monkeypatch, stub_doc):
    run = _brochure_run(monkeypatch)
    quiet = (datetime.now(timezone.utc) - cruns.stale_after() - timedelta(seconds=30)).isoformat()
    run["progress"] = {"state": "generating", "done": 1, "total": 3, "updated_at": quiet}
    cruns.save_run(run)
    pipeline.generate_document(run, press_id="press-2")
    assert cruns.get_run(run["id"])["progress"]["press_id"] == "press-2"
    assert len(stub_doc.builds) == 1


def test_a_failed_regenerate_keeps_the_last_good_pdf(monkeypatch, stub_doc):
    run = _brochure_run(monkeypatch)
    pipeline.generate_document(run, press_id="press-1")
    good = cruns.get_run(run["id"])
    stub_doc.fail = True
    with pytest.raises(RuntimeError, match="upstream secret body"):
        pipeline.generate_document(good, press_id="press-2")
    after = cruns.get_run(run["id"])
    assert after["artifacts"] == good["artifacts"] and after["previews"] == good["previews"]
    assert after["page_rows"] == good["page_rows"] and after["photos"] == good["photos"]
    assert cruns.read_artifact(run["id"], after["artifacts"][0]["ref"]) == b"%PDF-stub-1"
    progress = after["progress"]
    assert progress["state"] == "failed" and progress["reason"] == pipeline._GENERIC_FAILURE
    assert progress["press_id"] == "press-2" and progress["updated_at"]
    assert progress["spend"] == {"image_calls": None, "pages_rendered": 3}
    assert "upstream" not in str(after)
    assert pipeline.client_pages(after, str)[0]["preview_url"]      # last good previews still shown


def test_a_regenerate_whose_run_cannot_be_saved_keeps_the_last_good_files(monkeypatch, stub_doc):
    run = _brochure_run(monkeypatch)
    pipeline.generate_document(run)
    good = cruns.get_run(run["id"])
    real_save = cruns.save_run

    def store_down_at_the_swap(r):
        if (r.get("progress") or {}).get("state") == "done":
            raise RuntimeError("firestore unavailable")
        real_save(r)

    monkeypatch.setattr(cruns, "save_run", store_down_at_the_swap)
    with pytest.raises(pipeline.ArtifactStoreUnavailable):
        pipeline.generate_document(cruns.get_run(run["id"]))
    after = cruns.get_run(run["id"])
    assert after["artifacts"] == good["artifacts"] and after["previews"] == good["previews"]
    assert after["progress"]["state"] == "failed" and "unchanged" in after["progress"]["reason"]
    assert cruns.read_artifact(run["id"], after["artifacts"][0]["ref"]) == b"%PDF-stub-1"
    # Only the good generation's files remain (pdf + 3 previews + 2 photos): the
    # failed attempt's files were removed, the good ones were not.
    files = list((cruns.run_dir(run["id"]) / "artifacts").iterdir())
    assert len(files) == 1 + 3 + 2


def test_a_good_regenerate_replaces_and_removes_the_old_files(monkeypatch, stub_doc):
    run = _brochure_run(monkeypatch)
    pipeline.generate_document(run)
    first = cruns.get_run(run["id"])
    pipeline.generate_document(cruns.get_run(run["id"]))
    second = cruns.get_run(run["id"])
    assert second["artifacts"][0]["ref"] != first["artifacts"][0]["ref"]
    with pytest.raises(FileNotFoundError):
        cruns.read_artifact(run["id"], first["artifacts"][0]["ref"])
    assert cruns.read_artifact(run["id"], second["artifacts"][0]["ref"]) == b"%PDF-stub-2"


def test_the_stand_in_line_is_about_images_only(monkeypatch, stub_doc):
    stub_doc.copy_source = "manual"                  # the user's words, model photos
    run = _brochure_run(monkeypatch)
    pipeline.generate_document(run)
    log = cruns.get_run(run["id"])["decision_log"]
    assert not any("stand-in" in d["decision"] for d in log)
    stub_doc.photos_ai = False
    pipeline.generate_document(cruns.get_run(run["id"]))
    log = cruns.get_run(run["id"])["decision_log"]
    assert any(d["decision"].endswith("are stand-ins, not AI images") for d in log)


# --- page re-render --------------------------------------------------------------- #

def test_a_page_render_reuses_the_stored_photos_and_makes_no_image_call(monkeypatch, stub_doc):
    run = _brochure_run(monkeypatch)
    pipeline.generate_document(run)
    assert stub_doc.image_calls == 2
    made = cruns.get_run(run["id"])
    pipeline.render_document_page(cruns.get_run(run["id"]), 1,
                                  [{"key": "heading", "value": "What we handle"}])
    assert stub_doc.image_calls == 2                    # not one more
    last = stub_doc.builds[-1]
    assert last["photos"] == {"cover": _PNG, "closing": _PNG}
    # ...with the record of where they came from, so they stay credited.
    assert last["photo_sources"] == made["photo_sources"] and made["photo_sources"]["cover"]["gd_run_id"] == "gd1"
    assert last["plan"]["pages"][0]["heading"] == "What we handle"
    stored = cruns.get_run(run["id"])
    assert stored["plan"]["pages"][0]["heading"] == "What we handle"
    assert stored["artifacts"][0]["ref"] != made["artifacts"][0]["ref"]
    assert stored["photos"] == made["photos"]            # the same photos, kept
    assert stored["progress"]["spend"]["image_calls"] == 0
    assert any(d["decision"] == "Set page 1 again" for d in stored["decision_log"])


def test_a_page_render_without_the_photos_is_refused_not_regenerated(monkeypatch, stub_doc):
    run = _brochure_run(monkeypatch)
    pipeline.generate_document(run)
    made = cruns.get_run(run["id"])
    made["photos"] = {"cover": made["photos"]["cover"]}      # an old run lost one
    cruns.save_run(made)
    with pytest.raises(pipeline.PhotosMissing):
        pipeline.render_document_page(made, 1, [{"key": "heading", "value": "New"}])
    assert len(stub_doc.builds) == 1 and stub_doc.image_calls == 2
    assert cruns.get_run(run["id"])["plan"]["pages"][0]["heading"] == "What we do"


def test_a_page_render_that_cannot_fit_is_refused_before_anything(monkeypatch, stub_doc):
    run = _brochure_run(monkeypatch)
    pipeline.generate_document(run)
    stub_doc.report = {"ok": False, "pages": [], "errors": [
        {"page": 2, "plan_slot": "pages[0]", "slot": "pages[0].heading", "chars_over": 30,
         "message": "too long"}]}
    with pytest.raises(pipeline.TextCannotFit):
        pipeline.render_document_page(cruns.get_run(run["id"]), 1,
                                      [{"key": "heading", "value": "x" * 90}])
    assert len(stub_doc.builds) == 1


def test_a_failed_page_render_keeps_the_plan_that_matches_the_last_pdf(monkeypatch, stub_doc):
    run = _brochure_run(monkeypatch)
    pipeline.generate_document(run)
    stub_doc.fail = True
    with pytest.raises(RuntimeError):
        pipeline.render_document_page(cruns.get_run(run["id"]), 1,
                                      [{"key": "heading", "value": "Never shown"}])
    stored = cruns.get_run(run["id"])
    assert stored["plan"]["pages"][0]["heading"] == "What we do"
    assert stored["progress"]["state"] == "failed" and stored["progress"]["mode"] == "page_render"


# --- honesty ------------------------------------------------------------------- #

def test_a_planner_failure_then_a_good_plan_puts_the_run_back_to_idle(monkeypatch, stub_doc):
    sentence = ("The brochure plan could not be written because the AI service account is out "
                "of credit. Nothing was generated and no money was spent on images.")
    _fake_planner(monkeypatch, planner.PlanError(sentence, cause="out_of_credit"), _BROCHURE_PLAN)
    run = cruns.create_run("u1", "brochure", brand_id="legalsoft", brief="staffing", facts=_FACTS)
    with pytest.raises(planner.PlanError):
        pipeline.make_plan(run)
    failed = cruns.get_run(run["id"])["progress"]
    assert failed["state"] == "failed" and failed["reason"] == sentence   # the planner's own words
    pipeline.make_plan(cruns.get_run(run["id"]))
    assert cruns.get_run(run["id"])["progress"]["state"] == "idle"


def test_an_autonomous_brochure_goes_through_the_same_document_path(monkeypatch, stub_doc):
    _fake_planner(monkeypatch, _BROCHURE_PLAN)
    run = cruns.create_run("u1", "brochure", brand_id="legalsoft", brief="staffing",
                           autonomous=True, facts=_FACTS, page_count=3)
    pipeline.acknowledge(run)
    pipeline.run_autonomous(run)
    stored = cruns.get_run(run["id"])
    assert stored["state"] == "DONE" and stored["progress"]["state"] == "done"
    assert stub_doc.fit_calls == 1 and len(stub_doc.builds) == 1
    assert stored["artifacts"][0]["mime"] == "application/pdf" and stored["page_rows"]
    # A refusal there is not recorded over a running generation.
    stored["progress"] = {"state": "generating", "updated_at": cruns.now_iso(), "press_id": "p"}
    cruns.save_run(stored)
    with pytest.raises(pipeline.GenerationInProgress):
        pipeline.run_autonomous(stored)
    assert cruns.get_run(run["id"])["progress"]["press_id"] == "p"


def test_artifact_refs_stay_inside_the_runs_own_folder_and_bucket(monkeypatch):
    """A stored ref is server-written, but it is read back through checks that
    hold even if one were ever echoed from a client: a path inside the run's
    folder (a PATH comparison — a sibling folder whose name starts with the
    run id is not inside it), an object inside the run's partition of THIS
    service's bucket."""
    from app.config import settings

    rid = cruns.create_run("u1", "carousel", brand_id="legalsoft")["id"]
    sibling = cruns.run_dir(rid).parent / f"{rid}-x"
    sibling.mkdir(parents=True)
    (sibling / "f.txt").write_text("another run's file")
    with pytest.raises(ValueError):
        cruns.read_artifact(rid, f"../{rid}-x/f.txt")
    monkeypatch.setattr(settings, "gcs_bucket_name", "ours")
    with pytest.raises(ValueError, match="bucket"):
        cruns._own_object_path(rid, f"gs://theirs/generated/creative/{rid}/a.pdf")
    with pytest.raises(ValueError):
        cruns._own_object_path(rid, f"gs://ours/generated/creative/{rid}/../other/a.pdf")
    assert cruns._own_object_path(rid, f"gs://ours/generated/creative/{rid}/a.pdf") == \
        f"generated/creative/{rid}/a.pdf"


def test_renderer_slot_paths_become_slot_view_keys():
    assert pipeline._slot_key("pages[1].cards[0].bullets[2]") == "cards.0.bullets.2"
    assert pipeline._slot_key("cover.title") == "title"
    assert pipeline._slot_key("pages[3].contact.phone") == "contact.phone"
    assert pipeline._plan_index("pages[1]") == 2 and pipeline._plan_index("cover") == 0

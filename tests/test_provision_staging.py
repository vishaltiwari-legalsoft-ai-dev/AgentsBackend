"""``scripts/provision_staging.py`` builds staging's env from production's.

Pure: a fake production service (Cloud Run v2 JSON shape), no GCP call. Its own
module because no test module covered ``scripts/`` before.
"""
from __future__ import annotations

import copy
import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "provision_staging.py"


@pytest.fixture(scope="module")
def ps():
    spec = importlib.util.spec_from_file_location("provision_staging_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ref(secret: str, version: str = "1") -> dict:
    return {"secretKeyRef": {"secret": secret, "version": version}}


PROD = {"template": {"containers": [{"image": "img", "env": [
    {"name": "OPENROUTER_MODEL", "value": "some/model"},
    {"name": "EMPTY_LITERAL"},  # v2 omits an empty value
    {"name": "RENDERER_TOKEN", "valueSource": _ref("renderer-token", "latest")},
    {"name": "INBOX_GOOGLE_CLIENT_SECRET", "valueSource": _ref("inbox-google-client-secret")},
    {"name": "INBOX_CRON_KEY", "valueSource": _ref("inbox-cron-key")},
    {"name": "INBOX_TOKEN_KEY", "valueSource": _ref("inbox-token-key")},
    {"name": "FIRESTORE_DATABASE", "value": "lsbrandkit"},
]}]}}


def _by_name(env: list[dict]) -> dict[str, dict]:
    return {e["name"]: e for e in env}


def test_secret_references_stay_references_and_never_become_empty(ps):
    """``e.get("value", "")`` for every entry blanked INBOX_GOOGLE_CLIENT_SECRET
    and RENDERER_TOKEN on a fresh provision: a reference has no ``value``."""
    prod = copy.deepcopy(PROD)
    env = _by_name(ps.staging_env(prod))

    # Re-pointed to staging's own secret, as the live staging service is.
    assert env["RENDERER_TOKEN"] == {
        "name": "RENDERER_TOKEN",
        "valueSource": {"secretKeyRef": {"secret": "renderer-token-staging", "version": "latest"}},
    }
    # Deliberately shared (the Google OAuth client): the same reference, untouched.
    assert env["INBOX_GOOGLE_CLIENT_SECRET"] == PROD["template"]["containers"][0]["env"][3]

    refs = {e["name"] for e in PROD["template"]["containers"][0]["env"] if "valueSource" in e}
    for name in refs:
        assert env[name].get("value", None) != "", f"{name} was written as an empty value"
    assert prod == PROD, "staging_env mutated the production service it read"


def test_regenerated_keys_are_fresh_literals_and_literals_copy_as_literals(ps):
    env = _by_name(ps.staging_env(copy.deepcopy(PROD)))
    # Staging's own trust boundary: fresh values, never production's reference.
    for name in ("INBOX_CRON_KEY", "INBOX_TOKEN_KEY", "JWT_SECRET"):
        assert env[name]["value"] and "valueSource" not in env[name], name
    assert env["OPENROUTER_MODEL"] == {"name": "OPENROUTER_MODEL", "value": "some/model"}
    assert env["EMPTY_LITERAL"] == {"name": "EMPTY_LITERAL", "value": ""}
    assert env["FIRESTORE_DATABASE"]["value"] == ps.STAGING_DATABASE
    assert env["APP_ENV"]["value"] == "staging"


def test_an_unknown_value_source_is_carried_over_not_blanked(ps):
    other = {"name": "SOMETHING", "valueFrom": {"secretKeyRef": {"name": "x", "key": "1"}}}
    prod = {"template": {"containers": [{"env": [other]}]}}
    assert _by_name(ps.staging_env(prod))["SOMETHING"] == other

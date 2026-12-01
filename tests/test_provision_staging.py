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
    {"name": "CRON_OIDC_AUDIENCES", "value": "https://agentsbackend-prod.a.run.app"},
    {"name": "CRON_OIDC_EMAILS", "value": "cron-invoker@p.iam.gserviceaccount.com"},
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


def test_production_oidc_audiences_never_open_staging_crons(ps):
    """Production's audiences are production's URLs: inherited, a token the
    production scheduler minted would drive staging. Staging starts key-only."""
    env = _by_name(ps.staging_env(copy.deepcopy(PROD)))
    assert env["CRON_OIDC_AUDIENCES"] == {"name": "CRON_OIDC_AUDIENCES", "value": ""}


def test_an_unknown_value_source_is_carried_over_not_blanked(ps):
    other = {"name": "SOMETHING", "valueFrom": {"secretKeyRef": {"name": "x", "key": "1"}}}
    prod = {"template": {"containers": [{"env": [other]}]}}
    assert _by_name(ps.staging_env(prod))["SOMETHING"] == other


# --------------------------------------------------------------------------- #
# IAM: read-modify-write, never a replace
#
# ``--apply`` on an existing service used to send setIamPolicy with ONLY
# ``allUsers`` — a full replace that would drop every binding on staging — and
# reached it because its getIamPolicy was a POST (404), read as "not invokable".
# A fake session stands in for the Cloud Run v2 API; no GCP call.
# --------------------------------------------------------------------------- #

class _Resp:
    def __init__(self, status: int, body: dict | None = None, text: str = "") -> None:
        self.status_code = status
        self._body = body if body is not None else {}
        self.text = text or str(self._body)

    def json(self) -> dict:
        return self._body


class _FakeRun:
    """Records every call; getIamPolicy answers ``policy``, setIamPolicy ``set_answer``."""

    def __init__(self, policy: dict | None, set_answer: _Resp | None = None,
                 get_status: int = 200) -> None:
        self.policy = policy
        self.set_answer = set_answer or _Resp(200, {})
        self.get_status = get_status
        self.calls: list[tuple[str, str, dict]] = []

    def get(self, url, params=None, timeout=None):  # noqa: ARG002
        self.calls.append(("GET", url, dict(params or {})))
        if url.endswith(":getIamPolicy"):
            return _Resp(self.get_status, copy.deepcopy(self.policy) if self.get_status == 200 else {})
        return _Resp(404)

    def post(self, url, json=None, timeout=None, **kwargs):  # noqa: ARG002
        self.calls.append(("POST", url, copy.deepcopy(json or {})))
        if url.endswith(":setIamPolicy"):
            return self.set_answer
        return _Resp(404)

    def set_bodies(self) -> list[dict]:
        return [body for verb, url, body in self.calls
                if verb == "POST" and url.endswith(":setIamPolicy")]


#: Staging as it stands: one existing invoker, plus bindings an operator added.
LIVE_POLICY = {
    "version": 3,
    "etag": "BwYabc123=",
    "bindings": [
        {"role": "roles/run.invoker", "members": ["serviceAccount:scheduler@p.iam.gserviceaccount.com"]},
        {"role": "roles/run.developer", "members": ["user:ops@legalsoft.com"]},
        {"role": "roles/run.viewer", "members": ["group:eng@legalsoft.com"],
         "condition": {"title": "office-hours", "expression": "request.time < timestamp('2027-01-01T00:00:00Z')"}},
    ],
}
IAM_ENABLED_SERVICE = {"name": "agentsbackend-staging", "uri": "https://x.run.app"}


def test_apply_on_an_existing_service_never_drops_a_binding(ps):
    run = _FakeRun(copy.deepcopy(LIVE_POLICY))
    message = ps.ensure_public_invoker(run, ps.STAGING_SERVICE, IAM_ENABLED_SERVICE)

    (sent,) = run.set_bodies()
    policy = sent["policy"]
    assert policy["etag"] == LIVE_POLICY["etag"], "the write must carry the etag it read at"
    assert policy["version"] == 3, "a conditional binding needs version 3 to round-trip"
    # Every original binding is still there, member for member, condition intact…
    for original in LIVE_POLICY["bindings"]:
        match = next(b for b in policy["bindings"]
                     if b["role"] == original["role"] and b.get("condition") == original.get("condition"))
        assert set(original["members"]) <= set(match["members"]), original["role"]
    # …and the only change is allUsers joining the existing invoker binding.
    invoker = next(b for b in policy["bindings"] if b["role"] == "roles/run.invoker")
    assert invoker["members"] == ["serviceAccount:scheduler@p.iam.gserviceaccount.com", "allUsers"]
    assert len(policy["bindings"]) == len(LIVE_POLICY["bindings"])
    assert "3 existing binding(s) kept" in message
    # Read with v2's real verb, asking for version 3.
    assert ("GET", ps._iam_url(ps.STAGING_SERVICE, "getIamPolicy"),
            {"options.requestedPolicyVersion": 3}) in run.calls


def test_with_public_invoker_adds_a_binding_when_there_is_none_and_mutates_nothing(ps):
    policy = {"etag": "e1", "bindings": [{"role": "roles/run.developer", "members": ["user:a@x.com"]}]}
    before = copy.deepcopy(policy)
    merged = ps.with_public_invoker(policy)
    assert policy == before
    assert merged["bindings"] == before["bindings"] + [
        {"role": "roles/run.invoker", "members": ["allUsers"]}]
    assert merged["etag"] == "e1"


def test_invoker_iam_disabled_means_no_iam_call_at_all(ps):
    """Production's shape, and staging's today: nothing to add, nothing touched."""
    run = _FakeRun(copy.deepcopy(LIVE_POLICY))
    message = ps.ensure_public_invoker(run, ps.STAGING_SERVICE,
                                       {**IAM_ENABLED_SERVICE, "invokerIamDisabled": True})
    assert run.calls == []
    assert "disabled" in message and "untouched" in message


def test_already_public_is_left_alone(ps):
    policy = copy.deepcopy(LIVE_POLICY)
    policy["bindings"][0]["members"].append("allUsers")
    run = _FakeRun(policy)
    assert "untouched" in ps.ensure_public_invoker(run, ps.STAGING_SERVICE, IAM_ENABLED_SERVICE)
    assert run.set_bodies() == []


def test_an_org_policy_refusal_is_skipped_with_a_message_not_raised(ps):
    refusal = _Resp(400, text=('{"error": {"code": 400, "status": "FAILED_PRECONDITION", "message": '
                               '"One or more users named in the policy do not belong to a permitted '
                               'customer, perhaps due to an organization policy."}}'))
    run = _FakeRun(copy.deepcopy(LIVE_POLICY), set_answer=refusal)
    message = ps.ensure_public_invoker(run, ps.STAGING_SERVICE, IAM_ENABLED_SERVICE)
    assert message.startswith("skipped:") and "untouched" in message
    # The one write it attempted still carried every binding.
    assert len(run.set_bodies()[0]["policy"]["bindings"]) == len(LIVE_POLICY["bindings"])


def test_an_unreadable_policy_is_never_written(ps):
    run = _FakeRun(None, get_status=403)
    with pytest.raises(RuntimeError, match="getIamPolicy failed"):
        ps.ensure_public_invoker(run, ps.STAGING_SERVICE, IAM_ENABLED_SERVICE)
    assert run.set_bodies() == []


def test_any_other_write_failure_is_loud(ps):
    """A 409 is an etag conflict — someone changed the policy meanwhile — and a
    403 without the org wording is a missing permission: neither is a skip."""
    for answer in (_Resp(409, text='{"error": {"status": "ABORTED"}}'),
                   _Resp(403, text='{"error": {"status": "PERMISSION_DENIED"}}')):
        run = _FakeRun(copy.deepcopy(LIVE_POLICY), set_answer=answer)
        with pytest.raises(RuntimeError, match="setIamPolicy failed"):
            ps.ensure_public_invoker(run, ps.STAGING_SERVICE, IAM_ENABLED_SERVICE)


def test_a_service_not_yet_visible_is_skipped_without_touching_iam(ps):
    run = _FakeRun(copy.deepcopy(LIVE_POLICY))
    assert ps.ensure_public_invoker(run, ps.STAGING_SERVICE, None).startswith("skipped:")
    assert run.calls == []

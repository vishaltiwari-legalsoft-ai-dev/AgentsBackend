#!/usr/bin/env python
"""Create, re-credential, pause, resume or delete a Cloud Scheduler HTTP job.

Jobs are shaped exactly like the five live production ones (since 2026-12-01):
POST, body "{}", headers Content-Type + User-Agent and NO X-Cron-Key, an OIDC
token minted as the cron-invoker service account with audience = the job's own
target URI, retryCount 0 (the next fire is the retry).

Why that audience: ``app.security.verify_cron_caller`` admits a token whose
``aud`` is an allowed origin (CRON_OIDC_AUDIENCES) followed by the called path,
and whose verified email is in CRON_OIDC_EMAILS. Bound to the full URI, a token
minted for one cron cannot drive another. A URI with a query or a fragment could
never match that audience, so it is refused here rather than 401ing every fire.

Legacy key, opt-in only: ``--legacy-cron-key-env NAME`` ALSO sends X-Cron-Key,
read from this process's environment by NAME and masked in every print. It is
for a key-only deployment (staging starts with CRON_OIDC_AUDIENCES empty), never
for production, whose jobs stopped carrying the shared key on 2026-12-01.

Dry-run by default; --apply writes. Lives in backend/scripts/. Run from backend/:

  .venv/Scripts/python scripts/scheduler_job.py inbox-poll-5min \
      --url https://agentsbackend-32ixmby3bq-uc.a.run.app/api/inbox/cron/poll \
      --schedule "*/5 * * * *" --tz Asia/Kolkata --deadline 300s
  .venv/Scripts/python scripts/scheduler_job.py inbox-poll-5min-staging \
      --url https://agentsbackend-staging-32ixmby3bq-uc.a.run.app/api/inbox/cron/poll \
      --legacy-cron-key-env INBOX_CRON_KEY
  ... --patch-auth     an existing job: replace ONLY httpTarget.headers + httpTarget.oidcToken
                       (REST PATCH with updateMask; audience = its live URI)
  ... --pause | --resume | --delete        (rollback ladder: pause first, delete when pulled)

Updates go through the REST API, not ``gcloud scheduler jobs update http``:
gcloud 587.0.0's ``--remove-headers`` crashes with a NoneType TypeError.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

# Beside repair_invoker_flag.py in backend/scripts/; when copied elsewhere,
# "run from backend/" still finds it via the cwd.
for _dir in (Path(__file__).resolve().parent, Path.cwd() / "scripts"):
    if (_dir / "repair_invoker_flag.py").exists():
        sys.path.insert(0, str(_dir))
        break
from repair_invoker_flag import PROJECT, REGION, _session  # noqa: E402

JOBS = f"https://cloudscheduler.googleapis.com/v1/projects/{PROJECT}/locations/{REGION}/jobs"
#: The identity every live job's token is minted as. It holds no roles: being
#: named in the backend's CRON_OIDC_EMAILS is the whole of its authority.
DEFAULT_SERVICE_ACCOUNT = f"cron-invoker@{PROJECT}.iam.gserviceaccount.com"
#: The credential-only PATCH. A map in an update mask is replaced whole, which is
#: what drops a stale X-Cron-Key; schedule, URI, body and deadline are untouched.
AUTH_UPDATE_MASK = "httpTarget.headers,httpTarget.oidcToken"
LEGACY_KEY_HEADER = "X-Cron-Key"
TIMEOUT_S = 30


def check_target(uri: str) -> str:
    """The URI, or exit: the backend can only ever match ``https://host/path``."""
    parts = urlsplit(uri)
    if parts.scheme != "https" or not parts.netloc or parts.query or parts.fragment:
        sys.exit(f"target must be https://host/path with no query or fragment — the token's "
                 f"audience is the URI and the backend matches origin + path: {uri}")
    return uri


def job_headers(legacy_key: str = "") -> dict[str, str]:
    """The live jobs' headers. The shared key only on explicit opt-in."""
    headers = {"Content-Type": "application/json", "User-Agent": "Google-Cloud-Scheduler"}
    if legacy_key:
        headers[LEGACY_KEY_HEADER] = legacy_key
    return headers


def oidc_token(uri: str, service_account: str) -> dict[str, str]:
    return {"serviceAccountEmail": service_account, "audience": uri}


def job_body(name: str, uri: str, service_account: str, *, description: str,
             schedule: str, tz: str, deadline: str, legacy_key: str = "") -> dict[str, Any]:
    """The full create body for one job."""
    return {
        "name": f"projects/{PROJECT}/locations/{REGION}/jobs/{name}",
        "description": description,
        "schedule": schedule,
        "timeZone": tz,
        "attemptDeadline": deadline,
        "retryConfig": {"retryCount": 0},
        "httpTarget": {
            "uri": uri,
            "httpMethod": "POST",
            "headers": job_headers(legacy_key),
            "body": base64.b64encode(b"{}").decode(),
            "oidcToken": oidc_token(uri, service_account),
        },
    }


def auth_patch(uri: str, service_account: str, legacy_key: str = "") -> dict[str, Any]:
    """The PATCH body for ``AUTH_UPDATE_MASK``: exactly the two masked fields."""
    return {"httpTarget": {"headers": job_headers(legacy_key),
                           "oidcToken": oidc_token(uri, service_account)}}


def masked(body: dict[str, Any], key_env: str) -> str:
    """The body as printable JSON: a legacy key shows as its env NAME and length."""
    shown = json.loads(json.dumps(body))
    headers = shown["httpTarget"]["headers"]
    if LEGACY_KEY_HEADER in headers:
        headers[LEGACY_KEY_HEADER] = f"<{key_env}, {len(headers[LEGACY_KEY_HEADER])} chars>"
    return json.dumps(shown, indent=2)


def _report(verb: str, r: Any, secret: str = "") -> None:
    text = "" if r.ok else r.text
    if secret:
        text = text.replace(secret, "<redacted>")
    print(f"{verb} -> HTTP {r.status_code}", text[:300])


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("name")
    p.add_argument("--url", help="the job's target; also its token audience")
    p.add_argument("--service-account", metavar="EMAIL", default=DEFAULT_SERVICE_ACCOUNT,
                   help="identity the OIDC token is minted as; must be in the backend's "
                        "CRON_OIDC_EMAILS (default: %(default)s)")
    p.add_argument("--legacy-cron-key-env", metavar="NAME", default="",
                   help="ALSO send X-Cron-Key from this env var - only for a key-only "
                        "deployment such as staging; never production")
    p.add_argument("--schedule", default="*/5 * * * *")
    p.add_argument("--tz", default="Asia/Kolkata")
    p.add_argument("--deadline", default="300s")
    p.add_argument("--description", default="Inbox Triage (a12): poll the recruiter's inbox")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--patch-auth", action="store_true",
                      help="existing job: replace only its headers + OIDC token")
    mode.add_argument("--pause", action="store_true")
    mode.add_argument("--resume", action="store_true")
    mode.add_argument("--delete", action="store_true")
    p.add_argument("--apply", action="store_true")
    a = p.parse_args(argv)

    lifecycle = a.pause or a.resume or a.delete
    key = ""
    if not lifecycle:
        if a.url:
            check_target(a.url)
        elif not a.patch_auth:
            sys.exit("--url is required to create")
        if a.legacy_cron_key_env:
            key = os.environ.get(a.legacy_cron_key_env, "")
            if not key:
                sys.exit(f"{a.legacy_cron_key_env} is not set in this shell — export it first")

    S = _session()
    full = f"{JOBS}/{a.name}"
    existing = S.get(full, timeout=TIMEOUT_S)
    if existing.status_code not in (200, 404):
        sys.exit(f"cannot read {a.name}: HTTP {existing.status_code} {existing.text[:300]}")
    live = existing.json() if existing.status_code == 200 else None
    print(f"{a.name}: {'exists' if live else 'absent'} "
          f"(state {live.get('state') if live else '-'})")

    if lifecycle:
        verb = "pause" if a.pause else "resume" if a.resume else "delete"
        if live is None:
            sys.exit("nothing to do — job absent")
        if not a.apply:
            print(f"DRY RUN — would {verb} {a.name}. Re-run with --apply.")
            return
        r = (S.delete(full, timeout=TIMEOUT_S) if a.delete
             else S.post(f"{full}:{verb}", timeout=TIMEOUT_S))
        _report(verb, r)
        return

    if a.patch_auth:
        if live is None:
            sys.exit("nothing to patch — job absent")
        target = live.get("httpTarget") or {}
        uri = check_target(target.get("uri", ""))
        if a.url and a.url != uri:
            sys.exit(f"--url differs from the job's live URI ({uri}); "
                     "--patch-auth changes the credential only, never the target")
        body = auth_patch(uri, a.service_account, key)
        print(f"PATCH {a.name}?updateMask={AUTH_UPDATE_MASK}")
        print(masked(body, a.legacy_cron_key_env))
        if (target.get("headers") == body["httpTarget"]["headers"]
                and target.get("oidcToken") == body["httpTarget"]["oidcToken"]):
            print("already in this shape — nothing to do")
            return
        if not a.apply:
            print("DRY RUN — job not changed. Re-run with --apply.")
            return
        r = S.patch(f"{full}?updateMask={AUTH_UPDATE_MASK}", json=body, timeout=TIMEOUT_S)
        _report("patch", r, key)
        return

    body = job_body(a.name, a.url, a.service_account, description=a.description,
                    schedule=a.schedule, tz=a.tz, deadline=a.deadline, legacy_key=key)
    print(masked(body, a.legacy_cron_key_env))
    if live is not None:
        sys.exit("job exists — --patch-auth to change only its credential, or delete it first; "
                 "this script changes nothing else on a live job")
    if not a.apply:
        print("DRY RUN — no job created. Re-run with --apply.")
        return
    r = S.post(JOBS, json=body, timeout=TIMEOUT_S)
    _report("create", r, key)
    if r.ok:
        j = r.json()
        print("  state:", j.get("state"), " next:", j.get("scheduleTime"))


if __name__ == "__main__":
    main()

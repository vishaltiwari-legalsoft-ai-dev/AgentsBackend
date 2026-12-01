"""Authentication: Google ID-token verification + app JWT issuing/verification.

Login is Google-only (Google Identity Services). The frontend obtains a Google
ID token, posts it here, we verify it against our Google Web Client ID, then
issue our own JWT that the SPA stores and sends as a Bearer token.
"""

from __future__ import annotations

import hmac
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Mapping
from urllib.parse import urlsplit

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from google.auth import exceptions as google_auth_exceptions
from google.auth import transport as google_transport
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token

from app.config import email_in, settings

logger = logging.getLogger("agentos.auth")
_bearer = HTTPBearer(auto_error=False)

# Deadline for fetching Google's signing certificates during ID-token
# verification. This sits on the *sign-in path*, in a sync handler, i.e. on one
# of anyio's 40 worker threads — and google-auth's transport defaults to a 120s
# timeout it never overrides. The certs are a small static JSON from Google's
# edge; 10s is already a generous outlier, and failing fast lets the user retry
# instead of holding a thread for two minutes.
GOOGLE_CERT_FETCH_TIMEOUT_SECONDS = 10


class _TimedRequest(google_requests.Request):
    """google-auth transport with our deadline instead of its 120s default.

    ``verify_oauth2_token`` calls the transport without a timeout, so overriding
    the default in ``__call__`` is the only seam that reaches the cert fetch.
    """

    def __call__(  # type: ignore[override]
        self, url, method="GET", body=None, headers=None,
        timeout=GOOGLE_CERT_FETCH_TIMEOUT_SECONDS, **kwargs,
    ):
        return super().__call__(
            url, method=method, body=body, headers=headers, timeout=timeout, **kwargs
        )


#: Bounds on how long a fetched certificate set is reused. Google's cert
#: endpoint states its own lifetime in ``Cache-Control: max-age`` (hours); the
#: floor keeps a ``max-age=0`` from turning every cron call into a fetch, the
#: ceiling keeps a rotated-out key from being trusted for days, and the default
#: covers a response that states no lifetime at all.
_CERT_CACHE_DEFAULT_SECONDS = 300
_CERT_CACHE_MIN_SECONDS = 60
_CERT_CACHE_MAX_SECONDS = 24 * 3600
_MAX_AGE = re.compile(r"max-age\s*=\s*(\d+)", re.IGNORECASE)


def _cert_cache_seconds(headers: Mapping[str, str]) -> int:
    """How long Google says this certificate response stays good."""
    cache_control = next(
        (str(v) for k, v in headers.items() if str(k).lower() == "cache-control"), ""
    )
    match = _MAX_AGE.search(cache_control)
    if not match:
        return _CERT_CACHE_DEFAULT_SECONDS
    return max(_CERT_CACHE_MIN_SECONDS, min(int(match.group(1)), _CERT_CACHE_MAX_SECONDS))


class _CachedResponse(google_transport.Response):
    """A certificate response held in memory: status, headers, body — no socket."""

    def __init__(self, status_code: int, headers: Mapping[str, str], data: bytes) -> None:
        self._status = status_code
        self._headers = dict(headers)
        self._data = data

    @property
    def status(self) -> int:
        return self._status

    @property
    def headers(self) -> Mapping[str, str]:
        return self._headers

    @property
    def data(self) -> bytes:
        return self._data


class _CachingCertRequest(_TimedRequest):
    """``_TimedRequest`` that reuses a good GET answer for its stated lifetime.

    ``verify_oauth2_token`` fetches Google's signing certificates on EVERY call
    and google-auth caches nothing, so without this each cron request — and,
    worse, each forged bearer an anonymous caller sends — would be a round trip
    to Google. Only 200s are kept; a failed fetch is retried next call. Two
    threads that miss together may both fetch; that is cheaper than holding a
    lock across a network call on a worker thread.
    """

    def __init__(self, session=None) -> None:
        super().__init__(session=session)
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, _CachedResponse]] = {}

    def __call__(  # type: ignore[override]
        self, url, method="GET", body=None, headers=None,
        timeout=GOOGLE_CERT_FETCH_TIMEOUT_SECONDS, **kwargs,
    ):
        if method != "GET" or body is not None:
            return super().__call__(
                url, method=method, body=body, headers=headers, timeout=timeout, **kwargs
            )
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(url)
        if hit is not None and hit[0] > now:
            return hit[1]
        response = super().__call__(url, method=method, headers=headers, timeout=timeout, **kwargs)
        if response.status != 200:
            return response
        fresh = _CachedResponse(response.status, response.headers, response.data)
        with self._lock:
            self._cache[url] = (now + _cert_cache_seconds(fresh.headers), fresh)
        return fresh


def _require_config(field: str) -> str:
    """``settings.require`` mapped to an honest HTTP status.

    ``require`` raises ``RuntimeError``, which inside a dependency or handler
    becomes a 500 — "the server crashed" — when the truth is "this deployment
    is missing a setting". 503 says that without leaking which one to the
    caller; the name goes to the log, where operators can act on it.
    """
    try:
        return settings.require(field)
    except RuntimeError as exc:
        logger.error("auth is not configured: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication is not configured on this server.",
        ) from exc


def verify_google_id_token(credential: str) -> dict[str, str]:
    """Verify a Google ID token and return key profile claims.

    Raises HTTP 401 if the token is invalid or its audience does not match our
    configured Google Web Client ID; 503 if this deployment has no client id.
    """
    client_id = _require_config("google_client_id")
    try:
        claims = google_id_token.verify_oauth2_token(
            credential,
            _TimedRequest(),
            client_id,
            clock_skew_in_seconds=60,  # tolerate minor server/Google clock drift
        )
    except ValueError as exc:
        logger.warning("Google ID token verification failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid Google credential: {exc}",
        ) from exc

    email = claims.get("email")
    if not email or not claims.get("email_verified", False):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Google account email is not verified",
        )
    return {
        "sub": claims.get("sub", ""),
        "email": email,
        "name": claims.get("name", email.split("@")[0]),
        "picture": claims.get("picture", ""),
    }


def is_creator(email: str) -> bool:
    """Top-tier role (above Super Admin): may manage secrets/integrations."""
    return email.lower() in settings.creator_email_set


def is_admin(email: str) -> bool:
    # Creators are a superset of Super Admins — they keep all admin access.
    return email_in(email, settings.admin_email_set) or is_creator(email)


def is_geo_editor(email: str) -> bool:
    """May shape the GEO agent's registry — prompts, personas, brand config.

    A NARROW role, and the first per-agent one here: it unlocks the eight
    registry-shaping GEO routes and nothing else. It is not a step on the
    admin ladder — a GEO editor is not an admin and cannot read Secrets, the
    admin database viewer or any other agent's writes.

    Creators are included the same way they are in ``is_admin``: the people who
    could already do this keep doing it, and the implication is stated once
    here rather than re-derived at each guard.
    """
    return email_in(email, settings.geo_editor_email_set) or is_creator(email)


def is_geo_only(email: str) -> bool:
    """Whether this account's reach STOPS at the GEO workspace.

    The counterpart to ``is_geo_editor`` and its opposite in direction.
    ``is_geo_editor`` is additive — it opens nine routes on top of whatever the
    account already reached. This is subtractive: it closes every route outside
    one workspace. That distinction is the whole defect this closes. Being in
    ``ALLOWED_EMAILS`` meant the entire workspace, so "GEO panel only" was a
    label on a flag that removed nothing, and four outside contractors could
    read the company marketing tracker in two requests.

    Creators and admins are exempt unconditionally, and the check runs BEFORE
    the list lookup on purpose: an owner who fat-fingers their own address into
    ``GEO_ONLY_EMAILS`` must not be able to lock themselves out of the panel
    they administer. It is the same "the people who could already do this keep
    doing it" implication ``is_admin`` and ``is_geo_editor`` carry, stated once
    here rather than re-derived at the guard.

    Strictly opt-in and per exact address: the shipped default names nobody,
    and ``settings.geo_only_email_set`` has already dropped any ``@domain``
    entry, so ``email_in`` can only ever match a full address here.
    """
    if is_creator(email) or is_admin(email):
        return False
    return email_in(email, settings.geo_only_email_set)


def create_token(
    user_id: str, email: str, session_id: str | None = None, timezone: str = "UTC"
) -> str:
    now = int(time.time())
    payload = {
        "sub": user_id,
        "email": email,
        "admin": is_admin(email),
        "creator": is_creator(email),
        # Session this token belongs to, so each request can be attributed back
        # to a sign-in (older tokens simply won't carry it).
        "sid": session_id,
        # Caller's IANA timezone, stamped onto run rows for local-time display.
        "tz": timezone,
        "iat": now,
        "exp": now + settings.jwt_expires_minutes * 60,
    }
    return jwt.encode(payload, _require_config("jwt_secret"), algorithm="HS256")


def _still_allowed(email: str) -> bool:
    """Re-apply the sign-in allowlist to an already-issued token.

    Deliberately delegates to ``app.routers.auth.is_allowed_email`` rather than
    re-implementing the rule. Two copies of an access rule drift, and the copy
    that drifts is the one that grants access it shouldn't. The import is local
    because ``app.routers.auth`` imports *this* module at load time — by the
    time any request runs, both are in ``sys.modules`` and this is a dict
    lookup, not a re-import.
    """
    from app.routers.auth import is_allowed_email

    return is_allowed_email(email)


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> dict[str, object]:
    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required"
        )
    try:
        payload = jwt.decode(
            credentials.credentials, _require_config("jwt_secret"), algorithms=["HS256"]
        )
    except jwt.PyJWTError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token"
        ) from exc

    # Gating sign-in only protects accounts that sign in *after* the gate: a
    # token minted before it stays valid for the rest of its 7-day life, and
    # revoking someone's access has no effect until it expires. So the
    # allowlist is re-checked here, on every request, against the email claim
    # already inside the token — a set-membership test, no database round trip.
    email = str(payload.get("email") or "")
    try:
        allowed = _still_allowed(email)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — cannot evaluate the rule
        # Fail closed and say so honestly: an authorisation check that cannot
        # run must never be read as "authorised". 503, not 401 — the token may
        # be perfectly good; it is the server that is broken.
        logger.exception("could not evaluate the sign-in allowlist")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authorisation is temporarily unavailable.",
        ) from exc
    if not allowed:
        # 401 (not 403) on purpose: the frontend's existing 401 handler clears
        # the session and returns the user to sign-in, which is exactly the
        # right outcome for a token that should no longer exist.
        logger.warning("rejected token for non-allowlisted account: %s", email)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="This account is no longer authorised to use AgentOS.",
        )

    # Same reasoning one step further: the admin/creator claims were stamped at
    # mint time, so dropping an address from CREATOR_EMAILS left that token
    # holding Settings → Secrets for the rest of its 7-day life. Re-derive both
    # from the email claim instead — the same helpers the minting path uses, and
    # the same kind of set-membership lookup as the allowlist above, so there is
    # no cost argument for trusting the stale copy. The claims stay in the
    # payload; they simply stop being authoritative.
    #
    # ``is_geo_editor`` joins them rather than being stamped into the token at
    # mint time: a claim minted today would still be honoured for the rest of
    # its 7-day life after the address left GEO_EDITOR_EMAILS, which is the
    # exact defect the two flags above were moved here to close. It is
    # deliberately absent from ``create_token`` for the same reason — a claim
    # nothing reads cannot drift.
    try:
        admin, creator = is_admin(email), is_creator(email)
        geo_editor = is_geo_editor(email)
        # The SCOPE, derived here for the same reason as the three flags above
        # and never stamped into the token: a scope minted at sign-in would
        # outlive its own revocation by the 7-day token life, and the direction
        # that matters most is the one where scoping someone DOWN has to take
        # effect on the next request rather than next week.
        geo_only = is_geo_only(email)
    except Exception as exc:  # noqa: BLE001 — cannot evaluate the role config
        # Fail closed, exactly as above: a role check that cannot run is not a
        # grant. 503 because the token may be fine; the server is not.
        logger.exception("could not evaluate the role configuration")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authorisation is temporarily unavailable.",
        ) from exc

    return {
        "id": payload["sub"],
        "email": payload["email"],
        "is_admin": admin,
        "is_creator": creator,
        "is_geo_editor": geo_editor,
        "is_geo_only": geo_only,
        "session_id": payload.get("sid") or "",
        "timezone": payload.get("tz") or "UTC",
    }


def optional_principal(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> dict[str, object] | None:
    """``get_current_user`` for callers who may legitimately not have a token.

    Exists for exactly one consumer: ``app.scopes.deny_outside_geo``, which is
    attached to EVERY router at include time — public routes, cron routes and
    OAuth callbacks included. Depending on ``get_current_user`` there would
    have turned the sign-in door and the Cloud Run liveness probe into
    authenticated endpoints, which is a far larger change than the one being
    made.

    So a missing or unusable token is not an error here, it is ``None``: the
    scope layer has nothing to narrow and steps aside, and the route's own
    guard — if it has one — still answers 401 a moment later, from the same
    function, with the same message. Nothing is made reachable that was not
    already: this returns a principal, never a decision.

    Delegating to ``get_current_user`` rather than decoding here is the point.
    A second decode would be a second copy of the sign-in allowlist re-check
    and the role re-derivation, and the copy that drifts is always the one that
    grants what it should not. The cost is one extra HS256 verification per
    request, which is a set of hash operations on a string already in memory.
    """
    if credentials is None:
        return None
    try:
        return get_current_user(credentials)
    except HTTPException:
        # 401 (bad/expired/de-provisioned) and 503 (auth unconfigured) both mean
        # "no principal to narrow". The route's own dependency raises the very
        # same thing immediately after, so suppressing it here changes what is
        # reachable by nothing at all.
        return None


def require_admin(
    user: dict[str, object] = Depends(get_current_user),
) -> dict[str, object]:
    if not user.get("is_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin only")
    return user


def require_creator(
    user: dict[str, object] = Depends(get_current_user),
) -> dict[str, object]:
    """Creator-only guard — for managing secrets/integrations."""
    if not user.get("is_creator"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Creator only"
        )
    return user


def require_geo_editor(
    user: dict[str, object] = Depends(get_current_user),
) -> dict[str, object]:
    """GEO editor guard — the registry-shaping routes of the GEO agent.

    Reads the ONE flag ``get_current_user`` derived, exactly as
    ``require_admin`` does. It deliberately does not also check ``is_creator``:
    that implication already lives in ``is_geo_editor``, and a second copy of
    an access rule is a second thing to drift — with the drifting copy being
    the one that grants what it should not.

    Delegating to ``get_current_user`` rather than decoding the JWT here is
    load-bearing, not stylistic: it is what keeps the per-request sign-in
    allowlist in front of the role check, so a de-provisioned account is
    refused with 401 before this ever runs.
    """
    if not user.get("is_geo_editor"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="GEO editor only"
        )
    return user


# --------------------------------------------------------------------------- #
# Scheduled callers — the cron endpoints
#
# Cloud Run does not check callers here (``invoker-iam-disabled``; the org
# policy bans ``allUsers``), so each cron handler is its own front door. Two
# credentials open it, either one enough:
#
# * its OWN shared key in ``x-cron-key`` (constant-time compare) — the original
#   door, unchanged, so jobs keep working while they move over;
# * a Google-signed OIDC ID token in ``Authorization: Bearer`` — what Cloud
#   Scheduler mints when a job names a service account — whose audience is THIS
#   endpoint's URL on an allowed origin and whose verified email is allowlisted.
#
# The audience carries the endpoint's path on purpose. Cloud Scheduler's
# default audience is the job's target URI, so a job needs no audience setting
# at all, and a token minted for the inbox poll cannot drive the MR refresh —
# the same "one leaked credential buys one cron" isolation the per-cron keys
# give.
# --------------------------------------------------------------------------- #

#: Comma-separated origins (``https://host``, no path) the service answers on.
#: A token's ``aud`` must be one of these followed by the called path.
CRON_OIDC_AUDIENCES_ENV = "CRON_OIDC_AUDIENCES"
#: Comma-separated service-account emails whose tokens may run scheduled jobs.
CRON_OIDC_EMAILS_ENV = "CRON_OIDC_EMAILS"
#: Scheduler mints a fresh token per attempt; a little drift is all it needs.
CRON_OIDC_CLOCK_SKEW_SECONDS = 30
#: Ceiling on a verification failure's reason in the log — a sentence, not a dump.
_CRON_LOG_REASON_MAX_CHARS = 200

#: One transport for every cron verification, so its certificate cache is shared
#: process-wide. Building it opens no socket.
_CRON_CERT_REQUEST = _CachingCertRequest()


def _csv_env(name: str) -> list[str]:
    return [part.strip() for part in os.environ.get(name, "").split(",") if part.strip()]


def _cron_oidc_origins() -> list[str]:
    """``CRON_OIDC_AUDIENCES`` as origins; an entry that is not one is dropped, loudly."""
    origins: list[str] = []
    for raw in _csv_env(CRON_OIDC_AUDIENCES_ENV):
        parts = urlsplit(raw)
        if (parts.scheme != "https" or not parts.netloc or parts.path not in ("", "/")
                or parts.query or parts.fragment):
            logger.error(
                "%s entry ignored: %r is not an origin (https://host, no path)",
                CRON_OIDC_AUDIENCES_ENV, raw,
            )
            continue
        origins.append(f"https://{parts.netloc.lower()}")
    return origins


def _cron_oidc_emails() -> set[str]:
    return {email.lower() for email in _csv_env(CRON_OIDC_EMAILS_ENV)}


def _bearer_token(request: Request) -> str:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


def _log_reason(exc: Exception, token: str) -> str:
    """The library's reason with the token taken out of it.

    google-auth puts the raw token in some messages ("Wrong number of segments
    in token: b'...'"), so the text is never logged as-is: the token and every
    long segment of it are cut, the line is flattened and capped.
    """
    reason = " ".join(str(exc).split())
    for piece in sorted({token, *token.split(".")}, key=len, reverse=True):
        if len(piece) >= 8:
            reason = reason.replace(piece, "<token>")
    return f"{type(exc).__name__}: {reason}"[:_CRON_LOG_REASON_MAX_CHARS]


def _verify_scheduler_token(token: str, path: str, origins: list[str],
                            emails: set[str]) -> str:
    """The allowlisted service account a valid token belongs to, or raise.

    401 for a token that is not valid for this endpoint (signature, expiry,
    issuer, audience); 403 for a valid token whose identity may not run jobs;
    503 when Google's certificates cannot be fetched — that is not the
    caller's fault, and Cloud Scheduler retries a 503.
    """
    audiences = [origin + path for origin in origins]
    try:
        claims = google_id_token.verify_oauth2_token(
            token, _CRON_CERT_REQUEST, audiences,
            clock_skew_in_seconds=CRON_OIDC_CLOCK_SKEW_SECONDS,
        )
    except google_auth_exceptions.TransportError as exc:
        logger.error("cron OIDC: Google's signing certificates could not be fetched (%s): %s",
                     path, _log_reason(exc, token))
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The scheduler's identity could not be verified right now.",
        ) from None
    except (ValueError, google_auth_exceptions.GoogleAuthError, jwt.PyJWTError) as exc:
        logger.warning("cron OIDC token refused on %s: %s", path, _log_reason(exc, token))
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid scheduler identity token",
            headers={"WWW-Authenticate": "Bearer"},
        ) from None

    email = str(claims.get("email") or "").strip().lower()
    if claims.get("email_verified") not in (True, "true"):
        logger.warning("cron OIDC token refused on %s: email %r is not verified", path, email)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="This identity may not run scheduled jobs")
    if email not in emails:
        logger.warning("cron OIDC token refused on %s: %r is not in %s",
                       path, email, CRON_OIDC_EMAILS_ENV)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="This identity may not run scheduled jobs")
    return email


def verify_cron_caller(request: Request, key_env: str) -> str:
    """Admit a scheduled caller of this endpoint, or raise. Returns how: ``"key"`` or the account.

    Fails closed: with neither the key nor BOTH OIDC variables configured the
    endpoint is inert (503), exactly as before OIDC existed. With OIDC unset the
    key path is the old one: a missing, empty or wrong key is a 403. A bearer is
    only looked at when OIDC is configured, so a stray ``Authorization`` header
    changes nothing on a key-only deployment.
    """
    expected = os.environ.get(key_env, "")
    origins, emails = _cron_oidc_origins(), _cron_oidc_emails()
    if bool(origins) != bool(emails):
        logger.error("cron OIDC is half-configured (%s and %s must both be set); "
                     "only the key is accepted", CRON_OIDC_AUDIENCES_ENV, CRON_OIDC_EMAILS_ENV)
    oidc_on = bool(origins and emails)
    if not expected and not oidc_on:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail=f"{key_env} not configured")

    presented = request.headers.get("x-cron-key")
    # Bytes, not str: compare_digest raises TypeError on a non-ASCII str, and a
    # header can carry anything — that must be a 403, not a 500.
    if expected and presented is not None and hmac.compare_digest(
            presented.encode("utf-8"), expected.encode("utf-8")):
        return "key"

    token = _bearer_token(request)
    if oidc_on and token:
        return _verify_scheduler_token(token, request.url.path, origins, emails)
    if expected:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Bad cron key")
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="Scheduler identity token required",
                        headers={"WWW-Authenticate": "Bearer"})


def require_cron_caller(key_env: str) -> Callable[[Request], str]:
    """The dependency every cron route sits behind, keyed to its OWN secret.

    Attach it as a route-level dependency (``dependencies=[Depends(...)]``):
    those resolve before the handler's own, so a refused caller never builds an
    activity trail or touches a store. Sync on purpose — FastAPI runs it on a
    worker thread, so the (cached, rare) certificate fetch never blocks the
    event loop.
    """
    def dependency(request: Request) -> str:
        return verify_cron_caller(request, key_env)

    dependency.__name__ = f"require_cron_caller_{key_env.lower()}"
    dependency.__doc__ = f"Scheduled-caller guard keyed to {key_env}."
    dependency.cron_key_env = key_env  # type: ignore[attr-defined]  # read by the route conformance test
    return dependency

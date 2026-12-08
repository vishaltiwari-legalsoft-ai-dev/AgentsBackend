"""Inbox Triage (a12) — each signed-in user's own Gmail inbox, one row per
message in a sheet that user owns.

Read-only against Gmail (``gmail.readonly``), per-user OAuth, never a shared
mailbox credential. The sheet is the owner's dashboard; Firestore is the record and
the checkpoint. The hub never stores a mail body.

``INBOX_OFFLINE=1`` — the test suite's default, set in ``backend/conftest.py``
— makes every external seam (the token exchange and refresh, the Gmail and
Sheets clients, the model) raise :class:`InboxOffline` before a socket is
opened. A test reaches those paths through fakes at the module seams, never by
clearing the flag.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass

AGENT_ID = "a12"
AGENT_NAME = "Inbox Triage"


class InboxOffline(RuntimeError):
    """An external call was attempted while ``INBOX_OFFLINE=1``."""


def offline() -> bool:
    return os.environ.get("INBOX_OFFLINE") == "1"


def refuse_if_offline(what: str) -> None:
    """The guard every external seam calls first."""
    if offline():
        raise InboxOffline(f"{what} is unavailable while INBOX_OFFLINE=1.")


def user_label(user_id: str) -> str:
    """A stable, non-reversible handle for logs and the cron envelope. The id
    is internal, but neither the scheduler's logs nor ours need ids at all."""
    return hashlib.sha256(str(user_id).encode()).hexdigest()[:12]


# --------------------------------------------------------------------------- #
# Staged switches — ``off`` | ``users:<prefix>,<prefix>`` | ``on``
# --------------------------------------------------------------------------- #

ROLLOUT_OFF = "off"
ROLLOUT_USERS = "users"
ROLLOUT_ON = "on"
#: The shortest user-id prefix a ``users:`` list may name. Twelve characters
#: is how a connection is named in a census; anything shorter could take in
#: users nobody meant, so it is dropped rather than honoured.
ROLLOUT_PREFIX_CHARS = 12


@dataclass(frozen=True)
class Rollout:
    """Who a staged switch is on for. ``invalid`` holds what the value said
    and could not be honoured (an unknown word, a prefix too short to be
    safe), for the caller to log; it never widens who is covered."""

    mode: str = ROLLOUT_OFF
    prefixes: tuple[str, ...] = ()
    invalid: tuple[str, ...] = ()

    def allows(self, user_id: str) -> bool:
        if self.mode == ROLLOUT_ON:
            return True
        if self.mode != ROLLOUT_USERS:
            return False
        user_id = str(user_id or "")
        return bool(user_id) and any(user_id.startswith(prefix) for prefix in self.prefixes)


def parse_rollout(raw: str | None) -> Rollout:
    """A staged switch's value: ``off`` (also unset or empty), ``on``, or
    ``users:`` followed by comma-separated user-id prefixes of at least
    :data:`ROLLOUT_PREFIX_CHARS` characters. Case and surrounding spaces do
    not matter for the words; a prefix is matched exactly as written.

    Fail-closed: anything else is ``off``, and a ``users:`` list with no
    usable prefix covers nobody. A typo can never switch a feature on for
    everyone."""
    text = str(raw or "").strip()
    word = text.lower()
    if word in ("", ROLLOUT_OFF):
        return Rollout()
    if word == ROLLOUT_ON:
        return Rollout(mode=ROLLOUT_ON)
    if word.startswith(ROLLOUT_USERS + ":"):
        entries = [entry.strip() for entry in text.split(":", 1)[1].split(",") if entry.strip()]
        usable = tuple(dict.fromkeys(e for e in entries if len(e) >= ROLLOUT_PREFIX_CHARS))
        return Rollout(
            mode=ROLLOUT_USERS, prefixes=usable,
            invalid=tuple(e for e in entries if len(e) < ROLLOUT_PREFIX_CHARS),
        )
    return Rollout(invalid=(text,))


def rollout(name: str) -> Rollout:
    """The staged switch ``name`` (``INBOX_FOCUS_TABS``; from S2
    ``INBOX_SORTER`` and ``INBOX_SORTER_APPLY``; from S3 ``INBOX_PROFILE``;
    later ``INBOX_WORK_TABS``), read from the environment on every call so a
    change needs no restart. Unset is off."""
    return parse_rollout(os.environ.get(name))

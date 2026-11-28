"""Protection of the cataloged datasets.

Cataloged datasets are READ-ONLY: they may be read and evaluated, never deleted, truncated, renamed,
updated or overwritten, and nothing inside them may be changed. Automated tests depend on them.

Enforcement is an allowlist: a write or delete is allowed only on objects created by the current run, recognized by
the run tag this run generated (QA<yyyymmddHHMM><4 chars>) in their name, or by an id that one of this run's create
calls returned. A tag passed in from an earlier run does not count: objects of earlier runs are existing data (user
decision 2026-11-27). Anything else is refused. The protected name patterns from catalog/datasets.yaml only make the
refusal message precise. Every component that writes or deletes must call DataGuard before sending the request.
"""

from __future__ import annotations

import re
import secrets
import string
import uuid
from datetime import datetime, timezone
from functools import lru_cache
from typing import Iterable

from . import catalog

RUN_TAG_RE = re.compile(r"QA\d{12}[A-Z0-9]{4}")
_ALPHABET = string.ascii_uppercase + string.digits


class ProtectedDataError(Exception):
    """A write or delete was refused to protect data the run does not own."""


_PROBE_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "urn:rtpe-qa:security-probe")


def probe_uuid(run_tag: str) -> str:
    """The id the security probes of a run put in UUID path parameters (routes match only well-formed ids). A
    version-5 UUID derived from the run tag: the services issue version-3/4 ids, so it never names an existing object.
    Only probe plans (never sent with a valid token) may carry it."""
    return str(uuid.uuid5(_PROBE_NAMESPACE, run_tag))


def new_run_tag(now: datetime | None = None, suffix: str | None = None) -> str:
    moment = now or datetime.now(timezone.utc)
    tail = suffix or "".join(secrets.choice(_ALPHABET) for _ in range(4))
    tag = f"QA{moment:%Y%m%d%H%M}{tail}"
    if not RUN_TAG_RE.fullmatch(tag):
        raise ValueError(f"Invalid run tag {tag!r}")
    return tag


@lru_cache(maxsize=None)
def _patterns() -> dict[str, tuple[re.Pattern[str], ...]]:
    raw = catalog.load("datasets")["protection"]["protected_name_patterns"]
    return {kind: tuple(re.compile(p, re.IGNORECASE) for p in patterns) for kind, patterns in raw.items()}


def protected_match(kind: str, name: str) -> str | None:
    """Returns the matching protected pattern, or None. Unknown kinds are checked against all patterns."""
    groups = _patterns()
    candidates = groups.get(kind) or tuple(p for ps in groups.values() for p in ps)
    for pattern in candidates:
        if pattern.fullmatch(name.strip()):
            return pattern.pattern
    return None


class DataGuard:
    """reused=True: the tag was passed in (an earlier run's tag), not created by this run. Objects carrying it are
    existing data (user decision 2026-11-27): such a guard refuses every write and delete; it can only read.
    approved_cleanup(): owns exactly the leftover names the user approved (catalog/approved-cleanups.yaml), nothing else."""

    def __init__(self, run_tag: str, *, reused: bool = False):
        if not RUN_TAG_RE.fullmatch(run_tag or ""):
            raise ValueError(f"Invalid run tag {run_tag!r}: expected QA<yyyymmddHHMM><4 chars>.")
        self.run_tag = run_tag
        self.reused = reused
        self.only: frozenset[str] | None = None

    @classmethod
    def approved_cleanup(cls, run_tag: str, names: Iterable[str]) -> "DataGuard":
        names = frozenset(names)
        if not names or any(run_tag not in n for n in names):
            raise ProtectedDataError(f"An approved cleanup names objects of run {run_tag} exactly: {sorted(names)}.")
        guard = cls(run_tag)
        guard.only = names
        return guard

    def owns(self, name: str) -> bool:
        if self.reused:
            return False
        if self.only is not None:
            return name in self.only
        return self.run_tag in (name or "")

    def check_reuse(self, op: str) -> None:
        if self.reused:
            raise ProtectedDataError(
                f"{op} refused: run tag {self.run_tag} was passed in, not created by this run. Objects of an earlier run are "
                "existing data: the agent only writes or deletes what it creates in the same run (user decision 2026-11-27). "
                "Run without --run-tag."
            )

    def check_write(self, kind: str, name: str, *, op: str = "delete", parent: tuple[str, str] | None = None) -> None:
        """Raise unless this run may `op` (delete/update/rename/upsert) the object.

        parent=(kind, name) for objects inside another one (nodes of a dimension, items of a lookup):
        the parent must belong to this run too.
        """
        self.check_reuse(op)
        if parent is not None:
            parent_kind, parent_name = parent
            if not self.owns(parent_name):
                self._refuse(parent_kind, parent_name, f"{op} inside")
            return  # children (nodes, lookup items) of an object this run created belong to the run
        if not self.owns(name):
            self._refuse(kind, name, op)

    def check_bulk(self, op: str) -> None:
        raise ProtectedDataError(
            f"{op} refused: bulk or tenant-wide operations are never allowed. "
            "Delete by name only the objects this run created."
        )

    def _refuse(self, kind: str, name: str, op: str) -> None:
        other = RUN_TAG_RE.search(name or "")
        if other:
            raise ProtectedDataError(
                f"{op} refused: {kind} {name!r} belongs to another run ({other.group(0)}), not {self.run_tag}."
            )
        hit = protected_match(kind, name)
        if hit:
            raise ProtectedDataError(
                f"{op} refused: {kind} {name!r} belongs to a cataloged dataset (pattern {hit!r}). "
                "Datasets are read-only: automated tests use them."
            )
        raise ProtectedDataError(
            f"{op} refused: {kind} {name!r} was not created by this run (run tag {self.run_tag}). "
            "The agent only changes or deletes what it created."
        )

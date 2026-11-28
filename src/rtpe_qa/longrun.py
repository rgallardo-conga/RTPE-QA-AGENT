"""Long runs: no long tests unless the user explicitly asks for one (user decision 2026-11-28).

A live load-type run planned to last more than LIMIT_S (10 minutes) is refused unless the caller passes --allow-long
(coordinator decision 2026-11-28: enforced in code). The agent passes it only when the user explicitly asks for a long
test in that same request; earlier approvals never count (the 2026-11-28 qa2 load plan is cancelled and void).

Covered paths: `rtpe-qa load` (every profile), `rtpe-qa test` (the planner's load-type executors), `rtpe-qa k6-suite`
and `rtpe-qa k6-legacy` (load-type scenarios and scripts, whose duration the external script sets: unknown, so long),
and the functions that start the runs (rtpe_qa.load.execute, rtpe_qa.executors.run, rtpe_qa.legacy.run) as a second
line. Dry runs are never refused; short runs (sanity, spike, smoke, functional, e2e) are not affected.
"""

from __future__ import annotations

from typing import Iterable

from .target import GuardError

LIMIT_S = 600
FLAG = "--allow-long"
LOAD_TYPES = frozenset({"load", "soak", "spike", "stress", "performance"})
COMMANDS = ("load", "k6-suite", "k6-legacy")  # the commands that start load-type runs (and take --allow-long)
DECISION = "user decision 2026-11-28: no long tests"
UNKNOWN = "unknown (the external script sets it)"


class LongRunError(GuardError):
    """A live run longer than the limit without --allow-long."""


def is_load_type(types: Iterable[str]) -> bool:
    return bool(LOAD_TYPES & set(types or ()))


def is_long(seconds: float | None) -> bool:
    """None = unknown (set by an external script): counts as long."""
    return seconds is None or float(seconds) > LIMIT_S


def human(seconds: float | None) -> str:
    if seconds is None:
        return UNKNOWN
    sec = int(round(float(seconds)))
    h, rest = divmod(sec, 3600)
    m, s = divmod(rest, 60)
    return "".join(part for part in (f"{h}h" if h else "", f"{m}m" if m else "", f"{s}s" if s or not sec else ""))


def _length(seconds: float | None) -> str:
    if seconds is None:
        return f"planned duration {UNKNOWN}, counted as longer than {LIMIT_S // 60} min"
    return f"planned duration {human(seconds)} is longer than {LIMIT_S // 60} min"


def note(seconds: float | None, *, allow_long: bool) -> str | None:
    """Plan note for a long run (dry runs print it), or None for a short one."""
    if not is_long(seconds):
        return None
    if allow_long:
        return f"long run: {_length(seconds)}; allowed by {FLAG}"
    return (f"long run: {_length(seconds)}: --live is refused unless the user explicitly asks for a long test in that "
            f"request ({FLAG}; {DECISION})")


def check(seconds: float | None, *, allow_long: bool, what: str) -> None:
    """Raise LongRunError unless a live load-type run of this planned duration may start. Call it before anything is
    sent (no token, no fixture, no process)."""
    if allow_long or not is_long(seconds):
        return
    raise LongRunError(
        f"{what}: {_length(seconds)}. Long tests run only when the user explicitly asks for one in the same request "
        f"({DECISION}); then pass {FLAG}. Nothing was sent."
    )

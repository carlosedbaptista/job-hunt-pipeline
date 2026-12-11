"""schedule_logic.py -- pure weekday run-slot logic for Europe/Zurich.

The target cadence is 09:00, 14:00 and 19:00 Europe/Zurich, Monday to
Friday, including public holidays and while the candidate travels. That
is a local-time rule, and GitHub Actions cron is UTC-only, so a fixed UTC
cron drifts by an hour twice a year. This module is the testable source
of truth; the private copy wires it as documented in
GITHUB_ACTIONS_SETUP.md (seasonal UTC cron pairs, or a frequent tick that
asks ``due_slots`` and runs only when a slot is due).

Pure functions, no I/O: the caller owns persistence of completed slot
keys, which is what makes a delayed or duplicated trigger harmless.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Iterable, List, Optional, Set
from zoneinfo import ZoneInfo

ZURICH = ZoneInfo("Europe/Zurich")
RUN_TIMES = (time(9, 0), time(14, 0), time(19, 0))
# A trigger may arrive late (GitHub cron delays are normal). A slot stays
# due for this long; after that it is skipped rather than run stale, and
# the next slot's ingestion window still covers the postings.
DEFAULT_GRACE = timedelta(hours=2)


@dataclass(frozen=True)
class RunSlot:
    local_date: date
    local_time: time

    @property
    def key(self) -> str:
        """Idempotency key: one key per slot, ever. Persist completed keys."""
        return f"{self.local_date.isoformat()}T{self.local_time.strftime('%H:%M')}"

    @property
    def starts_at(self) -> datetime:
        """Aware Europe/Zurich start, DST-correct by construction."""
        return datetime.combine(self.local_date, self.local_time, tzinfo=ZURICH)

    @property
    def starts_at_utc(self) -> datetime:
        return self.starts_at.astimezone(timezone.utc)


def is_run_day(day: date) -> bool:
    """Monday-Friday. Holidays and travel do not cancel a run."""
    return day.weekday() < 5


def slots_for_date(day: date) -> List[RunSlot]:
    if not is_run_day(day):
        return []
    return [RunSlot(day, t) for t in RUN_TIMES]


def next_slot(after: datetime) -> RunSlot:
    """First slot strictly after ``after`` (any aware datetime)."""
    if after.tzinfo is None:
        raise ValueError("after must be timezone-aware")
    local = after.astimezone(ZURICH)
    day = local.date()
    for offset in range(0, 8):
        for slot in slots_for_date(day + timedelta(days=offset)):
            if slot.starts_at > local:
                return slot
    raise AssertionError("unreachable: a weekday occurs within 8 days")


def due_slots(now: datetime, completed_keys: Iterable[str] = (),
              grace: timedelta = DEFAULT_GRACE) -> List[RunSlot]:
    """Slots that should run at ``now`` and have not completed yet.

    A slot is due from its Zurich start until ``grace`` later. Completed
    keys are excluded, so a duplicated trigger runs nothing twice, and a
    trigger delayed past the grace window skips the stale slot instead
    of running it hours late.
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    done: Set[str] = set(completed_keys)
    local = now.astimezone(ZURICH)
    due: List[RunSlot] = []
    for offset in (-1, 0):
        for slot in slots_for_date(local.date() + timedelta(days=offset)):
            if slot.key in done:
                continue
            if slot.starts_at <= local <= slot.starts_at + grace:
                due.append(slot)
    return due


def should_run(now: datetime, completed_keys: Iterable[str] = (),
               grace: timedelta = DEFAULT_GRACE) -> Optional[RunSlot]:
    due = due_slots(now, completed_keys, grace)
    return due[0] if due else None


def utc_cron_expressions(day: date) -> List[str]:
    """GitHub Actions cron lines (UTC, Mon-Fri) matching Zurich slots on
    ``day``. The UTC hour changes with DST, so a private copy either
    swaps these seasonally or ticks frequently and gates on due_slots;
    GITHUB_ACTIONS_SETUP.md documents both, with the gate preferred."""
    exprs = []
    for slot in slots_for_date(day):
        utc = slot.starts_at_utc
        exprs.append(f"{utc.minute} {utc.hour} * * 1-5")
    return exprs

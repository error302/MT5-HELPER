"""Explicit finite versus ongoing demo session scheduling.

This controls only the observation/entry window. It does not bypass broker,
strategy, calendar, loss, sizing or position time-exit checks.
"""
from dataclasses import dataclass
from datetime import datetime,timedelta,timezone


def _utc(value):
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("session time must be timezone-aware")
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class TrialSchedule:
    deadline: datetime | None

    @classmethod
    def starting(cls, at, *, hours=8, continuous=False):
        at=_utc(at)
        if not 0<hours<=24:
            raise ValueError("finite trial duration must be within 24 hours")
        return cls(None if continuous else at+timedelta(hours=hours))

    @classmethod
    def from_metadata(cls, value):
        deadline=value.get("deadline_utc")
        if value.get("continuous") is True:
            if deadline is not None:raise ValueError("continuous session cannot carry a deadline")
            return cls(None)
        if not isinstance(deadline,str):raise ValueError("finite session requires a deadline")
        return cls(_utc(datetime.fromisoformat(deadline)))

    @property
    def entry_cutoff(self):
        return self.deadline-timedelta(hours=4) if self.deadline is not None else None

    def allows_entries(self, at):
        at=_utc(at)
        return self.entry_cutoff is None or at<self.entry_cutoff

    def finished(self, at):
        at=_utc(at)
        return self.deadline is not None and at>=self.deadline

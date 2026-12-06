"""Finite trials remain finite; ongoing demo observation is explicit."""
from datetime import datetime,timedelta,timezone
import pytest
from xauusd.schedule import TrialSchedule

START=datetime(2026,11,2,17,0,tzinfo=timezone.utc)


def test_default_trial_keeps_the_original_eight_hour_deadline():
    schedule=TrialSchedule.starting(START)
    assert schedule.deadline==START+timedelta(hours=8)
    assert schedule.allows_entries(START+timedelta(hours=3))
    assert not schedule.allows_entries(START+timedelta(hours=4))
    assert not schedule.finished(START+timedelta(hours=7))
    assert schedule.finished(START+timedelta(hours=8))


def test_continuous_mode_does_not_silently_close_the_entry_window():
    schedule=TrialSchedule.starting(START,continuous=True)
    assert schedule.deadline is None
    assert schedule.entry_cutoff is None
    for hours in (0,4,8,24,48,24*30):
        at=START+timedelta(hours=hours)
        assert schedule.allows_entries(at)
        assert not schedule.finished(at)


@pytest.mark.parametrize("hours",[0,-1,25,float('nan')])
def test_invalid_finite_duration_is_rejected(hours):
    with pytest.raises(ValueError):TrialSchedule.starting(START,hours=hours)


def test_naive_session_times_cannot_shift_the_deadline():
    with pytest.raises(ValueError):TrialSchedule.starting(START.replace(tzinfo=None))


def test_continuous_schedule_can_be_restored_from_shared_metadata():
    schedule=TrialSchedule.from_metadata({"continuous":True,"deadline_utc":None})
    assert schedule.allows_entries(START+timedelta(days=1))
    assert not schedule.finished(START+timedelta(days=1))


def test_missing_deadline_without_explicit_continuous_flag_fails_closed():
    with pytest.raises(ValueError):TrialSchedule.from_metadata({"deadline_utc":None})


def test_old_bounded_metadata_is_still_accepted():
    deadline=START+timedelta(hours=8)
    schedule=TrialSchedule.from_metadata({"deadline_utc":deadline.isoformat()})
    assert schedule.finished(deadline)

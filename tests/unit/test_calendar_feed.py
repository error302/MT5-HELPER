from datetime import datetime, timezone, timedelta
import pytest
from xauusd.calendar_feed import parse_calendar, fetch_calendar

NOW = datetime(2026, 11, 2, 12, tzinfo=timezone.utc)
ROWS = [
    {"title": "ISM Manufacturing PMI", "country": "USD", "date": "2026-11-02T10:00:00-05:00", "impact": "High"},
    {"title": "Payrolls", "country": "USD", "date": "2026-11-06T08:30:00-05:00", "impact": "High"},
]


def test_calendar_converts_offsets_and_keeps_high_impact_us_events():
    events = parse_calendar(ROWS, now=NOW)
    assert len(events) == 2
    assert events[0].scheduled_utc.hour == 15


def test_old_week_cannot_be_freshened_by_fetching_again():
    with pytest.raises(ValueError, match="week"):
        parse_calendar(ROWS, now=NOW + timedelta(days=10))


def test_naive_or_unparseable_high_impact_date_blocks_whole_feed():
    with pytest.raises(ValueError):
        parse_calendar([dict(ROWS[0], date="2026-11-02T10:00:00")], now=NOW)


def test_empty_calendar_is_not_evidence_of_event_free_week():
    with pytest.raises(ValueError):
        parse_calendar([], now=NOW)


def test_fetch_failure_returns_missing_coverage(tmp_path):
    def fetch(url):
        raise OSError("network unavailable")
    health, events = fetch_calendar(tmp_path, now=NOW, fetch=fetch)
    assert health.status.value == "error"
    assert not events


def test_cached_calendar_does_not_extend_heartbeat(tmp_path):
    calls = []
    def fetch(url):
        calls.append(url)
        return ROWS
    health, events = fetch_calendar(tmp_path, now=NOW, fetch=fetch)
    second, _ = fetch_calendar(tmp_path, now=NOW+timedelta(seconds=30), fetch=fetch)
    assert second.last_success_utc == health.last_success_utc
    assert len(calls) == 1


def test_failure_backoff_is_shared_and_does_not_claim_healthy_coverage(tmp_path):
    calls=[]
    def fetch(url):
        calls.append(url)
        raise OSError('offline')
    first,_=fetch_calendar(tmp_path,now=NOW,fetch=fetch)
    second,events=fetch_calendar(tmp_path,now=NOW+timedelta(seconds=20),fetch=fetch)
    assert len(calls)==1
    assert first.status.value==second.status.value=='error'
    assert not events
    assert 'retry' in second.detail.lower()
    fetch_calendar(tmp_path,now=NOW+timedelta(minutes=5),fetch=fetch)
    assert len(calls)==2


@pytest.mark.parametrize('retry_after',['1800','Mon, 02 Nov 2026 12:30:00 GMT'])
def test_rate_limit_retry_after_is_honoured(tmp_path,retry_after):
    import httpx
    calls=[]
    def fetch(url):
        calls.append(url)
        response=httpx.Response(429,headers={'Retry-After':retry_after},request=httpx.Request('GET',url))
        response.raise_for_status()
    fetch_calendar(tmp_path,now=NOW,fetch=fetch)
    fetch_calendar(tmp_path,now=NOW+timedelta(minutes=16),fetch=fetch)
    assert len(calls)==1
    fetch_calendar(tmp_path,now=NOW+timedelta(minutes=30),fetch=fetch)
    assert len(calls)==2


def test_success_after_backoff_restores_real_coverage(tmp_path):
    def broken(url):raise OSError('offline')
    fetch_calendar(tmp_path,now=NOW,fetch=broken)
    health,events=fetch_calendar(tmp_path,now=NOW+timedelta(minutes=5),fetch=lambda url:ROWS)
    assert health.status.value=='ok'
    assert len(events)==2
    assert not (tmp_path/'retry.json').exists()


def test_active_fetch_lock_prevents_duplicate_provider_requests(tmp_path):
    import json
    (tmp_path/'fetch.lock').write_text(json.dumps({'at':NOW.isoformat()}))
    def forbidden(url):raise AssertionError('duplicate request')
    health,events=fetch_calendar(tmp_path,now=NOW,fetch=forbidden)
    assert health.status.value=='error'
    assert 'progress' in health.detail
    assert not events


def test_crashed_fetch_lock_can_recover(tmp_path):
    import json
    (tmp_path/'fetch.lock').write_text(json.dumps({'at':(NOW-timedelta(minutes=2)).isoformat()}))
    health,events=fetch_calendar(tmp_path,now=NOW,fetch=lambda url:ROWS)
    assert health.status.value=='ok'
    assert len(events)==2


def test_rate_limited_refresh_cannot_relabel_stale_calendar_as_fresh(tmp_path):
    import httpx
    initial,_=fetch_calendar(tmp_path,now=NOW,fetch=lambda url:ROWS)
    def limited(url):
        httpx.Response(429,request=httpx.Request('GET',url)).raise_for_status()
    failed,events=fetch_calendar(tmp_path,now=NOW+timedelta(minutes=6),fetch=limited)
    blocked,_=fetch_calendar(tmp_path,now=NOW+timedelta(minutes=7),fetch=lambda url:ROWS)
    assert initial.last_success_utc==NOW
    assert failed.status.value==blocked.status.value=='error'
    assert failed.last_success_utc is None
    assert not events

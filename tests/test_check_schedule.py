"""Tests for the configurable price check schedule."""

import schedule as schedule_lib

import app as app_module
from app import configure_scheduler, describe_check_schedule, get_check_schedule

# Reuse fixtures from the alerts tests.
from tests.test_security_and_alerts import client, logged_in, user  # noqa: F401


def test_default_is_midnight_daily():
    assert get_check_schedule({}) == {'mode': 'daily', 'times': ['00:00']}


def test_daily_times_parsed_sorted_and_deduplicated():
    sched = get_check_schedule({'PRICE_CHECK_TIMES': ' 18:00, 06:00,18:00 '})
    assert sched == {'mode': 'daily', 'times': ['06:00', '18:00']}


def test_invalid_times_fall_back_to_default():
    for bad in ('25:00', '6:00', 'noon', '06:00,xx'):
        assert get_check_schedule({'PRICE_CHECK_TIMES': bad})['times'] == ['00:00']


def test_interval_takes_precedence():
    sched = get_check_schedule({'PRICE_CHECK_INTERVAL_HOURS': '6', 'PRICE_CHECK_TIMES': '06:00'})
    assert sched == {'mode': 'interval', 'hours': 6.0}


def test_invalid_interval_falls_back_to_default():
    for bad in ('0', '-1', '0.1', 'abc', 'nan', 'inf'):
        sched = get_check_schedule({'PRICE_CHECK_INTERVAL_HOURS': bad})
        assert sched == {'mode': 'daily', 'times': ['00:00']}, bad


def test_describe():
    assert describe_check_schedule({'mode': 'daily', 'times': ['00:00']}) == 'Daily at 00:00'
    assert describe_check_schedule({'mode': 'interval', 'hours': 1.0}) == 'Every 1 hour'
    assert describe_check_schedule({'mode': 'interval', 'hours': 6.0}) == 'Every 6 hours'
    assert describe_check_schedule({'mode': 'interval', 'hours': 0.5}) == 'Every 30 minutes'


def test_configure_scheduler_daily():
    s = schedule_lib.Scheduler()
    configure_scheduler(s, {'mode': 'daily', 'times': ['06:00', '18:00']})
    assert len(s.jobs) == 2
    assert {str(j.at_time) for j in s.jobs} == {'06:00:00', '18:00:00'}
    assert all(j.job_func.func is app_module.safe_check_prices for j in s.jobs)


def test_configure_scheduler_interval():
    s = schedule_lib.Scheduler()
    configure_scheduler(s, {'mode': 'interval', 'hours': 1.5})
    assert len(s.jobs) == 1
    assert s.jobs[0].interval == 90 and s.jobs[0].unit == 'minutes'


def test_settings_page_shows_schedule(logged_in, monkeypatch):
    monkeypatch.delenv('PRICE_CHECK_INTERVAL_HOURS', raising=False)
    monkeypatch.setenv('PRICE_CHECK_TIMES', '06:00,18:00')
    resp = logged_in.get('/settings')
    assert resp.status_code == 200
    assert b'Daily at 06:00, 18:00' in resp.data

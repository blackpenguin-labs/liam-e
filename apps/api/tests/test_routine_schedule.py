"""The schedule of a routine: local wall time across clock changes, hourly by elapsed time, refusals."""

from datetime import UTC, datetime, timedelta

import pytest

from api.routines.schedule import ScheduleError, parse


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def planned(schedule, start: datetime, end: datetime) -> list[datetime]:
    times, moment = [], schedule.next_after(start)
    while moment is not None and moment <= end:
        times.append(moment)
        moment = schedule.next_after(moment)
    return times


def test_a_daily_schedule_keeps_its_local_time_when_summer_time_starts():
    schedule = parse("2027-03-01T07:00", "Europe/Berlin", "FREQ=DAILY")
    times = planned(schedule, utc("2027-03-26T00:00"), utc("2027-03-30T00:00"))
    # 07:00 in Berlin is 06:00 UTC until 27 March and 05:00 UTC from 28 March: one run per day.
    assert times == [utc("2027-03-26T06:00"), utc("2027-03-27T06:00"), utc("2027-03-28T05:00"), utc("2027-03-29T05:00")]


def test_a_daily_schedule_keeps_its_local_time_when_summer_time_ends():
    schedule = parse("2027-03-01T07:00", "Europe/Berlin", "FREQ=DAILY")
    times = planned(schedule, utc("2027-10-30T00:00"), utc("2027-11-02T00:00"))
    assert times == [utc("2027-10-30T05:00"), utc("2027-10-31T06:00"), utc("2027-11-01T06:00")]


def test_a_wall_time_the_clock_change_skips_or_repeats_runs_once_that_day():
    schedule = parse("2027-03-01T02:30", "Europe/Berlin", "FREQ=DAILY")
    # 02:30 does not exist on 28 March: the run comes at 03:30 summer time, once.
    assert planned(schedule, utc("2027-03-27T12:00"), utc("2027-03-29T00:00")) == [utc("2027-03-28T01:30")]
    # 02:30 exists twice on 31 October: the run comes at the first one, and not again an hour later.
    assert planned(schedule, utc("2027-10-30T12:00"), utc("2027-11-01T00:00")) == [utc("2027-10-31T00:30")]
    assert schedule.next_after(utc("2027-10-31T00:45")) == utc("2027-11-01T01:30")


def test_the_latest_planned_time_is_the_one_catch_up_after_missed_days():
    schedule = parse("2027-03-01T07:00", "Europe/Berlin", "FREQ=DAILY")
    now = utc("2027-03-29T12:00")
    assert schedule.latest_at_or_before(now) == utc("2027-03-29T05:00")
    assert schedule.next_after(now) == utc("2027-03-30T05:00")
    assert schedule.latest_at_or_before(utc("2027-02-28T12:00")) is None  # before the first planned time


def test_weekdays_and_months_follow_the_task_rules():
    weekly = parse("2027-03-01T07:00", "Europe/Berlin", "FREQ=WEEKLY;BYDAY=MO,TH")
    assert planned(weekly, utc("2027-03-01T12:00"), utc("2027-03-09T00:00")) == [utc("2027-03-04T06:00"), utc("2027-03-08T06:00")]
    monthly = parse("2027-01-31T07:00", "Europe/Berlin", "FREQ=MONTHLY;BYMONTHDAY=-1")
    assert planned(monthly, utc("2027-02-01T00:00"), utc("2027-04-01T00:00")) == [utc("2027-02-28T06:00"), utc("2027-03-31T05:00")]


def test_an_hourly_schedule_counts_elapsed_hours():
    schedule = parse("2027-03-27T23:00", "Europe/Berlin", "FREQ=HOURLY;INTERVAL=2")
    times = planned(schedule, utc("2027-03-27T22:00"), utc("2027-03-28T05:00"))
    assert times == [utc("2027-03-28T00:00"), utc("2027-03-28T02:00"), utc("2027-03-28T04:00")]
    assert all(later - earlier == timedelta(hours=2) for earlier, later in zip(times, times[1:]))
    assert schedule.next_after(utc("2027-03-01T00:00")) == utc("2027-03-27T22:00")  # never before the start
    assert schedule.latest_at_or_before(utc("2027-03-28T03:59")) == utc("2027-03-28T02:00")


@pytest.mark.parametrize("rule", ["FREQ=MINUTELY;INTERVAL=90", "FREQ=SECONDLY"])
def test_anything_more_frequent_than_hourly_is_refused(rule):
    with pytest.raises(ScheduleError) as error:
        parse("2027-03-01T07:00", "Europe/Berlin", rule)
    assert error.value.code == "schedule_too_frequent"


@pytest.mark.parametrize("start,zone,rule", [
    ("2027-03-01T07:00", "Europe/Nowhere", "FREQ=DAILY"),
    ("2027-03-01T07:00", "", "FREQ=DAILY"),
    ("2027-03-01 07:00", "Europe/Berlin", "FREQ=DAILY"),
    ("2027-03-01T07:00:30", "Europe/Berlin", "FREQ=DAILY"),
    ("2027-03-28T02:30", "Europe/Berlin", "FREQ=DAILY"),  # a start that does not exist
    ("2027-03-01T07:00", "Europe/Berlin", "FREQ=DAILY;COUNT=3"),
    ("2027-03-01T07:00", "Europe/Berlin", "FREQ=DAILY;UNTIL=20270401T000000Z"),
    ("2027-03-01T07:00", "Europe/Berlin", "FREQ=DAILY;BYHOUR=7,8,9"),
    ("2027-03-01T07:00", "Europe/Berlin", "FREQ=DAILY;BYMINUTE=0,30"),
    ("2027-03-01T07:00", "Europe/Berlin", "FREQ=YEARLY"),
    ("2027-03-01T07:00", "Europe/Berlin", "FREQ=HOURLY;INTERVAL=0"),
    ("2027-03-01T07:00", "Europe/Berlin", "FREQ=HOURLY;BYMINUTE=0,30"),
    ("2027-03-01T07:00", "Europe/Berlin", "FREQ=MONTHLY;BYMONTHDAY=31;BYMONTH=2"),  # never occurs
    ("2027-03-01T07:00", "Europe/Berlin", "DAILY"),
    ("2027-03-01T07:00", "Europe/Berlin", ""),
])
def test_invalid_schedules_are_refused(start, zone, rule):
    with pytest.raises(ScheduleError) as error:
        parse(start, zone, rule)
    assert error.value.code == "schedule_invalid"

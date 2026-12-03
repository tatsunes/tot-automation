import sys
from datetime import date, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from punch_rules import Action, DayRecord, decide, decide_period, target_period  # noqa: E402

WEEKDAY = date(2026, 11, 17)  # 火
SUNDAY = date(2026, 11, 15)
HOLIDAY = date(2026, 11, 23)  # 勤労感謝の日(月)


def rec(day: date, **kw) -> DayRecord:
    kw.setdefault("has_error", True)
    return DayRecord(day=day, **kw)


def test_weekday_both_missing():
    d = decide(rec(WEEKDAY))
    assert d.action is Action.REQUEST
    assert d.requests == [("出勤", time(9, 20)), ("退勤", time(20, 0))]


def test_missing_out_only():
    d = decide(rec(WEEKDAY, clock_in=time(9, 30)))
    assert d.requests == [("退勤", time(20, 0))]


def test_missing_in_only():
    d = decide(rec(WEEKDAY, clock_out=time(19, 0)))
    assert d.requests == [("出勤", time(9, 20))]


def test_sunday_out_time():
    assert decide(rec(SUNDAY, clock_in=time(9, 0))).requests == [("退勤", time(18, 30))]


def test_holiday_out_time():
    assert decide(rec(HOLIDAY, clock_in=time(9, 0))).requests == [("退勤", time(18, 30))]


def test_saturday_is_weekday_rule():
    assert decide(rec(date(2026, 11, 14), clock_in=time(9, 0))).requests == [("退勤", time(20, 0))]


def test_pending_skipped():
    assert decide(rec(WEEKDAY, clock_in=time(9, 0), pending_out=True)).action is Action.SKIP


def test_pending_one_side_requests_other():
    d = decide(rec(WEEKDAY, pending_in=True))
    assert d.requests == [("退勤", time(20, 0))]


def test_both_pending_skipped():
    assert decide(rec(WEEKDAY, pending_in=True, pending_out=True)).action is Action.SKIP


def test_day_off_with_punch_notifies():
    assert decide(rec(WEEKDAY, is_day_off=True, clock_in=time(9, 0))).action is Action.NOTIFY


def test_day_off_without_punch_skips():
    assert decide(rec(WEEKDAY, is_day_off=True)).action is Action.SKIP


def test_in_after_expected_out_notifies():
    assert decide(rec(SUNDAY, clock_in=time(19, 0))).action is Action.NOTIFY


def test_out_before_expected_in_notifies():
    assert decide(rec(WEEKDAY, clock_out=time(9, 0))).action is Action.NOTIFY


def test_no_error_skipped():
    assert decide(rec(WEEKDAY, has_error=False)).action is Action.SKIP


def test_both_punched_but_error_notifies():
    d = decide(rec(WEEKDAY, clock_in=time(9, 0), clock_out=time(18, 0)))
    assert d.action is Action.NOTIFY


def test_target_period():
    assert target_period(date(2026, 12, 7)) == (date(2026, 11, 1), date(2026, 12, 6))
    assert target_period(date(2027, 1, 1)) == (date(2026, 12, 1), date(2026, 12, 31))
    assert target_period(date(2026, 3, 1)) == (date(2026, 2, 1), date(2026, 2, 28))


def test_period_excludes_today_and_older():
    today = date(2026, 12, 7)
    recs = [rec(date(2026, 10, 31)), rec(date(2026, 11, 1)), rec(date(2026, 12, 6)), rec(today)]
    assert [d.day for d in decide_period(recs, today)] == [date(2026, 11, 1), date(2026, 12, 6)]


def test_select_candidates():
    from datetime import date, time

    from punch_rules import DayRecord, select_candidates

    today = date(2026, 12, 3)
    full = dict(clock_in=time(9, 20), clock_out=time(20, 0))
    recs = [
        DayRecord(date(2026, 11, 2), False, **full),  # 正常
        DayRecord(date(2026, 11, 3), True, **full),  # エラー判定
        DayRecord(date(2026, 11, 4), False, clock_in=time(9, 20)),  # 退勤欠け
        DayRecord(date(2026, 11, 5), False, is_day_off=True),  # 公休
        DayRecord(date(2026, 11, 6), False, clock_in=time(9, 20), pending_out=True),  # 申請中
        DayRecord(date(2026, 11, 9), False, clock_in=time(9, 20)),  # 申請済み
        DayRecord(date(2026, 12, 3), False),  # 期間外
    ]
    state = {"2026-11-09:退勤": "x"}
    days = [r.day.day for r in select_candidates(recs, today, state)]
    assert days == [3, 4]

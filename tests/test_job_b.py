import sys
from datetime import date, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from job_b import build_message  # noqa: E402
from punch_rules import Action, Decision  # noqa: E402
from timecard import parse_row  # noqa: E402


def raw(**kw):
    base = {
        "date": "11/06（金）",
        "schedule": "■社員9:40-19:30",
        "in": {"sign": "位置(携帯)", "text": "09:20"},
        "out": {"sign": "", "text": ""},
        "error": True,
    }
    base.update(kw)
    return base


def test_parse_missing_out():
    r = parse_row(raw(), 2026)
    assert r.day == date(2026, 11, 6)
    assert r.clock_in == time(9, 20) and r.clock_out is None
    assert r.has_error and not r.is_day_off


def test_parse_pending_is_not_real_punch():
    r = parse_row(raw(out={"sign": "申", "text": "20:00"}), 2026)
    assert r.clock_out is None and r.pending_out


def test_parse_day_off():
    assert parse_row(raw(schedule="公休・シフト休"), 2026).is_day_off


def test_parse_bad_date():
    assert parse_row(raw(date=""), 2026) is None


def test_message():
    ds = [
        Decision(date(2026, 12, 4), Action.REQUEST, [("出勤", time(9, 20)), ("退勤", time(20, 0))]),
        Decision(date(2026, 12, 5), Action.NOTIFY, reason="公休・シフト休なのに打刻あり"),
    ]
    msg = build_message(date(2026, 12, 7), ds, ["12/8(火) RuntimeError: x"], True)
    assert "12/4(金) 出勤 09:20 / 退勤 20:00" in msg
    assert "12/5(土) 公休・シフト休なのに打刻あり" in msg
    assert "失敗: 1件" in msg

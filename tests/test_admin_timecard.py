from datetime import date, time

from admin_timecard import build_context, parse_admin_row
from approval_rules import ApprovalRules, DayContext, DayPunch, StampRequest, check_request
from datetime import datetime


def cell(text="", *signs):
    return {"text": text, "signs": list(signs)}


def raw(d="12/01（火）", inn=None, out=None, rs=None, re_=None, sch="■社員9:40-19:30"):
    return {"date": d, "schedule": sch, "inn": inn or cell(), "out": out or cell(),
            "rest_start": rs or cell(), "rest_end": re_ or cell()}


def test_parse_both():
    p = parse_admin_row(raw(inn=cell("09:20", "位置(携帯)"), out=cell("20:00", "認")), 2026)
    assert (p.day, p.punch_in, p.punch_out) == (date(2026, 12, 1), time(9, 20), time(20, 0))
    assert not p.pending_in and not p.pending_out


def test_parse_empty_day():
    p = parse_admin_row(raw(d="12/02（水）", sch="公休・シフト休"), 2026)
    assert p.punch_in is None and p.punch_out is None and p.rests == []


def test_pending_not_counted():
    p = parse_admin_row(raw(inn=cell("09:20", "申")), 2026)
    assert p.punch_in is None and p.pending_in


def test_rests_pairs_and_partial():
    p = parse_admin_row(raw(rs=cell("12:00 15:00"), re_=cell("13:00")), 2026)
    assert p.rests == [(time(12, 0), time(13, 0)), (time(15, 0), None)]


def test_bad_date():
    assert parse_admin_row(raw(d="合計"), 2026) is None
    assert parse_admin_row(raw(d="2/30（月）"), 2026) is None


def test_build_context():
    pm = {date(2026, 12, 1): DayPunch(date(2026, 12, 1), "x", time(9, 0), time(18, 0)),
          date(2026, 12, 2): DayPunch(date(2026, 12, 2))}
    ctx = build_context(pm, date(2026, 12, 1), [date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)])
    assert ctx.punches_known and ctx.punch_in == time(9, 0) and set(ctx.window) == set(pm)
    assert not build_context(None, date(2026, 12, 1), []).punches_known
    assert not build_context(pm, date(2026, 12, 9), []).punches_known


# --- 実打刻と申請を合わせた判定 ---
R = ApprovalRules()
NOW = datetime(2026, 12, 3, 12, 0)
D = date(2026, 12, 1)


def req(kind, t):
    h, m = map(int, t.split(":"))
    return StampRequest("1", "1", "架空 太郎", D, kind, datetime(2026, 12, 1, h, m), "Reset巻", "0058 Reset巻",
                        "打刻忘れ", "x", "--")


def judge(r, ctx):
    return check_request(r, [], ctx, R, NOW)


def has(rs, key):
    return any(key in x for x in rs)


def test_out_request_with_actual_in_ok():
    assert judge(req("退勤", "19:00"), DayContext(punch_in=time(9, 30), punches_known=True)) == []


def test_only_one_side_with_actual_none():
    assert has(judge(req("退勤", "19:00"), DayContext(punches_known=True)), "片方だけ")


def test_over_12h_with_actual_in():
    assert has(judge(req("退勤", "21:00"), DayContext(punch_in=time(8, 30), punches_known=True)), "勤務時間の異常")


def test_under_4h_with_actual_in():
    assert has(judge(req("退勤", "12:00"), DayContext(punch_in=time(9, 30), punches_known=True)), "勤務時間の異常")


def test_rest_reduces_hours_below_min():
    ctx = DayContext(punch_in=time(9, 0), rests=[(time(10, 0), time(12, 30))], punches_known=True)
    assert has(judge(req("退勤", "13:00"), ctx), "勤務時間の異常")


def test_actual_in_too_early_flagged_on_out_request():
    assert has(judge(req("退勤", "17:00"), DayContext(punch_in=time(6, 0), punches_known=True)), "時間帯の異常")


def test_in_request_with_late_actual_out_flagged():
    assert has(judge(req("出勤", "10:00"), DayContext(punch_out=time(22, 30), punches_known=True)), "時間帯の異常")


def test_unknown_punches_hold():
    assert has(judge(req("退勤", "19:00"), DayContext()), "実打刻を取得できず")

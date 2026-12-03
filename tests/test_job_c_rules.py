from datetime import date, datetime, time

from approval_rules import ApprovalRules, DayContext, StampRequest, check_request

R = ApprovalRules()
NOW = datetime(2026, 12, 3, 12, 0)
D = date(2026, 12, 1)


def mk(rid="1", kind="出勤", t="09:30", **kw) -> StampRequest:
    h, m = map(int, t.split(":"))
    base = dict(request_id=rid, emp_code="1", name="架空 太郎", target_date=D, kind=kind,
                req_dt=datetime(2026, 12, 1, h, m), stamp_section="Reset巻", emp_section="0058 Reset巻",
                message="打刻忘れ", applied_at="x", before="--", status="")
    base.update(kw)
    return StampRequest(**base)


OUT_CTX = DayContext(punch_out=time(19, 30), punches_known=True)


def reasons(req, others=(), ctx=OUT_CTX):
    return check_request(req, list(others), ctx, R, NOW)


def has(rs, key):
    return any(key in r for r in rs)


def test_ok():
    assert reasons(mk()) == []


def test_duplicate():
    assert has(reasons(mk(), [mk(rid="2")]), "重複")


def test_duplicate_ignores_rejected():
    assert not has(reasons(mk(), [mk(rid="2", status="棄却")]), "重複")


def test_already_punched():
    assert has(reasons(mk(before="09:35")), "打刻済み")


def test_only_one_side():
    assert has(reasons(mk(), ctx=DayContext(punches_known=True)), "片方だけ")


def test_pair_with_other_request_ok():
    assert reasons(mk(), [mk(rid="2", kind="退勤", t="19:30")], DayContext(punches_known=True)) == []


def test_in_after_out():
    assert has(reasons(mk(t="20:00")), "出勤が退勤以上")


def test_date_mismatch():
    assert has(reasons(mk(req_dt=datetime(2026, 12, 2, 9, 30))), "対象日")


def test_future():
    assert has(reasons(mk(req_dt=datetime(2026, 12, 4, 9, 30))), "未来")


def test_too_long():
    assert has(reasons(mk(t="08:30"), ctx=DayContext(punch_out=time(21, 0), punches_known=True)), "勤務時間")


def test_too_short():
    assert has(reasons(mk(t="16:00"), ctx=DayContext(punch_out=time(19, 30), punches_known=True)), "勤務時間")


def test_early_in():
    assert has(reasons(mk(t="07:30")), "早すぎる")


def test_late_out():
    assert has(reasons(mk(kind="退勤", t="22:00"), ctx=DayContext(punch_in=time(10, 0), punches_known=True)), "遅すぎる")


def test_day_off():
    ctx = DayContext(schedule_text="公休・シフト休", punch_out=time(19, 30), punches_known=True)
    assert has(reasons(mk(), ctx=ctx), "シフト")


def test_wrong_stamp_section():
    assert has(reasons(mk(stamp_section="新潟")), "所属違い(打刻先)")


def test_wrong_employee_section():
    assert has(reasons(mk(emp_section="0011 新潟")), "所属違い(従業員)")


def test_empty_message():
    assert has(reasons(mk(message=" ")), "申請理由なし")


def test_unknown_punches_hold():
    assert has(reasons(mk(), ctx=DayContext()), "実打刻を取得できず")


def test_config_override():
    r = ApprovalRules.from_config({"approval": {"max_hours": 10, "earliest_in": "07:00"}})
    assert r.max_hours == 10 and r.earliest_in == time(7, 0)


def test_out_after_in_approved_is_not_half():
    """出勤を承認済み（他者の承認待ち側に移動）でも、相方として渡せば退勤が「片方だけ」にならない。"""
    pending_out = mk(rid="2", kind="退勤", t="19:00")
    approved_in = mk(rid="1", kind="出勤", t="09:30", status="")
    empty = DayContext(punches_known=True)
    assert has(reasons(pending_out, [], empty), "片方だけ")
    assert not has(reasons(pending_out, [approved_in], empty), "片方だけ")


def test_duplicate_detected_against_approved():
    assert has(reasons(mk(rid="2"), [mk(rid="1")]), "重複")

from datetime import time

import judge
from approval_rules import ApprovalRules, DayContext
from job_c import SAME_DAY_REASON, build_notice, execute_plan, make_plan
from test_job_c_rules import NOW, mk

R = ApprovalRules()
CNT = {"スケジュール / 休暇申請": 0, "打刻申請": 2, "従業員申請": 3, "時間外勤務申請": 0}


def ctx_for(*rids):
    return {r: DayContext(punch_out=time(19, 30), punches_known=True) for r in rids}


def plan(pending, fn, rules=R):
    return make_plan(pending, [], ctx_for(*(p.request_id for p in pending)), {}, CNT, rules, NOW, judge_fn=fn)


def approve_all(payload):
    return {p["request_id"]: {"verdict": "approve", "reasons": []} for p in payload}


class Press:
    def __init__(self, reason=""):
        self.calls: list[set[str]] = []
        self.reason = reason

    def __call__(self, ids, done):
        self.calls.append(set(ids))
        if not self.reason:
            done += sorted(ids)
        return self.reason


def test_only_approved_go_to_bulk():
    # 1=承認 / 2=Claudeがhold（別の人）
    pend = [mk(rid="1"), mk(rid="2", emp_code="2", name="架空 花子")]
    p = plan(pend, lambda pl: {x["request_id"]: {"verdict": "approve" if x["request_id"] == "1" else "hold", "reasons": ["変"]} for x in pl})
    press = Press()
    res = execute_plan(p, False, press)
    assert press.calls == [{"1"}] and res.done_ids == ["1"]


def test_same_day_hold_propagates():
    pend = [mk(rid="1"), mk(rid="2", kind="退勤", t="18:30")]
    p = plan(pend, lambda pl: {x["request_id"]: {"verdict": "approve" if x["request_id"] == "1" else "hold", "reasons": ["変"]} for x in pl})
    assert p.approve == []
    reasons = {r.request_id: rs for r, rs in p.hold}
    assert SAME_DAY_REASON in reasons["1"]
    press = Press()
    execute_plan(p, False, press)
    assert press.calls == []


def test_claude_failure_passes_nothing():
    def boom(_):
        raise judge.JudgeError("x")

    p = plan([mk()], boom)
    press = Press()
    res = execute_plan(p, False, press)
    assert p.fatal and press.calls == [] and not res.attempted


def test_over_limit_passes_nothing():
    pend = [mk(rid=str(i)) for i in range(1, 4)]
    p = plan(pend, approve_all, rules=ApprovalRules(max_pending=2))
    press = Press()
    execute_plan(p, False, press)
    assert p.fatal and press.calls == []


def test_dry_run_does_not_press():
    p = plan([mk()], approve_all)
    press = Press()
    res = execute_plan(p, True, press)
    assert press.calls == [] and not res.attempted
    assert "承認予定" in build_notice(p, True, res)


def test_notice_after_approve_and_stop():
    p = plan([mk()], approve_all)
    ok = execute_plan(p, False, Press())
    t = build_notice(p, False, ok)
    assert "承認した申請 1件" in t and "架空 太郎 12/1 出勤09:30" in t and "打刻申請以外の承認待ち: 従業員申請3件" in t
    stopped = execute_plan(p, False, Press(reason="ダイアログの文言が不一致"))
    t = build_notice(p, False, stopped)
    assert "途中で止まりました: ダイアログの文言が不一致" in t and "承認できた 0件 / できなかった 1件" in t


def test_press_exception_is_reported():
    def bad(ids, done):
        raise RuntimeError("x")

    res = execute_plan(plan([mk()], approve_all), False, bad)
    assert res.attempted and "例外" in res.reason

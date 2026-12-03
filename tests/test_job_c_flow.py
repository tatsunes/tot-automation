from datetime import datetime, time

import judge
from approval_rules import ApprovalRules, DayContext
from job_c import build_notice, make_plan
from test_job_c_rules import NOW, mk

R = ApprovalRules()
CTX = {"1": DayContext(punch_out=time(19, 30), punches_known=True)}
CNT = {"スケジュール / 休暇申請": 0, "打刻申請": 1, "従業員申請": 2, "時間外勤務申請": 0}


def plan(pending, fn, ctx=CTX):
    return make_plan(pending, [], ctx, {}, CNT, R, NOW, judge_fn=fn)


def approve_all(payload):
    return {p["request_id"]: {"verdict": "approve", "reasons": []} for p in payload}


def test_approve_only_when_both_ok():
    p = plan([mk()], approve_all)
    assert [r.request_id for r in p.approve] == ["1"] and not p.fatal


def test_machine_ng_never_approved_even_if_claude_approves():
    p = plan([mk(message="")], approve_all, {"1": CTX["1"]})
    assert not p.approve and p.hold


def test_claude_hold():
    p = plan([mk()], lambda pl: {x["request_id"]: {"verdict": "hold", "reasons": ["変"]} for x in pl})
    assert not p.approve and p.hold[0][1] == ["変"]


def test_judge_failure_approves_nothing():
    def boom(_):
        raise judge.JudgeError("x")

    p = plan([mk()], boom)
    assert not p.approve and p.fatal


def test_over_limit():
    p = plan([mk(rid=str(i)) for i in range(21)], approve_all)
    assert not p.approve and p.fatal


def test_foreign_section_excluded():
    p = plan([mk(rid="9", emp_section="0011 新潟")], approve_all)
    assert not p.approve and len(p.foreign) == 1


def test_other_counts_in_notice():
    p = plan([], approve_all)
    assert "従業員申請2件" in build_notice(p, True)


def test_parse_verdicts_validation():
    import pytest

    ok = '[{"request_id":"1","verdict":"approve","reasons":[]}]'
    assert judge.parse_verdicts(ok, ["1"])["1"]["verdict"] == "approve"
    for bad, ids in [(ok, ["1", "2"]), ("[]", ["1"]), ("x", ["1"]),
                     ('[{"request_id":"1","verdict":"ok","reasons":[]}]', ["1"]), (ok + ok[:0], ["2"])]:
        with pytest.raises(judge.JudgeError):
            judge.parse_verdicts(bad, ids)


def test_split_batches_keeps_person_together_and_max15():
    payload = [{"request_id": str(i), "employee_code": str(i % 6)} for i in range(40)]
    batches = judge.split_batches(payload)
    assert all(len(b) <= 15 for b in batches) and sum(map(len, batches)) == 40


def test_judge_batch_failure_fails_all(monkeypatch):
    import pytest

    calls = []

    def fake(batch):
        calls.append(len(batch))
        if len(calls) == 2:
            raise judge.JudgeError("x")
        return {p["request_id"]: {"verdict": "approve", "reasons": []} for p in batch}

    monkeypatch.setattr(judge, "_judge_batch", fake)
    with pytest.raises(judge.JudgeError):
        judge.judge([{"request_id": str(i), "employee_code": "1"} for i in range(20)])
    assert calls == [15, 5]


def test_judge_batch_missing_id_fails(monkeypatch):
    import pytest

    monkeypatch.setattr(judge, "_judge_batch", lambda b: {b[0]["request_id"]: {"verdict": "hold", "reasons": []}})
    with pytest.raises(judge.JudgeError):
        judge.judge([{"request_id": "1", "employee_code": "1"}, {"request_id": "2", "employee_code": "1"}])

import json

import pytest

import job_c


def test_process_ids_all_done():
    res = job_c.process_ids(["1", "2", "3"], lambda r: ("skipped", "x") if r == "2" else ("done", ""))
    assert res.done == ["1", "3"] and res.skipped == ["2"] and not res.reason


def test_stops_at_first_failure():
    seen = []

    def fn(r):
        seen.append(r)
        return ("failed", "機械チェック") if r == "2" else ("done", "")

    res = job_c.process_ids(["1", "2", "3"], fn)
    assert seen == ["1", "2"]
    assert res.done == ["1"] and res.stopped_id == "2" and res.reason == "機械チェック"


def test_exception_stops():
    def fn(r):
        raise RuntimeError("boom")

    res = job_c.process_ids(["1", "2"], fn)
    assert res.stopped_id == "1" and "RuntimeError" in res.reason and not res.done


def test_notice_contains_counts_and_reason():
    res = job_c.BatchResult(done=["1"], skipped=["2"], stopped_id="3", reason="ダイアログ")
    t = job_c.build_batch_notice(res, 10)
    assert "中断" in t and "承認 1件" in t and "ダイアログ" in t
    assert "完了" in job_c.build_batch_notice(job_c.BatchResult(done=["1"]), 1)


def test_load_ids(tmp_path):
    p = tmp_path / "a.json"
    p.write_text(json.dumps({"ids": ["1", 2]}))
    assert job_c.load_ids(str(p)) == ["1", "2"]
    p.write_text(json.dumps({"ids": ["1", "1"]}))
    with pytest.raises(ValueError):
        job_c.load_ids(str(p))
    p.write_text(json.dumps({"ids": ["a"]}))
    with pytest.raises(ValueError):
        job_c.load_ids(str(p))
    p.write_text(json.dumps({"ids": []}))
    with pytest.raises(ValueError):
        job_c.load_ids(str(p))


def test_notice_wording():
    t = job_c.build_batch_notice(job_c.BatchResult(done=["1"], skipped=["2", "3"]), 3)
    assert "対象外(承認待ちにない) 2件" in t and "完了" in t


def test_split_targets():
    from test_job_c_rules import mk

    pend = [mk(rid="1"), mk(rid="2"), mk(rid="9", emp_section="0011 新潟")]
    todo, out = job_c.split_targets(["1", "3", "9", "2"], pend, "0058 Reset巻")
    assert todo == ["1", "2"] and out == ["3", "9"]


def test_verify_after_bulk_ok():
    from test_job_c_rules import mk

    before = [mk(rid="1"), mk(rid="2"), mk(rid="3")]
    gone, problem = job_c.verify_after_bulk(before, [mk(rid="3")], {"1", "2"}, 1, 1)
    assert gone == ["1", "2"] and problem == ""


def test_verify_after_bulk_problems():
    from test_job_c_rules import mk

    before = [mk(rid="1"), mk(rid="2"), mk(rid="3")]
    # 対象が残っている / 対象外が消えた / 打刻申請以外の件数が変わった
    _, p = job_c.verify_after_bulk(before, [mk(rid="1")], {"1", "2"}, 1, 0)
    assert "まだ残っている" in p and "対象外の申請が1件消えた" in p and "1件→0件" in p


def test_dialog_decision():
    import approval_page as ap

    assert ap.dialog_decision("選択した申請を承認します。よろしいですか？")
    assert not ap.dialog_decision("選択した申請を棄却します")
    assert not ap.dialog_decision("承認を取り消して却下しますか")
    assert not ap.dialog_decision("よろしいですか？")


def test_approved_state_record_and_requests(tmp_path):
    import approved_state
    from test_job_c_rules import mk

    p = tmp_path / "state" / "approved.json"
    assert approved_state.load(p) == {}
    approved_state.record(mk(rid="9", kind="出勤", t="09:30"), p)
    state = approved_state.load(p)
    reqs = approved_state.to_requests(state)
    assert reqs[0].kind == "出勤" and reqs[0].target_date == mk().target_date and reqs[0].req_dt.hour == 9
    p.write_text("{broken")
    assert approved_state.load(p) == {}


def test_restored_record_gets_emp_code_from_pending_name():
    import approved_state
    from test_job_c_rules import mk

    state = {"5": {"emp_code": "", "name": "架空 太郎", "date": "2026-12-01", "kind": "出勤",
                   "time": "2026-12-01 09:30", "emp_section": "0058 Reset巻", "stamp_section": "Reset巻"},
             "6": {"name": "壊れ"}}
    reqs = approved_state.to_requests(state, [mk(rid="1", kind="退勤", t="19:00")])
    assert len(reqs) == 1 and reqs[0].emp_code == "1"

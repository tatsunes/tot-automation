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
    assert "中断" in t and "承認 1件" in t and "ダイアログ" in t and "残り8件" in t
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


def test_partition_ids():
    todo, skipped, unknown = job_c.partition_ids(
        ["1", "2", "3", "4"], {"1"}, {"2": "t"}, {"3"}
    )
    assert todo == ["1"] and skipped == ["2", "3"] and unknown == ["4"]


def test_unknown_does_not_stop():
    res = job_c.process_ids(["1", "2", "3"], lambda r: ("unknown", "所在不明") if r == "2" else ("done", ""))
    assert res.done == ["1", "3"] and res.unknown == ["2"] and not res.reason
    assert "所在不明ID: 2" in job_c.build_batch_notice(res, 3)


def test_classify_absent():
    assert job_c.classify_absent("1", {"1": "t"}, set())[0] == "skipped"
    assert job_c.classify_absent("1", {}, {"1"})[0] == "skipped"
    assert job_c.classify_absent("1", {}, set())[0] == "unknown"


def test_approved_state_record(tmp_path):
    import approved_state

    p = tmp_path / "state" / "approved.json"
    assert approved_state.load(p) == {}
    approved_state.record("9", p)
    approved_state.record("8", p)
    assert set(approved_state.load(p)) == {"8", "9"}
    p.write_text("{broken")
    assert approved_state.load(p) == {}

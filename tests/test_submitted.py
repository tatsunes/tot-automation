import sys
from datetime import date, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import submitted  # noqa: E402
from punch_rules import Action, Decision  # noqa: E402

D = date(2026, 12, 4)


def req(*kinds):
    times = {"出勤": time(9, 20), "退勤": time(20, 0)}
    return Decision(D, Action.REQUEST, requests=[(k, times[k]) for k in kinds])


def test_record_and_load(tmp_path):
    f = tmp_path / "state" / "submitted.json"
    submitted.record(D, "出勤", "t1", f)
    submitted.record(D, "退勤", "t2", f)
    assert submitted.load(f) == {"2026-12-04:出勤": "t1", "2026-12-04:退勤": "t2"}


def test_all_submitted_becomes_notify():
    out = submitted.apply_submitted([req("出勤", "退勤")], {"2026-12-04:出勤": "t", "2026-12-04:退勤": "t"})
    assert out[0].action is Action.NOTIFY and out[0].reason == submitted.REASON


def test_partial_submitted_requests_rest_only():
    out = submitted.apply_submitted([req("出勤", "退勤")], {"2026-12-04:出勤": "t"})
    assert out[0].action is Action.REQUEST and [k for k, _ in out[0].requests] == ["退勤"]


def test_unrelated_untouched():
    notify = Decision(D, Action.NOTIFY, reason="x")
    assert submitted.apply_submitted([req("出勤"), notify], {})[1] is notify


def test_broken_file_is_quarantined(tmp_path):
    f = tmp_path / "submitted.json"
    f.write_text("{broken", encoding="utf-8")
    assert submitted.load(f) == {}
    assert (tmp_path / "submitted.json.broken").exists()

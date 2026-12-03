import json
import subprocess

import pytest

import judge


def _ok(*a, **k):
    out = json.dumps({"result": '[{"request_id":"1","verdict":"approve","reasons":[]}]'})
    return subprocess.CompletedProcess(a, 0, stdout=out, stderr="")


def test_retry_once_on_file_not_found(monkeypatch):
    calls = []
    sleeps = []

    def fake_run(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise FileNotFoundError("claude")
        return _ok(*a)

    monkeypatch.setattr(judge.subprocess, "run", fake_run)
    monkeypatch.setattr(judge.time, "sleep", sleeps.append)
    assert judge._judge_batch([{"request_id": "1"}])["1"]["verdict"] == "approve"
    assert len(calls) == 2
    assert sleeps == [judge.RETRY_WAIT_SEC]


def test_no_third_attempt(monkeypatch):
    calls = []

    def fake_run(*a, **k):
        calls.append(1)
        raise FileNotFoundError("claude")

    monkeypatch.setattr(judge.subprocess, "run", fake_run)
    monkeypatch.setattr(judge.time, "sleep", lambda s: None)
    with pytest.raises(judge.JudgeError):
        judge._judge_batch([{"request_id": "1"}])
    assert len(calls) == 2

import base64
import hashlib
import hmac
import json
import sys
import threading
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import callback_server  # noqa: E402
import proposals  # noqa: E402
from job_a import Entry  # noqa: E402

SECRET = "dummy-secret"
TOKEN = "dummy-url-token"
USER = "user-1"


def sign(body: bytes, secret: str = SECRET) -> str:
    return base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()


@pytest.fixture
def env(monkeypatch, tmp_path):
    from datetime import date

    monkeypatch.setattr(proposals, "PROPOSAL_DIR", tmp_path)
    monkeypatch.setattr(callback_server, "load_secrets", lambda: (SECRET, TOKEN))
    monkeypatch.setattr(callback_server.common, "load_config", lambda: {"notify": {"user_id": USER}})
    msgs: list[str] = []
    started: list[tuple] = []
    monkeypatch.setattr(callback_server.notify, "send", lambda m, dry_run=False: msgs.append(m) or True)
    monkeypatch.setattr(callback_server, "start_transcription", lambda y, m, t: started.append((y, m, t)))
    server = ThreadingHTTPServer(("127.0.0.1", 0), callback_server.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield {
        "port": server.server_address[1],
        "msgs": msgs,
        "started": started,
        "entries": [Entry("志賀", date(2027, 1, 4), "社")],
    }
    server.shutdown()


def post(env, event, path=f"/tot/{TOKEN}/callback", secret=SECRET, sig=None):
    body = json.dumps(event).encode()
    c = HTTPConnection("127.0.0.1", env["port"])
    c.request("POST", path, body, {"X-WORKS-Signature": sig if sig is not None else sign(body, secret)})
    code = c.getresponse().status
    c.close()
    import time

    time.sleep(0.1)  # 200返却後の処理を待つ
    return code


def ev(token, action="ok", user=USER):
    return {"type": "message", "source": {"userId": user}, "content": {"type": "text", "text": "x", "postback": f"tot:{action}:{token}"}}


def test_signature_ok_and_bad(env):
    t = proposals.create(2027, 1, env["entries"])
    assert post(env, ev(t), secret="wrong") == 403
    assert post(env, ev(t), sig="") == 403
    assert env["started"] == []
    assert post(env, ev(t)) == 200
    assert env["started"] == [(2027, 1, t)]


def test_wrong_url_token(env):
    t = proposals.create(2027, 1, env["entries"])
    assert post(env, ev(t), path="/tot/other/callback") == 404
    assert env["started"] == []
    assert proposals.load(t)["used"] is False


def test_wrong_user_ignored(env):
    t = proposals.create(2027, 1, env["entries"])
    assert post(env, ev(t, user="other")) == 200
    assert env["started"] == [] and env["msgs"] == []
    assert proposals.load(t)["used"] is False


def test_expired(env, tmp_path):
    t = proposals.create(2027, 1, env["entries"])
    p = tmp_path / f"{t}.json"
    d = json.loads(p.read_text())
    d["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    p.write_text(json.dumps(d))
    assert post(env, ev(t)) == 200
    assert env["started"] == [] and "無効" in env["msgs"][-1]


def test_double_press_runs_once(env):
    t = proposals.create(2027, 1, env["entries"])
    post(env, ev(t))
    post(env, ev(t))
    assert len(env["started"]) == 1


def test_unknown_token(env):
    assert post(env, ev("A" * 22)) == 200
    assert env["started"] == []


def test_cancel(env):
    t = proposals.create(2027, 1, env["entries"])
    post(env, ev(t, "no"))
    assert env["started"] == [] and "取りやめ" in env["msgs"][-1]
    assert proposals.load(t)["used"] is True
    post(env, ev(t))
    assert env["started"] == []


def test_postback_event_format(env):
    t = proposals.create(2027, 1, env["entries"])
    post(env, {"type": "postback", "source": {"userId": USER}, "data": f"tot:ok:{t}"})
    assert len(env["started"]) == 1


def test_hash_mismatch_does_not_save(monkeypatch, tmp_path, env):
    # 提案時と登録予定が違えば保存せず、新しい提案を送り直す
    import job_a

    t = proposals.create(2027, 1, env["entries"])  # 提案時は1件
    changed = [*env["entries"], Entry("志賀", env["entries"][0].day.replace(day=5), "社")]
    monkeypatch.setattr(job_a.common, "load_config", lambda: {"shift": {"sheet_id": "x"}, "notify": {"user_id": USER}})
    monkeypatch.setattr(job_a, "_collect", lambda y, m, s: (job_a.Outcome(entries=changed), None))
    drive = {}

    def fake_ui(y, m, dry, *a):
        drive["dry"] = dry
        a[-1].matched, a[-1].mismatched = 2, 0

    monkeypatch.setattr(job_a, "_drive_ui", fake_ui)
    sent = {}
    monkeypatch.setattr(job_a.notify, "send_buttons", lambda t_, b, dry_run: sent.update(text=t_, b=b) or True)
    job_a.run(2027, 1, False, True, proposal=t)
    assert drive["dry"] is True  # 保存モードでは動かさない
    assert sent["text"].startswith("シフト表が変わったので、新しい内容で確認してください")
    assert sent["b"][0][1].split(":")[2] != t


def test_hash_match_saves(monkeypatch, env):
    import job_a

    t = proposals.create(2027, 1, env["entries"])
    monkeypatch.setattr(job_a.common, "load_config", lambda: {"shift": {"sheet_id": "x"}})
    monkeypatch.setattr(job_a, "_collect", lambda y, m, s: (job_a.Outcome(entries=env["entries"]), None))
    drive = {}
    monkeypatch.setattr(job_a, "_drive_ui", lambda y, m, dry, *a: drive.update(dry=dry))
    monkeypatch.setattr(job_a.notify, "send", lambda m, dry_run: True)
    job_a.run(2027, 1, False, True, proposal=t)
    assert drive["dry"] is False


def test_test_button_replies_without_starting(env):
    t = proposals.create(0, 0, [], kind="test", expire=timedelta(minutes=30))
    assert post(env, ev(t, "test")) == 200
    assert env["started"] == [] and "message.postback" in env["msgs"][-1]
    assert proposals.load(t)["used"] is True
    post(env, ev(t, "test"))
    assert len(env["msgs"]) == 2 and "無効" in env["msgs"][-1]


def test_test_button_postback_event_shape(env):
    t = proposals.create(0, 0, [], kind="test", expire=timedelta(minutes=30))
    post(env, {"type": "postback", "source": {"userId": USER}, "data": f"tot:test:{t}"})
    assert "postbackイベント" in env["msgs"][-1] and env["started"] == []


def test_kind_mismatch_never_starts(env):
    t = proposals.create(0, 0, [], kind="test", expire=timedelta(minutes=30))
    post(env, ev(t, "ok"))
    assert env["started"] == [] and proposals.load(t)["used"] is False
    s = proposals.create(2027, 1, env["entries"])
    post(env, ev(s, "test"))
    assert env["started"] == [] and proposals.load(s)["used"] is False


def test_test_button_expired(env, tmp_path):
    t = proposals.create(0, 0, [], kind="test", expire=timedelta(seconds=-1))
    post(env, ev(t, "test"))
    assert "無効" in env["msgs"][-1]

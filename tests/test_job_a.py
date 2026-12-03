import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import sheet  # noqa: E402
from job_a import Entry, Outcome, build_message, build_plan, cell_kind, next_month  # noqa: E402

CFG = {
    "staff_rows": [5, 9],
    "date_row": 2,
    "weekday_row": 3,
    "name_col": 2,
    "first_day_col": 3,
    "name_map": {"志賀": "志賀", "中野": "高橋 舜太"},
    "work_symbols": ["〇", "／", "新潟", "県央", "東京", "新発田"],
    "off_symbols": ["✕"],
    "skip_symbols": ["有", "夏休み"],
}


def make_values(rows: dict[int, list[str]], year: int = 2027, month: int = 1) -> list[list[str]]:
    import calendar

    n = calendar.monthrange(year, month)[1]
    wd = "月火水木金土日"
    v = [[""] * (2 + n) for _ in range(9)]
    v[1] = ["", f"{month}月"] + [str(d) for d in range(1, n + 1)]
    v[2] = ["", ""] + [wd[date(year, month, d).weekday()] for d in range(1, n + 1)]
    for r, (name, *cells) in ((r, c) for r, c in rows.items()):
        v[r - 1] = ["", name] + cells + [""] * (n - len(cells))
    return v


def test_sheet_title():
    assert sheet.sheet_title(2027, 1) == "R9.1"
    assert sheet.sheet_title(2026, 12) == "R8.12"


def test_normalize_removes_direction_marks_and_unifies_cross():
    assert sheet.normalize_cell("‪✕‬‪‪") == "✕"
    assert sheet.normalize_cell("×") == "✕"
    assert sheet.normalize_cell(" 〇 ") == "〇"


def test_parse_ok_and_plan_holidays():
    cells = ["〇", "✕", "〇", "有", "新潟", "東京", "新発田", "夏休み"] + ["〇"] * 23
    v = make_values({5: ["志賀", *cells], 6: ["中野", *cells]})
    p = sheet.parse_shift(v, 2027, 1, CFG)
    assert p.issues == []
    plan = build_plan(p, 2027, 1, CFG)
    by = {(e.name, e.day.day): e.kind for e in plan}
    assert by[("志賀", 1)] == sheet.KIND_NICHI  # 元日
    assert by[("志賀", 2)] == sheet.KIND_OFF
    assert by[("志賀", 3)] == sheet.KIND_NICHI  # 日曜
    assert ("志賀", 4) not in by  # 有は触らない
    assert by[("志賀", 5)] == sheet.KIND_SHA  # 勤務地メモ・火曜
    assert by[("志賀", 11)] == sheet.KIND_NICHI  # 成人の日
    assert by[("志賀", 6)] == sheet.KIND_SHA  # 東京(水曜)
    assert by[("志賀", 7)] == sheet.KIND_SHA  # 新発田(木曜)
    assert ("志賀", 8) not in by  # 夏休みは有と同じ
    assert len(plan) == 2 * 29


def test_issue_unknown_symbol_and_name():
    cells = ["〇"] * 30 + ["謎記号"]
    v = make_values({5: ["志賀", *cells], 6: ["謎の人", *cells]})
    p = sheet.parse_shift(v, 2027, 1, CFG)
    assert any("知らない記号" in i and "謎記号" in i for i in p.issues)
    assert any("対応不明の名前" in i for i in p.issues)


def test_issue_blank_sheet_and_partial_blank():
    v = make_values({5: ["志賀"], 6: ["中野", "〇", "〇"]})
    p = sheet.parse_shift(v, 2027, 1, CFG)
    assert any("志賀: シフト未入力" in i for i in p.issues)
    assert any("中野: 未入力のマスあり" in i for i in p.issues)


def test_issue_wrong_weekday_row():
    v = make_values({5: ["志賀", *(["〇"] * 31)]})
    v[2][2] = "月"
    p = sheet.parse_shift(v, 2027, 1, CFG)
    assert any("曜日" in i for i in p.issues)


def test_cell_kind():
    assert cell_kind("") == ""
    assert cell_kind("■社員9:40-19:30") == sheet.KIND_SHA
    assert cell_kind("◎日祝 社員9:40-18:00") == sheet.KIND_NICHI
    assert cell_kind("公休・シフト休") == sheet.KIND_OFF
    assert cell_kind("有休").startswith("?")


def test_next_month():
    assert next_month(date(2026, 12, 31)) == (2027, 1)
    assert next_month(date(2026, 11, 30)) == (2026, 12)


def test_build_message():
    o = Outcome(
        entries=[Entry("志賀", date(2027, 1, 4), "社"), Entry("志賀", date(2027, 1, 2), "公休")],
        issues=["既に登録済みのセルが1件あり、上書きになる"],
        matched=155,
        mismatched=0,
    )
    msg = build_message(2027, 1, o, True)
    assert "登録予定: 2件" in msg and "志賀: ■社 1 / ◎日 0 / 公休 1" in msg
    assert "一致155マス / 不一致0マス" in msg and "上書き" in msg and "dry-run" in msg


def test_run_never_saves_and_sends_buttons(monkeypatch, tmp_path):
    # 通常実行は常に画面確認のみ（ui_dry=True）。問題なしならボタン付き提案を送る
    import job_a
    import proposals

    monkeypatch.setattr(proposals, "PROPOSAL_DIR", tmp_path)
    monkeypatch.setattr(job_a.common, "load_config", lambda: {"shift": {**CFG, "sheet_id": "x"}})
    cells = ["〇"] * 31
    monkeypatch.setattr(job_a.sheet, "fetch_values", lambda *a, **k: make_values({5: ["志賀", *cells]}))
    calls = {}

    def fake_ui(y, m, dry, scfg, parsed, out):
        calls["dry"] = dry
        out.matched, out.mismatched = 10, 0

    monkeypatch.setattr(job_a, "_drive_ui", fake_ui)
    sent = {}
    monkeypatch.setattr(job_a.notify, "send_buttons", lambda t, b, dry_run: sent.update(text=t, buttons=b) or True)
    monkeypatch.setattr(job_a.notify, "send", lambda *a, **k: sent.update(plain=True) or True)
    assert job_a.run(2027, 1, False, True) == 0
    assert calls["dry"] is True and "plain" not in sent
    assert [b[0] for b in sent["buttons"]] == ["転記入力する", "やめる"]
    token = sent["buttons"][0][1].split(":")[2]
    assert proposals.load(token)["used"] is False


def test_run_with_issues_sends_text_only(monkeypatch, tmp_path):
    import job_a
    import proposals

    monkeypatch.setattr(proposals, "PROPOSAL_DIR", tmp_path)
    monkeypatch.setattr(job_a.common, "load_config", lambda: {"shift": {**CFG, "sheet_id": "x"}})
    monkeypatch.setattr(job_a.sheet, "fetch_values", lambda *a, **k: None)
    monkeypatch.setattr(job_a, "_drive_ui", lambda *a: None)
    sent = {}
    monkeypatch.setattr(job_a.notify, "send_buttons", lambda *a, **k: sent.update(buttons=1) or True)
    monkeypatch.setattr(job_a.notify, "send", lambda msg, dry_run: sent.update(msg=msg) or True)
    job_a.run(2027, 1, False, True)
    assert "buttons" not in sent and "保存せず通知のみ" in sent["msg"]
    assert list(tmp_path.iterdir()) == []

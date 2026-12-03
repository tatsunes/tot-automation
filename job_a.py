from __future__ import annotations

import argparse
import logging
import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime

import common
import jpholiday
import login
import notify
import proposals
import sheet
from job_b import dismiss_welcome_modal
from playwright.sync_api import Page, sync_playwright
from sheet import KIND_NICHI, KIND_OFF, KIND_SHA

logger = logging.getLogger(__name__)

KIND_LABEL = {KIND_SHA: "■社", KIND_NICHI: "◎日", KIND_OFF: "公休"}
PATTERN_KEY = {
    KIND_SHA: "work_pattern",
    KIND_NICHI: "holiday_pattern",
    KIND_OFF: "off_pattern",
}

# 登録画面の全セルを読む（セル表示テキストと、登録済みの元パターンID）
READ_GRID_JS = """() => {
  const rows = {}, cells = {};
  document.querySelectorAll('input.schedule_checkbox').forEach(cb => {
    const m = cb.name.match(/^schedule_copy_(\\d+)$/);
    if (!m) return;
    const emp = m[1];
    if (!(emp in rows)) {
      const tr = cb.closest('tr');
      rows[emp] = [...tr.children].slice(0, 2).map(td => td.textContent).join(' ').replace(/\\s+/g, ' ').trim();
    }
    const p = document.getElementById('schedule_pattern_' + emp + '_' + cb.value);
    const o = document.getElementById('original_schedulepatternid_' + emp + '_' + cb.value);
    cells[emp + '_' + cb.value] = [p ? p.textContent.replace(/\\s+/g, ' ').trim() : null, o ? o.value : ''];
  });
  return {rows: rows, cells: cells};
}"""


@dataclass
class Entry:
    name: str
    day: date
    kind: str


@dataclass
class Outcome:
    issues: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    entries: list[Entry] = field(default_factory=list)
    matched: int | None = None
    mismatched: int | None = None
    mismatch_detail: list[str] = field(default_factory=list)
    existing: int = 0
    existing_total: int | None = None
    saved: bool | None = None
    shot: str = ""


def _ws(text: str) -> str:
    return re.sub(r"\s+", "", text)


def is_holiday_like(d: date) -> bool:
    return d.weekday() == 6 or jpholiday.is_holiday(d)


def build_plan(
    parsed: sheet.ParsedShift, year: int, month: int, cfg: dict
) -> list[Entry]:
    entries: list[Entry] = []
    for name, syms in parsed.symbols.items():
        for d, s in syms.items():
            day = date(year, month, d)
            if s in cfg["work_symbols"]:
                entries.append(
                    Entry(name, day, KIND_NICHI if is_holiday_like(day) else KIND_SHA)
                )
            elif s in cfg["off_symbols"]:
                entries.append(Entry(name, day, KIND_OFF))
            # skip_symbols（有）と空欄は触らない
    return entries


def cell_kind(text: str | None) -> str:
    t = _ws(text or "")
    if not t:
        return ""
    if "公休" in t or "シフト休" in t:
        return KIND_OFF
    if t.startswith("■社"):
        return KIND_SHA
    if t.startswith("◎日"):
        return KIND_NICHI
    return f"?{t}"


def summarize(entries: list[Entry]) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for e in entries:
        out.setdefault(e.name, {KIND_SHA: 0, KIND_NICHI: 0, KIND_OFF: 0})[e.kind] += 1
    return out


def build_message(year: int, month: int, o: Outcome, dry_run: bool, proposing: bool = False) -> str:
    tag = "（dry-run: 保存していません）" if dry_run else ""
    lines = [
        f"[ToTシフト登録]{tag}",
        f"対象月: {year}年{month}月（シート {sheet.sheet_title(year, month)}）",
    ]
    total = {k: sum(1 for e in o.entries if e.kind == k) for k in KIND_LABEL}
    label = "登録予定" if dry_run or not o.saved else "登録"
    lines.append(
        f"■ {label}: {len(o.entries)}件（{KIND_LABEL[KIND_SHA]} {total[KIND_SHA]} / "
        f"{KIND_LABEL[KIND_NICHI]} {total[KIND_NICHI]} / {KIND_LABEL[KIND_OFF]} {total[KIND_OFF]}）"
    )
    for name, c in summarize(o.entries).items():
        lines.append(
            f"・{name}: {KIND_LABEL[KIND_SHA]} {c[KIND_SHA]} / {KIND_LABEL[KIND_NICHI]} {c[KIND_NICHI]} "
            f"/ {KIND_LABEL[KIND_OFF]} {c[KIND_OFF]}"
        )
    if o.existing_total is not None:
        lines.append(f"■ 既存の登録: 対象月に{o.existing_total}マス")
    if o.matched is not None:
        lines.append(f"■ 入力後の照合: 一致{o.matched}マス / 不一致{o.mismatched}マス")
        lines += [f"・{m}" for m in o.mismatch_detail[:10]]
    if o.saved is not None:
        lines.append("■ 保存: " + ("完了" if o.saved else "失敗"))
    if o.issues:
        lines.append(f"■ 保存せず通知のみ（要確認）: {len(o.issues)}件")
        lines += [f"・{i}" for i in o.issues]
    elif dry_run:
        lines.append("■ 通知のみにする条件: なし（本番なら確認ボタンを送ります）")
    if proposing:
        lines.append("■ まだ保存していません。下のボタンで転記を実行できます")
    if o.failures:
        lines.append(f"■ 失敗: {len(o.failures)}件")
        lines += [f"・{f}" for f in o.failures]
    return "\n".join(lines)


def open_registration(page: Page, year: int, month: int, section_label: str) -> None:
    # スケジュール管理 → 所属指定 → 対象月へ移動 → スケジュール登録
    with page.expect_navigation(timeout=30000):
        page.locator("a:has-text('スケジュール管理')").first.evaluate("e => e.click()")
    page.wait_for_load_state("networkidle", timeout=30000)
    sel = page.locator("select[name=selected_section_id]")
    label = next(
        (t for t in sel.locator("option").all_inner_texts() if section_label in t), None
    )
    if label is None:
        raise RuntimeError(f"所属 {section_label} が選択肢にない")
    sel.select_option(label=label)
    with page.expect_navigation(timeout=30000):
        page.locator("#display_button").click()
    page.wait_for_load_state("networkidle", timeout=30000)
    for _ in range(24):
        cur = _displayed_month(page)
        diff = (year * 12 + month) - (cur[0] * 12 + cur[1])
        if diff == 0:
            break
        btn = "#button_next_month" if diff > 0 else "#button_before_month"
        with page.expect_navigation(timeout=30000):
            page.locator(btn).evaluate("e => e.click()")
        page.wait_for_load_state("networkidle", timeout=30000)
    if _displayed_month(page) != (year, month):
        raise RuntimeError(f"表示月を {year}/{month:02d} にできない")
    with page.expect_navigation(timeout=30000):
        page.locator("#button_05").evaluate("e => e.click()")
    page.wait_for_load_state("networkidle", timeout=30000)
    if _displayed_month(page) != (year, month):
        raise RuntimeError("登録画面の表示月が対象月と違う")


def _displayed_month(page: Page) -> tuple[int, int]:
    for v in page.locator("input[type=text]").evaluate_all(
        "els => els.map(e => e.value)"
    ):
        m = re.fullmatch(r"(\d{4})/(\d{2})", v)
        if m:
            return int(m.group(1)), int(m.group(2))
    raise RuntimeError("表示月の入力欄が見つからない")


def read_grid(
    page: Page,
) -> tuple[dict[str, str], dict[tuple[str, str], tuple[str, str]]]:
    raw = page.evaluate(READ_GRID_JS)
    cells = {tuple(k.split("_", 1)): (v[0], v[1]) for k, v in raw["cells"].items()}
    return raw["rows"], cells  # type: ignore[return-value]


def match_staff(
    rows: dict[str, str], name_map: dict[str, str], names: list[str]
) -> tuple[dict[str, str], list[str]]:
    # 行テキストで名前照合する（IDは決め打ちしない）
    found: dict[str, str] = {}
    issues: list[str] = []
    for name in names:
        hit = [emp for emp, txt in rows.items() if _ws(name_map[name]) in _ws(txt)]
        if len(hit) == 1:
            found[name] = hit[0]
        else:
            issues.append(f"{name}: ToTの行を一意に特定できない（{len(hit)}件）")
    return found, issues


def pattern_value(page: Page, text: str) -> str:
    opts = page.locator("select[name=schedule_pattern_id] option").evaluate_all(
        "els => els.map(e => [e.value, e.textContent])"
    )
    hit = [v for v, t in opts if _ws(t) == _ws(text)]
    if len(hit) != 1:
        raise RuntimeError(f"パターン「{text}」を一意に特定できない（{len(hit)}件）")
    return hit[0]


def apply_entries(
    page: Page, entries: list[Entry], emp_ids: dict[str, str], cfg: dict
) -> None:
    for kind in (KIND_SHA, KIND_NICHI, KIND_OFF):
        targets = [e for e in entries if e.kind == kind]
        if not targets:
            continue
        page.locator("select[name=schedule_pattern_id]").select_option(
            value=pattern_value(page, cfg[PATTERN_KEY[kind]])
        )
        for e in targets:
            page.locator(f"#schedule_copy_{emp_ids[e.name]}_{e.day:%Y%m%d}").evaluate(
                "e => e.click()"
            )
        logger.info("%s を %d マスに適用", KIND_LABEL[kind], len(targets))


def verify_grid(
    page: Page,
    entries: list[Entry],
    emp_ids: dict[str, str],
    before: dict[tuple[str, str], tuple[str, str]],
    year: int,
    month: int,
) -> tuple[int, int, list[str]]:
    # 全マス照合: 登録対象は期待の区分、それ以外は入力前から変化なし
    _, after = read_grid(page)
    expected = {(emp_ids[e.name], f"{e.day:%Y%m%d}"): e.kind for e in entries}
    id_to_name = {v: k for k, v in emp_ids.items()}
    ok = 0
    detail: list[str] = []
    for key, (text, _) in after.items():
        if key[0] not in id_to_name:
            continue
        want = expected.get(key, cell_kind(before[key][0]))
        got = cell_kind(text)
        if got == want:
            ok += 1
        else:
            detail.append(
                f"{id_to_name[key[0]]} {key[1][4:6]}/{key[1][6:]} 期待={want or '空欄'} 実際={text!r}"
            )
    return ok, len(detail), detail


def _collect(year: int, month: int, scfg: dict) -> tuple[Outcome, sheet.ParsedShift]:
    out = Outcome()
    title = sheet.sheet_title(year, month)
    try:
        values = sheet.fetch_values(scfg["sheet_id"], title)
    except Exception as e:
        logger.exception("シフト表の読み取りに失敗")
        out.failures.append(f"シフト表の読み取りに失敗: {type(e).__name__}: {e}")
        values = None
    if values is None:
        if not out.failures:
            out.issues.append(f"シフト表に翌月のシート {title} がない")
        parsed = sheet.ParsedShift()
    else:
        parsed = sheet.parse_shift(values, year, month, scfg)
        out.issues += parsed.issues
        logger.info("シフト表読み取り: %d人 記号=%s", len(parsed.symbols), _symbol_counts(parsed))
    out.entries = build_plan(parsed, year, month, scfg)
    logger.info("登録予定=%d件 通知のみ理由=%d件", len(out.entries), len(out.issues))
    return out, parsed


def run(
    year: int,
    month: int,
    dry_run: bool,
    send: bool,
    today: date | None = None,
    proposal: str | None = None,
) -> int:
    # 通常実行（月末cron・--propose）は保存せず、確認ボタンを送る。保存は --proposal 指定時のみ
    cfg = common.load_config()
    scfg = cfg["shift"]
    out, parsed = _collect(year, month, scfg)
    prefix = ""
    execute = False
    if proposal and not dry_run:
        saved = proposals.load(proposal)
        if not saved or (saved["year"], saved["month"]) != (year, month):
            logger.error("提案が見つからない/対象月が違う")
            notify.send("[ToTシフト登録] 提案が見つからないため転記しませんでした。新しい提案を出してください", dry_run=not send)
            return 4
        if proposals.plan_hash(proposals.entries_to_plan(out.entries)) == saved["hash"]:
            execute = True
        else:
            logger.warning("提案時とシフト表の内容が違うため保存しない")
            prefix = "シフト表が変わったので、新しい内容で確認してください\n\n"

    # 入力できる材料がある場合のみ画面を操作する（dry-run・提案は理由があっても入力・照合まで試す）
    if (out.entries or not execute) and not out.failures:
        _drive_ui(year, month, not execute, scfg, parsed, out)

    if execute:
        msg = build_message(year, month, out, False)
        return 4 if not notify.send(msg, dry_run=not send) else (3 if out.failures else 0)

    can_propose = bool(out.entries) and not out.issues and not out.failures and out.matched is not None
    msg = prefix + build_message(year, month, out, dry_run, proposing=can_propose and not dry_run)
    if can_propose and not dry_run:
        token = proposals.create(year, month, out.entries) if send else "dry-run-token"
        sent = notify.send_buttons(
            msg,
            [("転記入力する", f"tot:ok:{token}"), ("やめる", f"tot:no:{token}")],
            dry_run=not send,
        )
    else:
        sent = notify.send(msg, dry_run=not send)
    if not sent:
        return 4
    return 3 if out.failures else 0


def _symbol_counts(parsed: sheet.ParsedShift) -> dict[str, int]:
    c: dict[str, int] = {}
    for syms in parsed.symbols.values():
        for s in syms.values():
            c[s or "(空欄)"] = c.get(s or "(空欄)", 0) + 1
    return c


def _drive_ui(
    year: int,
    month: int,
    dry_run: bool,
    scfg: dict,
    parsed: sheet.ParsedShift,
    out: Outcome,
) -> None:
    with sync_playwright() as p:
        browser = login.launch(p)
        page = browser.new_page(viewport={"width": 1600, "height": 1400})
        page.on("dialog", lambda d: d.accept())
        try:
            if not login.login(page, "admin"):
                out.failures.append("管理者ログインに失敗")
                return
            dismiss_welcome_modal(page)
            open_registration(page, year, month, scfg["section_label"])
            rows, before = read_grid(page)
            emp_ids, ids_issues = match_staff(
                rows, scfg["name_map"], list(parsed.symbols)
            )
            out.issues += ids_issues
            logger.info("名前の対応: %s", {n: f"…{e[-4:]}" for n, e in emp_ids.items()})
            plan = [e for e in out.entries if e.name in emp_ids]
            overwrite = [
                e
                for e in plan
                if before[(emp_ids[e.name], f"{e.day:%Y%m%d}")][0]
                or before[(emp_ids[e.name], f"{e.day:%Y%m%d}")][1]
            ]
            out.existing = len(overwrite)
            out.existing_total = sum(1 for t, o in before.values() if t or o)
            if not plan:
                logger.info("入力するマスがないため既存登録の確認のみ。既存=%d件", out.existing_total)
                page.goto("about:blank")
                return
            if overwrite:
                out.issues.append(
                    f"既に登録済みのセルが{len(overwrite)}件あり、上書きになる"
                )
            logger.info("既存登録=%d件（対象セルのうち）", len(overwrite))

            apply_entries(page, plan, emp_ids, scfg)
            out.matched, out.mismatched, out.mismatch_detail = verify_grid(
                page, plan, emp_ids, before, year, month
            )
            logger.info("照合結果: 一致=%d 不一致=%d", out.matched, out.mismatched)
            for d in out.mismatch_detail:
                logger.warning("不一致: %s", d)
            if out.mismatched:
                out.issues.append(f"入力後の照合で{out.mismatched}マス不一致")
            shot = common.screenshot_path(f"shift_{year}{month:02d}")
            page.screenshot(path=str(shot), full_page=True)
            out.shot = str(shot)
            logger.info("スクショ: %s", shot)

            if dry_run:
                logger.info(
                    "[dry-run] 保存ボタンは押さない。ページを離れて入力を破棄する"
                )
                page.goto("about:blank")
            elif out.issues:
                logger.info("通知のみ条件に該当したため保存しない。入力を破棄する")
                page.goto("about:blank")
            else:
                out.saved = _save_and_recheck(
                    page, plan, emp_ids, before, scfg, year, month, out
                )
        except Exception as e:
            logger.exception("ジョブA失敗")
            out.failures.append(f"{type(e).__name__}: {e}")
            try:
                page.screenshot(
                    path=str(common.screenshot_path("joba_fail")), full_page=True
                )
            except Exception:
                logger.exception("スクショ保存失敗")
        finally:
            browser.close()


def _save_and_recheck(
    page: Page,
    plan: list[Entry],
    emp_ids: dict[str, str],
    before: dict[tuple[str, str], tuple[str, str]],
    scfg: dict,
    year: int,
    month: int,
    out: Outcome,
) -> bool:
    # 本番モード専用。保存後に登録画面を開き直し、保存内容を再度全マス照合する
    with page.expect_navigation(timeout=60000):
        page.locator("#button_02_1").evaluate("e => e.click()")
    page.wait_for_load_state("networkidle", timeout=30000)
    if page.locator(".htBlock-messageArea--error").count() > 0:
        logger.error(
            "保存エラー表示: %s",
            page.locator(".htBlock-messageArea--error").first.inner_text().strip(),
        )
        return False
    open_registration(page, year, month, scfg["section_label"])
    ok, ng, detail = verify_grid(page, plan, emp_ids, before, year, month)
    logger.info("保存後の再照合: 一致=%d 不一致=%d", ok, ng)
    if ng:
        out.failures.append(f"保存後の再照合で{ng}マス不一致")
        out.failures += detail[:5]
    return ng == 0


def next_month(today: date) -> tuple[int, int]:
    return (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument(
        "--send", action="store_true", help="通知を実送信する（未指定はログ出力のみ）"
    )
    ap.add_argument("--propose", action="store_true", help="確認ボタン付きの提案を出す（通常実行と同じ）")
    ap.add_argument("--proposal", help="ボタンで承認された提案トークン（一致時のみ保存）")
    ap.add_argument("--month", help="YYYY-MM（未指定は実行日の翌月）")
    ap.add_argument("--today", help="YYYY-MM-DD（検証用）")
    args = ap.parse_args()
    common.setup_logging("job_a")
    common.load_env()
    if args.proposal and not args.month:
        saved = proposals.load(args.proposal)
        if not saved:
            logger.error("提案が見つからない")
            return 4
        args.month = f"{saved['year']}-{saved['month']:02d}"
    if args.month:
        try:
            dt = datetime.strptime(args.month, "%Y-%m")
        except ValueError:
            logger.error("--month は YYYY-MM 形式で指定してください")
            return 2
        year, month = dt.year, dt.month
    else:
        today = (
            datetime.strptime(args.today, "%Y-%m-%d").date()
            if args.today
            else date.today()
        )
        year, month = next_month(today)
    run_day = (
        datetime.strptime(args.today, "%Y-%m-%d").date() if args.today else None
    )
    return run(year, month, args.dry_run, args.send, run_day, args.proposal)


if __name__ == "__main__":
    sys.exit(main())

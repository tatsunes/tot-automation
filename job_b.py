from __future__ import annotations

import argparse
import dataclasses
import logging
import sys
from datetime import date, datetime, time

import common
import login
import notify
import submitted
import timecard
from playwright.sync_api import Page, sync_playwright
from punch_rules import (
    IN,
    OUT,
    Action,
    DayRecord,
    Decision,
    Rules,
    decide,
    decide_period,
    select_candidates,
    target_period,
)

logger = logging.getLogger(__name__)

TYPE_CODES = {IN: "1", OUT: "2"}
WEEK = "月火水木金土日"
EDIT_ERROR_TEXT = "エラー勤務"
BLANK_ROW_MAX_SUFFIX = 3  # 空行の name は _1 から始まる（既存打刻は長い打刻ID）


def fmt_day(d: date) -> str:
    return f"{d.month}/{d.day}({WEEK[d.weekday()]})"


def build_rules(cfg: dict) -> Rules:
    p = cfg["punch"]
    to_t = lambda s: time(*map(int, s.split(":")))  # noqa: E731
    return Rules(to_t(p["clock_in"]), to_t(p["weekday_out"]), to_t(p["holiday_out"]))


def build_message(
    today: date,
    decisions: list[Decision],
    failures: list[str],
    dry_run: bool,
    done: list[date] | None = None,
    stats: tuple[int, int, int] | None = None,
    mismatches: list[tuple[date, bool, bool]] | None = None,
) -> str:
    start, end = target_period(today)
    requests = [d for d in decisions if d.action is Action.REQUEST]
    notifies = [d for d in decisions if d.action is Action.NOTIFY]
    tag = "（dry-run: 申請はしていません）" if dry_run else ""
    lines = [f"[ToT打刻エラー修正]{tag}", f"対象期間: {start:%Y/%m/%d}〜{end:%Y/%m/%d}"]
    if stats is not None:
        lines.append(
            f"候補{stats[0]}日 / 編集画面を開いた{stats[1]}日 / うちエラー{stats[2]}日"
        )
    label = "打刻申請予定" if dry_run else "打刻申請"
    lines.append(f"■ {label}: {len(requests)}件")
    for d in requests:
        body = " / ".join(f"{k} {t:%H:%M}" for k, t in d.requests)
        mark = (
            "" if dry_run or done is None else (" ✓" if d.day in done else " ✗未完了")
        )
        lines.append(f"・{fmt_day(d.day)} {body}{mark}")
    lines.append(f"■ 要確認（申請していません）: {len(notifies)}件")
    lines += [f"・{fmt_day(d.day)} {d.reason}" for d in notifies]
    if mismatches:
        lines.append(f"■ 見た目の判定とずれた日: {len(mismatches)}件")
        for d, tc, ed in mismatches:
            lines.append(
                f"・{fmt_day(d)} タイムカード={'エラー' if tc else '正常'} / 編集画面={'エラー' if ed else 'メッセージなし'}"
            )
    if failures:
        lines.append(f"■ 失敗: {len(failures)}件")
        lines += [f"・{f}" for f in failures]
    if not requests and not notifies and not failures:
        lines.append("エラー勤務はありませんでした")
    return "\n".join(lines)


def dismiss_welcome_modal(page: Page) -> None:
    # 「Touch On Time へようこそ」案内モーダルがあれば閉じる
    for _ in range(8):
        if "ようこそ" not in page.inner_text("body"):
            return
        for label in ("次へ", "閉じる", "完了", "はじめる", "OK"):
            btn = page.locator(
                f"button:visible:text-is('{label}'), a:visible:text-is('{label}')"
            )
            if btn.count() > 0:
                logger.info("案内モーダルを閉じる: %s", label)
                btn.first.click()
                page.wait_for_timeout(500)
                break
        else:
            logger.warning("案内モーダルの閉じるボタンが見つからない")
            return


def open_punch_request(page: Page, day: date) -> None:
    # クリックは別行のメニューが開く誤作動があるため、optionを選んでchangeを発火する
    row = page.locator(
        timecard.ROW_SELECTOR,
        has=page.locator(
            "td.htBlock-scrollTable_day", has_text=f"{day.month:02d}/{day.day:02d}"
        ),
    )
    if row.count() != 1:
        raise RuntimeError(
            f"{fmt_day(day)} の行が一意に特定できない（{row.count()}件）"
        )
    sel = row.locator("select.htBlock-selectOther")
    value = sel.locator("option", has_text="打刻申請").first.get_attribute("value")
    with page.expect_navigation(timeout=30000):
        sel.select_option(value=value)
    page.wait_for_load_state("networkidle", timeout=30000)


def _blank_row_numbers(page: Page) -> list[str]:
    names = page.locator("select[name^='recording_type_code_']").evaluate_all(
        "els => els.map(e => e.name)"
    )
    nums = [n.rsplit("_", 1)[1] for n in names]
    return [n for n in nums if n.isdigit() and len(n) <= BLANK_ROW_MAX_SUFFIX]


def fill_punch_form(
    page: Page, day: date, requests: list[tuple[str, time]], remark: str
) -> list[dict[str, str]]:
    blanks = _blank_row_numbers(page)
    if len(blanks) < len(requests):
        raise RuntimeError(
            f"空の打刻行が足りない（空き{len(blanks)}行 / 必要{len(requests)}行）"
        )
    for n, (kind, t) in zip(blanks, requests):
        page.locator(f"select[name='recording_type_code_{n}']").select_option(
            value=TYPE_CODES[kind]
        )
        box = page.locator(f"input[name='recording_timestamp_time_{n}']")
        box.click()
        box.press_sequentially(f"{t:%H%M}", delay=50)
        box.blur()
        page.locator(f"input[name='request_remark_{n}']").fill(remark)

    # 入力後の全フィールドを読み直す
    readback: list[dict[str, str]] = []
    for n, (kind, t) in zip(blanks, requests):
        row = {
            "種別": page.locator(
                f"select[name='recording_type_code_{n}'] option:checked"
            )
            .inner_text()
            .strip(),
            "日付": page.locator(
                f"input[name='recording_timestamp_date_{n}']"
            ).input_value(),
            "時刻": page.locator(
                f"input[name='recording_timestamp_time_{n}']"
            ).input_value(),
            "所属": page.locator(f"select[name='section_id_{n}'] option:checked")
            .inner_text()
            .strip(),
            "メッセージ": page.locator(
                f"input[name='request_remark_{n}']"
            ).input_value(),
        }
        logger.info("入力確認 行%s: %s", n, row)
        if (
            row["種別"] != kind
            or row["時刻"] != f"{t:%H:%M}"
            or row["メッセージ"] != remark
        ):
            raise RuntimeError(
                f"入力値が期待と違う: 期待={kind} {t:%H:%M} / 実際={row}"
            )
        if row["日付"].replace("/", "") != f"{day:%Y%m%d}":
            raise RuntimeError(f"日付が対象日と違う: {row['日付']} (対象 {day})")
        readback.append(row)
    return readback


def submit_and_verify(page: Page, day: date, kinds: list[str]) -> bool:
    # 本番モード専用。クリックした時点で記録する（遷移失敗でも二重申請しないため）
    clicked = False
    try:
        with page.expect_navigation(timeout=30000):
            page.locator("button#button_01.specific-saveButtonBottom").click()
            clicked = True
    finally:
        if clicked:
            ts = datetime.now().isoformat(timespec="seconds")
            for kind in kinds:
                submitted.record(day, kind, ts)
    page.wait_for_load_state("networkidle", timeout=30000)
    if page.locator(".htBlock-messageArea--error").count() > 0:
        logger.error(
            "申請エラー表示: %s",
            page.locator(".htBlock-messageArea--error").first.inner_text().strip(),
        )
        return False
    return True


def back_to_timecard(page: Page, year: int, month: int) -> None:
    with page.expect_navigation(timeout=30000):
        page.locator("#action_03").evaluate("e => e.click()")
    page.wait_for_load_state("networkidle", timeout=30000)
    timecard.goto_month(page, year, month)


def has_edit_error(page: Page) -> bool:
    return EDIT_ERROR_TEXT in page.inner_text("body")


def fill_and_submit(page: Page, dec: Decision, remark: str, dry_run: bool) -> bool:
    day = dec.day
    fill_punch_form(page, day, dec.requests, remark)
    page.screenshot(
        path=str(common.screenshot_path(f"edit_{day:%Y%m%d}")), full_page=True
    )
    if dry_run:
        logger.info(
            "[dry-run] %s: 入力・読み直しまで完了。打刻申請ボタンは押さない",
            fmt_day(day),
        )
        return True
    ok = submit_and_verify(page, day, [k for k, _ in dec.requests])
    page.screenshot(
        path=str(common.screenshot_path(f"submitted_{day:%Y%m%d}")), full_page=True
    )
    return ok


def run(today: date, dry_run: bool, probe: date | None, send: bool) -> int:
    cfg = common.load_config()
    rules = build_rules(cfg)
    remark = cfg["punch"]["remark"]
    start, end = target_period(today)
    months = sorted({(start.year, start.month), (end.year, end.month)})
    failures: list[str] = []
    records: list[DayRecord] = []
    decisions: list[Decision] = []
    done: list[date] = []
    mismatches: list[tuple[date, bool, bool]] = []
    n_cand = opened = edit_errors = 0

    with sync_playwright() as p:
        browser = login.launch(p)
        page = browser.new_page(viewport={"width": 1600, "height": 1400})
        try:
            if not login.login(page, "employee"):
                failures.append("従業員ログインに失敗")
            else:
                dismiss_welcome_modal(page)
                for ym in months:
                    timecard.goto_month(page, *ym)
                    records += timecard.read_month(page)
                state = submitted.load()
                cands = select_candidates(records, today, state)
                if probe is not None:
                    src = next((r for r in records if r.day == probe), None)
                    if src is None:
                        failures.append(f"probe日 {probe} が読み取り対象にない")
                    elif src not in cands:
                        cands.append(src)
                cand_days = {c.day for c in cands}
                # 候補日以外は従来判定（エラーなし=SKIP）
                decisions = [
                    d for d in decide_period(records, today, rules)
                    if d.day not in cand_days
                ]
                n_cand = len(cands)
                logger.info("候補日=%d: %s", n_cand, [fmt_day(c.day) for c in cands])
                for rec in cands:
                    day = rec.day
                    try:
                        timecard.goto_month(page, day.year, day.month)
                        open_punch_request(page, day)
                        opened += 1
                        edit_err = has_edit_error(page) or day == probe
                        if edit_err:
                            edit_errors += 1
                        if rec.has_error != edit_err and day != probe:
                            mismatches.append((day, rec.has_error, edit_err))
                        logger.info(
                            "%s 編集画面: エラー勤務=%s (タイムカード判定=%s)",
                            fmt_day(day), edit_err, rec.has_error,
                        )
                        if edit_err:
                            dec = submitted.apply_submitted(
                                [decide(dataclasses.replace(rec, has_error=True), rules)],
                                state,
                            )[0]
                        else:
                            dec = Decision(day, Action.SKIP, reason="編集画面にエラー勤務なし")
                        decisions.append(dec)
                        if dec.action is Action.REQUEST:
                            if fill_and_submit(page, dec, remark, dry_run):
                                done.append(day)
                            else:
                                failures.append(f"{fmt_day(day)} 申請に失敗")
                        back_to_timecard(page, day.year, day.month)
                    except Exception as e:
                        logger.exception("%s の処理に失敗", fmt_day(day))
                        failures.append(f"{fmt_day(day)} {type(e).__name__}: {e}")
                        page.screenshot(
                            path=str(common.screenshot_path(f"fail_{day:%Y%m%d}")),
                            full_page=True,
                        )
                        try:
                            timecard.goto_month(page, day.year, day.month)
                        except Exception:
                            logger.exception("タイムカードへ戻れない")
        except Exception as e:
            logger.exception("ジョブB失敗")
            failures.append(f"{type(e).__name__}: {e}")
            try:
                page.screenshot(
                    path=str(common.screenshot_path("jobb_fail")), full_page=True
                )
            except Exception:
                logger.exception("スクショ保存失敗")
        finally:
            browser.close()

    by_action = {a: [d for d in decisions if d.action is a] for a in Action}
    logger.info(
        "読み取り行数=%d 判定: 申請予定=%d 通知のみ=%d スキップ=%d",
        len(records),
        len(by_action[Action.REQUEST]),
        len(by_action[Action.NOTIFY]),
        len(by_action[Action.SKIP]),
    )
    logger.info(
        "候補=%d 編集画面を開いた=%d エラー勤務=%d ずれ=%d",
        n_cand, opened, edit_errors, len(mismatches),
    )
    msg = build_message(
        today, decisions, failures, dry_run, done if not dry_run else None,
        stats=(n_cand, opened, edit_errors), mismatches=mismatches,
    )
    # 開発中は実送信しない（送信は --send 指定時のみ）
    sent = notify.send(msg, dry_run=not send)
    # 終了コード: 0=正常 / 3=失敗あり(通知済み) / 4=通知自体が失敗（run.shが保険通知を送る）
    if not sent:
        return 4
    return 3 if failures else 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument(
        "--send", action="store_true", help="通知を実送信する（未指定はログ出力のみ）"
    )
    ap.add_argument("--today", help="YYYY-MM-DD（検証用。未指定は今日）")
    ap.add_argument(
        "--probe-date", help="YYYY-MM-DD 編集画面の動作確認用（--dry-run 必須）"
    )
    args = ap.parse_args()
    common.setup_logging("job_b")
    common.load_env()
    if args.probe_date and not args.dry_run:
        logger.error("--probe-date は --dry-run と併用してください")
        return 2
    parse = lambda s: datetime.strptime(s, "%Y-%m-%d").date()  # noqa: E731
    today = parse(args.today) if args.today else date.today()
    return run(
        today,
        args.dry_run,
        parse(args.probe_date) if args.probe_date else None,
        args.send,
    )


if __name__ == "__main__":
    sys.exit(main())

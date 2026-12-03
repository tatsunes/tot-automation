from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import sys
from dataclasses import dataclass, field
from datetime import datetime, time
from typing import Any

import admin_timecard
import approval_page as ap
import common
import judge
import login
import notify
from approval_rules import ApprovalRules, DayContext, StampRequest, check_request
from playwright.sync_api import sync_playwright

logger = logging.getLogger(__name__)


@dataclass
class Plan:
    approve: list[StampRequest] = field(default_factory=list)
    hold: list[tuple[StampRequest, list[str]]] = field(default_factory=list)
    foreign: list[StampRequest] = field(default_factory=list)  # 0058以外の従業員（対象外）
    other_counts: dict[str, int] = field(default_factory=dict)
    fatal: str = ""  # 空でなければ1件も承認しない
    details: dict[str, dict[str, Any]] = field(default_factory=dict)  # 申請ID -> 機械チェック・判定・判断材料


def _fmt_punch(t_in: time | None, t_out: time | None, rests: list[tuple[time | None, time | None]]) -> dict[str, Any]:
    def f(t: time | None) -> str | None:
        return t.strftime("%H:%M") if t else None

    return {"in": f(t_in), "out": f(t_out), "rests": [[f(a), f(b)] for a, b in rests]}


def to_payload(
    req: StampRequest, machine: list[str], ctx: DayContext, nearby: dict[str, str], others: list[StampRequest]
) -> dict[str, Any]:
    return {
        "request_id": req.request_id,
        "employee_code": req.emp_code,
        "name": req.name,
        "date": req.target_date.isoformat(),
        "kind": req.kind,
        "requested_time": req.req_dt.strftime("%Y-%m-%d %H:%M") if req.req_dt else None,
        "stamp_section": req.stamp_section,
        "message": req.message,
        "applied_at": req.applied_at,
        "before": req.before,
        "machine_reasons": machine,
        "schedule_on_day": ctx.schedule_text,
        "schedule_nearby": nearby,
        "actual_on_day": _fmt_punch(ctx.punch_in, ctx.punch_out, ctx.rests) if ctx.punches_known else None,
        "actual_nearby": {
            d.isoformat(): _fmt_punch(p.punch_in, p.punch_out, p.rests)
            for d, p in sorted(ctx.window.items()) if d != req.target_date
        },
        "same_person_other_requests": [
            {"request_id": o.request_id, "date": o.target_date.isoformat(), "kind": o.kind,
             "time": o.req_dt.strftime("%H:%M") if o.req_dt else None, "status": o.status}
            for o in others
            if o.emp_code == req.emp_code and o.request_id != req.request_id
        ],
        "other_requests_same_person_day": [
            {"kind": o.kind, "time": o.req_dt.strftime("%H:%M") if o.req_dt else None, "status": o.status}
            for o in others
            if o.emp_code == req.emp_code and o.target_date == req.target_date and o.request_id != req.request_id
        ],
    }


def collect_contexts(
    page, list_url: str, reqs: list[StampRequest]
) -> tuple[dict[str, DayContext], dict[str, dict[str, str]]]:
    """従業員ごとに1回だけ個人タイムカードを開き、申請ごとに対象日±3日の実打刻を割り当てる。"""
    by_emp: dict[str, list[StampRequest]] = {}
    for r in reqs:
        by_emp.setdefault(r.employee_id, []).append(r)
    contexts: dict[str, DayContext] = {}
    nearby: dict[str, dict[str, str]] = {}
    for emp_id, rs in by_emp.items():
        days = {d for r in rs for d in ap.context_window(r.target_date)}
        punches = admin_timecard.read_employee_punches(page, list_url, emp_id, days) if emp_id else None
        for r in rs:
            ctx = admin_timecard.build_context(punches, r.target_date, ap.context_window(r.target_date))
            contexts[r.request_id] = ctx
            nearby[r.request_id] = {d.isoformat(): p.schedule_text for d, p in ctx.window.items() if d != r.target_date}
            logger.info("実打刻 request=%s 取得=%s 窓内の日数=%d", r.request_id, ctx.punches_known, len(ctx.window))
    return contexts, nearby


def make_plan(
    pending: list[StampRequest],
    finished: list[StampRequest],
    contexts: dict[str, DayContext],
    nearby: dict[str, dict[str, str]],
    other_counts: dict[str, int],
    rules: ApprovalRules,
    now: datetime,
    judge_fn=judge.judge,
) -> Plan:
    plan = Plan(other_counts={k: v for k, v in other_counts.items() if k != ap.CATEGORIES[1] and v})
    mine = [r for r in pending if rules.section_label in r.emp_section]
    plan.foreign = [r for r in pending if r not in mine]
    if len(mine) > rules.max_pending:
        plan.fatal = f"承認待ちが{len(mine)}件で上限{rules.max_pending}件を超えている"
        plan.hold = [(r, ["件数超過"]) for r in mine]
        return plan
    if not mine:
        return plan
    everyone = pending + finished
    machine = {
        r.request_id: check_request(r, everyone, contexts.get(r.request_id, DayContext()), rules, now) for r in mine
    }
    payload = [
        to_payload(r, machine[r.request_id], contexts.get(r.request_id, DayContext()), nearby.get(r.request_id, {}), everyone)
        for r in mine
    ]
    plan.details = {p["request_id"]: {"payload": p, "machine": p["machine_reasons"]} for p in payload}
    try:
        verdicts = judge_fn(payload)
    except judge.JudgeError as e:
        logger.error("Claude判定失敗: %s", e)
        plan.fatal = f"Claudeの判定に失敗: {e}"
        plan.hold = [(r, machine[r.request_id] or ["Claude判定なし"]) for r in mine]
        return plan
    for r in mine:
        v = verdicts[r.request_id]
        plan.details[r.request_id].update(verdict=v["verdict"], claude_reasons=v["reasons"])
        if machine[r.request_id] or v["verdict"] != "approve":
            plan.hold.append((r, machine[r.request_id] + v["reasons"]))
        else:
            plan.approve.append(r)
    return plan


def fmt_req(r: StampRequest) -> str:
    t = r.req_dt.strftime("%H:%M") if r.req_dt else "?"
    return f"{r.name} {r.target_date.month}/{r.target_date.day} {r.kind}{t}"


def build_notice(plan: Plan, dry_run: bool) -> str:
    lines = ["[ToT自動化] 申請承認チェック"]
    if plan.fatal:
        lines.append(f"※1件も承認しません: {plan.fatal}")
    if plan.approve:
        head = "承認予定（承認操作は未実装のため実行していません）"
        lines.append(f"■{head} {len(plan.approve)}件")
        lines += [f"・{fmt_req(r)}" for r in plan.approve]
    if plan.hold:
        lines.append(f"■保留 {len(plan.hold)}件")
        for r, reasons in plan.hold:
            lines.append(f"・{fmt_req(r)}: " + " / ".join(reasons))
    if plan.foreign:
        lines.append(f"■Reset巻以外の従業員の申請（対象外） {len(plan.foreign)}件")
    if plan.other_counts:
        lines.append("■打刻申請以外の承認待ち: " + ", ".join(f"{k}{v}件" for k, v in plan.other_counts.items()))
    if len(lines) == 1:
        lines.append("承認待ちはありません")
    return "\n".join(lines)


def _alert(text: str, dry_run: bool) -> int:
    # 終了コード: 3=失敗(通知済み) / 4=通知自体が失敗（run.shが保険通知を送る）
    return 3 if notify.send(text, dry_run=dry_run) else 4


def dump_json(plan: Plan, path: str) -> None:
    """申請ごとの判定結果をJSONに書く（xlsx作成用。個人情報を含むので扱い注意）。"""
    hold_ids = {r.request_id for r, _ in plan.hold}
    rows = []
    for r in [*plan.approve, *(r for r, _ in plan.hold)]:
        d = plan.details.get(r.request_id, {})
        rows.append({
            **d.get("payload", {"request_id": r.request_id, "name": r.name}),
            "claude_verdict": d.get("verdict"),
            "claude_reasons": d.get("claude_reasons", []),
            "final": "保留" if r.request_id in hold_ids else "承認予定",
        })
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"fatal": plan.fatal, "rows": rows}, f, ensure_ascii=False, indent=1)


def run(dry_run: bool, max_pending: int | None = None, dump_path: str = "") -> int:
    cfg = common.load_config()
    rules = ApprovalRules.from_config(cfg)
    if max_pending is not None:
        rules = dataclasses.replace(rules, max_pending=max_pending)  # 手動実行時のみ上限を上書き
    now = datetime.now()
    with sync_playwright() as p:
        browser = login.launch(p)
        page = browser.new_page(viewport={"width": 1500, "height": 1600})
        try:
            if not login.login(page, "admin"):
                return _alert("[ToT自動化] 申請承認: ログイン失敗。承認は行いません", dry_run)
            import job_b

            job_b.dismiss_welcome_modal(page)
            ap.open_approval(page)
            if not ap.apply_filter(page):
                return _alert("[ToT自動化] 申請承認: 0058 Reset巻の絞り込みを確認できず、1件も承認しません", dry_run)
            counts = ap.read_counts(page)
            pending = ap.read_stamp_requests(page) if counts[ap.CATEGORIES[1]] else []
            if not ap.filter_effective(page):
                return _alert("[ToT自動化] 申請承認: 絞り込み状態が変わったため、1件も承認しません", dry_run)
            ap.switch_tab(page, ap.TAB_FINISHED)
            finished = ap.read_stamp_requests(page) if ap.read_counts(page)[ap.CATEGORIES[1]] else []
            contexts: dict[str, DayContext] = {}
            nearby: dict[str, dict[str, str]] = {}
            if len(pending) <= rules.max_pending:
                list_url = admin_timecard.daily_list_url(page)
                contexts, nearby = collect_contexts(page, list_url, [r for r in pending if rules.section_label in r.emp_section])
        finally:
            browser.close()
    plan = make_plan(pending, finished, contexts, nearby, counts, rules, now)
    if dump_path:
        dump_json(plan, dump_path)
    sent = notify.send(build_notice(plan, dry_run), dry_run=dry_run)
    if not dry_run:
        logger.warning("承認操作は未実装のため、承認は行っていません（承認予定%d件）", len(plan.approve))
    return 0 if sent else 4


def approve_one(request_id: str, max_pending: int | None = None) -> int:
    """指定した1件だけ承認ボタンを押し、画面と移動先を確認して止まる（本番承認の動作確認用）。

    機械チェックだけは再実行して、問題のある申請は押さない。Claude判定は行わないので、
    押す前に dry-run の結果で「承認予定」だったIDを指定すること。
    """
    cfg = common.load_config()
    rules = ApprovalRules.from_config(cfg)
    now = datetime.now()
    shot = str(common.BASE_DIR / "screenshots" / f"{now:%Y%m%d_%H%M%S}_approve_{request_id}")
    with sync_playwright() as p:
        browser = login.launch(p)
        page = browser.new_page(viewport={"width": 1500, "height": 1600})
        try:
            if not login.login(page, "admin"):
                logger.error("ログイン失敗。押しません")
                return 3
            import job_b

            job_b.dismiss_welcome_modal(page)
            ap.open_approval(page)
            if not ap.apply_filter(page):
                logger.error("絞り込みを確認できない。押しません")
                return 3
            pending = ap.read_stamp_requests(page) if ap.read_counts(page)[ap.CATEGORIES[1]] else []
            target = next((r for r in pending if r.request_id == request_id), None)
            if target is None or rules.section_label not in target.emp_section:
                logger.error("申請ID %s は私の承認待ち(Reset巻)にない。押しません", request_id)
                return 3
            finished_page_state = ap.filter_effective(page)
            if not finished_page_state:
                return 3
            list_url = admin_timecard.daily_list_url(page)
            ap.switch_tab(page, ap.TAB_PENDING)
            contexts, _ = collect_contexts(page, list_url, [target])
            machine = check_request(target, pending, contexts.get(request_id, DayContext()), rules, now)
            if machine:
                logger.error("機械チェックに該当: %s。押しません", machine)
                return 3
            # collect_contexts が画面遷移するため、承認待ち一覧に戻って押す
            ap.open_approval(page)
            if not ap.apply_filter(page):
                return 3
            ap.read_stamp_requests(page)  # 打刻申請ブロックを展開する
            res = ap.click_approve_one(page, request_id, shot)
            logger.info("承認ボタン1回押下の結果: %s", res)
            if res["clicked"] != "yes":
                return 3
            ap.open_approval(page)
            ap.apply_filter(page)
            where = ap.locate_request(page, request_id)
            moved = where in ("others", "finished")
            logger.info("押下後の所在: %s（移動確認=%s）。ここで停止します", where, moved)
            return 0 if moved else 3
        finally:
            browser.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--max-pending", type=int, default=None, help="承認待ち件数の上限を手動実行時のみ上書き")
    parser.add_argument("--dump-json", default="", help="判定結果をJSONで書き出すパス")
    parser.add_argument("--approve-one", default="", metavar="申請ID", help="1件だけ承認ボタンを押して画面を確認し、止まる")
    parser.add_argument("--send", action="store_true", help="通知を実送信する（未指定はログ出力のみ）")
    args = parser.parse_args()
    common.setup_logging("job_c")
    common.load_env()
    try:
        if args.approve_one:
            return approve_one(args.approve_one, args.max_pending)
        return run(args.dry_run or not args.send, args.max_pending, args.dump_json)
    except Exception:
        logger.exception("ジョブC失敗")
        return _alert("[ToT自動化] 申請承認: エラー終了。承認は行っていません", args.dry_run or not args.send)


if __name__ == "__main__":
    sys.exit(main())

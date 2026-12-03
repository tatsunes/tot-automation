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
import approved_state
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
    _hold_same_day(plan)
    return plan


SAME_DAY_REASON = "同じ日の他の申請が保留のため"


def _hold_same_day(plan: Plan) -> None:
    """同じ人・同じ日の申請が1件でも保留なら、その日の申請をすべて保留にする（片方だけ承認してエラーが残るのを防ぐ）。"""
    def key(r: StampRequest) -> tuple[str, Any]:
        return (r.emp_code or r.name, r.target_date)

    held = {key(r) for r, _ in plan.hold}
    keep: list[StampRequest] = []
    for r in plan.approve:
        if key(r) in held:
            plan.hold.append((r, [SAME_DAY_REASON]))
        else:
            keep.append(r)
    plan.approve = keep


def fmt_req(r: StampRequest) -> str:
    t = r.req_dt.strftime("%H:%M") if r.req_dt else "?"
    return f"{r.name} {r.target_date.month}/{r.target_date.day} {r.kind}{t}"


@dataclass
class ApplyResult:
    """承認操作の結果。attempted=False は押していない（dry-run・承認予定なし・fatal）。"""
    attempted: bool = False
    done_ids: list[str] = field(default_factory=list)
    reason: str = ""  # 空でなければ途中で止まった


def execute_plan(plan: Plan, dry_run: bool, press_fn) -> ApplyResult:
    """承認予定だけを press_fn(ids) に渡す。dry-run・fatal・承認予定なしでは押さない。"""
    res = ApplyResult()
    if dry_run or plan.fatal or not plan.approve:
        return res
    res.attempted = True
    done: list[str] = []
    try:
        res.reason = press_fn({r.request_id for r in plan.approve}, done)
    except Exception as e:  # 押す途中の想定外でも通知まで進める
        logger.exception("承認操作で例外")
        res.reason = f"例外: {type(e).__name__}（承認済みの有無は私の承認待ちで要確認）"
    res.done_ids = list(done)
    return res


def build_notice(plan: Plan, dry_run: bool, result: ApplyResult | None = None) -> str:
    result = result or ApplyResult()
    lines = ["[ToT自動化] 申請承認チェック"]
    if plan.fatal:
        lines.append(f"※1件も承認しません: {plan.fatal}")
    if result.attempted:
        done = set(result.done_ids)
        ok = [r for r in plan.approve if r.request_id in done]
        ng = [r for r in plan.approve if r.request_id not in done]
        if result.reason:
            lines.append(f"※承認の途中で止まりました: {result.reason}")
            lines.append(f"承認できた {len(ok)}件 / できなかった {len(ng)}件")
        if ok:
            lines.append(f"■承認した申請 {len(ok)}件")
            lines += [f"・{fmt_req(r)}" for r in ok]
        if ng:
            lines.append(f"■承認できなかった申請 {len(ng)}件")
            lines += [f"・{fmt_req(r)}" for r in ng]
    elif plan.approve:
        head = "承認予定（dry-runのため押していません）" if dry_run else "承認予定（承認していません）"
        lines.append(f"■{head} {len(plan.approve)}件")
        lines += [f"・{fmt_req(r)}" for r in plan.approve]
    if plan.hold:
        lines.append(f"■保留 {len(plan.hold)}件")
        for r, reasons in plan.hold:
            lines.append(f"・{fmt_req(r)}: " + " / ".join(reasons))
    if plan.foreign:
        lines.append(f"■Reset巻以外の従業員の申請（対象外） {len(plan.foreign)}件")
    lines.append("■打刻申請以外の承認待ち: " + (", ".join(f"{k}{v}件" for k, v in plan.other_counts.items()) or "0件"))
    if not (plan.approve or plan.hold or plan.foreign or plan.other_counts or plan.fatal):
        lines = [lines[0], "承認待ちはありません"]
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
            finished = approved_state.to_requests(approved_state.load(), pending)  # 承認済みの相方・重複はapproved.jsonから
            contexts: dict[str, DayContext] = {}
            nearby: dict[str, dict[str, str]] = {}
            if len(pending) <= rules.max_pending:
                list_url = admin_timecard.daily_list_url(page)
                contexts, nearby = collect_contexts(page, list_url, [r for r in pending if rules.section_label in r.emp_section])
            plan = make_plan(pending, finished, contexts, nearby, counts, rules, now)
            if dump_path:
                dump_json(plan, dump_path)
            shot = str(common.BASE_DIR / "screenshots" / f"{now:%Y%m%d_%H%M%S}_weekly_bulk")
            result = execute_plan(plan, dry_run, lambda ids, done: press_bulk(page, pending, ids, shot, done))
        finally:
            browser.close()
    logger.info("承認結果: 承認=%d 押した=%s 止まった理由=%s", len(result.done_ids), result.attempted, result.reason)
    sent = notify.send(build_notice(plan, dry_run, result), dry_run=dry_run)
    if result.reason:
        return 3 if sent else 4
    return 0 if sent else 4


def approve_in_session(page, request_id: str, rules: ApprovalRules, now: datetime, shot: str) -> tuple[str, str]:
    """ログイン済みのpageで1件承認する。戻り値は (status, 理由)。
    status: done=承認して私の承認待ちから消えたのを確認 / skipped=私の承認待ちにない(対象外) / failed=押す処理に関わる失敗。
    他者の承認待ち・確定済みは見に行かない。相方は私の承認待ちと approved.json から作る。
    """
    import job_b

    job_b.dismiss_welcome_modal(page)
    ap.open_approval(page)
    if not ap.apply_filter(page):
        return "failed", "絞り込みを確認できない"
    pending = ap.read_stamp_requests(page) if ap.read_counts(page)[ap.CATEGORIES[1]] else []
    target = next((r for r in pending if r.request_id == request_id), None)
    if target is None:
        return "skipped", "私の承認待ちにない"
    if rules.section_label not in target.emp_section:
        return "failed", "Reset巻の申請ではない"
    list_url = admin_timecard.daily_list_url(page)
    contexts, _ = collect_contexts(page, list_url, [target])
    others = pending + approved_state.to_requests(approved_state.load(), pending)
    machine = check_request(target, others, contexts.get(request_id, DayContext()), rules, now)
    if machine:
        return "failed", f"機械チェックに該当: {machine}"
    # collect_contexts が画面遷移するため、承認待ち一覧に戻って押す
    ap.open_approval(page)
    if not ap.apply_filter(page):
        return "failed", "絞り込みを確認できない(再表示)"
    ap.read_stamp_requests(page)  # 打刻申請ブロックを展開する
    res = ap.click_approve_one(page, request_id, shot)
    logger.info("承認ボタン1回押下の結果: %s", res)
    if res["clicked"] != "yes":
        return "failed", "承認ボタンを特定できず押していない"
    if res["dialog"] or res["modal_text"]:
        return "failed", "確認ダイアログが出た(キャンセル済み・未承認)"
    ap.open_approval(page)
    ap.apply_filter(page)
    after = ap.read_stamp_requests(page) if ap.read_counts(page)[ap.CATEGORIES[1]] else []
    if any(r.request_id == request_id for r in after):
        return "failed", "押下後も私の承認待ちに残っている"
    approved_state.record(target)  # 承認待ちから消えたので記録
    return "done", "承認待ちから消えた"


def approve_one(request_id: str) -> int:
    """指定した1件だけ承認ボタンを押し、承認待ちから消えたことを確認して止まる。"""
    rules = ApprovalRules.from_config(common.load_config())
    now = datetime.now()
    shot = str(common.BASE_DIR / "screenshots" / f"{now:%Y%m%d_%H%M%S}_approve_{request_id}")
    with sync_playwright() as p:
        browser = login.launch(p)
        page = browser.new_page(viewport={"width": 1500, "height": 1600})
        try:
            if not login.login(page, "admin"):
                logger.error("ログイン失敗。押しません")
                return 3
            status, reason = approve_in_session(page, request_id, rules, now, shot)
            logger.info("結果: %s %s。ここで停止します", status, reason)
            return 0 if status in ("done", "skipped") else 3
        finally:
            browser.close()


@dataclass
class BatchResult:
    done: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # 対象外（私の承認待ちにない）
    stopped_id: str = ""
    reason: str = ""  # 空なら最後まで完了


def load_ids(path: str) -> list[str]:
    """{"ids": [...]} または配列のJSONを読む。数字以外・重複があれば ValueError。"""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    ids = data.get("ids") if isinstance(data, dict) else data
    if not isinstance(ids, list) or not ids:
        raise ValueError("idsが空か形式が不正")
    ids = [str(i) for i in ids]
    if any(not i.isdigit() for i in ids) or len(set(ids)) != len(ids):
        raise ValueError("idsに数字以外または重複がある")
    return ids


def process_ids(ids: list[str], approve_fn) -> BatchResult:
    """IDを1件ずつ処理する。failed / 例外ならそこで全体を止める。"""
    res = BatchResult()
    for rid in ids:
        try:
            status, reason = approve_fn(rid)
        except Exception as e:  # 想定外の画面状態でも次の承認に進まない
            logger.exception("承認処理で例外 request=%s", rid)
            status, reason = "failed", f"例外: {type(e).__name__}"
        if status == "done":
            res.done.append(rid)
        elif status == "skipped":
            res.skipped.append(rid)
        else:
            res.stopped_id, res.reason = rid, reason
            break
    return res


def build_batch_notice(res: BatchResult, total: int, title: str = "申請の一括承認") -> str:
    lines = [f"[ToT自動化] {title} " + ("中断" if res.reason else "完了")]
    lines.append(f"承認 {len(res.done)}件 / 対象外(承認待ちにない) {len(res.skipped)}件 / リスト全{total}件")
    if res.reason:
        lines.append(f"停止理由: {res.reason}" + (f"（申請ID {res.stopped_id}）" if res.stopped_id else ""))
    return "\n".join(lines)


def split_targets(ids: list[str], pending: list[StampRequest], section_label: str) -> tuple[list[str], list[str]]:
    """リストのIDを (対象=今の私の承認待ち(Reset巻)にある, 対象外) に分ける。承認待ちにないIDは調べない。"""
    ok = {r.request_id for r in pending if section_label in r.emp_section}
    return [i for i in ids if i in ok], [i for i in ids if i not in ok]


def approve_ids_file(path: str, send: bool) -> int:
    ids = load_ids(path)
    rules = ApprovalRules.from_config(common.load_config())
    now = datetime.now()
    res = BatchResult()
    with sync_playwright() as p:
        browser = login.launch(p)
        page = browser.new_page(viewport={"width": 1500, "height": 1600})
        try:
            if not login.login(page, "admin"):
                res.reason = "ログイン失敗"
            else:
                import job_b

                job_b.dismiss_welcome_modal(page)
                ap.open_approval(page)
                if not ap.apply_filter(page):
                    res.reason = "絞り込みを確認できない"
                else:
                    pend = ap.read_stamp_requests(page) if ap.read_counts(page)[ap.CATEGORIES[1]] else []
                    todo, skipped = split_targets(ids, pend, rules.section_label)
                    logger.info("承認対象=%d 対象外=%d", len(todo), len(skipped))

                    def fn(rid: str) -> tuple[str, str]:
                        shot = str(common.BASE_DIR / "screenshots" / f"{datetime.now():%Y%m%d_%H%M%S}_approve_{rid}")
                        return approve_in_session(page, rid, rules, now, shot)

                    res = process_ids(todo, fn)
                    res.skipped += skipped
        finally:
            browser.close()
    text = build_batch_notice(res, len(ids))
    logger.info("一括承認の結果: 承認=%d 対象外=%d 停止=%s 理由=%s", len(res.done), len(res.skipped), res.stopped_id, res.reason)
    sent = notify.send(text, dry_run=not send)
    if res.reason:
        return 3
    return 0 if sent else 4


def verify_after_bulk(
    before: list[StampRequest], after: list[StampRequest], target: set[str], other_count_before: int, other_count_after: int
) -> tuple[list[str], str]:
    """押した後の確認。戻り値は (消えた対象ID, 問題の説明。空なら正常)。
    (a) 対象IDがすべて消えた (b) 対象外の打刻申請と打刻申請以外が残っている。"""
    after_ids = {r.request_id for r in after}
    gone = sorted(i for i in target if i not in after_ids)
    problems = []
    if len(gone) != len(target):
        problems.append(f"対象IDが{len(target) - len(gone)}件まだ残っている")
    non_target = {r.request_id for r in before} - target
    lost = non_target - after_ids
    if lost:
        problems.append(f"対象外の申請が{len(lost)}件消えた")
    if other_count_after != other_count_before:
        problems.append(f"打刻申請以外の承認待ちが{other_count_before}件→{other_count_after}件に変わった")
    return gone, " / ".join(problems)


def approve_bulk(path: str, send: bool) -> int:
    """リストのうち今の私の承認待ちにあるIDだけを、チェック→一括承認ボタン1回で承認する。歯止めはすべて押す前に検証する。"""
    ids = load_ids(path)
    rules = ApprovalRules.from_config(common.load_config())
    now = datetime.now()
    shot = str(common.BASE_DIR / "screenshots" / f"{now:%Y%m%d_%H%M%S}_bulk")
    reason = ""
    done: list[str] = []
    skipped: list[str] = []
    with sync_playwright() as p:
        browser = login.launch(p)
        page = browser.new_page(viewport={"width": 1500, "height": 1600})
        try:
            reason = _bulk_flow(page, ids, rules, now, shot, done, skipped)
        except Exception as e:
            logger.exception("一括承認で例外")
            reason = f"例外: {type(e).__name__}（承認済みの有無は私の承認待ちで要確認）"
        finally:
            browser.close()
    res = BatchResult(done=done, skipped=skipped, reason=reason)
    text = build_batch_notice(res, len(ids), "申請の一括承認(まとめて承認)")
    logger.info("一括(bulk)の結果: 承認=%d 対象外=%d 停止理由=%s", len(done), len(skipped), reason)
    sent = notify.send(text, dry_run=not send)
    if reason:
        return 3
    return 0 if sent else 4


def _bulk_flow(page, ids, rules, now, shot, done: list[str], skipped: list[str]) -> str:
    """問題があれば理由の文字列を返す（空なら正常）。done/skipped に結果を入れる。"""
    import job_b

    if not login.login(page, "admin"):
        return "ログイン失敗"
    job_b.dismiss_welcome_modal(page)
    ap.open_approval(page)
    if not ap.apply_filter(page):
        return "絞り込みを確認できない"
    counts = ap.read_counts(page)
    pending = ap.read_stamp_requests(page) if counts[ap.CATEGORIES[1]] else []
    todo, out = split_targets(ids, pending, rules.section_label)
    skipped += out
    logger.info("承認対象=%d 対象外=%d（私の承認待ち%d件）", len(todo), len(out), len(pending))
    if not todo:
        return ""
    target = set(todo)
    # 2. 対象の全件に機械チェック（相方は私の承認待ち＋approved.json）
    list_url = admin_timecard.daily_list_url(page)
    reqs = [r for r in pending if r.request_id in target]
    contexts, _ = collect_contexts(page, list_url, reqs)
    others = pending + approved_state.to_requests(approved_state.load(), pending)
    hits = [(r, check_request(r, others, contexts.get(r.request_id, DayContext()), rules, now)) for r in reqs]
    hits = [(r, m) for r, m in hits if m]
    if hits:
        for r, m in hits:
            logger.error("機械チェックに該当 request=%s: %s", r.request_id, m)
        return f"機械チェックに該当 {len(hits)}件（{fmt_req(hits[0][0])} ほか）。1件も承認していません"
    return press_bulk(page, pending, target, shot, done)


def press_bulk(page, pending: list[StampRequest], target: set[str], shot: str, done: list[str]) -> str:
    """機械チェック済みのtarget IDだけを、チェック→一括承認ボタン1回で承認する共通処理。
    pending は押す前に読んだ私の承認待ち。問題があれば理由の文字列を返す（空なら正常）。done に承認できたIDを入れる。"""
    # 画面を戻してチェック操作
    ap.open_approval(page)
    if not ap.apply_filter(page):
        return "絞り込みを確認できない(再表示)"
    counts_before = ap.read_counts(page)
    other_before = sum(v for k, v in counts_before.items() if k != ap.CATEGORIES[1])
    pending2 = ap.read_stamp_requests(page) if counts_before[ap.CATEGORIES[1]] else []
    if {r.request_id for r in pending2} != {r.request_id for r in pending}:
        return "機械チェック後に承認待ちの内容が変わった。1件も承認していません"
    # 3-4. 全選択は使わず対象行だけチェック→押す直前に画面のチェックを全件読み直して一致確認
    ap.set_checks(page, target)
    on_screen = set(ap.checked_ids(page))
    if on_screen != target or page.evaluate(ap.ALL_CHECKED_JS):
        logger.error("チェック不一致 画面=%d件 対象=%d件 差=%s", len(on_screen), len(target), sorted(on_screen ^ target)[:5])
        return "押す直前のチェック行が対象IDと一致しない。押していません"
    # 5. 一括承認ボタンを1回だけ
    res = ap.click_bulk_approve(page, shot)
    logger.info("一括承認ボタン押下の結果: %s", res)
    if not res["clicked"]:
        return "一括承認ボタンを特定できず押していない"
    if res["modal_text"]:
        return f"画面内のモーダルが出たため中断（未確定）: {res['modal_text']}"
    if res["dialogs"] and not all(res["accepted"]):
        return f"確認ダイアログの文言が条件に合わずキャンセル: {res['dialogs']}"
    # 6. 押した後に読み直して確認
    ap.open_approval(page)
    ap.apply_filter(page)
    counts_after = ap.read_counts(page)
    after = ap.read_stamp_requests(page) if counts_after[ap.CATEGORIES[1]] else []
    other_after = sum(v for k, v in counts_after.items() if k != ap.CATEGORIES[1])
    gone, problem = verify_after_bulk(pending, after, target, other_before, other_after)
    by_id = {r.request_id: r for r in pending}
    for i in gone:
        approved_state.record(by_id[i])
    done += gone
    return problem


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--max-pending", type=int, default=None, help="承認待ち件数の上限を手動実行時のみ上書き")
    parser.add_argument("--dump-json", default="", help="判定結果をJSONで書き出すパス")
    parser.add_argument("--approve-one", default="", metavar="申請ID", help="1件だけ承認ボタンを押して画面を確認し、止まる")
    parser.add_argument("--approve-ids-file", default="", metavar="JSON", help='{"ids": [...]} のIDを1件ずつ承認する。1件でも確認に失敗したら全体を止める')
    parser.add_argument("--bulk", action="store_true", help="--approve-ids-file と併用: チェックを入れてまとめて承認ボタンを1回押す")
    parser.add_argument("--send", action="store_true", help="通知を実送信する（未指定はログ出力のみ）")
    args = parser.parse_args()
    common.setup_logging("job_c")
    common.load_env()
    try:
        if args.approve_one:
            return approve_one(args.approve_one)
        if args.approve_ids_file:
            if args.bulk:
                return approve_bulk(args.approve_ids_file, args.send)
            return approve_ids_file(args.approve_ids_file, args.send)
        return run(args.dry_run or not args.send, args.max_pending, args.dump_json)
    except Exception:
        logger.exception("ジョブC失敗")
        return _alert("[ToT自動化] 申請承認: エラー終了。承認は行っていません", args.dry_run or not args.send)


if __name__ == "__main__":
    sys.exit(main())

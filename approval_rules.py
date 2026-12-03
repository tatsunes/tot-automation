from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field, fields
from datetime import date, datetime, time
from typing import Any

logger = logging.getLogger(__name__)

IN = "出勤"
OUT = "退勤"


@dataclass(frozen=True)
class ApprovalRules:
    section_label: str = "Reset巻"
    max_hours: float = 12.0
    min_hours: float = 4.0
    earliest_in: time = time(8, 0)
    latest_out: time = time(21, 30)
    day_off_words: tuple[str, ...] = ("公休", "シフト休")
    max_pending: int = 20

    @classmethod
    def from_config(cls, cfg: dict[str, Any]) -> ApprovalRules:
        # config.yaml の approval: セクションがあれば既定値を上書きする
        sec = cfg.get("approval") or {}
        kwargs: dict[str, Any] = {}
        for f in fields(cls):
            if f.name not in sec:
                continue
            v = sec[f.name]
            if f.name in ("earliest_in", "latest_out"):
                h, m = str(v).split(":")
                v = time(int(h), int(m))
            elif f.name == "day_off_words":
                v = tuple(v)
            kwargs[f.name] = v
        return cls(**kwargs)


@dataclass
class StampRequest:
    request_id: str
    emp_code: str
    name: str
    target_date: date
    kind: str  # 出勤 / 退勤 / その他
    req_dt: datetime | None
    stamp_section: str  # 打刻先所属
    emp_section: str  # 従業員の所属（p.specific-target_company）
    message: str
    applied_at: str
    before: str  # 申請前の値（"--"は打刻なし）
    status: str = ""
    employee_id: str = ""


@dataclass
class DayPunch:
    """管理者のタイムカードから読んだ1日分の実打刻。"""

    day: date
    schedule_text: str = ""
    punch_in: time | None = None
    punch_out: time | None = None
    rests: list[tuple[time | None, time | None]] = field(default_factory=list)
    pending_in: bool = False  # 申請中（未承認）の時刻は実打刻に含めない
    pending_out: bool = False


@dataclass
class DayContext:
    schedule_text: str = ""
    punch_in: time | None = None
    punch_out: time | None = None
    rests: list[tuple[time | None, time | None]] = field(default_factory=list)
    punches_known: bool = False
    window: dict[date, DayPunch] = field(default_factory=dict)  # 対象日±3日の実打刻


def _active(r: StampRequest) -> bool:
    return not any(w in r.status for w in ("棄却", "却下", "差戻", "差し戻し"))


def check_request(
    req: StampRequest,
    others: list[StampRequest],
    ctx: DayContext,
    rules: ApprovalRules,
    now: datetime,
) -> list[str]:
    """機械チェック。返り値が空なら問題なし、1件でもあれば保留。"""
    reasons: list[str] = []
    same_day = [o for o in others if o.request_id != req.request_id and o.emp_code == req.emp_code
                and o.target_date == req.target_date and _active(o)]

    if any(o.kind == req.kind for o in same_day):
        reasons.append("重複: 同じ人・同じ日・同じ打刻種別の申請が他にもある")
    if req.before.strip() not in ("--", "", "－"):
        reasons.append("打刻済みへの申請: 申請前の値が打刻なし(--)ではない")
    if req.kind not in (IN, OUT):
        reasons.append(f"未対応の打刻種別: {req.kind}")
    if req.stamp_section != rules.section_label:
        reasons.append(f"所属違い(打刻先): {req.stamp_section}")
    if rules.section_label not in req.emp_section:
        reasons.append(f"所属違い(従業員): {req.emp_section}")
    if not req.message.strip():
        reasons.append("申請理由なし: 申請メッセージが空")
    if req.req_dt is None:
        reasons.append("時刻の矛盾: 申請時刻を解釈できない")
    else:
        if req.req_dt.date() != req.target_date:
            reasons.append("時刻の矛盾: 申請時刻の日付が対象日と違う")
        if req.req_dt > now:
            reasons.append("時刻の矛盾: 申請時刻が未来")

    # 申請後の出勤・退勤を、実打刻と同じ人・日の他申請から組み立てる
    t_in, t_out = ctx.punch_in, ctx.punch_out
    cand = [req] + [o for o in same_day if o.req_dt is not None]
    for o in cand:
        if o.req_dt is None:
            continue
        if o.kind == IN and t_in is None:
            t_in = o.req_dt.time()
        elif o.kind == OUT and t_out is None:
            t_out = o.req_dt.time()
    if not ctx.punches_known:
        reasons.append("実打刻を取得できず、片方だけ・勤務時間を判定できない")
    elif t_in is None or t_out is None:
        reasons.append("片方だけ: 承認しても出勤・退勤が揃わない")
    else:
        if t_in >= t_out:
            reasons.append("時刻の矛盾: 出勤が退勤以上")
        else:
            hours = (datetime.combine(req.target_date, t_out) - datetime.combine(req.target_date, t_in)).seconds / 3600
            hours -= _rest_hours(ctx)
            if hours > rules.max_hours:
                reasons.append(f"勤務時間の異常: {hours:.1f}時間(上限{rules.max_hours:g})")
            elif hours < rules.min_hours:
                reasons.append(f"勤務時間の異常: {hours:.1f}時間(下限{rules.min_hours:g})")
    if req.kind == IN and req.req_dt and req.req_dt.time() < rules.earliest_in:
        reasons.append("時間帯の異常: 出勤が早すぎる")
    if req.kind == OUT and req.req_dt and req.req_dt.time() > rules.latest_out:
        reasons.append("時間帯の異常: 退勤が遅すぎる")
    # 申請していない側（実打刻 or 他の申請由来）の時刻も時間帯を確認する
    if t_in is not None and not (req.kind == IN and req.req_dt) and t_in < rules.earliest_in:
        reasons.append("時間帯の異常: 出勤が早すぎる(実打刻/他の申請)")
    if t_out is not None and not (req.kind == OUT and req.req_dt) and t_out > rules.latest_out:
        reasons.append("時間帯の異常: 退勤が遅すぎる(実打刻/他の申請)")
    if req.kind == IN and any(w in ctx.schedule_text for w in rules.day_off_words):
        reasons.append("シフトとの食い違い: 公休・シフト休の日に出勤の申請")
    return reasons


def _rest_hours(ctx: DayContext) -> float:
    """開始・終了が揃った休憩だけを合計する（片方だけの休憩は無視）。"""
    total = 0.0
    for start, end in ctx.rests:
        if start and end and start < end:
            total += (datetime.combine(date.min, end) - datetime.combine(date.min, start)).seconds / 3600
    return total


_KIND_RE = re.compile(r"\((出勤|退勤)\)")


def parse_kind(text: str) -> str:
    m = _KIND_RE.search(text)
    return m.group(1) if m else (text.strip() or "不明")

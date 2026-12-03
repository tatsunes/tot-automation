from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, time, timedelta
from enum import Enum

import jpholiday

IN = "出勤"
OUT = "退勤"


class Action(Enum):
    REQUEST = "request"
    NOTIFY = "notify"
    SKIP = "skip"


@dataclass(frozen=True)
class DayRecord:
    day: date
    has_error: bool
    clock_in: time | None = None
    clock_out: time | None = None
    pending_in: bool = False
    pending_out: bool = False
    is_day_off: bool = False


@dataclass(frozen=True)
class Decision:
    day: date
    action: Action
    requests: list[tuple[str, time]] = field(default_factory=list)
    reason: str = ""


@dataclass(frozen=True)
class Rules:
    clock_in: time = time(9, 20)
    weekday_out: time = time(20, 0)
    holiday_out: time = time(18, 30)


def is_holiday_type(d: date) -> bool:
    return d.weekday() == 6 or jpholiday.is_holiday(d)


def target_period(today: date) -> tuple[date, date]:
    # 前月1日〜昨日
    first_this = today.replace(day=1)
    first_prev = (first_this - timedelta(days=1)).replace(day=1)
    return first_prev, today - timedelta(days=1)


def decide(rec: DayRecord, rules: Rules = Rules()) -> Decision:
    d = rec.day
    if not rec.has_error:
        return Decision(d, Action.SKIP, reason="エラーなし")

    has_in = rec.clock_in is not None
    has_out = rec.clock_out is not None

    if rec.is_day_off and (has_in or has_out):
        return Decision(d, Action.NOTIFY, reason="公休・シフト休なのに打刻あり")
    if rec.is_day_off:
        return Decision(d, Action.SKIP, reason="公休・シフト休で打刻なし")

    need_in = not has_in and not rec.pending_in
    need_out = not has_out and not rec.pending_out
    if has_in and has_out:
        return Decision(d, Action.NOTIFY, reason="出退勤とも打刻済みだがエラー（休憩等）")

    out_time = rules.holiday_out if is_holiday_type(d) else rules.weekday_out

    if not need_in and not need_out:
        return Decision(d, Action.SKIP, reason="申請中のためスキップ")

    if need_out and has_in and out_time <= rec.clock_in:
        return Decision(d, Action.NOTIFY, reason=f"出勤{rec.clock_in:%H:%M}が退勤予定{out_time:%H:%M}以降")
    if need_in and has_out and rules.clock_in >= rec.clock_out:
        return Decision(d, Action.NOTIFY, reason=f"退勤{rec.clock_out:%H:%M}が出勤予定{rules.clock_in:%H:%M}以前")

    requests: list[tuple[str, time]] = []
    if need_in:
        requests.append((IN, rules.clock_in))
    if need_out:
        requests.append((OUT, out_time))
    return Decision(d, Action.REQUEST, requests=requests)


def decide_period(records: list[DayRecord], today: date, rules: Rules = Rules()) -> list[Decision]:
    start, end = target_period(today)
    return [decide(r, rules) for r in sorted(records, key=lambda r: r.day) if start <= r.day <= end]


def select_candidates(
    records: list[DayRecord], today: date, submitted_state: dict[str, str]
) -> list[DayRecord]:
    # タイムカードでエラー判定の日 + 公休でなく打刻が欠け、申請中でも申請済みでもない日
    start, end = target_period(today)

    def missing(r: DayRecord) -> bool:
        if r.is_day_off:
            return False
        need_in = (
            r.clock_in is None
            and not r.pending_in
            and f"{r.day:%Y-%m-%d}:{IN}" not in submitted_state
        )
        need_out = (
            r.clock_out is None
            and not r.pending_out
            and f"{r.day:%Y-%m-%d}:{OUT}" not in submitted_state
        )
        return need_in or need_out

    return [
        r
        for r in sorted(records, key=lambda r: r.day)
        if start <= r.day <= end and (r.has_error or missing(r))
    ]

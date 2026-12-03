from __future__ import annotations

import logging
import re
from datetime import date, time
from typing import Any

import timecard
from approval_rules import DayContext, DayPunch
from playwright.sync_api import Page

logger = logging.getLogger(__name__)

# 管理者の日別一覧 → 従業員の「タイムカード」ボタン → 月別個人タイムカード（読み取りのみ）
READ_ADMIN_ROWS_JS = """() => {
  const tx = (e) => e ? e.textContent.replace(/\\s+/g, ' ').trim() : '';
  const cell = (td) => {
    if (!td) return {signs: [], text: ''};
    const c = td.cloneNode(true);
    c.querySelectorAll('.specific-record_additional_info').forEach(e => e.remove());
    const signs = [...c.querySelectorAll('[class*="record_sign"]')].map(e => tx(e));
    c.querySelectorAll('[class*="record_sign"]').forEach(e => e.remove());
    return {signs: signs, text: tx(c)};
  };
  const rows = [...document.querySelectorAll('tr')].filter(r => r.querySelector('td.start_end_timerecord'));
  return rows.map(r => {
    const day = r.querySelector('td.htBlock-scrollTable_day');
    const se = [...r.querySelectorAll('td.start_end_timerecord')].map(cell);
    const rest = [...r.querySelectorAll('td.rest_timerecord')].map(cell);
    return {
      date: day ? tx(day) : '',
      schedule: tx(r.querySelector('td.schedule')),
      inn: se[0] || {signs: [], text: ''},
      out: se[1] || {signs: [], text: ''},
      rest_start: rest[0] || {signs: [], text: ''},
      rest_end: rest[1] || {signs: [], text: ''},
    };
  });
}"""

_DATE_RE = re.compile(r"(\d{1,2})/(\d{1,2})")
_TIME_RE = re.compile(r"(\d{1,2}):(\d{2})")


def _times(text: str) -> list[time]:
    return [time(int(h), int(m)) for h, m in _TIME_RE.findall(text) if int(h) < 24 and int(m) < 60]


def _first_time(cell: dict[str, Any]) -> tuple[time | None, bool]:
    """(時刻, 申請中か)。申請中("申")の時刻は実打刻として扱わない。"""
    ts = _times(cell.get("text", ""))
    pending = any("申" in s for s in cell.get("signs", []))
    return (None if pending or not ts else ts[0], pending and bool(ts))


def parse_admin_row(raw: dict[str, Any], year: int) -> DayPunch | None:
    m = _DATE_RE.search(raw.get("date", ""))
    if not m:
        return None
    try:
        day = date(year, int(m.group(1)), int(m.group(2)))
    except ValueError:
        return None
    t_in, p_in = _first_time(raw["inn"])
    t_out, p_out = _first_time(raw["out"])
    starts, ends = _times(raw["rest_start"]["text"]), _times(raw["rest_end"]["text"])
    rests = [
        (starts[i] if i < len(starts) else None, ends[i] if i < len(ends) else None)
        for i in range(max(len(starts), len(ends)))
    ]
    return DayPunch(
        day=day, schedule_text=raw.get("schedule", ""), punch_in=t_in, punch_out=t_out,
        rests=rests, pending_in=p_in, pending_out=p_out,
    )


def read_month_punches(page: Page) -> dict[date, DayPunch]:
    """表示中の月別個人タイムカードから日ごとの実打刻を読む。"""
    page.wait_for_selector("td.start_end_timerecord", timeout=30000)
    year, month = timecard.displayed_month(page)
    out: dict[date, DayPunch] = {}
    for raw in page.evaluate(READ_ADMIN_ROWS_JS):
        rec = parse_admin_row(raw, year)
        if rec and rec.day.month == month:
            out[rec.day] = rec
    return out


def daily_list_url(page: Page) -> str:
    page.locator("text=全メニュー").first.click()
    page.wait_for_timeout(800)
    return page.locator("a[href*='daily_working_list']").first.evaluate("e=>e.href")


def read_employee_punches(
    page: Page, list_url: str, employee_id: str, days: set[date]
) -> dict[date, DayPunch] | None:
    """日別一覧から従業員の個人タイムカードを開き、必要な日の実打刻を返す。失敗時は None。"""
    try:
        page.goto(list_url)
        page.wait_for_load_state("networkidle")
        page.select_option("select[name=display_limit]", "500")
        page.locator("#display_button").click()
        page.wait_for_load_state("networkidle")
        btn = page.locator(f"#button_2_{employee_id}")
        if btn.count() != 1:
            logger.error("日別一覧に従業員のタイムカードボタンが見つからない（件数=%d）", btn.count())
            return None
        btn.click()
        page.wait_for_load_state("networkidle")
        result: dict[date, DayPunch] = {}
        for ym in sorted({(d.year, d.month) for d in days}):
            timecard.goto_month(page, *ym)
            result.update(read_month_punches(page))
        return result
    except Exception:
        logger.exception("実打刻の取得失敗 employee_id=%s", employee_id)
        return None


def build_context(punches: dict[date, DayPunch] | None, day: date, window_days: list[date]) -> DayContext:
    """実打刻が取れなかった（None・対象日の行なし）ときは punches_known=False のまま。"""
    if not punches or day not in punches:
        return DayContext()
    p = punches[day]
    return DayContext(
        schedule_text=p.schedule_text, punch_in=p.punch_in, punch_out=p.punch_out, rests=p.rests,
        punches_known=True, window={d: punches[d] for d in window_days if d in punches},
    )

from __future__ import annotations

import logging
import re
from datetime import date, time
from typing import Any

from playwright.sync_api import Page
from punch_rules import DayRecord

logger = logging.getLogger(__name__)

ROW_SELECTOR = "tr:has(select.htBlock-selectOther), tr:has(td.start_end_timerecord)"

# 日別テーブルの各行から必要な値だけを取り出す（打刻セルの位置情報テキストは除外）
READ_ROWS_JS = """() => {
  const isRow = (r) => r.querySelector('select.htBlock-selectOther') || r.querySelector('td.start_end_timerecord');
  const first = [...document.querySelectorAll('tr')].find(isRow);
  if (!first) return null;
  const table = first.closest('table');
  const cellInfo = (td) => {
    if (!td) return {sign: '', text: ''};
    const c = td.cloneNode(true);
    c.querySelectorAll('.specific-record_additional_info').forEach(e => e.remove());
    const signEl = c.querySelector('[class*="record_sign"], .specific-requested');
    const sign = signEl ? signEl.textContent.trim() : '';
    if (signEl) signEl.remove();
    return {sign: sign, text: c.textContent.replace(/\\s+/g, ' ').trim()};
  };
  const isPink = (bg) => /rgb\\(252, 175, 183\\)|rgb\\(255, 214, 218\\)|rgb\\(255, 237, 239\\)/.test(bg);
  const rows = [...table.querySelectorAll('tr')].filter(isRow);
  return rows.map(r => {
    const tds = [...r.children];
    const byCls = (name) => tds.filter(td => td.classList.contains(name));
    const rec = byCls('start_end_timerecord');
    const dayTd = r.querySelector('td.htBlock-scrollTable_day');
    const markup = r.outerHTML;
    const realError = !!r.querySelector('img.specific-status_close, [title="エラー勤務です。"]')
      || tds.some(td => td.classList.contains('specific-uncomplete'));
    const error = realError || /warn|alart_icon_error|⚠|⚠/i.test(markup.replace(/<option[\\s\\S]*?<\\/option>/g, ''))
      || tds.some(td => isPink(getComputedStyle(td).backgroundColor))
      || isPink(getComputedStyle(r).backgroundColor);
    return {
      date: dayTd ? dayTd.textContent.replace(/\\s+/g, '') : '',
      schedule: byCls('schedule')[0] ? byCls('schedule')[0].textContent.replace(/\\s+/g, ' ').trim() : '',
      in: cellInfo(rec[0]),
      out: cellInfo(rec[1]),
      error: error,
    };
  });
}"""

_DATE_RE = re.compile(r"(\d{1,2})/(\d{1,2})")
_TIME_RE = re.compile(r"(\d{1,2}):(\d{2})")
DAY_OFF_WORDS = ("公休", "シフト休")


def _parse_time(text: str) -> time | None:
    m = _TIME_RE.search(text)
    return time(int(m.group(1)), int(m.group(2))) if m else None


def parse_row(raw: dict[str, Any], year: int) -> DayRecord | None:
    m = _DATE_RE.search(raw.get("date", ""))
    if not m:
        return None
    day = date(year, int(m.group(1)), int(m.group(2)))
    result: dict[str, Any] = {}
    for key in ("in", "out"):
        cell = raw[key]
        t = _parse_time(cell["text"])
        pending = "申" in cell["sign"]
        # 申請中の時刻は実打刻ではないので打刻なし扱いにし、pendingで二重申請を防ぐ
        result[key] = (None if pending else t, pending)
    schedule = raw.get("schedule", "")
    return DayRecord(
        day=day,
        has_error=bool(raw["error"]),
        clock_in=result["in"][0],
        clock_out=result["out"][0],
        pending_in=result["in"][1],
        pending_out=result["out"][1],
        is_day_off=any(w in schedule for w in DAY_OFF_WORDS),
    )


def displayed_month(page: Page) -> tuple[int, int]:
    return int(page.locator("#year").input_value()), int(
        page.locator("#month").input_value()
    )


def goto_month(page: Page, year: int, month: int) -> None:
    # 前月/翌月ボタンで目的の月まで移動する（最大3回）
    for _ in range(3):
        cur = displayed_month(page)
        if cur == (year, month):
            return
        btn = "#before_month" if cur > (year, month) else "#next_month"
        with page.expect_navigation(timeout=30000):
            page.locator(btn).evaluate("e => e.click()")
        page.wait_for_load_state("networkidle", timeout=30000)
    if displayed_month(page) != (year, month):
        raise RuntimeError(f"{year}/{month} のタイムカードへ移動できない")


def read_month(page: Page) -> list[DayRecord]:
    page.wait_for_selector(ROW_SELECTOR, timeout=30000)
    raws = page.evaluate(READ_ROWS_JS)
    if not raws:
        raise RuntimeError("タイムカードの日別行が読めない")
    year, month = displayed_month(page)
    records = []
    for raw in raws:
        rec = parse_row(raw, year)
        if rec is None or rec.day.month != month:
            logger.warning("日付を解釈できない行をスキップ: %s", raw.get("date"))
            continue
        records.append(rec)
    logger.info(
        "%d/%d の行数=%d エラー行=%d",
        year,
        month,
        len(records),
        sum(r.has_error for r in records),
    )
    return records

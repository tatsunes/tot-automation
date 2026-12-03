from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta

from playwright.sync_api import Page

from approval_rules import DayContext, StampRequest, parse_kind

logger = logging.getLogger(__name__)

TAB_PENDING = "私の承認待ち"
TAB_FINISHED = "確定済み"
SECTION_LABEL = "0058 Reset巻"
CATEGORIES = ("スケジュール / 休暇申請", "打刻申請", "従業員申請", "時間外勤務申請")
TABLE = "#request_timerecord_table_area"

READ_ROWS_JS = """() => {
  const t = document.querySelector('#request_timerecord_table_area');
  if (!t) return [];
  const tx = (e) => e ? e.textContent.replace(/\\s+/g, ' ').trim() : '';
  return [...t.querySelectorAll('tbody tr')].map(r => {
    const html = r.outerHTML;
    const flag = r.querySelector('input.approve_target');
    const idm = (flag && flag.id.match(/approve_flag_(\\d+)/)) || html.match(/selected_request_id=(\\d+)/);
    const target = r.querySelector('td.specific-target');
    const ps = target ? [...target.querySelectorAll('p')] : [];
    const affi = target ? target.querySelector('p.specific-target_affi') : null;
    const labels = {};
    r.querySelectorAll('.htBlock-simpleList label').forEach(l => {
      labels[tx(l).replace(/[:：]/g, '')] = tx(l.nextElementSibling);
    });
    const status = r.querySelector('td.htBlock-requestTable_mainRow p.specific-target_name');
    const act = r.querySelector('input[name=action_id][onclick]');
    const oc = act ? act.getAttribute('onclick') : html;
    const emp = oc.match(/employee_id=(\\d+)/);
    const day = r.querySelector('td.specific-date');
    return {
      request_id: idm ? idm[1] : '',
      status: tx(status),
      date: day ? tx(day.querySelector('span')) + '/' + tx(day.querySelector('.specific-date_day')) : '',
      code: ps.length ? tx(ps[0]) : '',
      name: tx(target ? target.querySelector('p.specific-target_name') : null),
      company: tx(target ? target.querySelector('p.specific-target_company') : null),
      affi: affi && affi.nextElementSibling ? tx(affi.nextElementSibling) : '',
      upper: tx(r.querySelector('.specific-schedule_upper')),
      labels: labels,
      employee_id: emp ? emp[1] : '',
    };
  });
}"""


def open_approval(page: Page) -> None:
    page.locator("text=全メニュー").first.click()
    page.wait_for_timeout(800)
    page.goto(page.locator("a:has-text('申請承認')").first.evaluate("e=>e.href"))
    page.wait_for_load_state("networkidle")


def apply_filter(page: Page) -> bool:
    """0058 Reset巻で絞り込む。絞り込みが効いたと確認できたときだけ True。"""
    page.select_option("select[name=selected_section_id]", label=SECTION_LABEL)
    page.select_option("select[name=request_date_type]", index=0)
    page.locator("#display_button").click()
    page.wait_for_load_state("networkidle")
    return filter_effective(page)


def filter_effective(page: Page) -> bool:
    sel = page.evaluate(
        "()=>{const s=document.querySelector('select[name=selected_section_id]');"
        "return s?s.options[s.selectedIndex].text.trim():''}"
    )
    ok = sel == SECTION_LABEL and "はじめに従業員の表示条件" not in page.inner_text("body")
    if not ok:
        logger.error("絞り込みを確認できない: 選択中=%r", sel)
    return ok


def switch_tab(page: Page, name: str) -> None:
    if name != TAB_PENDING:
        page.locator(f"a:has-text('{name}')").first.click()
        page.wait_for_load_state("networkidle")


def read_counts(page: Page) -> dict[str, int]:
    text = page.inner_text("body")
    out: dict[str, int] = {}
    for cat in CATEGORIES:
        m = re.search(re.escape(cat) + r"\s*(なし|あり（(\d+)件）)", text)
        if not m:
            raise RuntimeError(f"件数表示を読めない: {cat}")
        out[cat] = int(m.group(2)) if m.group(2) else 0
    return out


def read_stamp_requests(page: Page) -> list[StampRequest]:
    if page.locator("label.specific-blockPanel_title:has-text('打刻申請')").count():
        page.locator("label.specific-blockPanel_title:has-text('打刻申請')").first.click()
        page.wait_for_timeout(800)
    rows = page.evaluate(READ_ROWS_JS)
    reqs: list[StampRequest] = []
    for r in rows:
        reqs.append(parse_row(r))
    return reqs


def parse_row(r: dict) -> StampRequest:
    lab = r["labels"]
    m = re.search(r"(\d{4})/(\d{1,2})/(\d{1,2}).*?(\d{1,2}):(\d{2})", r["upper"])
    req_dt = datetime(*map(int, m.groups())) if m else None
    dm = re.match(r"(\d{4})/(\d{1,2})/(\d{1,2})", r["date"])
    target = date(*map(int, dm.groups())) if dm else (req_dt.date() if req_dt else date.min)
    code = re.search(r"\d+", r["code"])
    return StampRequest(
        request_id=r["request_id"],
        emp_code=code.group(0) if code else r["code"],
        name=r["name"],
        target_date=target,
        kind=parse_kind(r["upper"]),
        req_dt=req_dt,
        stamp_section=re.sub(r"^\d+\s*", "", r["affi"]).strip(),
        emp_section=r["company"],
        message=lab.get("申請メッセージ", ""),
        applied_at=lab.get("申請日時", ""),
        before=lab.get("申請前", ""),
        status=r["status"],
        employee_id=r["employee_id"],
    )


def read_day_context(page: Page, base_url: str, employee_id: str, day: date) -> DayContext:
    """管理者の日別ポップアップ（読み取り専用）からスケジュール・実打刻を取る。取れなければ punches_known=False。"""
    if not employee_id:
        return DayContext()
    url = (
        f"{base_url}?page_id=/working/daily_working_list&action_id=1&employee_id={employee_id}"
        f"&working_date={day:%Y%m%d}&date_selection_type=1&year={day.year}&month={day.month:02d}"
        f"&day={day.day:02d}&unable_edit=1&disable_check_point=1&disable_menu=1&show_only=1"
    )
    try:
        page.goto(url)
        page.wait_for_load_state("networkidle")
        sched = page.evaluate(
            "()=>{const s=document.querySelector('select[name=schedule_pattern_id]');"
            "return s?s.options[s.selectedIndex].text.trim():null}"
        )
        if sched is None:
            return DayContext()
        # 実打刻の取得は未確認（ポップアップはスケジュール編集のみ）。判定不能として扱う
        return DayContext(schedule_text=sched, punches_known=False)
    except Exception:
        logger.exception("日別データの取得失敗 employee_id=%s %s", employee_id, day)
        return DayContext()


def context_window(day: date, n: int = 3) -> list[date]:
    return [day + timedelta(days=i) for i in range(-n, n + 1)]

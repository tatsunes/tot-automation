from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta

from playwright.sync_api import Page

from approval_rules import StampRequest, parse_kind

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


def context_window(day: date, n: int = 3) -> list[date]:
    return [day + timedelta(days=i) for i in range(-n, n + 1)]


ROW_INFO_JS = """(rid) => {
  const f = document.querySelector('#approve_flag_' + rid);
  const row = f ? f.closest('tr') : null;
  if (!row) return null;
  return [...row.querySelectorAll('button, input[type=button], input[type=submit], a.btn, a[class*=button]')].map(e => ({
    tag: e.tagName, id: e.id || '', name: e.getAttribute('name') || '',
    text: (e.value || e.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 30),
  }));
}"""


def find_approve_button(page: Page, request_id: str):
    """対象行の個別承認ボタン approve_<ID> を返す。ちょうど1つに特定できなければ None（押さない）。"""
    info = page.evaluate(ROW_INFO_JS, request_id)
    logger.info("行内のボタン候補 request=%s: %s", request_id, info)
    if info is None:
        return None
    loc = page.locator(f'{TABLE} [id="approve_{request_id}-request_timerecord"]')
    if loc.count() != 1:
        logger.error("approve_%s を1つに特定できない(count=%d)。押さずに中止", request_id, loc.count())
        return None
    return loc.first


def click_approve_one(page: Page, request_id: str, shot_prefix: str) -> dict[str, str]:
    """承認ボタンを1回だけ押し、直後の画面（ダイアログ・モーダル）を記録して止まる。追加の操作はしない。"""
    result = {"clicked": "no", "dialog": "", "modal_text": ""}
    btn = find_approve_button(page, request_id)
    if btn is None:
        return result
    dialogs: list[str] = []

    def on_dialog(d) -> None:
        # ネイティブの確認ダイアログは中身を記録してキャンセル側で閉じる（確定させない）
        dialogs.append(f"{d.type}: {d.message}")
        d.dismiss()

    page.once("dialog", on_dialog)
    page.screenshot(path=f"{shot_prefix}_before.png")
    btn.click()
    result["clicked"] = "yes"
    page.wait_for_timeout(1500)
    page.screenshot(path=f"{shot_prefix}_after.png")
    result["dialog"] = " | ".join(dialogs)
    modal = page.locator(".modal:visible, [role=dialog]:visible, .ui-dialog:visible")
    if modal.count():
        result["modal_text"] = re.sub(r"\s+", " ", modal.first.inner_text())[:300]
    return result


CHECKED_JS = "()=>[...document.querySelectorAll('input.approve_target:checked')].map(x=>x.id.replace('approve_flag_',''))"
ALL_CHECKED_JS = "()=>[...document.querySelectorAll('input.checkbox_approve_all:checked')].length"
APPROVE_WORDS = ("承認",)
REJECT_WORDS = ("棄却", "却下", "差し戻し", "差戻")


def checked_ids(page: Page) -> list[str]:
    return page.evaluate(CHECKED_JS)


def set_checks(page: Page, ids: set[str]) -> None:
    """全選択チェックは使わず、いったん全行のチェックを外してから対象IDの行だけ入れる（チェックは label[for] で操作）。"""
    for rid in checked_ids(page):
        page.locator(f'label[for="approve_flag_{rid}"]').first.click()
    for rid in sorted(ids):
        page.locator(f'label[for="approve_flag_{rid}"]').first.click()


def dialog_decision(message: str) -> bool:
    """確認ダイアログにOKしてよいか。「承認」を含み、棄却・却下・差し戻しを含まないときだけ True。"""
    return any(w in message for w in APPROVE_WORDS) and not any(w in message for w in REJECT_WORDS)


def click_bulk_approve(page: Page, shot_prefix: str) -> dict[str, object]:
    """一括承認ボタン(approve_0-request_timerecord)を1回だけ押す。ダイアログは文言を記録し、条件を満たすときだけOK。"""
    result: dict[str, object] = {"clicked": False, "dialogs": [], "accepted": [], "modal_text": ""}
    btn = page.locator('[id="approve_0-request_timerecord"]:visible')
    if btn.count() != 1:
        logger.error("一括承認ボタンを1つに特定できない(count=%d)。押さない", btn.count())
        return result
    msgs: list[str] = result["dialogs"]  # type: ignore[assignment]
    acc: list[bool] = result["accepted"]  # type: ignore[assignment]

    def on_dialog(d) -> None:
        msgs.append(f"{d.type}: {d.message}")
        ok = dialog_decision(d.message)
        acc.append(ok)
        d.accept() if ok else d.dismiss()

    page.on("dialog", on_dialog)
    try:
        page.screenshot(path=f"{shot_prefix}_before.png", full_page=True)
        btn.first.click()
        result["clicked"] = True
        page.wait_for_timeout(3000)
        page.wait_for_load_state("networkidle")
        page.screenshot(path=f"{shot_prefix}_after.png", full_page=True)
        modal = page.locator(".modal:visible, [role=dialog]:visible, .ui-dialog:visible")
        if modal.count():
            result["modal_text"] = re.sub(r"\s+", " ", modal.first.inner_text())[:300]
    finally:
        page.remove_listener("dialog", on_dialog)
    return result

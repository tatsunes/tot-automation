import pytest
from playwright.sync_api import sync_playwright

import timecard

ROW = """<table><tr class="{rcls}">
<td class="htBlock-scrollTable_day" {title}>{img}12/1(月)</td>
<td class="schedule {ucls}">10:00-19:00<select class="htBlock-selectOther"><option>x</option></select></td>
<td class="start_end_timerecord {ucls}">{in_}</td>
<td class="start_end_timerecord {ucls}">{out}</td></tr></table>"""


def _rows(html: str) -> list[dict]:
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page()
        pg.set_content(html)
        r = pg.evaluate(timecard.READ_ROWS_JS)
        b.close()
    return r


@pytest.fixture(scope="module")
def _skip_if_no_browser():
    try:
        with sync_playwright() as p:
            p.chromium.launch().close()
    except Exception:
        pytest.skip("chromium が使えない")


def test_error_row_real_dom(_skip_if_no_browser):
    html = ROW.format(
        rcls="", title="title='エラー勤務です。'",
        img='<img class="specific-status_close" alt="エラー">', ucls="specific-uncomplete",
        in_='<span class="specific-requested">[申]</span>', out="",
    )
    r = _rows(html)[0]
    assert r["error"] is True
    assert "申" in r["in"]["sign"]
    rec = timecard.parse_row(r, 2026)
    assert rec and rec.has_error and rec.pending_in and not rec.pending_out


def test_normal_row(_skip_if_no_browser):
    html = ROW.format(
        rcls="", title="", img="", ucls="",
        in_='<span class="specific-normal_record_sign">●</span>10:00',
        out='<span class="specific-normal_record_sign">●</span>19:00',
    )
    r = _rows(html)[0]
    assert r["error"] is False
    rec = timecard.parse_row(r, 2026)
    assert rec and not rec.has_error and not rec.pending_in and rec.clock_in is not None

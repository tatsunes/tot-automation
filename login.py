from __future__ import annotations

import argparse
import logging
import os
import sys

from playwright.sync_api import Browser, Page, Playwright, sync_playwright

import common

logger = logging.getLogger(__name__)

# ログイン画面の実調査前なので、input名は候補を順に探す（調査後に確定させる）
ID_SELECTORS = ["input[name='login_id']", "input[name='user_id']", "input[name='id']", "input[type='text']"]
PW_SELECTORS = ["input[type='password']"]
COMPANY_SELECTORS = ["input[name='company_code']", "input[name='company_id']"]
SUBMIT_SELECTORS = ["#login_button", "button[type='submit']", "input[type='submit']", "button:has-text('ログイン')"]

ROLES = {
    "admin": ("TOT_ADMIN_LOGIN_URL", "TOT_ADMIN_ID", "TOT_ADMIN_PASSWORD"),
    "employee": ("TOT_EMPLOYEE_LOGIN_URL", "TOT_EMPLOYEE_ID", "TOT_EMPLOYEE_PASSWORD"),
}


def _first(page: Page, selectors: list[str]):
    for s in selectors:
        loc = page.locator(s)
        if loc.count() > 0:
            return loc.first
    return None


def launch(p: Playwright) -> Browser:
    return p.chromium.launch(headless=True)


def describe_form(page: Page) -> list[dict[str, str | None]]:
    # 認証情報を入れずにフォーム構成だけ取得する
    return [
        {"name": i.get_attribute("name"), "type": i.get_attribute("type"), "id": i.get_attribute("id")}
        for i in page.locator("input, button").all()
    ]


def login(page: Page, role: str, dry_run: bool = False) -> bool:
    url_key, id_key, pw_key = ROLES[role]
    url, uid, pw = os.getenv(url_key), os.getenv(id_key), os.getenv(pw_key)
    company = os.getenv("TOT_COMPANY_CODE", "")
    if not (url and uid and pw):
        logger.error("%s: .env の %s/%s/%s が未記入", role, url_key, id_key, pw_key)
        return False
    try:
        page.goto(url, timeout=30000)
        if company:
            box = _first(page, COMPANY_SELECTORS)
            if box is None:
                raise RuntimeError("企業コード欄が見つからない")
            box.fill(company)
        id_box, pw_box = _first(page, ID_SELECTORS), _first(page, PW_SELECTORS)
        if id_box is None or pw_box is None:
            raise RuntimeError("ID/パスワード欄が見つからない")
        id_box.fill(uid)
        pw_box.fill(pw)
        if dry_run:
            logger.info("[dry-run] %s: 入力まで実施、ログインボタンは押さない", role)
            return True
        btn = _first(page, SUBMIT_SELECTORS)
        if btn is None:
            raise RuntimeError("ログインボタンが見つからない")
        btn.click()
        page.wait_for_load_state("networkidle", timeout=30000)
        logger.info("%s: ログイン後URL=%s", role, page.url.split("?")[0])
        return True
    except Exception:
        logger.exception("%s: ログイン失敗", role)
        try:
            page.screenshot(path=str(common.screenshot_path(f"login_fail_{role}")))
        except Exception:
            logger.exception("スクショ保存失敗")
        return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--role", choices=list(ROLES), required=True)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--inspect", action="store_true", help="認証なしでフォーム構成を表示")
    args = ap.parse_args()
    common.setup_logging("login")
    common.load_env()
    with sync_playwright() as p:
        browser = launch(p)
        page = browser.new_page()
        try:
            if args.inspect:
                url = os.getenv(ROLES[args.role][0])
                if not url:
                    logger.error("ログインURLが未記入")
                    return 1
                page.goto(url, timeout=30000)
                logger.info("到達URL=%s title=%s", page.url, page.title())
                for item in describe_form(page):
                    logger.info("フォーム要素: %s", item)
                page.screenshot(path=str(common.screenshot_path(f"inspect_{args.role}")))
                return 0
            return 0 if login(page, args.role, args.dry_run) else 1
        finally:
            browser.close()


if __name__ == "__main__":
    sys.exit(main())

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import timedelta
from pathlib import Path

import requests
from dotenv import dotenv_values

import common

LW_DIR = "/home/ubuntu/projects/scheduled_tasks/lineworks_sender"
LW_ENV_FILE = Path("/home/ubuntu/projects/docker-infra/secrets/lineworks.env")
TOKEN_CACHE = common.BASE_DIR / ".lw_token_cache.json"
API_BASE_URL = "https://www.worksapis.com/v1.0"
TIMEOUT_SEC = 10

logger = logging.getLogger(__name__)


def _get_token(env: dict[str, str | None]) -> str:
    sys.path.insert(0, LW_DIR)
    from lineworks_client import get_access_token

    key = Path(env["LW_PRIVATE_KEY_PATH"] or "").read_text(encoding="utf-8")
    return get_access_token(
        env["LW_CLIENT_ID"] or "",
        env["LW_CLIENT_SECRET"] or "",
        env["LW_SERVICE_ACCOUNT_ID"] or "",
        key,
        TOKEN_CACHE,
    )


def send(text: str, dry_run: bool = False) -> bool:
    user_id = common.load_config()["notify"]["user_id"]
    if dry_run:
        logger.info("[dry-run] 送信先userId=%s 本文:\n%s", user_id, text)
        return True
    try:
        env = dotenv_values(LW_ENV_FILE)
        token = _get_token(env)
        url = f"{API_BASE_URL}/bots/{env['LW_BOT_ID']}/users/{user_id}/messages"
        res = requests.post(
            url,
            data=json.dumps({"content": {"type": "text", "text": text}}, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
            timeout=TIMEOUT_SEC,
        )
        res.raise_for_status()
        logger.info("通知送信成功 status=%s", res.status_code)
        return True
    except Exception:
        logger.exception("通知送信失敗")
        return False


def _post(content: dict, user_id: str) -> None:
    env = dotenv_values(LW_ENV_FILE)
    token = _get_token(env)
    url = f"{API_BASE_URL}/bots/{env['LW_BOT_ID']}/users/{user_id}/messages"
    res = requests.post(
        url,
        data=json.dumps({"content": content}, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        timeout=TIMEOUT_SEC,
    )
    res.raise_for_status()


def build_button_content(text: str, buttons: list[tuple[str, str]]) -> dict:
    # button_template ではpostbackアクションが使えないため、messageアクション+postbackプロパティで送る
    # （label最大20字・postback最大1000字・ボタン最大10個。押すとlabelがトークに発言される）
    return {
        "type": "button_template",
        "contentText": text,
        "actions": [
            {"type": "message", "label": label[:20], "postback": postback}
            for label, postback in buttons
        ],
    }


def send_buttons(text: str, buttons: list[tuple[str, str]], dry_run: bool = False) -> bool:
    user_id = common.load_config()["notify"]["user_id"]
    content = build_button_content(text, buttons)
    if dry_run:
        logger.info("[dry-run] 送信先userId=%s ボタン付き本文:\n%s\nボタン=%s", user_id, text, [b[0] for b in buttons])
        return True
    try:
        _post(content, user_id)
        logger.info("ボタン付き通知送信成功")
        return True
    except Exception:
        logger.exception("ボタン付き通知送信失敗")
        return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--test-button", action="store_true", help="ボタン受信の動作確認用（転記とは無関係）")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--message", default="[ToT自動化] 通知テストです")
    args = ap.parse_args()
    common.setup_logging("notify")
    if args.test_button:
        import proposals

        token = "dry-run-token" if args.dry_run else proposals.create(
            0, 0, [], kind="test", expire=timedelta(minutes=30)
        )
        ok = send_buttons("ボタンの動作テストです", [("テストOK", f"tot:test:{token}")], args.dry_run)
        return 0 if ok else 1
    if not args.test:
        logger.error("--test か --test-button を指定してください")
        return 1
    return 0 if send(args.message, args.dry_run) else 1


if __name__ == "__main__":
    sys.exit(main())

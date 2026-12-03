from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from dotenv import dotenv_values

import common
import notify
import proposals

logger = logging.getLogger(__name__)

BOT_ENV_FILE = Path(
    os.environ.get("TOT_BOT_ENV", "/home/ubuntu/projects/docker-infra/secrets/tot_bot.env")
)
HOST = "127.0.0.1"
PORT = int(os.environ.get("TOT_CALLBACK_PORT", "8511"))
MAX_BODY = 64 * 1024
RUN_SH = common.BASE_DIR / "run.sh"
LOCK_FILE = "/tmp/tot.lock"
PAYLOAD_RE = re.compile(r"tot:(ok|no|test):([A-Za-z0-9_-]+)")


def load_secrets() -> tuple[str, str] | None:
    # 毎回読む（ファイル配置後の再起動を不要にする）
    env = dotenv_values(BOT_ENV_FILE) if BOT_ENV_FILE.exists() else {}
    secret, token = env.get("LW_BOT_SECRET"), env.get("TOT_CALLBACK_TOKEN")
    return (secret, token) if secret and token else None


def verify_signature(secret: str, body: bytes, signature: str) -> bool:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()
    return hmac.compare_digest(base64.b64encode(digest).decode("ascii"), signature or "")


def extract_payload(event: dict[str, Any]) -> str:
    # postbackイベントは data、messageアクション(ボタンテンプレート)は content.postback で届く
    if event.get("type") == "postback":
        return str(event.get("data") or "")
    content = event.get("content") or {}
    return str(content.get("postback") or "")


def describe_shape(event: dict[str, Any]) -> str:
    # 受け取ったリクエストの形だけを返す（本文・ID・秘密値は含めない）
    content = event.get("content") or {}
    if event.get("type") == "postback":
        where = "postbackイベント(data)"
    elif content.get("postback"):
        where = "message.postback"
    else:
        where = "postbackなし"
    return f"type={event.get('type')} content.type={content.get('type')} postbackの場所={where} keys={sorted(event)}"


def start_transcription(year: int, month: int, token: str) -> None:
    # 二重起動防止は flock、LINE WORKSの待ち時間内に返すため裏で起動する
    cmd = ["flock", "-w", "900", LOCK_FILE, str(RUN_SH), "shift", "--month", f"{year}-{month:02d}", "--proposal", token]
    log = open(common.LOG_DIR / "cron.log", "ab")
    subprocess.Popen(cmd, stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True)


def handle_event(event: dict[str, Any]) -> None:
    user_id = common.load_config()["notify"]["user_id"]
    if (event.get("source") or {}).get("userId") != user_id:
        logger.warning("許可外のuserIdからのイベントを無視")
        return
    logger.info("受信イベントの形: %s", describe_shape(event))
    m = PAYLOAD_RE.fullmatch(extract_payload(event))
    if not m:
        return
    action, token = m.groups()
    saved = proposals.load(token)
    if saved is not None and (saved.get("kind", "shift") == "test") != (action == "test"):
        logger.warning("提案の種類とボタンの種類が合わない")
        return
    data = proposals.consume(token)
    if data is None:
        logger.warning("提案が存在しない/使用済み/期限切れ")
        notify.send("[ToTシフト登録] この確認は無効です（使用済みか期限切れ）。必要なら新しい提案を出してください")
        return
    if action == "test":
        where = "postbackイベント" if event.get("type") == "postback" else "message.postback"
        notify.send(f"[ToT] ボタンの受信を確認しました（受け取った形: {where}）。転記は何も起動していません")
        return
    if action == "no":
        notify.send("[ToTシフト登録] 取りやめました")
        return
    notify.send(f"[ToTシフト登録] 受け付けました。{data['year']}年{data['month']}月の転記を始めます")
    start_transcription(data["year"], data["month"], token)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:  # URLにトークンが入るためアクセスログは出さない
        pass

    def _reply(self, code: int) -> None:
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        try:
            secrets_ = load_secrets()
            if secrets_ is None:
                logger.error("tot_bot.env が未配置/不完全")
                return self._reply(503)
            secret, url_token = secrets_
            if not hmac.compare_digest(self.path, f"/tot/{url_token}/callback"):
                return self._reply(404)
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                return self._reply(413)
            body = self.rfile.read(length)
            if not verify_signature(secret, body, self.headers.get("X-WORKS-Signature", "")):
                logger.warning("署名不一致")
                return self._reply(403)
            event = json.loads(body.decode("utf-8"))
            # LINE WORKSには先に200を返し、処理は同じスレッドで軽く済ませる（転記本体は別プロセス）
            self._reply(200)
            try:
                handle_event(event)
            except Exception:
                logger.exception("イベント処理失敗")
        except Exception:
            logger.exception("リクエスト処理失敗")
            try:
                self._reply(500)
            except Exception:
                pass


def main() -> int:
    common.setup_logging("callback_server")
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    logger.info("受け口を起動 %s:%d", HOST, PORT)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())

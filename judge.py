from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

import common

logger = logging.getLogger(__name__)

PROMPT_FILE = common.BASE_DIR / "prompts" / "judge_prompt.md"
CLAUDE_PATH_EXTRA = "/home/ubuntu/.npm-global/bin"
TIMEOUT_SEC = 300
LIMIT_WORDS = ("usage limit", "rate limit", "limit reached", "上限")
VERDICTS = ("approve", "hold")
BATCH_SIZE = 15
RETRY_WAIT_SEC = 10  # claude起動のFileNotFoundError時（自動更新中）の待ち


class JudgeError(Exception):
    pass


def _env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
    env["PATH"] = f"{CLAUDE_PATH_EXTRA}:{env.get('PATH', '')}"
    return env


def parse_verdicts(text: str, expected_ids: list[str]) -> dict[str, dict[str, Any]]:
    """claudeの出力文字列を検証してIDごとの判定にする。不正なら JudgeError。"""
    s = text.strip()
    m = re.search(r"\[.*\]", s, re.DOTALL)
    if not m:
        raise JudgeError("JSON配列が見つからない")
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError as e:
        raise JudgeError(f"JSONを読めない: {e}") from e
    if not isinstance(data, list):
        raise JudgeError("配列ではない")
    out: dict[str, dict[str, Any]] = {}
    for item in data:
        if not isinstance(item, dict) or not isinstance(item.get("request_id"), str):
            raise JudgeError("要素の形式が不正")
        rid = item["request_id"]
        if rid in out:
            raise JudgeError(f"申請IDが重複: {rid}")
        if item.get("verdict") not in VERDICTS:
            raise JudgeError(f"verdictが不正: {rid}")
        reasons = item.get("reasons", [])
        if not isinstance(reasons, list):
            raise JudgeError(f"reasonsが不正: {rid}")
        out[rid] = {"verdict": item["verdict"], "reasons": [str(r) for r in reasons]}
    if set(out) != set(expected_ids):
        raise JudgeError("申請IDが過不足")
    return out


def split_batches(payload: list[dict[str, Any]], size: int = BATCH_SIZE) -> list[list[dict[str, Any]]]:
    """従業員単位でまとめて並べ替え、size件ずつに分ける（同じ人はなるべく同じバッチに入る）。"""
    ordered = sorted(payload, key=lambda p: str(p.get("employee_code", "")))
    return [ordered[i:i + size] for i in range(0, len(ordered), size)]


def judge(payload: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """申請をバッチに分けて判定する。どれか1バッチでも失敗・ID過不足なら JudgeError（1件も承認しない）。"""
    expected = [str(p["request_id"]) for p in payload]
    if len(set(expected)) != len(expected):
        raise JudgeError("入力の申請IDが重複")
    batches = split_batches(payload)
    out: dict[str, dict[str, Any]] = {}
    for i, batch in enumerate(batches, 1):
        logger.info("Claude判定 バッチ%d/%d (%d件)", i, len(batches), len(batch))
        out.update(_judge_batch(batch))
    if set(out) != set(expected):
        raise JudgeError("申請IDが過不足")
    return out


def _judge_batch(payload: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """claude -p を1回呼んで判定。失敗時は JudgeError。"""
    expected = [str(p["request_id"]) for p in payload]
    cmd = [
        "claude", "-p",
        "--output-format", "json",
        "--tools", "",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--no-session-persistence",
        "--settings", '{"disableAllHooks": true}',
        "--system-prompt", PROMPT_FILE.read_text(encoding="utf-8"),
        "--model", "sonnet",
        "標準入力のJSONを判定し、指定形式のJSON配列だけを返してください。",
    ]
    def run() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            cmd,
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True, text=True, timeout=TIMEOUT_SEC, env=_env(), cwd="/tmp",
        )

    try:
        try:
            proc = run()
        except FileNotFoundError:
            # Claude Codeの自動更新と重なると一瞬バイナリが無くなるため、1回だけやり直す
            logger.warning("claudeが見つからない。%d秒後に1回だけやり直す", RETRY_WAIT_SEC)
            time.sleep(RETRY_WAIT_SEC)
            proc = run()
    except (subprocess.TimeoutExpired, OSError) as e:
        raise JudgeError(f"claude -p の実行失敗: {type(e).__name__}") from e
    raw = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0:
        raise JudgeError(f"claude -p が異常終了 rc={proc.returncode}")
    try:
        wrapper = json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        raise JudgeError("ラッパーJSONを読めない") from e
    result = wrapper.get("result")
    if wrapper.get("is_error") or not isinstance(result, str):
        raise JudgeError("claude がエラーを返した")
    if any(w in raw.lower() for w in LIMIT_WORDS[:3]) and "request_id" not in result:
        raise JudgeError("利用上限のメッセージ")
    return parse_verdicts(result, expected)

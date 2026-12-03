from __future__ import annotations

import json
import logging
import os
from datetime import date
from pathlib import Path

from punch_rules import Action, Decision

logger = logging.getLogger(__name__)

STATE_FILE = Path(__file__).resolve().parent / "state" / "submitted.json"
REASON = "申請済みのはずだが反映を確認できない"


def _key(day: date, kind: str) -> str:
    return f"{day:%Y-%m-%d}:{kind}"


def is_submitted(state: dict[str, str], day: date, kind: str) -> bool:
    return _key(day, kind) in state


def load(path: Path = STATE_FILE) -> dict[str, str]:
    # 壊れていても落とさない（空扱い。二重申請より通知の方が安全側なので壊れたファイルは退避）
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in data.items()}
    except (OSError, ValueError, AttributeError):
        logger.exception("submitted.json が読めない。退避して空から開始: %s", path)
        try:
            path.rename(path.with_suffix(".json.broken"))
        except OSError:
            logger.exception("退避に失敗")
        return {}


def record(day: date, kind: str, ts: str, path: Path = STATE_FILE) -> None:
    state = load(path)
    state[_key(day, kind)] = ts
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def apply_submitted(decisions: list[Decision], state: dict[str, str]) -> list[Decision]:
    # 申請記録のある日付×種別は再申請しない。全件記録済みなら通知に格下げ
    result: list[Decision] = []
    for d in decisions:
        if d.action is not Action.REQUEST:
            result.append(d)
            continue
        fresh = [(k, t) for k, t in d.requests if _key(d.day, k) not in state]
        if len(fresh) == len(d.requests):
            result.append(d)
        elif fresh:
            result.append(Decision(d.day, Action.REQUEST, requests=fresh))
        else:
            result.append(Decision(d.day, Action.NOTIFY, reason=REASON))
    return result

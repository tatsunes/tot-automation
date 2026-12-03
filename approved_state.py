from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

STATE_FILE = Path(__file__).resolve().parent / "state" / "approved.json"


def load(path: Path = STATE_FILE) -> dict[str, str]:
    """承認ボタンを押した申請ID -> 押した日時。読めなければ空から始める（押す対象は画面で確認するので安全側）。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        logger.exception("approved.json が読めない: %s", path)
        return {}


def record(request_id: str, path: Path = STATE_FILE) -> None:
    state = load(path)
    state[request_id] = datetime.now().isoformat(timespec="seconds")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import common

logger = logging.getLogger(__name__)

PROPOSAL_DIR = common.BASE_DIR / "state" / "proposals"
EXPIRE_DAYS = 7
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{16,64}")
_lock = threading.Lock()


def entries_to_plan(entries: list[Any]) -> list[list[str]]:
    # 登録予定を並び順に依存しない形にする
    return sorted([e.name, f"{e.day:%Y-%m-%d}", e.kind] for e in entries)


def plan_hash(plan: list[list[str]]) -> str:
    raw = json.dumps(plan, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _path(token: str, base: Path | None = None) -> Path | None:
    if not TOKEN_RE.fullmatch(token or ""):
        return None
    return (base or PROPOSAL_DIR) / f"{token}.json"


def create(
    year: int,
    month: int,
    entries: list[Any],
    base: Path | None = None,
    kind: str = "shift",
    expire: timedelta | None = None,
) -> str:
    d = base or PROPOSAL_DIR
    d.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(16)
    plan = entries_to_plan(entries)
    now = datetime.now(timezone.utc)
    data = {
        "kind": kind,
        "year": year,
        "month": month,
        "plan": plan,
        "hash": plan_hash(plan),
        "created_at": now.isoformat(),
        "expires_at": (now + (expire or timedelta(days=EXPIRE_DAYS))).isoformat(),
        "used": False,
    }
    with _lock:
        _write(d / f"{token}.json", data)
    return token


def _write(p: Path, data: dict[str, Any]) -> None:
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def load(token: str, base: Path | None = None) -> dict[str, Any] | None:
    p = _path(token, base)
    if p is None or not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.exception("提案ファイルの読み込み失敗")
        return None


def consume(token: str, base: Path | None = None, now: datetime | None = None) -> dict[str, Any] | None:
    # 存在・未使用・期限内のときだけ使用済みにして内容を返す。条件外は None
    p = _path(token, base)
    if p is None:
        return None
    with _lock:
        data = load(token, base)
        if not data or data.get("used"):
            return None
        if (now or datetime.now(timezone.utc)) > datetime.fromisoformat(data["expires_at"]):
            return None
        data["used"] = True
        data["used_at"] = (now or datetime.now(timezone.utc)).isoformat()
        _write(p, data)
        return data

from __future__ import annotations

import json
import logging
from datetime import date, datetime
from pathlib import Path
from typing import Any

from approval_rules import StampRequest

logger = logging.getLogger(__name__)

STATE_FILE = Path(__file__).resolve().parent / "state" / "approved.json"


def load(path: Path = STATE_FILE) -> dict[str, dict[str, Any]]:
    """承認ボタンを押した申請ID -> 申請の項目。読めなければ空から始める。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        logger.exception("approved.json が読めない: %s", path)
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def _item(req: StampRequest) -> dict[str, Any]:
    return {
        "approved_at": datetime.now().isoformat(timespec="seconds"),
        "emp_code": req.emp_code, "employee_id": req.employee_id, "name": req.name,
        "date": req.target_date.isoformat(), "kind": req.kind,
        "time": req.req_dt.strftime("%Y-%m-%d %H:%M") if req.req_dt else None,
        "emp_section": req.emp_section, "stamp_section": req.stamp_section,
    }


def record(req: StampRequest, path: Path = STATE_FILE) -> None:
    state = load(path)
    state[req.request_id] = _item(req)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def to_requests(state: dict[str, dict[str, Any]], pending: list[StampRequest] | None = None) -> list[StampRequest]:
    """承認済みの記録を StampRequest にする（機械チェックで相方・重複を見るため）。項目が欠けた記録は除く。
    従業員コードが空の記録（ログから復元した分）は、承認待ち一覧の同じ氏名から補う（承認待ちにいない人は相方になりえない）。
    """
    codes = {r.name: r.emp_code for r in pending or []}
    out: list[StampRequest] = []
    for rid, d in state.items():
        try:
            out.append(StampRequest(
                request_id=rid, emp_code=d["emp_code"] or codes.get(d["name"], ""), name=d["name"],
                target_date=date.fromisoformat(d["date"]), kind=d["kind"],
                req_dt=datetime.strptime(d["time"], "%Y-%m-%d %H:%M") if d.get("time") else None,
                stamp_section=d.get("stamp_section", ""), emp_section=d.get("emp_section", ""),
                message="", applied_at="", before="", status="承認済み", employee_id=d.get("employee_id", ""),
            ))
        except (KeyError, ValueError):
            logger.warning("approved.json の記録が不完全なので相方判定に使わない: %s", rid)
    return out

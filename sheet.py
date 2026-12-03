from __future__ import annotations

import calendar
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import gspread

logger = logging.getLogger(__name__)

WEEK = "月火水木金土日"
# 方向制御文字（シフト表の✕に混入している）を除去する
_INVISIBLE = re.compile(r"[​-‏‪-‮⁦-⁩﻿]")
_CROSS_VARIANTS = {"×", "✖", "✗"}
CROSS = "✕"

# シフトの区分（登録内容）
KIND_SHA = "社"  # ■社員9:40-19:30（月〜土）
KIND_NICHI = "日"  # ◎日祝 社員9:40-18:00（日曜・祝日）
KIND_OFF = "公休"  # 公休・シフト休


@dataclass
class ParsedShift:
    # 氏名 -> {日: 正規化済み記号}（空欄は ""）
    symbols: dict[str, dict[int, str]] = field(default_factory=dict)
    issues: list[str] = field(default_factory=list)


def normalize_cell(text: str) -> str:
    t = _INVISIBLE.sub("", text)
    t = re.sub(r"\s+", "", t)
    return CROSS if t in _CROSS_VARIANTS else t


def sheet_title(year: int, month: int) -> str:
    return f"R{year - 2018}.{month}"


def fetch_values(sheet_id: str, title: str) -> list[list[str]] | None:
    # シートが無ければ None
    gc = gspread.service_account(filename=os.environ["GOOGLE_SA_JSON"])
    book = gc.open_by_key(sheet_id)
    try:
        return book.worksheet(title).get_all_values()
    except gspread.WorksheetNotFound:
        return None


def _cell(row: list[str], idx: int) -> str:
    return row[idx] if idx < len(row) else ""


def parse_shift(
    values: list[list[str]], year: int, month: int, cfg: dict[str, Any]
) -> ParsedShift:
    res = ParsedShift()
    first, last = cfg["staff_rows"]
    col0 = cfg["first_day_col"] - 1
    known = (
        set(cfg["work_symbols"]) | set(cfg["off_symbols"]) | set(cfg["skip_symbols"])
    )
    ndays = calendar.monthrange(year, month)[1]

    if len(values) < last:
        res.issues.append(f"シート行数が足りない（{len(values)}行）")
        return res
    day_row = values[cfg["date_row"] - 1]
    wd_row = values[cfg["weekday_row"] - 1]
    days = [normalize_cell(_cell(day_row, col0 + i)) for i in range(ndays)]
    if days != [str(d) for d in range(1, ndays + 1)]:
        res.issues.append(f"日付行が1〜{ndays}日になっていない")
        return res
    if normalize_cell(_cell(day_row, col0 - 1)) not in ("", f"{month}月"):
        res.issues.append(f"月の表記が{month}月ではない")
    bad_wd = [
        d
        for d in range(1, ndays + 1)
        if normalize_cell(_cell(wd_row, col0 + d - 1))
        not in ("", WEEK[date(year, month, d).weekday()])
    ]
    if bad_wd:
        res.issues.append(f"曜日が実際とずれている日: {bad_wd}")

    unknown: list[str] = []
    for r in range(first, last + 1):
        row = values[r - 1]
        name = normalize_cell(_cell(row, cfg["name_col"] - 1))
        if not name:
            continue
        if name not in cfg["name_map"]:
            res.issues.append(f"対応不明の名前「{name}」（{r}行目）")
            continue
        syms = {
            d: normalize_cell(_cell(row, col0 + d - 1)) for d in range(1, ndays + 1)
        }
        res.symbols[name] = syms
        blanks = [d for d, s in syms.items() if not s]
        if len(blanks) == ndays:
            res.issues.append(f"{name}: シフト未入力")
        elif blanks:
            res.issues.append(f"{name}: 未入力のマスあり（{len(blanks)}日）")
        unknown += [
            f"{name}{d}日「{s}」" for d, s in syms.items() if s and s not in known
        ]
    if unknown:
        shown = "、".join(unknown[:10]) + (
            f" ほか{len(unknown) - 10}件" if len(unknown) > 10 else ""
        )
        res.issues.append(f"知らない記号: {shown}")
    if not res.symbols:
        res.issues.append("スタッフ行が読み取れない")
    return res

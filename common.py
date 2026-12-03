from __future__ import annotations

import logging
import logging.handlers
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
LOG_DIR = BASE_DIR / "logs"
SHOT_DIR = BASE_DIR / "screenshots"
CONFIG_FILE = BASE_DIR / "config.yaml"
ENV_FILE = BASE_DIR / ".env"
DEFAULT_SA_JSON = "/home/ubuntu/projects/docker-infra/secrets/credentials.json"
RETENTION_DAYS = 14

logger = logging.getLogger(__name__)


def setup_logging(name: str) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s - %(message)s")
    file_handler = logging.handlers.TimedRotatingFileHandler(
        LOG_DIR / f"{name}.log", when="midnight", backupCount=RETENTION_DAYS, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(fmt)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers.clear()
    root.addHandler(file_handler)
    root.addHandler(stream)


def load_env() -> None:
    if ENV_FILE.exists():
        load_dotenv(ENV_FILE)
    os.environ.setdefault("GOOGLE_SA_JSON", DEFAULT_SA_JSON)


def load_config() -> dict[str, Any]:
    with CONFIG_FILE.open(encoding="utf-8") as f:
        return yaml.safe_load(f)


def cleanup_old_files(days: int = RETENTION_DAYS) -> int:
    # 個人情報を含むため古いログ・スクショを削除する
    limit = time.time() - days * 86400
    removed = 0
    for d in (LOG_DIR, SHOT_DIR):
        if not d.exists():
            continue
        for p in d.rglob("*"):
            try:
                if p.is_file() and p.stat().st_mtime < limit:
                    p.unlink()
                    removed += 1
            except OSError as e:
                logger.warning("削除失敗 %s: %s", p, e)
    logger.info("古いファイルを削除: %d件", removed)
    return removed


def screenshot_path(label: str) -> Path:
    SHOT_DIR.mkdir(parents=True, exist_ok=True)
    return SHOT_DIR / f"{datetime.now():%Y%m%d_%H%M%S}_{label}.png"

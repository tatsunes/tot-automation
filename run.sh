#!/bin/bash
# 使い方: run.sh <python-script> [args...]  (例: run.sh login.py --role admin --dry-run)
set -u
cd "$(dirname "$0")" || exit 1
export TZ=Asia/Tokyo
# 個人情報を含むログ・スクショを14日で削除
find logs screenshots -type f -mtime +14 -delete 2>/dev/null
exec .venv/bin/python "$@"

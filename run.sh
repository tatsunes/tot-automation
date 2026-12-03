#!/bin/bash
# 使い方: run.sh <python-script> [args...]  (例: run.sh login.py --role admin --dry-run)
#         run.sh weekly [--dry-run]  週次ジョブ（ジョブB。--dry-run なしは本番送信）
set -u
cd "$(dirname "$0")" || exit 1
export TZ=Asia/Tokyo
# 個人情報を含むログ・スクショを14日で削除
find logs screenshots -type f -mtime +14 -delete 2>/dev/null

if [ "${1:-}" != "weekly" ]; then
  exec .venv/bin/python "$@"
fi

shift
if [ "${1:-}" = "--dry-run" ]; then
  MODE_ARGS=(--dry-run)
  LIVE=0
else
  MODE_ARGS=(--send)
  LIVE=1
fi

# ジョブB（打刻エラー修正）。終了コード 0=正常 / 3=失敗あり(通知済み) / 4・その他=通知前に異常終了
.venv/bin/python job_b.py "${MODE_ARGS[@]}"
rc=$?
if [ "$LIVE" -eq 1 ] && [ "$rc" -ne 0 ] && [ "$rc" -ne 3 ]; then
  echo "[$(date -Iseconds)] job_b 異常終了 rc=$rc 保険通知を送信"
  .venv/bin/python notify.py --test --message "ToT週次ジョブが異常終了しました（ログ: $PWD/logs/cron.log）"
fi

# ジョブC: 未作成。作成後ここに追加する（Bが失敗してもCは実行する）

exit 0

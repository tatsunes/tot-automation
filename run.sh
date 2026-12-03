#!/bin/bash
# 使い方: run.sh <python-script> [args...]  (例: run.sh login.py --role admin --dry-run)
#         run.sh weekly [--dry-run]  週次ジョブ（ジョブB→ジョブC。--dry-run なしは本番送信）
#         run.sh shift [--dry-run] [--month YYYY-MM]  月次シフト登録の提案（ジョブA。保存はせず、確認ボタンを通知送信）
#         run.sh shift --propose --month YYYY-MM  同上（月末を待たず手動で提案を出す）
#         run.sh shift --month YYYY-MM --proposal <トークン>  ボタン承認後の転記・保存（受け口サーバーが起動）
set -u
cd "$(dirname "$0")" || exit 1
export TZ=Asia/Tokyo
# 個人情報を含むログ・スクショを14日で削除
find logs screenshots -type f -mtime +14 -delete 2>/dev/null

if [ "${1:-}" = "shift" ]; then
  shift
  DRY=0
  for a in "$@"; do [ "$a" = "--dry-run" ] && DRY=1; done
  if [ "$DRY" -eq 1 ]; then
    .venv/bin/python job_a.py "$@"
  else
    .venv/bin/python job_a.py --send "$@"
  fi
  rc=$?
  if [ "$DRY" -eq 0 ] && [ "$rc" -ne 0 ] && [ "$rc" -ne 3 ]; then
    echo "[$(date -Iseconds)] job_a 異常終了 rc=$rc 保険通知を送信"
    .venv/bin/python notify.py --test --message "ToTシフト登録ジョブが異常終了しました（ログ: $PWD/logs/cron.log）"
  fi
  exit 0
fi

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

# ジョブC（申請承認。本番は機械チェックOKかつClaude approveの申請を一括承認して通知）。Bが失敗してもCは実行する
# 終了コード: 0=正常 / 3=失敗あり(通知済み) / 4・その他=通知前に異常終了
.venv/bin/python job_c.py "${MODE_ARGS[@]}"
rc=$?
if [ "$LIVE" -eq 1 ] && [ "$rc" -ne 0 ] && [ "$rc" -ne 3 ]; then
  echo "[$(date -Iseconds)] job_c 異常終了 rc=$rc 保険通知を送信"
  .venv/bin/python notify.py --test --message "ToT週次ジョブC 異常終了（ログ: $PWD/logs/cron.log）"
fi

exit 0

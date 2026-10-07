#!/usr/bin/env bash
# 本機補發：台北 21:30 檢查今天的 daily-screener 有沒有跑，沒有就手動觸發。
# 由 crontab 呼叫（週一到週五 21:30），log 寫到 fallback.log。
set -euo pipefail
cd "$(dirname "$0")"

since=$(date -u +%Y-%m-%dT13:00:00Z)   # 台北 21:00 之後建立的 run 才算今天的
count=$(gh run list --workflow daily.yml -L 20 \
  --json createdAt,status,conclusion \
  --jq "[.[] | select(.createdAt >= \"$since\")
              | select(.status != \"completed\" or .conclusion == \"success\")] | length")

if [ "$count" -gt 0 ]; then
  echo "$(date '+%F %T') 今天已有 run（$count 筆），不補發"
else
  echo "$(date '+%F %T') 今天還沒跑，手動觸發"
  gh workflow run daily.yml
fi

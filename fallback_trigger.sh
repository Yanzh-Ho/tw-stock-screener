#!/usr/bin/env bash
# 本機補發：台北 21:30 檢查今天的 daily-screener 有沒有跑，沒有就手動觸發。
# 由 Windows 工作排程器「tw-stock-screener-fallback」透過 wsl.exe 呼叫（週一到週五 21:30，錯過會在開機後補跑），log 寫到 fallback.log。
set -euo pipefail
cd "$(dirname "$0")"

# 最近一個已過的台北 21:00 之後建立的 run 才算數；
# 這樣電腦當時沒開、隔天開機才補跑時，也不會把凌晨延遲到的排程 run 漏算而重複推播
since=$(date -u -d '13 hours ago' +%Y-%m-%dT13:00:00Z)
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

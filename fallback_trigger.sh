#!/usr/bin/env bash
# 本機補發：台北 21:30 檢查今天的 daily-screener 有沒有跑，沒有就手動觸發。
# 由 Windows 工作排程器「tw-stock-screener-fallback」透過 conhost --headless wsl.exe 呼叫（不跳視窗；週一到週五 21:30，錯過會在開機後補跑），log 寫到 fallback.log。
set -euo pipefail
cd "$(dirname "$0")"

# 最近一個已過的台北 21:00 之後建立的 run 才算數；
# 這樣電腦當時沒開、隔天開機才補跑時，也不會把凌晨延遲到的排程 run 漏算而重複推播
since=$(date -u -d '13 hours ago' +%Y-%m-%dT13:00:00Z)

# 電腦剛喚醒時網路常還沒通，gh 失敗就等 30 秒重試；
# 每次重試都重新查一次 run 數，觸發請求其實已送達但回應逾時的情況下也不會重複觸發
tries=6
for i in $(seq 1 "$tries"); do
  if count=$(gh run list --workflow daily.yml -L 20 \
      --json createdAt,status,conclusion \
      --jq "[.[] | select(.createdAt >= \"$since\")
                  | select(.status != \"completed\" or .conclusion == \"success\")] | length"); then
    if [ "$count" -gt 0 ]; then
      echo "$(date '+%F %T') 今天已有 run（$count 筆），不補發"
      exit 0
    fi
    echo "$(date '+%F %T') 今天還沒跑，手動觸發"
    if gh workflow run daily.yml; then
      exit 0
    fi
  fi
  echo "$(date '+%F %T') gh 失敗（第 $i/$tries 次）"
  [ "$i" -lt "$tries" ] && sleep 30
done

echo "$(date '+%F %T') 重試 $tries 次仍失敗，放棄"
exit 1

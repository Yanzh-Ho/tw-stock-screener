# 台股每日 MACD 翻紅篩選

每個交易日收盤後掃描全市場（上市 + 上櫃普通股），找出 **MACD 柱狀體由負翻正**
且同時滿足動能、趨勢、大盤、籌碼、週線條件的個股，結果用 Telegram bot 推播。

## 用途與邏輯

掃描依序通過八道關卡（訊息會附上逐關剩餘檔數的「漏斗」）：

| # | 關卡 | 條件 |
|---|------|------|
| 1 | 流動性 | 20 日均量 ≥ `MIN_AVG_VOL_LOTS` 張 |
| 2 | MACD 翻紅 | 柱狀體前一日 < 0、當日 > 0 |
| 3 | 零軸之上 | DIF > 0（`USE_ZERO_LINE`） |
| 4 | 站上 20MA | 收盤 > 20MA（`REQUIRE_MA_RISING` 可再要求 20MA 上揚） |
| 5 | 站上 60MA | 收盤 > 60MA（`USE_MA60`） |
| 6 | 乖離不過大 | 與 20MA 乖離 ≤ `MAX_BIAS` % |
| 7 | 放量 | 當日量 / 前 5 日均量 ≥ `VOL_RATIO` |
| 8 | 週線 MACD 為正 | 週線柱狀體 > 0（`USE_WEEKLY`） |

另外兩道獨立濾網：

- **大盤濾網**（`USE_MARKET_FILTER`，預設關閉）：開啟時加權指數收盤必須在 20MA 之上，否則當天不出名單。
- **籌碼濾網**（`USE_CHIPS`）：通過前八關的個股才去查 FinMind，外資或投信近
  `CHIP_DAYS` 日合計買超才留下。查不到籌碼的個股會保留並標記「籌碼未知」，不會默默刪掉。

資料來源：

- 股票清單：證交所 / 櫃買中心 OpenAPI（官方）
- 日線、加權指數：Yahoo Finance（`yfinance`，非官方）
- 三大法人買賣超：[FinMind](https://finmindtrade.com)（只查少數幾檔以節省額度）

## 追蹤清單

每天通過到「放量」的股票自動加入追蹤清單（`tracking.json`），之後每天另發一則訊息：

- ✅ 續留：收盤仍在 20MA 之上；⚠️ 警示：仍在 20MA 之上但 MACD 柱狀體翻負
- ❌ 跌破 20MA 當天通知一次並移出；🎓 追蹤滿 20 個交易日期滿移出
- 追蹤期間再次入選不重複加入；大盤濾網未過的日子照樣檢查清單，只是不加新股
- 同一個資料日重跑（補發）不會重複異動清單

清單由 workflow 每次執行後 commit 回 repo；`--dry-run` 不寫入也不 commit。
`--backfill` 會用歷史股價重算過去 20 個交易日的入選並套用移除規則，**覆蓋**現有清單，
並另外送出一份補登摘要。

## 多頭中的高價股

主名單只抓「翻紅當天」，高價股多半早就翻紅、很少上榜，所以每天另發一則訊息列出已在多頭中的高價股：
收盤 ≥ `HIGH_PRICE_MIN`（預設 500 元）、20 日均量達標、MACD 柱狀體為正、DIF > 0、站上 20MA 與 60MA。
不要求當天翻紅與放量；依「翻紅第幾天」由少到多排序，最多列 `HIGH_PRICE_MAX`（預設 15）檔，
乖離超過 `MAX_BIAS` 的標 ⚠️。主名單已列的不重複；大盤濾網未過時不發。`HIGH_PRICE_MIN = None` 可關閉。

## 設定步驟

### 1. 本機

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env    # 填入 TG_TOKEN / TG_CHAT_ID / FINMIND_TOKEN
```

`.env` 已被 `.gitignore` 排除，不會進版控。程式只用標準庫讀取它，不需要 `python-dotenv`。

### 2. 取得 token

- **TG_TOKEN**：Telegram 找 [@BotFather](https://t.me/BotFather) → `/newbot`。
- **TG_CHAT_ID**：跟自己的 bot 講一句話，再找 [@userinfobot](https://t.me/userinfobot)
  查自己的 id；群組的話把 bot 加進群組後用 `getUpdates` 看 `chat.id`。
- **FINMIND_TOKEN**：FinMind 免費註冊後在個人頁面取得（選填，但不填額度很低）。

### 3. 執行

```bash
python screener.py --dry-run   # 掃描 + 訊息印在終端機，不送 Telegram（測試用）
python screener.py             # 正式執行，會推播並更新 tracking.json
python screener.py --backfill --dry-run   # 預覽補登過去 20 個交易日的追蹤清單
```

Yahoo 的資料是收盤後陸續更新的。最新資料日的股票不到 `MIN_FRESH_RATIO`（80%）時，
程式會中止、不送出訊息（run 標記為失敗），稍後再跑即可。

全市場掃描約 2000 檔，分 10 批向 Yahoo 下載，批次之間有 2 秒間隔，整趟約 3–6 分鐘。

### 4. 逐項檢查外部連線

改參數或久沒跑之後，建議先確認四個資料來源都還正常：

```bash
python check_sources.py openapi    # 證交所 / 櫃買 OpenAPI 欄位
python check_sources.py yahoo      # yfinance 批次下載 5 檔 + ^TWII
python check_sources.py finmind    # FinMind（每次只送 1 個請求，失敗不重試）
python check_sources.py telegram   # 驗證 token / chat_id
```

> FinMind 會封鎖短時間內送出大量錯誤請求的 IP，所以 `finmind` 這項刻意只送一次請求。
> 失敗時請先看印出的原始回應，不要反覆重跑。

### 5. GitHub Actions

`.github/workflows/daily.yml` 每週一至週五 UTC 13:30（台北 21:30）執行，
也可以在 Actions 頁面手動 `Run workflow`。需要在 repo 設定三個 secrets：
`TG_TOKEN`、`TG_CHAT_ID`、`FINMIND_TOKEN`。手動執行時可勾選 `dry_run`、`backfill`。

Telegram 推播預設關閉（掃描和追蹤清單照常每天更新）。要打開：repo → Settings → Secrets and variables →
Actions → **Variables** 新增 `TG_ENABLED` = `true`；刪掉或改成其他值就關閉。

本機另有 `fallback_trigger.sh`，由 Windows 工作排程器（工作名稱 `tw-stock-screener-fallback`，透過 `conhost.exe --headless wsl.exe` 呼叫，不跳視窗）在週一至週五台北 21:30 執行，電腦當時沒開則開機後補跑：
今天還沒有成功或執行中的 run 就手動觸發一次（電腦需開著並已登入，WSL 會自動被喚起）。
連不上 GitHub 時每 30 秒重試，最多 6 次，結果寫在 `fallback.log`。

## 如何調整參數

所有可調參數都集中在 `screener.py` 開頭的「可調參數」區塊，改完直接跑即可：

| 參數 | 預設 | 說明 |
|------|------|------|
| `INCLUDE_OTC` | `True` | 是否納入上櫃 |
| `MIN_AVG_VOL_LOTS` | `1000` | 20 日均量門檻（張）；想放寬成交量就調小 |
| `VOL_RATIO` | `1.5` | 當日量 / 前 5 日均量的放量倍數 |
| `REQUIRE_MA_RISING` | `False` | 另外要求 20MA 上揚，很嚴格 |
| `MA_SLOPE_DAYS` | `5` | 判斷 20MA 上揚時回看幾天 |
| `USE_MARKET_FILTER` | `False` | 大盤濾網開關（關閉時大盤在 20MA 之下也照常出名單） |
| `USE_ZERO_LINE` | `True` | 要求 DIF > 0 |
| `USE_MA60` | `True` | 要求收盤 > 60MA |
| `MAX_BIAS` | `10.0` | 乖離上限（%），設 `None` 不限制 |
| `USE_CHIPS` | `True` | 籌碼濾網開關 |
| `CHIP_DAYS` | `3` | 法人買超累計天數 |
| `USE_WEEKLY` | `True` | 要求週線 MACD 柱狀體 > 0 |
| `MAX_RESULTS` | `30` | 訊息最多列幾檔 |
| `MAX_CHIP_QUERIES` | `60` | 最多查幾檔籌碼（保護 FinMind 額度） |
| `BATCH` | `200` | 每批向 Yahoo 下載幾檔 |

**放寬名單**（結果太少時）：先關 `USE_WEEKLY`，再關 `USE_ZERO_LINE`，
然後把 `VOL_RATIO` 降到 `1.2`、`MIN_AVG_VOL_LOTS` 降到 `500`。

**收緊名單**（結果太多時）：開 `REQUIRE_MA_RISING`、把 `MAX_BIAS` 收到 `6.0`、
`VOL_RATIO` 升到 `2.0`。

調整 `BATCH` 時請保留 `scan()` 裡批次之間的 `time.sleep(2)`，那是避免被 Yahoo 擋連線用的。

## 注意

- 這是規則篩選結果，**不是買賣建議**。
- Yahoo Finance 與 FinMind 都不是證交所的官方行情，資料可能延遲或缺漏；
  程式對抓不到的資料採「放行並標記」而非靜默忽略，訊息裡會寫明。
- Token 一律放 `.env` 或 GitHub secrets，不要寫進程式碼。

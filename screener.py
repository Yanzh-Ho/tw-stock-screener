"""
台股每日篩選 v2：MACD 柱狀體由綠翻紅 + 動能 + 大盤 / 趨勢 / 籌碼 / 週線確認，
結果推送到 Telegram。使用「最近一個交易日」的收盤資料。

資料來源：
  - 股票清單：證交所 / 櫃買中心 OpenAPI（官方）
  - 歷史日線、加權指數：Yahoo Finance（yfinance，非官方）
  - 三大法人、融資融券：FinMind（只查通過其他條件的少數幾檔）

環境變數（本機測試可寫在同目錄的 .env，見 .env.example）：
  TG_TOKEN       Telegram bot token（跟 @BotFather 申請）
  TG_CHAT_ID     你的 chat id
  FINMIND_TOKEN  （選填，建議）FinMind 免費註冊後的 token

用法：
  python screener.py            # 照常掃描並推播 Telegram
  python screener.py --dry-run  # 照常掃描，訊息只印在終端機，不送 Telegram
"""
import argparse
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests

import tracker

# ---------- 可調參數（每個條件都能單獨開關）----------
INCLUDE_OTC = True         # 是否包含上櫃
MIN_AVG_VOL_LOTS = 1000    # 20 日均量門檻（張）
VOL_RATIO = 1.5            # 今日量 / 前 5 日均量
REQUIRE_MA_RISING = False  # True = 還要求 20MA 上揚（很嚴格）
MA_SLOPE_DAYS = 5

USE_MARKET_FILTER = False  # 1. True = 加權指數收盤 > 20MA 才出名單（已關閉：每天都出名單）
USE_ZERO_LINE = True       # 2. DIF > 0（零軸之上翻紅）
USE_MA60 = True            # 3. 收盤 > 60MA
MAX_BIAS = 10.0            # 4. 與 20MA 乖離上限（%），None = 不限制
USE_CHIPS = True           # 5. 外資或投信近 N 日合計買超
CHIP_DAYS = 3
USE_WEEKLY = True          # 6. 週線 MACD 柱狀體 > 0
USE_MARGIN = True          # 融資融券標註（只標註，不過濾）
MARGIN_DAYS = 5            # 融資增減看近幾日
SHORT_RATIO_HOT = 30.0     # 券資比 ≥ 此值（%）標 🔥

# WEEKLY_MODE / CHIPS_MODE："filter"＝刷掉不符合的股票（原本行為）
#                           "tag"＝不刷掉，只在訊息裡標示 ✅/❌ 與數字
WEEKLY_MODE = "tag"
CHIPS_MODE = "tag"

MAX_RESULTS = 30           # 訊息最多列幾檔
MAX_CHIP_QUERIES = 60      # 最多查幾檔籌碼（保護 FinMind 額度）
BATCH = 200                # 每批下載幾檔
HIGH_PRICE_MIN = 500       # 「多頭中的高價股」清單的股價門檻（元），None = 不出這份清單
HIGH_PRICE_MAX = 15        # 這份清單最多列幾檔（翻紅天數少的優先）
MIN_FRESH_RATIO = 0.8      # 最新資料日至少要有這個比例的股票，否則視為 Yahoo 尚未更新完、不送出
# ------------------------------------------------------

TWSE_URL = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
TPEX_URL = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
FINMIND_URL = "https://api.finmindtrade.com/api/v4/data"

STAGES = ["流動性", "MACD翻紅", "零軸之上", "站上20MA", "站上60MA", "乖離不過大", "放量"]
if WEEKLY_MODE == "filter":
    STAGES = STAGES + ["週線MACD為正"]


def load_env(path: str = ".env") -> None:
    """把同目錄 .env 的 KEY=VALUE 讀進環境變數（已存在的環境變數優先，不覆蓋）。

    只用標準庫，所以不必為了本機測試多裝 python-dotenv；
    GitHub Actions 上沒有 .env，會直接跳過並沿用 secrets 注入的環境變數。
    """
    f = Path(__file__).with_name(path) if not os.path.isabs(path) else Path(path)
    if not f.exists():
        return
    for raw in f.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip().strip('"').strip("'")
        if key and val and key not in os.environ:
            os.environ[key] = val


def is_common_stock(code: str) -> bool:
    """只留 4 碼普通股，排除 ETF(00 開頭)、權證、特別股等。"""
    return len(code) == 4 and code.isdigit() and code[0] != "0"


def get_tickers() -> dict[str, str]:
    """回傳 {Yahoo 代號: 股票名稱}"""
    tickers = {}
    r = requests.get(TWSE_URL, timeout=30)
    r.raise_for_status()
    for d in r.json():
        if is_common_stock(d["Code"]):
            tickers[d["Code"] + ".TW"] = d["Name"]

    if INCLUDE_OTC:
        data = None
        for attempt in (1, 2):   # TPEX 偶爾會在大型回應傳輸中斷，重試 1 次就好，不迴圈
            try:
                r = requests.get(TPEX_URL, timeout=30)
                r.raise_for_status()
                data = r.json()
                break
            except Exception as e:
                print(f"[警告] 上櫃清單抓取失敗（第 {attempt} 次）：{e}")
                if attempt == 1:
                    time.sleep(3)
        if data is not None:
            for d in data:
                code = d["SecuritiesCompanyCode"]
                if is_common_stock(code):
                    tickers[code + ".TWO"] = d["CompanyName"]
        else:
            print("[警告] 上櫃清單重試後仍失敗，本次只跑上市")
    return tickers


def macd_hist(close: pd.Series):
    """回傳 (DIF, 柱狀體)，參數 12/26/9。"""
    dif = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
    return dif, dif - dif.ewm(span=9, adjust=False).mean()


def check(df: pd.DataFrame):
    """
    單一股票檢查。df 需有 Close、Volume（日線，舊到新）。
    回傳 (結果 dict 或 None, 通過了前幾個 STAGES)。
    """
    df = df.dropna(subset=["Close", "Volume"])
    if len(df) < 130:      # 歷史太短，週線算不準
        return None, 0
    close, vol = df["Close"], df["Volume"]

    dif, hist = macd_hist(close)
    ma20 = close.rolling(20).mean()
    ma60 = close.rolling(60).mean()
    bias = (close.iloc[-1] / ma20.iloc[-1] - 1) * 100
    prev5 = vol.iloc[-6:-1].mean()
    ratio = vol.iloc[-1] / prev5 if prev5 > 0 else 0.0
    _, whist = macd_hist(close.resample("W-FRI").last().dropna())
    weekly_ok = bool(whist.iloc[-1] > 0)   # 無論 WEEKLY_MODE 為何都算出來，tag 模式要顯示

    above20 = close.iloc[-1] > ma20.iloc[-1]
    if REQUIRE_MA_RISING:
        above20 = above20 and ma20.iloc[-1] > ma20.iloc[-1 - MA_SLOPE_DAYS]

    conds = [
        vol.iloc[-20:].mean() / 1000 >= MIN_AVG_VOL_LOTS,   # Yahoo 的量是「股」
        hist.iloc[-2] < 0 < hist.iloc[-1],
        (not USE_ZERO_LINE) or dif.iloc[-1] > 0,
        above20,
        (not USE_MA60) or close.iloc[-1] > ma60.iloc[-1],
        MAX_BIAS is None or bias <= MAX_BIAS,
        ratio >= VOL_RATIO,
    ]
    if WEEKLY_MODE == "filter":
        conds.append((not USE_WEEKLY) or weekly_ok)

    passed = 0
    for ok in conds:
        if not ok:
            return None, passed
        passed += 1

    return {
        "close": float(close.iloc[-1]),
        "chg": float(close.iloc[-1] / close.iloc[-2] - 1) * 100,
        "ratio": float(ratio),
        "bias": float(bias),
        "weekly_ok": weekly_ok,
    }, passed


def market_status():
    """加權指數是否在 20MA 之上。回傳 (是否通過, 說明文字)；抓不到資料時放行並註明。"""
    try:
        import yfinance as yf
        close = yf.Ticker("^TWII").history(period="6mo")["Close"].dropna()
        ma20 = close.rolling(20).mean().iloc[-1]
        last = close.iloc[-1]
        ok = bool(last > ma20)
        return ok, f"加權 {last:,.0f} {'>' if ok else '<'} 20MA {ma20:,.0f} {'✅' if ok else '❌'}"
    except Exception as e:
        print(f"[警告] 加權指數抓取失敗：{e}")
        return True, "加權指數資料抓不到，大盤濾網本次未套用 ⚠️"


def scan(tickers: dict[str, str]):
    """回傳 (符合清單, 資料日, 漏斗統計, 全部日線)。"""
    import yfinance as yf

    symbols = list(tickers)
    frames = {}
    n_batches = (len(symbols) + BATCH - 1) // BATCH
    for i in range(0, len(symbols), BATCH):
        batch = symbols[i:i + BATCH]
        data = yf.download(batch, period="2y", interval="1d", group_by="ticker",
                           auto_adjust=True, threads=True, progress=False)
        got = 0
        for s in batch:
            try:
                df = data[s].dropna(subset=["Close"])
            except KeyError:
                continue
            if not df.empty:
                frames[s] = df
                got += 1
        # 印進度：整趟要好幾分鐘，沒有輸出會看不出是在跑還是卡住
        print(f"  批次 {i // BATCH + 1}/{n_batches}：取得 {got}/{len(batch)} 檔", flush=True)
        time.sleep(2)  # 對 Yahoo 客氣一點，避免被擋

    if not frames:
        return [], None, [], frames
    # 資料日取最新日期，但 Yahoo 是陸續更新的：只有少數幾檔到最新日時代表還在更新中，
    # 這時照跑會把其他股票全當成停牌跳過、送出錯誤的空名單，所以直接中止（run 失敗，之後可補發）
    last_dates = [df.index[-1].date() for df in frames.values()]
    data_date = max(last_dates)
    fresh = last_dates.count(data_date) / len(last_dates)
    if fresh < MIN_FRESH_RATIO:
        raise SystemExit(f"Yahoo 資料更新中：只有 {fresh:.0%} 的股票有 {data_date} 的資料"
                         f"（門檻 {MIN_FRESH_RATIO:.0%}），本次不送出，請稍後再跑")

    stale = sum(1 for d in last_dates if d != data_date)
    print(f"取得日線 {len(frames)}/{len(symbols)} 檔，資料日 {data_date}；"
          f"{stale} 檔最後交易日較舊（停牌或未更新）跳過，實際分析 {len(frames) - stale} 檔",
          flush=True)

    hits, funnel = [], [0] * len(STAGES)
    for s, df in frames.items():
        if df.index[-1].date() != data_date:   # 停牌或資料沒更新，跳過
            continue
        res, passed = check(df)
        for i in range(passed):
            funnel[i] += 1
        if res:
            hits.append({"symbol": s, "name": tickers[s], **res})
    return sorted(hits, key=lambda x: x["ratio"], reverse=True), data_date, funnel, frames


def add_chips(hits: list[dict], data_date) -> str:
    """
    幫每檔加上外資 / 投信近 CHIP_DAYS 日合計買賣超（張）。
    查不到的保留在名單並標記，不會默默刪掉。回傳狀態說明。
    """
    token = os.environ.get("FINMIND_TOKEN", "")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    start = (data_date - timedelta(days=15)).isoformat()
    note, broken = "", False

    for h in hits[:MAX_CHIP_QUERIES]:
        if broken:
            break
        try:
            r = requests.get(FINMIND_URL, headers=headers, timeout=30, params={
                "dataset": "TaiwanStockInstitutionalInvestorsBuySell",
                "data_id": h["symbol"].split(".")[0],
                "start_date": start,
            })
            if r.status_code != 200:
                # FinMind 會封鎖連續送錯誤請求的 IP，出錯就立刻停手
                broken, note = True, f"FinMind 回應 {r.status_code}，部分籌碼未查"
                break
            df = pd.DataFrame(r.json().get("data", []))
            if df.empty:
                continue
            df = df[df["date"] <= data_date.isoformat()]
            days = sorted(df["date"].unique())[-CHIP_DAYS:]
            df = df[df["date"].isin(days)]
            net = (df["buy"] - df["sell"]).groupby(df["name"]).sum() / 1000
            h["foreign"] = float(net.get("Foreign_Investor", 0))
            h["trust"] = float(net.get("Investment_Trust", 0))
            h["chip_date"] = days[-1] if days else None
            if days and days[-1] != data_date.isoformat():
                note = "籌碼資料尚未更新到資料日，用的是較早的日期"
        except Exception as e:
            broken, note = True, f"籌碼查詢失敗（{type(e).__name__}），部分未查"
        time.sleep(0.5)
    return note


def add_margin(hits: list[dict], data_date) -> str:
    """
    幫名單上每檔加上融資融券標註（只標註，不過濾）：
      券資比 = 融券餘額 ÷ 融資餘額（%）、融資近 MARGIN_DAYS 日增減（張）。
    融資餘額為 0 或查不到資料 → 不寫入欄位，訊息顯示「資券未知」。回傳狀態說明。
    """
    token = os.environ.get("FINMIND_TOKEN", "")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    start = (data_date - timedelta(days=15)).isoformat()
    note, used_dates = "", set()

    for h in hits[:MAX_CHIP_QUERIES]:
        try:
            r = requests.get(FINMIND_URL, headers=headers, timeout=30, params={
                "dataset": "TaiwanStockMarginPurchaseShortSale",
                "data_id": h["symbol"].split(".")[0],
                "start_date": start,
            })
            if r.status_code != 200:
                # 跟籌碼一樣：出錯就立刻停手，避免被 FinMind 封鎖
                note = f"FinMind 回應 {r.status_code}，部分資券未查"
                break
            df = pd.DataFrame(r.json().get("data", []))
            if df.empty:
                continue
            df = df[df["date"] <= data_date.isoformat()].sort_values("date").tail(MARGIN_DAYS)
            if df.empty:
                continue
            last = df.iloc[-1]
            margin = float(last["MarginPurchaseTodayBalance"])
            if margin <= 0:
                continue
            h["short_ratio"] = float(last["ShortSaleTodayBalance"]) / margin * 100
            h["margin_chg"] = margin - float(df.iloc[0]["MarginPurchaseYesterdayBalance"])
            used_dates.add(last["date"])
        except Exception as e:
            note = f"資券查詢失敗（{type(e).__name__}），部分未查"
            break
        time.sleep(0.5)

    stale = sorted(d for d in used_dates if d != data_date.isoformat())
    if stale:
        stale_note = f"資券資料尚未更新到資料日 {data_date}，用的是 {'、'.join(stale)} 的資料"
        note = f"{note}；{stale_note}" if note else stale_note
    return note


def chip_ok(h: dict) -> bool:
    """有查到籌碼 → 外資或投信買超才留；沒查到 → 保留但訊息會標「籌碼未知」。"""
    if "foreign" not in h:
        return True
    return h["foreign"] > 0 or h["trust"] > 0


def send_telegram(text: str) -> None:
    token, chat_id = os.environ["TG_TOKEN"], os.environ["TG_CHAT_ID"]
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    chunk = ""   # Telegram 單則上限 4096 字，依行切段
    for line in text.split("\n"):
        if len(chunk) + len(line) + 1 > 3800:
            requests.post(url, json={"chat_id": chat_id, "text": chunk}, timeout=30).raise_for_status()
            chunk = ""
        chunk += line + "\n"
    if chunk.strip():
        requests.post(url, json={"chat_id": chat_id, "text": chunk}, timeout=30).raise_for_status()


def notify(text: str, dry_run: bool) -> None:
    """訊息唯一出口：先印出來，非 dry-run 才送 Telegram。"""
    print(text)
    if dry_run:
        print("\n[--dry-run] 以上訊息未送出 Telegram。")
        return
    if os.environ.get("TG_ENABLED", "true").lower() == "false":
        print("\n[TG_ENABLED=false] Telegram 推播已關閉，以上訊息未送出。")
        return
    send_telegram(text)


def weekly_pass(h: dict) -> bool:
    return bool(h.get("weekly_ok"))


def chip_pass_flag(h: dict) -> bool:
    """有查到籌碼且外資或投信買超；查不到視為不符合（跟 chip_ok() 的「保留但標未知」不同，
    這裡只用來決定要不要標 ⭐，不影響股票會不會被列出來）。"""
    return "foreign" in h and (h["foreign"] > 0 or h["trust"] > 0)


def build_message(hits, data_date, total, funnel, market_note, chip_note="", chip_pass=None,
                  margin_note="") -> str:
    lines = [f"📈 MACD 翻紅篩選（資料日 {data_date} 收盤）", f"大盤：{market_note}", ""]

    steps = [f"掃描 {total}"] + [f"{n} {c}" for n, c in zip(STAGES, funnel)]
    if chip_pass is not None:
        steps.append(f"法人買超 {chip_pass}")
    lines += ["【逐關剩餘檔數】", " → ".join(steps)]

    # tag 模式：週線 / 籌碼不刷股票，額外補一行統計讓你知道有多少檔符合
    show_tags = WEEKLY_MODE == "tag" or CHIPS_MODE == "tag"
    if show_tags and hits:
        weekly_cnt = sum(1 for h in hits if weekly_pass(h))
        chip_cnt = sum(1 for h in hits if chip_pass_flag(h))
        both_cnt = sum(1 for h in hits if weekly_pass(h) and chip_pass_flag(h))
        lines.append(f"其中週線為正 {weekly_cnt} 檔、法人買超 {chip_cnt} 檔、兩者皆符合 {both_cnt} 檔")
    lines.append("")

    if show_tags:
        # 兩者皆符合的排最前面（⭐），其餘照舊依量比排序
        hits = sorted(hits, key=lambda h: (not (weekly_pass(h) and chip_pass_flag(h)), -h["ratio"]))

    if not hits:
        lines.append("沒有符合全部條件的股票。")
    for h in hits[:MAX_RESULTS]:
        code = h["symbol"].split(".")[0]
        star = "⭐ " if show_tags and weekly_pass(h) and chip_pass_flag(h) else ""
        lines.append(f"{star}{code} {h['name']}  {h['close']:.2f} ({h['chg']:+.1f}%)")
        detail = f"   量比 {h['ratio']:.1f}｜乖離 {h['bias']:+.1f}%"
        if USE_WEEKLY:
            detail += f"｜週線 {'✅' if weekly_pass(h) else '❌'}"
        if "foreign" in h:
            detail += f"｜外資 {h['foreign']:+,.0f}｜投信 {h['trust']:+,.0f}"
        elif USE_CHIPS:
            detail += "｜籌碼未知"
        lines.append(detail)
        if USE_MARGIN:
            if "short_ratio" in h:
                fire = "🔥" if h["short_ratio"] >= SHORT_RATIO_HOT else ""
                lines.append(f"   券資比 {fire}{h['short_ratio']:.1f}%｜融資{MARGIN_DAYS}日 {h['margin_chg']:+,.0f} 張")
            else:
                lines.append("   資券未知")
    if len(hits) > MAX_RESULTS:
        lines.append(f"…其餘 {len(hits) - MAX_RESULTS} 檔省略")
    if chip_note:
        lines += ["", f"⚠️ {chip_note}"]
    if margin_note:
        lines += ([] if chip_note else [""]) + [f"⚠️ {margin_note}"]
    lines += ["", "※ 規則篩選結果，非買賣建議"]
    return "\n".join(lines)


def high_price_trend(frames: dict, tickers: dict[str, str], data_date, exclude=()) -> list[dict]:
    """
    已在多頭中的高價股：主名單只抓「翻紅當天」，高價股多半早就翻紅而看不到，另外列一份。
    條件：收盤 ≥ HIGH_PRICE_MIN、流動性達標、柱狀體 > 0、DIF > 0、站上 20MA 與 60MA。
    exclude 是主名單已列的代號，不重複列。依翻紅天數由少到多排序。
    """
    out = []
    for s, df in frames.items():
        if s in exclude or s not in tickers or df.index[-1].date() != data_date:
            continue
        df = df.dropna(subset=["Close", "Volume"])
        if len(df) < 130:
            continue
        close, vol = df["Close"], df["Volume"]
        if close.iloc[-1] < HIGH_PRICE_MIN or vol.iloc[-20:].mean() / 1000 < MIN_AVG_VOL_LOTS:
            continue
        dif, hist = macd_hist(close)
        ma20, ma60 = close.rolling(20).mean().iloc[-1], close.rolling(60).mean().iloc[-1]
        if not (hist.iloc[-1] > 0 and dif.iloc[-1] > 0 and close.iloc[-1] > ma20 and close.iloc[-1] > ma60):
            continue
        neg = (hist <= 0).to_numpy().nonzero()[0]   # 最後一根非正柱之後的天數 = 已翻紅幾天
        out.append({
            "symbol": s, "name": tickers[s],
            "close": float(close.iloc[-1]),
            "chg": float(close.iloc[-1] / close.iloc[-2] - 1) * 100,
            "bias": float(close.iloc[-1] / ma20 - 1) * 100,
            "days": int(len(hist) - 1 - neg[-1]) if len(neg) else len(hist),
        })
    return sorted(out, key=lambda x: (x["days"], -x["chg"]))


def build_high_price_message(rows: list[dict], data_date) -> str:
    lines = [f"💎 多頭中的高價股（≥{HIGH_PRICE_MIN} 元，資料日 {data_date}）",
             "條件：MACD 柱狀體為正、DIF > 0、站上 20MA 與 60MA", ""]
    if not rows:
        lines.append("今天沒有符合的高價股。")
    for h in rows[:HIGH_PRICE_MAX]:
        hot = " ⚠️" if MAX_BIAS is not None and h["bias"] > MAX_BIAS else ""
        lines.append(f"{h['symbol'].split('.')[0]} {h['name']}  {h['close']:,.0f} ({h['chg']:+.1f}%)"
                     f"｜翻紅第 {h['days']} 天｜乖離 {h['bias']:+.1f}%{hot}")
    if len(rows) > HIGH_PRICE_MAX:
        lines.append(f"…其餘 {len(rows) - HIGH_PRICE_MAX} 檔省略（翻紅更久）")
    lines += ["", "※ 這份只看趨勢，不要求當天翻紅與放量；⚠️ = 乖離超過上限，非買賣建議"]
    return "\n".join(lines)


def main(dry_run: bool = False, do_backfill: bool = False):
    load_env()
    if not dry_run:
        missing = [k for k in ("TG_TOKEN", "TG_CHAT_ID") if not os.environ.get(k)]
        if missing:
            raise SystemExit(f"缺少環境變數 {', '.join(missing)}；"
                             f"本機測試請改用 python screener.py --dry-run")

    today = datetime.now(ZoneInfo("Asia/Taipei")).date()

    market_ok, market_note = market_status() if USE_MARKET_FILTER else (True, "濾網未啟用")
    if not market_ok:
        notify(f"📉 大盤濾網未過，今天不出名單\n{market_note}", dry_run)
        # 不出名單也照樣掃描，追蹤清單仍要每天檢查（只是當天不加入新股）

    tickers = get_tickers()
    print(f"共 {len(tickers)} 檔，開始掃描…")
    hits, data_date, funnel, frames = scan(tickers)
    if data_date is None:
        notify("⚠️ 今天抓不到任何股價資料，請檢查 Yahoo 是否擋連線。", dry_run)
        return
    if data_date != today:
        print(f"[提醒] 最新資料日是 {data_date}，不是今天（休市或資料未更新）。")
    if not market_ok:
        hits = []
    picked = list(hits)        # 通過到「放量」的全部，追蹤清單用（不受籌碼過濾、訊息檔數上限影響）

    if market_ok:
        chip_note, chip_pass = "", None
        if USE_CHIPS and hits:
            chip_note = add_chips(hits, data_date)
            if CHIPS_MODE == "filter":
                hits = [h for h in hits if chip_ok(h)]
                chip_pass = len(hits)

        margin_note = add_margin(hits, data_date) if USE_MARGIN and hits else ""

        msg = build_message(hits, data_date, len(tickers), funnel, market_note, chip_note, chip_pass,
                            margin_note)
        notify(msg, dry_run)

        if HIGH_PRICE_MIN is not None:
            rows = high_price_trend(frames, tickers, data_date, exclude={h["symbol"] for h in picked})
            notify(build_high_price_message(rows, data_date), dry_run)

    # ---------- 追蹤清單 ----------
    twii = tracker.fetch_index()
    if do_backfill:
        print(f"補登過去 {tracker.TRACK_DAYS} 個交易日…", flush=True)
        state, history = tracker.backfill(frames, tickers, data_date, twii, USE_MARKET_FILTER)
    else:
        state, history = tracker.load(), None
    missing = [e["symbol"] for e in state["active"] if e["symbol"] not in frames]
    frames = {**frames, **tracker.fetch_frames(missing)}
    tracker.step(state, data_date, frames, picked)
    notify(tracker.build_message(state, frames, data_date, twii), dry_run)
    if history is not None:
        notify(tracker.backfill_summary(history, state, frames, data_date), dry_run)
    if not dry_run:
        tracker.save(state)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="台股每日 MACD 翻紅篩選")
    ap.add_argument("--dry-run", action="store_true",
                    help="照常掃描，訊息只印在終端機，不送 Telegram，也不寫入追蹤清單")
    ap.add_argument("--backfill", action="store_true",
                    help=f"用歷史股價重建追蹤清單（過去 {tracker.TRACK_DAYS} 個交易日），會覆蓋現有清單")
    args = ap.parse_args()
    main(dry_run=args.dry_run, do_backfill=args.backfill)

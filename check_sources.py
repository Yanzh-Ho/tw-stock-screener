"""
外部連線逐項檢查工具（實測用，不送 Telegram）。

用法：
  python check_sources.py openapi    # 證交所 / 櫃買 OpenAPI 欄位
  python check_sources.py yahoo      # yfinance 批次下載 5 檔 + ^TWII
  python check_sources.py finmind    # FinMind 只送 1 次請求（2330）
  python check_sources.py telegram   # 只驗證 token / chat_id 可用（getMe）

FinMind 會封鎖短時間內大量錯誤請求的 IP，所以 finmind 這一項每次執行只送 1 個請求，
失敗就直接印出原始回應供檢查，不重試。
"""
import json
import sys

import pandas as pd
import requests

import screener

SAMPLE = ["2330.TW", "2317.TW", "2454.TW", "6488.TWO", "3105.TWO"]


def check_openapi() -> bool:
    ok = True
    for name, url, code_key, name_key in [
        ("證交所 TWSE", screener.TWSE_URL, "Code", "Name"),
        ("櫃買 TPEX", screener.TPEX_URL, "SecuritiesCompanyCode", "CompanyName"),
    ]:
        try:
            r = requests.get(url, timeout=60)
            r.raise_for_status()
            data = r.json()
            keys = list(data[0].keys())
            has = code_key in keys and name_key in keys
            codes = [d[code_key] for d in data if screener.is_common_stock(d[code_key])]
            print(f"\n[{name}] HTTP {r.status_code}  共 {len(data)} 筆")
            print(f"  欄位：{keys}")
            print(f"  需要的 {code_key}/{name_key} 存在：{'✅' if has else '❌'}")
            print(f"  資料日(ROC)：{data[0].get('Date')}")
            print(f"  4 碼普通股：{len(codes)} 檔（去重後 {len(set(codes))}）")
            print(f"  範例：{[(d[code_key], d[name_key]) for d in data if d[code_key] in ('2330', '6488', '3105')]}")
            ok = ok and has and len(codes) > 0
        except Exception as e:
            print(f"\n[{name}] ❌ 失敗 {type(e).__name__}: {e}")
            ok = False
    return ok


def check_yahoo() -> bool:
    import yfinance as yf

    print(f"yfinance {yf.__version__}")
    data = yf.download(SAMPLE, period="2y", interval="1d", group_by="ticker",
                       auto_adjust=True, threads=True, progress=False)
    print(f"\n[批次下載 {len(SAMPLE)} 檔] shape={data.shape}")
    print(f"  columns.nlevels={data.columns.nlevels}")
    print(f"  第一層欄位：{list(data.columns.levels[0]) if data.columns.nlevels > 1 else list(data.columns)}")
    print(f"  第二層欄位：{list(data.columns.levels[1]) if data.columns.nlevels > 1 else '—'}")
    print(f"  index: {type(data.index).__name__}  tz={getattr(data.index, 'tz', None)}")

    ok = True
    for s in SAMPLE:
        try:
            df = data[s].dropna(subset=["Close"])
        except KeyError as e:
            print(f"  {s}: ❌ data[s] KeyError {e}")
            ok = False
            continue
        need = {"Close", "Volume"}
        missing = need - set(df.columns)
        res, passed = screener.check(df)
        print(f"  {s}: {len(df)} 根K  最後 {df.index[-1].date()}  "
              f"收 {df['Close'].iloc[-1]:.2f}  量 {df['Volume'].iloc[-1]:,.0f}  "
              f"缺欄位={missing or '無'}  check()通過 {passed}/{len(screener.STAGES)} 關")
        if missing or len(df) < 130:
            ok = False

    # 單檔批次（最後一批可能只剩 1 檔）的欄位結構是否一樣
    one = yf.download(["2330.TW"], period="1mo", interval="1d", group_by="ticker",
                      auto_adjust=True, threads=True, progress=False)
    print(f"\n[單檔批次] nlevels={one.columns.nlevels}  "
          f"data['2330.TW'] 可取用：{'✅' if '2330.TW' in (one.columns.levels[0] if one.columns.nlevels > 1 else []) else '❌'}")

    print("\n[^TWII 大盤]")
    mkt_ok, note = screener.market_status()
    print(f"  market_status() -> {mkt_ok}, {note}")
    if "抓不到" in note:
        ok = False
    return ok


def check_finmind() -> bool:
    """只送 1 次請求。"""
    import os
    token = os.environ.get("FINMIND_TOKEN", "")
    print(f"FINMIND_TOKEN：{'已設定（' + str(len(token)) + ' 字元）' if token else '未設定（走匿名額度）'}")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    params = {
        "dataset": "TaiwanStockInstitutionalInvestorsBuySell",
        "data_id": "2330",
        "start_date": "2026-09-20",
    }
    r = requests.get(screener.FINMIND_URL, headers=headers, timeout=30, params=params)
    print(f"HTTP {r.status_code}")
    if r.status_code != 200:
        print("❌ 非 200，原始回應（不重試）：")
        print(r.text[:800])
        return False
    payload = r.json()
    print(f"  msg={payload.get('msg')!r}  status={payload.get('status')!r}")
    rows = payload.get("data", [])
    print(f"  data 筆數：{len(rows)}")
    if not rows:
        print("❌ data 為空")
        return False
    df = pd.DataFrame(rows)
    print(f"  欄位：{list(df.columns)}")
    print(f"  name 的值：{sorted(df['name'].unique())}")
    print(f"  date 範圍：{df['date'].min()} ~ {df['date'].max()}  (dtype={df['date'].dtype})")
    print("  最後一天原始列：")
    print(df[df["date"] == df["date"].max()].to_string(index=False))
    need = {"date", "buy", "sell", "name"}
    missing = need - set(df.columns)
    print(f"  需要的 {sorted(need)} 缺：{missing or '無'}")
    names = set(df["name"].unique())
    for want in ("Foreign_Investor", "Investment_Trust"):
        print(f"  name 含 {want}：{'✅' if want in names else '❌'}")
    return not missing and {"Foreign_Investor", "Investment_Trust"} <= names


def check_telegram() -> bool:
    import os
    token = os.environ.get("TG_TOKEN", "")
    chat_id = os.environ.get("TG_CHAT_ID", "")
    if not token or not chat_id:
        print("⚠️ TG_TOKEN / TG_CHAT_ID 未設定，跳過（--dry-run 不需要）")
        return False
    r = requests.get(f"https://api.telegram.org/bot{token}/getMe", timeout=30)
    print(f"getMe HTTP {r.status_code}: {json.dumps(r.json(), ensure_ascii=False)[:300]}")
    print(f"TG_CHAT_ID = {chat_id}")
    return r.status_code == 200


if __name__ == "__main__":
    screener.load_env()
    which = sys.argv[1] if len(sys.argv) > 1 else ""
    fn = {"openapi": check_openapi, "yahoo": check_yahoo,
          "finmind": check_finmind, "telegram": check_telegram}.get(which)
    if fn is None:
        print(__doc__)
        sys.exit(2)
    print(f"===== {which} =====")
    result = fn()
    print(f"\n===== {which}: {'✅ 通過' if result else '❌ 未通過'} =====")
    sys.exit(0 if result else 1)

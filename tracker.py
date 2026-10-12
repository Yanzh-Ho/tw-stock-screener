"""
追蹤清單：每日入選（通過到「放量」）的股票加入清單，之後每天檢查是否續留。

狀態判定（以資料日收盤）：
  ✅ 續留：收盤在 20MA 之上
  ⚠️ 警示：仍在 20MA 之上，但 MACD 柱狀體已翻負
  ❌ 移除：收盤跌破 20MA
  🎓 期滿：追蹤滿 TRACK_DAYS 個交易日自動移出

清單存在 tracking.json，由 workflow 每次執行後 commit 回 repo；dry-run 不寫入。
"""
import json
import time
from datetime import date
from pathlib import Path

import pandas as pd

TRACK_DAYS = 20            # 追蹤幾個交易日後期滿移出
STATE_FILE = Path(__file__).with_name("tracking.json")

MARK = {"ok": "✅", "warn": "⚠️", "drop": "❌", "grad": "🎓", "nodata": "⏸️"}
REASON = {"drop": "跌破20MA", "grad": f"期滿{TRACK_DAYS}日"}


# ---------- 存取 ----------

def load() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"as_of": None, "active": [], "removed_today": []}


def save(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# ---------- 資料 ----------

def upto(df: pd.DataFrame, day: date) -> pd.DataFrame:
    """截到 day（含）為止的日線。"""
    return df[df.index.date <= day]


def fetch_frames(symbols: list[str]) -> dict[str, pd.DataFrame]:
    """補抓不在掃描結果裡的追蹤股（例如上櫃清單抓失敗那天）。"""
    import yfinance as yf

    frames = {}
    if not symbols:
        return frames
    data = yf.download(symbols, period="1y", interval="1d", group_by="ticker",
                       auto_adjust=True, threads=True, progress=False)
    for s in symbols:
        try:
            df = data[s].dropna(subset=["Close"])
        except KeyError:
            continue
        if not df.empty:
            frames[s] = df
    time.sleep(2)
    return frames


def fetch_index() -> pd.Series:
    """加權指數收盤，index 為不帶時區的日期。抓不到回傳空 Series。"""
    try:
        import yfinance as yf
        close = yf.Ticker("^TWII").history(period="2y")["Close"].dropna()
        return pd.Series(close.values, index=pd.to_datetime(close.index.date))
    except Exception as e:
        print(f"[警告] 追蹤清單用的加權指數抓取失敗：{e}")
        return pd.Series(dtype=float)


def index_ret(twii: pd.Series, start: str, end: date):
    """加權指數從 start 收盤到 end 收盤的漲跌（%）；資料不足回傳 None。"""
    if twii.empty:
        return None
    a, b = twii.asof(pd.Timestamp(start)), twii.asof(pd.Timestamp(end))
    if pd.isna(a) or pd.isna(b):
        return None
    return (b / a - 1) * 100


# ---------- 判定 ----------

def evaluate(entry: dict, df: pd.DataFrame | None, day: date) -> dict:
    """回傳 {status, price, ret, held}。df 沒有 day 當天資料（停牌等）時 status = nodata，不移除。"""
    from screener import macd_hist

    out = {"status": "nodata", "price": entry["entry_price"], "ret": 0.0, "held": None}
    if df is None:
        return out
    close = upto(df, day)["Close"].dropna()
    if close.empty:
        return out
    entry_day = date.fromisoformat(entry["entry_date"])
    price = float(close.iloc[-1])
    out.update(price=price, ret=(price / entry["entry_price"] - 1) * 100,
               held=int(sum(1 for d in close.index.date if entry_day < d <= day)))
    if close.index[-1].date() != day or len(close) < 35:
        return out
    ma20 = close.rolling(20).mean().iloc[-1]
    _, hist = macd_hist(close)
    if price < ma20:
        out["status"] = "drop"
    elif out["held"] >= TRACK_DAYS:
        out["status"] = "grad"
    elif hist.iloc[-1] < 0:
        out["status"] = "warn"
    else:
        out["status"] = "ok"
    return out


def step(state: dict, day: date, frames: dict, hits: list[dict]) -> None:
    """
    以 day 收盤更新清單：先檢查既有追蹤股（跌破 / 期滿就移出），再把當天入選股加入。
    同一個資料日重跑（補發）時不再變動清單，只沿用上次的移除紀錄。
    """
    if state["as_of"] and date.fromisoformat(state["as_of"]) >= day:
        return
    keep, removed = [], []
    for e in state["active"]:
        r = evaluate(e, frames.get(e["symbol"]), day)
        if r["status"] in ("drop", "grad"):
            removed.append({**e, "exit_date": day.isoformat(), "exit_price": r["price"],
                            "reason": r["status"], "ret": r["ret"]})
        else:
            keep.append(e)
    tracked = {e["symbol"] for e in keep}
    for h in hits:
        if h["symbol"] not in tracked:
            keep.append({"symbol": h["symbol"], "name": h["name"],
                         "entry_date": day.isoformat(), "entry_price": round(h["close"], 2)})
            tracked.add(h["symbol"])
    state.update(as_of=day.isoformat(), active=keep, removed_today=removed)


# ---------- 補登 ----------

def trading_days(frames: dict, before: date, n: int) -> list[date]:
    """從日線推出 before 之前的最近 n 個交易日（至少一半股票有資料的日期才算）。"""
    counts: dict[date, int] = {}
    for df in frames.values():
        for d in df.index[-n - 10:].date:
            counts[d] = counts.get(d, 0) + 1
    days = sorted(d for d, c in counts.items() if c >= len(frames) / 2 and d < before)
    return days[-n:]


def backfill(frames: dict, names: dict, data_date: date, twii: pd.Series, market_filter: bool):
    """
    用歷史股價逐日重算過去 TRACK_DAYS 個交易日的入選股（價量條件到「放量」為止），
    並逐日套用移除規則，回傳 (重建的清單狀態, 期間所有入選紀錄)。
    data_date 當天不在這裡處理，交給正常流程的 step()。
    """
    from screener import check

    state = {"as_of": None, "active": [], "removed_today": []}
    history = []      # 每一筆入選，最後補上結果
    for day in trading_days(frames, data_date, TRACK_DAYS):
        hits = []
        if not market_filter or twii.empty or _market_ok(twii, day):
            for s, df in frames.items():
                d = upto(df, day)
                if d.empty or d.index[-1].date() != day:
                    continue
                res, _ = check(d)
                if res:
                    hits.append({"symbol": s, "name": names.get(s, s), **res})
        step(state, day, frames, hits)
        for r in state["removed_today"]:
            _close(history, r)
        for e in state["active"]:
            if e["entry_date"] == day.isoformat():
                history.append({**e, "outcome": None})
        print(f"  補登 {day}：入選 {len(hits)} 檔，移除 {len(state['removed_today'])} 檔，"
              f"清單 {len(state['active'])} 檔", flush=True)
    return state, history


def _market_ok(twii: pd.Series, day: date) -> bool:
    s = twii[twii.index <= pd.Timestamp(day)]
    return len(s) < 20 or bool(s.iloc[-1] > s.iloc[-20:].mean())


def _close(history: list[dict], removed: dict) -> None:
    for h in history:
        if h["symbol"] == removed["symbol"] and h["entry_date"] == removed["entry_date"]:
            h.update(outcome=removed["reason"], ret=removed["ret"], exit_date=removed["exit_date"])


def backfill_summary(history: list[dict], state: dict, frames: dict, data_date: date) -> str:
    """補登摘要。history 由 backfill() 產生，state 是已跑完 data_date 的清單。"""
    for r in state["removed_today"]:
        _close(history, r)
    for h in history:
        if h["outcome"] is None:
            h["ret"] = evaluate(h, frames.get(h["symbol"]), data_date)["ret"]
    groups = [("續留中", [h for h in history if h["outcome"] is None]),
              ("已移除（跌破20MA）", [h for h in history if h["outcome"] == "drop"]),
              ("已移除（期滿）", [h for h in history if h["outcome"] == "grad"])]
    days = trading_days(frames, data_date, TRACK_DAYS)
    lines = [f"🗂 追蹤清單補登摘要（{days[0]} ～ {days[-1]}，共 {len(days)} 個交易日）",
             f"期間共選出 {len(history)} 檔次（報酬算到 {data_date} 收盤或移除當天）", ""]
    for label, g in groups:
        avg = f"平均 {_pct(sum(h['ret'] for h in g) / len(g))}" if g else "—"
        lines.append(f"{label}：{len(g)} 檔｜{avg}")
    for label, g in groups[1:]:
        if g:
            lines += ["", f"【{label}】"]
            for h in sorted(g, key=lambda x: x["ret"], reverse=True):
                lines.append(f"{_label(h)}  {_md(h['entry_date'])}→{_md(h['exit_date'])}  {_pct(h['ret'])}")
    return "\n".join(lines)


# ---------- 訊息 ----------

def _label(e: dict) -> str:
    return f"{e['symbol'].split('.')[0]} {e['name']}"


def _pct(x: float) -> str:
    return f"{round(x, 1) + 0.0:+.1f}%"     # + 0.0 把 -0.0 變成 0.0


def _md(iso: str) -> str:
    return iso[5:].replace("-", "/")


def build_message(state: dict, frames: dict, data_date: date, twii: pd.Series) -> str:
    lines = [f"📋 追蹤清單（資料日 {data_date} 收盤）", "", "【今日移除】"]
    removed = state["removed_today"] if state["as_of"] == data_date.isoformat() else []
    if not removed:
        lines.append("無")
    for r in removed:
        lines.append(f"{MARK[r['reason']]} {_label(r)}  {REASON[r['reason']]}｜"
                     f"{_md(r['entry_date'])} {r['entry_price']:,.2f} → {r['exit_price']:,.2f}｜{_pct(r['ret'])}")

    rows = [(e, evaluate(e, frames.get(e["symbol"]), data_date)) for e in state["active"]]
    rows.sort(key=lambda x: x[1]["ret"], reverse=True)
    lines += ["", f"【續留中 {len(rows)} 檔】"]
    if not rows:
        lines.append("無")
    for e, r in rows:
        held = "—" if r["held"] is None else f"{r['held']} 日"
        lines.append(f"{MARK[r['status']]} {_label(e)}  {_pct(r['ret'])}")
        lines.append(f"   {_md(e['entry_date'])} 入選 {e['entry_price']:,.2f} → {r['price']:,.2f}｜持有 {held}")

    if rows:
        avg = sum(r["ret"] for _, r in rows) / len(rows)
        idx = [index_ret(twii, e["entry_date"], data_date) for e, _ in rows]
        idx = [x for x in idx if x is not None]
        bench = f"加權同期 {_pct(sum(idx) / len(idx))}" if idx else "加權同期 —（指數資料抓不到）"
        lines += ["", f"清單平均報酬 {_pct(avg)}｜{bench}（各檔入選日起算的平均）"]
    lines += ["", "✅續留 ⚠️柱狀體翻負 ❌跌破20MA 🎓期滿 ⏸️今日無資料"]
    return "\n".join(lines)

"""
回測：把 screener.py 的「MACD 翻紅 + 動能」條件套到過去約 2 年的每一個交易日，
看訊號出現之後實際表現如何，並比較不同參數組合、不同盤勢下的差異。

規則（盡量貼近實際操作）：
  - 訊號日 t 收盤符合條件 → t+1 開盤買進
  - 出場（跟追蹤清單一樣）：收盤跌破 20MA 當天收盤賣出；持有滿 TRACK_DAYS 個交易日期滿賣出
  - 另外算固定持有 5 / 10 / 20 日的報酬做參考
  - 交易成本：手續費 0.1425% × 2 + 證交稅 0.3%（來回約 0.585%）
  - 基準：同一段期間加權指數的漲跌，算超額報酬

限制：
  - 籌碼（法人買超）、融資融券需要逐檔查 FinMind，回測不納入
  - 週線條件用「上一個完整週」的週線 MACD，避免偷看未來
  - 股票清單是「今天」還在上市櫃的股票，已下市的不在裡面（倖存者偏差，會讓結果略為樂觀）

用法：
  python backtest.py                 # 下載資料、回測、輸出 reports/
  python backtest.py --cache data.pkl  # 下載後存成快取；下次同參數直接讀快取
"""
import argparse
import html
import json
import math
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

import screener as sc
from tracker import TRACK_DAYS

PERIOD = "3y"              # 下載長度；前 130 根做暖機，實際回測約 2.5 年
COST = 0.001425 * 2 + 0.003
HORIZONS = (5, 10, 20)
OUT = Path(__file__).with_name("reports")

# 參數組合：key = 顯示名稱，value = 覆蓋 base 的設定
BASE = dict(min_vol=sc.MIN_AVG_VOL_LOTS, vol_ratio=sc.VOL_RATIO, zero=sc.USE_ZERO_LINE,
            ma60=sc.USE_MA60, bias=sc.MAX_BIAS, rising=sc.REQUIRE_MA_RISING,
            weekly=False, market=False)
VARIANTS = {
    "目前設定": {},
    "＋週線為正": dict(weekly=True),
    "＋大盤>20MA": dict(market=True),
    "＋20MA上揚": dict(rising=True),
    "量比 1.2": dict(vol_ratio=1.2),
    "量比 2.0": dict(vol_ratio=2.0),
    "乖離 ≤6%": dict(bias=6.0),
    "不要求零軸": dict(zero=False),
    "收緊組合": dict(weekly=True, rising=True, bias=6.0),
}


# ---------- 資料 ----------

def download(symbols: list[str]) -> dict[str, pd.DataFrame]:
    import yfinance as yf

    frames = {}
    n = (len(symbols) + sc.BATCH - 1) // sc.BATCH
    for i in range(0, len(symbols), sc.BATCH):
        batch = symbols[i:i + sc.BATCH]
        data = yf.download(batch, period=PERIOD, interval="1d", group_by="ticker",
                           auto_adjust=True, threads=True, progress=False)
        got = 0
        for s in batch:
            try:
                df = data[s].dropna(subset=["Close"])
            except KeyError:
                continue
            if not df.empty:
                df.index = pd.to_datetime(df.index).tz_localize(None).normalize()
                frames[s] = df[["Open", "High", "Low", "Close", "Volume"]]
                got += 1
        print(f"  批次 {i // sc.BATCH + 1}/{n}：{got}/{len(batch)} 檔", flush=True)
        time.sleep(2)
    return frames


def download_index() -> pd.Series:
    import yfinance as yf

    s = yf.Ticker("^TWII").history(period=PERIOD)["Close"].dropna()
    s.index = pd.to_datetime(s.index).tz_localize(None).normalize()
    return s


# 出場規則比較：名稱 → 說明。全部「收盤判斷、收盤賣出」，順勢類最長抱 LONG_HOLD 日
LONG_HOLD = 40
EXITS = {
    "ma20": f"跌破20MA（目前追蹤清單，最長{TRACK_DAYS}日）",
    "ma20x2": f"連續2天收在20MA下（最長{TRACK_DAYS}日）",
    "hold20": "固定抱20日",
    "stop7": "停損-7%，否則抱20日",
    "ma60": f"跌破60MA（最長{LONG_HOLD}日）",
    "trail10": f"從最高收盤回落10%（最長{LONG_HOLD}日）",
    "stop7_trail15": f"停損-7%＋從最高回落15%（最長{LONG_HOLD}日）",
}


def exit_at(rule: str, t: int, entry: float, cv, m20, m60):
    """回傳 (出場 index, 原因)；資料不夠走完回傳 None。"""
    n = len(cv)
    cap = LONG_HOLD if rule in ("ma60", "trail10", "stop7_trail15") else TRACK_DAYS
    peak, below = entry, 0
    for j in range(t + 1, min(t + 1 + cap, n)):
        peak = max(peak, cv[j])
        if rule == "ma20" and cv[j] < m20[j]:
            return j, "drop"
        if rule == "ma20x2":
            below = below + 1 if cv[j] < m20[j] else 0
            if below >= 2:
                return j, "drop"
        if rule in ("stop7", "stop7_trail15") and cv[j] <= entry * 0.93:
            return j, "drop"
        if rule == "ma60" and cv[j] < m60[j]:
            return j, "drop"
        if rule == "trail10" and cv[j] <= peak * 0.90:
            return j, "drop"
        if rule == "stop7_trail15" and cv[j] <= peak * 0.85:
            return j, "drop"
    if t + cap < n:
        return t + cap, "grad"
    return None


# ---------- 訊號與結果 ----------

def candidates(sym: str, name: str, df: pd.DataFrame, twii: pd.Series) -> pd.DataFrame:
    """回傳這檔股票所有「流動性 + MACD 翻紅」的日子，附上各條件是否成立與事後報酬。"""
    df = df.dropna(subset=["Close", "Volume"])
    if len(df) < 160:
        return pd.DataFrame()
    o, c, v = df["Open"], df["Close"], df["Volume"]
    dif, hist = sc.macd_hist(c)
    ma20, ma60 = c.rolling(20).mean(), c.rolling(60).mean()
    liq = v.rolling(20).mean() / 1000
    ratio = v / v.shift(1).rolling(5).mean()
    _, wh = sc.macd_hist(c.resample("W-FRI").last().dropna())
    weekly = wh.shift(1).reindex(c.index, method="bfill")   # 上一個完整週

    idx = np.arange(len(c))
    sig = (idx >= 129) & (hist.shift(1) < 0).to_numpy() & (hist > 0).to_numpy()
    rows = []
    cv, ov, m20, m60 = c.to_numpy(), o.to_numpy(), ma20.to_numpy(), ma60.to_numpy()
    for t in np.nonzero(sig)[0]:
        if t + 1 >= len(c) or not np.isfinite(ov[t + 1]) or ov[t + 1] <= 0:
            continue
        entry = ov[t + 1]
        exits = {k: exit_at(k, t, entry, cv, m20, m60) for k in EXITS}
        if exits["ma20"] is None:
            continue              # 還沒走完，不算
        exit_i, reason = exits["ma20"]
        ret = cv[exit_i] / entry - 1 - COST
        d0, d1 = c.index[t], c.index[exit_i]
        bench = twii.asof(d1) / twii.asof(c.index[t + 1]) - 1 if len(twii) else np.nan
        row = {
            "symbol": sym, "name": name, "date": d0, "exit_date": d1, "reason": reason,
            "hold": int(exit_i - t), "ret": ret, "bench": bench, "excess": ret - bench,
            "close": cv[t], "liq": liq.iloc[t], "ratio": ratio.iloc[t],
            "zero": bool(dif.iloc[t] > 0), "above20": bool(cv[t] > m20[t]),
            "above60": bool(cv[t] > ma60.iloc[t]),
            "bias": (cv[t] / m20[t] - 1) * 100,
            "rising": bool(m20[t] > ma20.iloc[t - sc.MA_SLOPE_DAYS]),
            "weekly": bool(weekly.iloc[t] > 0) if pd.notna(weekly.iloc[t]) else False,
        }
        for k, e in exits.items():
            if e is None:
                row[f"x_{k}"], row[f"xh_{k}"], row[f"xb_{k}"] = np.nan, np.nan, np.nan
            else:
                row[f"x_{k}"] = cv[e[0]] / entry - 1 - COST
                row[f"xh_{k}"] = e[0] - t
                row[f"xb_{k}"] = row[f"x_{k}"] - (twii.asof(c.index[e[0]]) / twii.asof(c.index[t + 1]) - 1 if len(twii) else np.nan)
        for h in HORIZONS:
            row[f"r{h}"] = cv[t + h] / entry - 1 - COST if t + h < len(c) else np.nan
        rows.append(row)
    return pd.DataFrame(rows)


def add_regime(cand: pd.DataFrame, twii: pd.Series) -> pd.DataFrame:
    ma = twii.rolling(20).mean()
    up = twii > ma
    rising = ma > ma.shift(5)
    reg = pd.Series("盤整", index=twii.index)
    reg[up & rising] = "多頭"
    reg[~up & ~rising] = "空頭"
    cand["market_ok"] = up.reindex(cand["date"], method="ffill").to_numpy()
    cand["regime"] = reg.reindex(cand["date"], method="ffill").to_numpy()
    return cand


def select(cand: pd.DataFrame, p: dict) -> pd.DataFrame:
    m = (cand["liq"] >= p["min_vol"]) & cand["above20"] & (cand["ratio"] >= p["vol_ratio"])
    if p["zero"]:
        m &= cand["zero"]
    if p["ma60"]:
        m &= cand["above60"]
    if p["bias"] is not None:
        m &= cand["bias"] <= p["bias"]
    if p["rising"]:
        m &= cand["rising"]
    if p["weekly"]:
        m &= cand["weekly"]
    if p["market"]:
        m &= cand["market_ok"].astype(bool)
    return cand[m]


def exit_stats(t: pd.DataFrame) -> dict:
    out = {}
    for k, desc in EXITS.items():
        r = t[f"x_{k}"].dropna()
        if r.empty:
            continue
        sub = t.loc[r.index]
        w, l = r[r > 0].sum(), -r[r <= 0].sum()
        out[desc] = {"n": int(len(r)), "win": float((r > 0).mean()), "avg": float(r.mean()),
                     "median": float(r.median()), "excess": float(sub[f"xb_{k}"].mean()),
                     "pf": float(w / l) if l > 0 else math.inf, "hold": float(sub[f"xh_{k}"].mean())}
    return out


def stats(t: pd.DataFrame) -> dict:
    if t.empty:
        return {"n": 0}
    wins, losses = t.loc[t["ret"] > 0, "ret"].sum(), -t.loc[t["ret"] <= 0, "ret"].sum()
    out = {
        "n": int(len(t)),
        "days": int(t["date"].nunique()),
        "win": float((t["ret"] > 0).mean()),
        "avg": float(t["ret"].mean()),
        "median": float(t["ret"].median()),
        "excess": float(t["excess"].mean()),
        "beat": float((t["excess"] > 0).mean()),
        "pf": float(wins / losses) if losses > 0 else math.inf,
        "hold": float(t["hold"].mean()),
        "drop_rate": float((t["reason"] == "drop").mean()),
    }
    for h in HORIZONS:
        out[f"r{h}"] = float(t[f"r{h}"].mean())
    return out


# ---------- 報告 ----------

def pct(x, d=1):
    return "—" if x is None or (isinstance(x, float) and not math.isfinite(x)) else f"{x * 100:+.{d}f}%"


def bar_svg(labels, values, w=720, h=240, fmt=pct):
    """簡單長條圖（正綠負紅），values 為小數。"""
    if not values:
        return ""
    pad_l, pad_b, pad_t = 48, 40, 16
    vmax = max(max(values), 0) or 0.01
    vmin = min(min(values), 0)
    span = (vmax - vmin) or 0.01
    bw = (w - pad_l - 8) / len(values)
    y = lambda val: pad_t + (vmax - val) / span * (h - pad_t - pad_b)
    parts = [f'<svg viewBox="0 0 {w} {h}" class="chart" role="img">',
             f'<line x1="{pad_l}" x2="{w - 4}" y1="{y(0):.1f}" y2="{y(0):.1f}" class="axis"/>']
    for k in (vmax, vmin):
        if k:
            parts.append(f'<text x="{pad_l - 6}" y="{y(k) + 4:.1f}" class="tick" text-anchor="end">{fmt(k, 0)}</text>')
    step = max(1, len(labels) // 12)
    for i, (lab, val) in enumerate(zip(labels, values)):
        x = pad_l + i * bw + bw * 0.15
        top, bot = sorted((y(val), y(0)))
        cls = "pos" if val >= 0 else "neg"
        parts.append(f'<rect x="{x:.1f}" y="{top:.1f}" width="{bw * 0.7:.1f}" height="{max(bot - top, 1):.1f}" class="{cls}">'
                     f'<title>{html.escape(str(lab))}：{fmt(val)}</title></rect>')
        if i % step == 0:
            parts.append(f'<text x="{x + bw * 0.35:.1f}" y="{h - pad_b + 16}" class="tick" text-anchor="middle">{html.escape(str(lab))}</text>')
    parts.append("</svg>")
    return "".join(parts)


def table(head, rows, cls=""):
    th = "".join(f"<th>{html.escape(h)}</th>" for h in head)
    tr = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f'<div class="tw"><table class="{cls}"><thead><tr>{th}</tr></thead><tbody>{tr}</tbody></table></div>'


def color(x):
    if x is None or not math.isfinite(x):
        return "—"
    return f'<span class="{"pos" if x > 0 else "neg"}">{pct(x)}</span>'


def findings(res: dict, regimes: dict, weekly_split: dict, exits_res: dict | None = None) -> list[str]:
    """自動產生幾條重點結論。"""
    out = []
    if exits_res:
        er = exits_res.get("目前設定", {})
        if er:
            cur = er[EXITS["ma20"]]
            best_k, best = max(er.items(), key=lambda kv: kv[1]["excess"])
            if best is cur:
                out.append(f"出場規則：以超額報酬看，目前「跌破20MA就賣」已經是最好的（{pct(cur['excess'])}）；"
                           f"抱比較久的規則平均報酬較高，但主要是吃到大盤漲幅，超額沒有比較好。")
            else:
                out.append(f"出場規則：目前「跌破20MA就賣」平均超額 {pct(cur['excess'])}；"
                           f"改成「{best_k}」平均超額 {pct(best['excess'])}、平均每筆 {pct(best['avg'])}、"
                           f"平均抱 {best['hold']:.0f} 日。")
    base = res["目前設定"]
    if base["n"]:
        out.append(f"目前設定在回測期間共出現 {base['n']} 次訊號（{base['days']} 個交易日有訊號），"
                   f"照追蹤清單規則出場，勝率 {base['win'] * 100:.0f}%、平均每筆 {pct(base['avg'])}（已扣成本），"
                   f"相對加權平均超額 {pct(base['excess'])}。")
    ranked = sorted(((k, v) for k, v in res.items() if v["n"] >= 30), key=lambda kv: kv[1]["excess"], reverse=True)
    if ranked and ranked[0][0] != "目前設定":
        k, v = ranked[0]
        out.append(f"超額報酬最好的組合是「{k}」：平均超額 {pct(v['excess'])}、勝率 {v['win'] * 100:.0f}%，"
                   f"但訊號數只有 {v['n']} 次（目前設定的 {v['n'] / max(base['n'], 1) * 100:.0f}%）。")
    good = [(r, s) for r, s in regimes.items() if s["n"] >= 20]
    if good:
        worst = min(good, key=lambda rs: rs[1]["excess"])
        best = max(good, key=lambda rs: rs[1]["excess"])
        out.append(f"盤勢影響：{best[0]}時平均超額 {pct(best[1]['excess'])}，{worst[0]}時 {pct(worst[1]['excess'])}"
                   f"（勝率 {worst[1]['win'] * 100:.0f}%）——策略最容易失效的是{worst[0]}。")
    y, n = weekly_split.get("週線為正"), weekly_split.get("週線非正")
    if y and n and y["n"] and n["n"]:
        better = "有幫助" if y["excess"] > n["excess"] else "沒有明顯幫助"
        out.append(f"週線標記（訊息裡的 ✅）{better}：週線為正 {pct(y['excess'])} vs 非正 {pct(n['excess'])}。")
    return out


def build_html(meta, res, regimes, weekly_split, monthly, trades_base, exits_res) -> str:
    rows = []
    for k, v in res.items():
        if not v["n"]:
            rows.append([html.escape(k), "0"] + ["—"] * 8)
            continue
        rows.append([html.escape(k), str(v["n"]), f"{v['n'] / meta['days']:.2f}", f"{v['win'] * 100:.0f}%",
                     color(v["avg"]), color(v["median"]), color(v["excess"]), f"{v['beat'] * 100:.0f}%",
                     f"{v['pf']:.2f}" if math.isfinite(v["pf"]) else "∞", f"{v['hold']:.1f}"])
    var_tbl = table(["參數組合", "訊號數", "每日檔數", "勝率", "平均", "中位數", "平均超額", "贏大盤比例", "獲利因子", "平均持有"], rows, "num")

    ex_html = ""
    for grp, er in exits_res.items():
        ex_rows = [[html.escape(k), str(v["n"]), f"{v['win'] * 100:.0f}%", color(v["avg"]), color(v["median"]),
                    color(v["excess"]), f"{v['pf']:.2f}" if math.isfinite(v["pf"]) else "∞", f"{v['hold']:.1f}"]
                   for k, v in er.items()]
        ex_html += f"<h3>{html.escape(grp)}</h3>" + table(["出場規則", "筆數", "勝率", "平均", "中位數", "平均超額", "獲利因子", "平均持有"], ex_rows, "num")
        names = list(er)
        ex_html += f'<div class="card">{bar_svg([n[:8] for n in names], [er[n]["avg"] for n in names], h=200)}</div>'

    hz = []
    for k in ("目前設定", "收緊組合"):
        v = res[k]
        if v["n"]:
            hz.append([html.escape(k)] + [color(v[f"r{h}"]) for h in HORIZONS] + [color(v["avg"])])
    hz_tbl = table(["組合"] + [f"持有 {h} 日" for h in HORIZONS] + ["追蹤清單規則"], hz, "num")

    reg_rows = [[r, str(s["n"]), f"{s['win'] * 100:.0f}%" if s["n"] else "—", color(s.get("avg")) if s["n"] else "—",
                 color(s.get("excess")) if s["n"] else "—"] for r, s in regimes.items()]
    reg_tbl = table(["加權指數盤勢（訊號日）", "訊號數", "勝率", "平均", "平均超額"], reg_rows, "num")
    reg_chart = bar_svg(list(regimes), [s.get("excess", 0) if s["n"] else 0 for s in regimes.values()], w=480, h=200)

    wk_rows = [[k, str(s["n"]), f"{s['win'] * 100:.0f}%" if s["n"] else "—", color(s.get("avg")) if s["n"] else "—",
                color(s.get("excess")) if s["n"] else "—"] for k, s in weekly_split.items()]
    wk_tbl = table(["週線標記", "訊號數", "勝率", "平均", "平均超額"], wk_rows, "num")

    m_chart = bar_svg(list(monthly.index), list(monthly["excess"]))
    m_count = bar_svg(list(monthly.index), list(monthly["n"].astype(float)), h=160,
                      fmt=lambda x, d=0: f"{x:.0f}")

    best = trades_base.sort_values("ret", ascending=False)
    def trade_rows(df):
        return [[f"{r.symbol.split('.')[0]} {html.escape(r.name)}", r.date.strftime("%Y-%m-%d"),
                 r.exit_date.strftime("%Y-%m-%d"), "跌破20MA" if r.reason == "drop" else "期滿",
                 color(r.ret), color(r.excess)] for r in df.itertuples()]
    head = ["股票", "訊號日", "出場日", "出場原因", "報酬", "超額"]

    fl = "".join(f"<li>{html.escape(f)}</li>" for f in findings(res, regimes, weekly_split, exits_res))
    return f"""<!DOCTYPE html>
<html lang="zh-Hant"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>台股 MACD 翻紅策略回測</title>
<style>
:root{{--bg:#fafaf7;--fg:#1d1d1b;--mut:#6b6b66;--line:#e4e2dc;--pos:#c0392b;--neg:#1e8449;--card:#fff}}
@media (prefers-color-scheme:dark){{:root{{--bg:#151514;--fg:#ecebe6;--mut:#9a9993;--line:#2c2c2a;--card:#1d1d1b;--pos:#ef6f5e;--neg:#4fbf7a}}}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--fg);font:15px/1.6 -apple-system,"PingFang TC","Noto Sans TC",sans-serif}}
main{{max-width:960px;margin:0 auto;padding:28px 18px 60px}}h1{{font-size:24px;margin:0 0 4px}}h2{{font-size:17px;margin:34px 0 10px}}h3{{font-size:14px;margin:18px 0 6px;color:var(--mut)}}
.sub{{color:var(--mut);font-size:13px}}.card{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px 18px;margin-top:14px}}
ul{{padding-left:20px;margin:6px 0}}li{{margin:6px 0}}.tw{{overflow-x:auto}}table{{border-collapse:collapse;width:100%;font-size:13.5px}}
th,td{{padding:7px 9px;border-bottom:1px solid var(--line);white-space:nowrap;text-align:left}}th{{color:var(--mut);font-weight:500}}
table.num td:not(:first-child),table.num th:not(:first-child){{text-align:right}}
.pos{{color:var(--pos)}}.neg{{color:var(--neg)}}svg .pos{{fill:var(--pos)}}svg .neg{{fill:var(--neg)}}
.chart{{width:100%;height:auto}}.axis{{stroke:var(--line)}}.tick{{fill:var(--mut);font-size:11px}}
.kpis{{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px}}.kpi b{{display:block;font-size:22px}}.kpi span{{color:var(--mut);font-size:12px}}
.note{{color:var(--mut);font-size:12.5px}}
</style></head><body><main>
<h1>台股 MACD 翻紅策略回測</h1>
<div class="sub">期間 {meta['start']} ～ {meta['end']}｜{meta['days']} 個交易日｜{meta['stocks']} 檔上市櫃普通股｜產生於 {meta['generated']}</div>
<div class="card kpis">
<div class="kpi"><span>訊號數（目前設定）</span><b>{res['目前設定'].get('n', 0)}</b></div>
<div class="kpi"><span>勝率</span><b>{res['目前設定'].get('win', 0) * 100:.0f}%</b></div>
<div class="kpi"><span>平均每筆（扣成本）</span><b>{pct(res['目前設定'].get('avg'))}</b></div>
<div class="kpi"><span>平均超額（vs 加權）</span><b>{pct(res['目前設定'].get('excess'))}</b></div>
</div>
<h2>重點</h2><div class="card"><ul>{fl}</ul></div>
<h2>參數組合比較</h2>{var_tbl}
<p class="note">報酬 = 隔日開盤買進，依追蹤清單規則（收盤跌破 20MA 或滿 {TRACK_DAYS} 日）賣出，扣來回成本 {COST * 100:.3f}%。超額 = 減去同期加權指數漲跌。獲利因子 = 總獲利 ÷ 總虧損。紅漲綠跌。</p>
<h2>出場規則比較（同一批進場訊號）</h2>{ex_html}
<p class="note">進場相同，只換賣出規則。長條圖為平均每筆報酬（扣成本）。</p>
<h2>不同盤勢下的表現（目前設定）</h2>
<div class="card">{reg_chart}</div>{reg_tbl}
<p class="note">多頭 = 加權在 20MA 之上且 20MA 上揚；空頭 = 在 20MA 之下且 20MA 下彎；其餘為盤整。</p>
<h2>週線標記有沒有用</h2>{wk_tbl}
<h2>每月訊號的平均超額報酬（目前設定）</h2><div class="card">{m_chart}</div>
<h2>每月訊號數</h2><div class="card">{m_count}</div>
<h2>持有多久比較好</h2>{hz_tbl}
<h2>最好的 10 筆</h2>{table(head, trade_rows(best.head(10)))}
<h2>最差的 10 筆</h2>{table(head, trade_rows(best.tail(10).iloc[::-1]))}
<h2>限制</h2><div class="card"><ul>
<li>籌碼（外資 / 投信買超）與融資融券需要逐檔查 FinMind，沒有納入回測。</li>
<li>股票清單是現在仍上市櫃的股票，已下市的沒算進去（倖存者偏差，結果會略為樂觀）。</li>
<li>週線條件用上一個完整週，跟每日機器人用「本週到今天」的週線略有不同。</li>
<li>Yahoo 日線為非官方資料，可能有缺漏；這是規則回測，不是買賣建議。</li>
</ul></div>
</main></body></html>"""


def main(cache: str | None):
    t0 = time.time()
    if cache and Path(cache).exists():
        frames, names, twii = pd.read_pickle(cache)
        print(f"讀取快取 {cache}：{len(frames)} 檔")
    else:
        names = sc.get_tickers()
        print(f"共 {len(names)} 檔，下載 {PERIOD} 日線…", flush=True)
        frames = download(list(names))
        twii = download_index()
        if cache:
            pd.to_pickle((frames, names, twii), cache)

    parts = []
    for i, (s, df) in enumerate(frames.items()):
        parts.append(candidates(s, names.get(s, s), df, twii))
        if i % 300 == 0:
            print(f"  計算 {i}/{len(frames)}", flush=True)
    cand = pd.concat([p for p in parts if not p.empty], ignore_index=True)
    cand = add_regime(cand, twii)
    print(f"候選（流動性不限 + 翻紅）{len(cand)} 筆", flush=True)

    res = {k: stats(select(cand, {**BASE, **v})) for k, v in VARIANTS.items()}
    base_t = select(cand, BASE)
    regimes = {r: stats(base_t[base_t["regime"] == r]) for r in ("多頭", "盤整", "空頭")}
    weekly_split = {"週線為正": stats(base_t[base_t["weekly"]]), "週線非正": stats(base_t[~base_t["weekly"]])}
    exits_res = {"目前設定": exit_stats(base_t),
                 "＋20MA上揚": exit_stats(select(cand, {**BASE, "rising": True})),
                 "＋20MA上揚＋大盤>20MA": exit_stats(select(cand, {**BASE, "rising": True, "market": True}))}
    monthly = base_t.groupby(base_t["date"].dt.strftime("%y/%m")).agg(n=("ret", "size"), excess=("excess", "mean"))

    all_days = sorted({d for df in frames.values() for d in df.index[130:]})
    meta = {"start": str(cand["date"].min().date()), "end": str(cand["date"].max().date()),
            "days": len([d for d in all_days if cand["date"].min() <= d <= cand["date"].max()]),
            "stocks": len(frames),
            "generated": datetime.now(ZoneInfo("Asia/Taipei")).strftime("%Y-%m-%d %H:%M")}

    OUT.mkdir(exist_ok=True)
    (OUT / "backtest.html").write_text(build_html(meta, res, regimes, weekly_split, monthly, base_t, exits_res), encoding="utf-8")
    clean = lambda d: {k: (None if isinstance(v, float) and not math.isfinite(v) else v) for k, v in d.items()}
    (OUT / "summary.json").write_text(json.dumps(
        {"meta": meta, "variants": {k: clean(v) for k, v in res.items()},
         "regimes": {k: clean(v) for k, v in regimes.items()},
         "weekly": {k: clean(v) for k, v in weekly_split.items()},
         "exits": {g: {k: clean(v) for k, v in er.items()} for g, er in exits_res.items()},
         "findings": findings(res, regimes, weekly_split, exits_res)},
        ensure_ascii=False, indent=2), encoding="utf-8")
    base_t[[c for c in base_t.columns if not c.startswith(("xh_", "xb_")) and c != "liq"]].to_csv(OUT / "trades.csv", index=False, encoding="utf-8-sig")
    print(f"完成，耗時 {time.time() - t0:.0f} 秒；報告在 {OUT}/backtest.html")
    for f in findings(res, regimes, weekly_split, exits_res):
        print(" •", f)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="MACD 翻紅策略回測")
    ap.add_argument("--cache", help="資料快取檔（pickle）")
    main(ap.parse_args().cache)

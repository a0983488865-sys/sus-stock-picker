# -*- coding: utf-8 -*-
"""0050 長期數字共用函式（研究 tools/core_0050_rule.py 和網站 sus_model.core_html 共用同一套，避免兩邊算法不同）

資料處理（Yahoo 原始資料有兩個錯，不能直接用 adjclose，也不能用 close——close 沒含配息）：
  1. 2014 年以前的價格沒有調整 2025-06 的 1 拆 4 → 2014 年以前開收盤 ÷4。
  2. 2014-10-24 配息 1.55 元沒有跟著 ÷4，Yahoo adjclose 那天多還原約 7.3%。
     → 不用 Yahoo adjclose，自己用「收盤＋配息」重建含息報酬指數；配息若超過前一天收盤 6% 視為沒拆分調整，÷4。
  3. 2025-06-11～06-17 拆分停止交易，Yahoo 給開高低收相同的假K棒 → 整段剔除。
  還原開盤＝當天原始開盤 ×（當天還原收盤÷原始收盤）。
成交：訊號用第 i 天收盤（晚上才知道），mode="open" 時第 i+1 天開盤成交（網站採用這個，不偷看收盤）。
成本：手續費 0.1425%、賣出證交稅 0.1%、每邊滑價 0.1%；現金利息由呼叫端決定（網站用 0%）。
"""
import json, datetime

D = datetime.date
FEE, FEE_MIN, TAX, SLIP = 0.001425, 20, 0.001, 0.001
LUMP, MONTHLY = 1_000_000, 10_000
SPLIT_FIX_BEFORE = D(2014, 1, 1)
HALT = (D(2025, 6, 11), D(2025, 6, 17))
DATA_FROM = D(2012, 1, 1)          # 跟研究一樣從 2012 起取資料（2014 起算，前面兩年給 200 日線暖機）
CRASH = [("2015", D(2015, 4, 1), D(2015, 9, 30)), ("2018", D(2018, 1, 1), D(2018, 12, 31)),
         ("2020", D(2020, 1, 1), D(2020, 4, 30)), ("2022", D(2022, 1, 1), D(2022, 12, 31))]
URL = ("https://query{h}.finance.yahoo.com/v8/finance/chart/0050.TW?period1=1325376000&period2={p2}"
       "&interval=1d&includeAdjustedClose=true&events=div,split")


# ============================================================================ 資料
def url(h=1):
    return URL.format(h=h, p2=int(datetime.datetime.now().timestamp()))


def parse_chart(r):
    """Yahoo chart result → {rows:[[日期,原始開,原始收,adjclose]], divs:[[日期,金額]], splits:[...]}"""
    tz = datetime.timezone(datetime.timedelta(hours=8))
    f = lambda t: datetime.datetime.fromtimestamp(t, tz).date().isoformat()
    q = r["indicators"]["quote"][0]
    adj = ((r["indicators"].get("adjclose") or [{}])[0].get("adjclose")) or [None] * len(r["timestamp"])
    rows = [[f(t), q["open"][i], q["close"][i], adj[i]] for i, t in enumerate(r["timestamp"])
            if q["close"][i] and q["open"][i] and f(t) >= DATA_FROM.isoformat()]
    ev = r.get("events") or {}
    divs = sorted([f(v["date"]), v["amount"]] for v in (ev.get("dividends") or {}).values())
    spl = sorted([f(v["date"]), v["splitRatio"]] for v in (ev.get("splits") or {}).values())
    return dict(rows=rows, divs=divs, splits=spl)


def build(J):
    """→ (日期, 還原開盤, 還原收盤＝含息報酬指數, 修正過的配息, 與 Yahoo adjclose 日報酬不一致的日子)"""
    ds, o, c = [], [], []
    for d, op, cl, _ in J["rows"]:
        d = D.fromisoformat(d)
        if HALT[0] <= d <= HALT[1]: continue
        k = 4.0 if d < SPLIT_FIX_BEFORE else 1.0
        ds.append(d); o.append(op / k); c.append(cl / k)
    div = {}
    for d, a in J["divs"]:
        div[D.fromisoformat(d)] = a
    if not ds:
        raise RuntimeError("0050 沒有日K")
    tr = [c[0]]
    fixed = []
    for i in range(1, len(ds)):
        a = div.get(ds[i], 0.0)
        if a and a / c[i - 1] > 0.06:
            fixed.append((ds[i], a)); a /= 4
        tr.append(tr[-1] * (c[i] + a) / c[i - 1])
    ao = [o[i] * tr[i] / c[i] for i in range(len(ds))]
    yac = {D.fromisoformat(r[0]): r[3] for r in J["rows"]}
    bad = [ds[i] for i in range(1, len(ds)) if ds[i] >= D(2014, 1, 3) and yac.get(ds[i]) and yac.get(ds[i - 1])
           and abs((tr[i] / tr[i - 1]) / (yac[ds[i]] / yac[ds[i - 1]]) - 1) > 0.002]
    return ds, ao, tr, fixed, bad


# ============================================================================ 規則
def ma_series(px, n):
    out, s = [None] * len(px), 0.0
    for i, x in enumerate(px):
        s += x
        if i >= n: s -= px[i - n]
        if i >= n - 1: out[i] = s / n
    return out


def rule_hold():
    return lambda i, h, P, M: True


def rule_band(sell_pct=0.0):
    """收盤跌破 200 日線 sell_pct% 以下才賣；收盤站回 200 日線（≥）就買"""
    def f(i, h, P, M):
        if M[i] is None: return h
        return P[i] >= M[i] * (1 - sell_pct / 100) if h else P[i] >= M[i]
    return f


def rule_confirm(n):
    """連 n 天收盤在 200 日線下才賣；連 n 天站上才買"""
    def f(i, h, P, M):
        if i < n - 1 or any(M[k] is None for k in range(i - n + 1, i + 1)): return h
        if h: return not all(P[k] < M[k] for k in range(i - n + 1, i + 1))
        return all(P[k] >= M[k] for k in range(i - n + 1, i + 1))
    return f


# ============================================================================ 模擬
def simulate(ds, AO, AC, M, i0, i1, rule, mode, rate, dca=False):
    """i0..i1 為期間內交易日索引。回傳逐日帳戶值、淨值（扣除新投入的時間加權）、投入流水、交易紀錄"""
    cash = 0.0 if dca else float(LUMP)
    units, hold = 0.0, False
    flows = []                       # (日期, 金額) 投入為負（XIRR 用）
    vals, nav, trades = [], [], []
    pending = None                   # 待成交方向（True＝買、False＝賣）
    last_sell = None
    if not dca:
        flows.append((ds[i0], -float(LUMP)))
    prev_d, prev_v, n_ = None, None, 1.0

    def buy(px, amt, d):
        nonlocal cash, units
        if amt <= 0: return
        fee = max(FEE * amt, FEE_MIN) if dca else FEE * amt
        u = (amt - fee) / (px * (1 + SLIP))
        units += u; cash -= amt

    def sell(px, d):
        nonlocal cash, units
        g = units * px * (1 - SLIP)
        fee = max(FEE * g, FEE_MIN) if dca else FEE * g
        cash += g - fee - TAX * g; units = 0.0

    def execute(want, px, d):
        nonlocal hold, last_sell
        if want and not hold:
            buy(px, cash, d); hold = True
            trades.append(("B", d, px, last_sell is not None and px > last_sell))
        elif not want and hold:
            sell(px, d); hold = False; last_sell = px
            trades.append(("S", d, px, False))

    for i in range(i0, i1 + 1):
        d = ds[i]
        if prev_d is not None and cash > 0:
            cash *= (1 + rate) ** ((d - prev_d).days / 365.0)
        flow = 0.0
        new_month = dca and (prev_d is None or d.month != prev_d.month)
        # 開盤：前一天訊號隔天開盤成交；定期定額（open 模式）在每月第一個交易日開盤投入
        if new_month:
            cash += MONTHLY; flow = MONTHLY; flows.append((d, -float(MONTHLY)))
        if pending is not None and mode == "open":
            execute(pending, AO[i], d); pending = None
        if new_month and hold and mode == "open":
            buy(AO[i], cash, d)
        # 收盤
        if pending is not None and mode == "close":
            execute(pending, AC[i], d); pending = None
        if new_month and hold and mode != "open":
            buy(AC[i], cash, d)
        want = rule(i, hold, AC, M)
        if i == i1:
            want = hold                                   # 期末最後一天不再下單
        if mode == "same":
            execute(want, AC[i], d)
        elif want != hold:
            pending = want
        v = cash + units * AC[i]
        if prev_v is not None:
            n_ *= (v - flow) / prev_v if prev_v > 0 else 1.0
        vals.append((d, v)); nav.append((d, n_))
        prev_d, prev_v = d, v
    flows.append((ds[i1], vals[-1][1]))
    return vals, nav, flows, trades


def xirr(flows):
    t0 = flows[0][0]
    def npv(r):
        return sum(a / (1 + r) ** ((d - t0).days / 365.0) for d, a in flows)
    lo, hi = -0.9, 1.0
    for _ in range(200):
        mid = (lo + hi) / 2
        if npv(mid) > 0: lo = mid
        else: hi = mid
    return mid


def mdd(series, a=None, b=None):
    pk, m = None, 0.0
    for d, v in series:
        if a and (d < a or d > b): continue
        pk = v if pk is None else max(pk, v)
        m = min(m, v / pk - 1)
    return m * 100


def stats(ds, sim, dca):
    vals, nav, flows, trades = sim
    yrs = (vals[-1][0] - vals[0][0]).days / 365.25
    if dca:
        ret = xirr(flows) * 100
    else:
        ret = ((vals[-1][1] / LUMP) ** (1 / yrs) - 1) * 100
    nsw = len(trades)
    wash = sum(1 for t in trades if t[0] == "B" and t[3])
    crash = {}
    for k, a, b in CRASH:
        if vals[0][0] <= a and vals[-1][0] >= b:
            crash[k] = mdd(nav, a, b)
    twr = ((nav[-1][1] / nav[0][1]) ** (1 / yrs) - 1) * 100
    return dict(ret=ret, twr=twr, mdd=mdd(nav), acct_mdd=mdd(vals) if dca else None, sw=nsw, wash=wash, crash=crash,
                yrs=yrs, d0=vals[0][0], d1=vals[-1][0], daily=[nav[i][1] / nav[i - 1][1] - 1 for i in range(1, len(nav))])


def long_stats(J, start=D(2014, 1, 1), mode="open", rate=0.0):
    """網站用：start 起一次投入，一直長抱 vs 200 日線（收盤跌破賣、站回買，隔天開盤成交），含成本、現金 0 利息"""
    ds, AO, AC, fixed, bad = build(J)
    M = ma_series(AC, 200)
    ii = [i for i, d in enumerate(ds) if d >= start and M[i] is not None]
    if len(ii) < 500:
        raise RuntimeError("0050 資料期間不足（%d 天）" % len(ii))
    i0, i1 = ii[0], ii[-1]
    H = stats(ds, simulate(ds, AO, AC, M, i0, i1, rule_hold(), mode, rate), False)
    S = stats(ds, simulate(ds, AO, AC, M, i0, i1, rule_band(0), mode, rate), False)
    return dict(d0=str(ds[i0]), d1=str(ds[i1]), n=i1 - i0 + 1, yrs=round(H["yrs"], 1),
                hold_cagr=H["ret"], hold_mdd=H["mdd"], sw_cagr=S["ret"], sw_mdd=S["mdd"], switches=S["sw"],
                fixed=fixed, bad=bad, p_tr=AC[-1], m200_tr=M[-1])

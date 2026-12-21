# -*- coding: utf-8 -*-
"""研究：核心 0050 該用什麼規則（執行長 2026-12-20 指派，只做研究，不改網站與選股邏輯）

用法：
  python tools/core_0050_rule.py --fetch   連網抓 Yahoo 0050.TW 日K（原始開收盤＋配息＋分割事件）存 research/core_0050.json
  python tools/core_0050_rule.py           離線計算、印報告（CORE 開頭的行）
  SUS_UNSEAL=1 python tools/core_0050_rule.py   另外列封存期（2026-07-01 起）與 2014–2026 全期對帳（只看、不挑）

資料處理（Yahoo 原始資料有兩個錯，不能直接用 adjclose）：
  1. 2014 年以前的價格沒有調整 2025-06 的 1 拆 4（2013-12-31 收 58.7、2014-01-02 收 14.64）→ 2014 年以前開收盤 ÷4。
     網站 long_0050_stats 從 2013 年 3 月開始取資料，2014 年頭 200 日線混到沒拆的價格 → 2014 年大半年被判成「跌破」。
  2. 2014-10-24 配息 1.55 元沒有跟著 ÷4，Yahoo adjclose 那天多還原約 7.3%（長抱報酬被灌水）。
     → 這裡不用 Yahoo adjclose，自己用「收盤＋配息」重建含息報酬指數；配息若超過前一天收盤 6% 視為沒拆分調整，÷4。
  還原開盤＝當天原始開盤 ×（當天還原收盤÷原始收盤），除息日開盤已是除息後價格，比例一致。

成交時點（訊號都用第 i 天收盤）：
  same  ：第 i 天收盤成交（網站現行）。用同一根收盤價判斷又成交＝嚴格說是偷看；實務上 13:25 收盤集合競價前
          用 13:24 的價格判斷可以近似，但不保證一致。
  open  ：第 i+1 天開盤成交（晚上看收盤、隔天開盤下單，素人最可行）。
  close ：第 i+1 天收盤成交。

成本：手續費 0.1425%（不打折；每筆最低 20 元，只影響定期定額每月 1 萬元的小額單）、賣出證交稅 0.1%、每邊滑價 0.1%。
現金利息：年 0% 與 1.5% 各算一次（按日曆日複利）。配息全部在除息日再投入（不計二代健保 2.11%、所得稅、
  約一個月的發放延遲；對長抱略有利，約每年 0.05～0.1 個百分點）。
  200 日線算在含息還原價上；看盤軟體的原始價格 200 日線偶爾判斷不同（2014 起約 128 天），網站若採用要統一口徑。
定期定額：報酬欄是 IRR（資金加權），不能跟一次投入的年化直接比；另列時間加權年化（TWR）供對照。

挑選／驗證：
  挑選期 2014-01-01～2020-12-31、驗證期 2021-01-01～2026-06-30（2026-07-01 起是 repo 的封存期，預設不用）。
  每期各自從現金起跑（200 日線用前面的資料暖機），互不延續。
  事先定好的挑選規則：擇時版本（200 日線、緩衝 2%／3%、連 3／5 天確認）裡，挑選期「隔天開盤成交、現金 0%」
  MAR（年化報酬÷|最大跌幅|）最高的那一組，帶進驗證期跟長抱、現行 200 日線、定期定額比。
  顯著性：驗證期每日報酬差（擇時−長抱）做 63 日區塊自助抽樣 2000 次，列年化差的 90% 區間。
"""
import os, sys, json, math, random, datetime

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
DATA = os.path.join(HERE, "research", "core_0050.json")
from holdout import HOLDOUT_FROM, unsealed

D = datetime.date
FEE, FEE_MIN, TAX, SLIP = 0.001425, 20, 0.001, 0.001
LUMP, MONTHLY = 1_000_000, 10_000
SEL = (D(2014, 1, 1), D(2020, 12, 31))
VAL = (D(2021, 1, 1), HOLDOUT_FROM - datetime.timedelta(days=1))
HOLD = (HOLDOUT_FROM, D(2100, 1, 1))
FULL = (D(2014, 1, 1), D(2100, 1, 1))
CRASH = [("2015", D(2015, 4, 1), D(2015, 9, 30)), ("2018", D(2018, 1, 1), D(2018, 12, 31)),
         ("2020", D(2020, 1, 1), D(2020, 4, 30)), ("2022", D(2022, 1, 1), D(2022, 12, 31))]
SPLIT_FIX_BEFORE = D(2014, 1, 1)
# 2025-06-11～06-17 0050 因 1 拆 4 停止交易，Yahoo 給開高低收相同的假K棒 → 整段剔除（不能成交、也不算進 200 日線與連 N 天）
HALT = (D(2025, 6, 11), D(2025, 6, 17))


# ============================================================================ 資料
def fetch():
    import urllib.request
    p2 = int(datetime.datetime.now().timestamp())
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/0050.TW?period1=1325376000&period2=%d"
           "&interval=1d&includeAdjustedClose=true&events=div,split" % p2)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    r = json.load(urllib.request.urlopen(req, timeout=30))["chart"]["result"][0]
    tz = datetime.timezone(datetime.timedelta(hours=8))
    f = lambda t: datetime.datetime.fromtimestamp(t, tz).date().isoformat()
    q = r["indicators"]["quote"][0]
    adj = r["indicators"]["adjclose"][0]["adjclose"]
    rows = [[f(t), q["open"][i], q["close"][i], adj[i]] for i, t in enumerate(r["timestamp"])
            if q["close"][i] and q["open"][i]]
    divs = sorted([f(v["date"]), v["amount"]] for v in (r.get("events") or {}).get("dividends", {}).values())
    spl = sorted([f(v["date"]), v["splitRatio"]] for v in (r.get("events") or {}).get("splits", {}).values())
    json.dump(dict(src="Yahoo 0050.TW 1d", fetched=datetime.date.today().isoformat(), rows=rows, divs=divs, splits=spl),
              open(DATA, "w"), ensure_ascii=False, separators=(",", ":"))
    print("CORE 抓到 %d 根日K（%s～%s）、配息 %d 筆、分割 %s" % (len(rows), rows[0][0], rows[-1][0], len(divs), spl))


def load():
    J = json.load(open(DATA, encoding="utf-8"))
    ds, o, c = [], [], []
    for d, op, cl, _ in J["rows"]:
        d = D.fromisoformat(d)
        if HALT[0] <= d <= HALT[1]: continue
        k = 4.0 if d < SPLIT_FIX_BEFORE else 1.0
        ds.append(d); o.append(op / k); c.append(cl / k)
    div = {}
    for d, a in J["divs"]:
        div[D.fromisoformat(d)] = a
    tr = [c[0]]
    fixed = []
    for i in range(1, len(ds)):
        a = div.get(ds[i], 0.0)
        if a and a / c[i - 1] > 0.06:
            fixed.append((ds[i], a)); a /= 4
        tr.append(tr[-1] * (c[i] + a) / c[i - 1])
    ao = [o[i] * tr[i] / c[i] for i in range(len(ds))]
    # 自檢：拆分處連續、與 Yahoo adjclose 的日報酬（排除已知錯的那天）一致
    yac = [r[3] for r in J["rows"]]
    bad = [ds[i] for i in range(1, len(ds)) if ds[i] >= D(2014, 1, 3) and yac[i] and yac[i - 1]
           and abs((tr[i] / tr[i - 1]) / (yac[i] / yac[i - 1]) - 1) > 0.002]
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


def boot_diff(a, b, yrs, block=63, n=2000, seed=7):
    """日報酬差 (a−b) 的區塊自助抽樣 → 年化差（以幾何年化相減近似）90% 區間"""
    rnd = random.Random(seed)
    L = len(a)
    out = []
    for _ in range(n):
        ga = gb = 0.0; k = 0
        while k < L:
            s = rnd.randrange(0, L - block + 1)
            for j in range(s, min(s + block, s + L - k)):
                ga += math.log1p(a[j]); gb += math.log1p(b[j])
            k += block
        out.append((math.exp(ga / yrs) - math.exp(gb / yrs)) * 100)
    out.sort()
    return out[int(0.05 * n)], out[int(0.95 * n)]


def site_calc(rows, start=D(2014, 1, 1)):
    """複製 sus_model.long_0050_stats：2013-03 起暖機、收盤判斷當天收盤成交、每次換倉扣 (0.285%+0.1%)/2、無滑價"""
    rows = [r for r in rows if r[0] >= start - datetime.timedelta(days=320)]
    px = [a for _, a in rows]; dd_ = [d for d, _ in rows]
    k0 = next(i for i, d in enumerate(dd_) if d >= start and i >= 200)
    cost = 0.001425 * 2 + 0.001
    hold, sw, inm, n = [1.0], [1.0], True, 0
    out_days = 0
    for i in range(k0 + 1, len(px)):
        r = px[i] / px[i - 1]
        hold.append(hold[-1] * r); sw.append(sw[-1] * (r if inm else 1.0))
        want = px[i] >= sum(px[i - 199:i + 1]) / 200
        if want != inm:
            inm = want; n += 1; sw[-1] *= (1 - cost / 2)
        if not inm and dd_[i].year == 2014: out_days += 1
    yrs = (dd_[-1] - dd_[k0]).days / 365.25
    m = lambda v: mdd(list(zip(range(len(v)), v)))
    return "長抱 年化 %.1f%% 最大跌 %.0f%%｜200日線 年化 %.1f%% 最大跌 %.0f%% 換倉 %d｜2014 年空手 %d 天" % (
        (hold[-1] ** (1 / yrs) - 1) * 100, m(hold), (sw[-1] ** (1 / yrs) - 1) * 100, m(sw), n, out_days)


# ============================================================================ 主程式
RULES = [
    ("a 一直長抱", rule_hold(), False),
    ("b 200日線(現行)", rule_band(0), False),
    ("c1 緩衝2%", rule_band(2), False),
    ("c2 緩衝3%", rule_band(3), False),
    ("d1 連3天確認", rule_confirm(3), False),
    ("d2 連5天確認", rule_confirm(5), False),
    ("e1 定額+長抱", rule_hold(), True),
    ("e2 定額+200日線", rule_band(0), True),
]
TIMING = ["b 200日線(現行)", "c1 緩衝2%", "c2 緩衝3%", "d1 連3天確認", "d2 連5天確認"]
MODES = [("same", "當天收盤(網站現行)"), ("open", "隔天開盤"), ("close", "隔天收盤")]


def idx_range(ds, a, b):
    ii = [i for i, d in enumerate(ds) if a <= d <= b]
    return (ii[0], ii[-1]) if ii else None


def run_period(ds, AO, AC, M, per, label, mode, rate):
    r = idx_range(ds, *per)
    res = {}
    for name, rule, dca in RULES:
        res[name] = stats(ds, simulate(ds, AO, AC, M, r[0], r[1], rule, mode, rate, dca), dca)
    return res


def fmt_table(res, title):
    print("CORE ── %s" % title)
    print("CORE %-14s %7s %7s %5s %4s  %s" % ("規則", "年化%", "最大跌%", "換倉", "被洗", "大跌時跌幅% (2015/2018/2020/2022)"))
    for name, _, dca in RULES:
        s = res[name]
        cr = "/".join(("%.0f" % s["crash"][k]) if k in s["crash"] else "—" for k, _, _ in CRASH)
        extra = ("（IRR，不可跟一次投入比；時間加權年化 %.1f%%；帳戶含新投入最大回落 %.0f%%）" % (s["twr"], s["acct_mdd"])) if dca else ""
        print("CORE %-14s %7.1f %7.1f %5d %4d  %s %s" % (name, s["ret"], s["mdd"], s["sw"], s["wash"], cr, extra))


def main():
    if "--fetch" in sys.argv:
        fetch(); return
    ds, AO, AC, fixed, bad = load()
    M = ma_series(AC, 200)
    print("CORE 資料 %s～%s %d 根；配息修正（未隨拆分調整 ÷4）：%s；與 Yahoo adjclose 日報酬不一致的日子：%s"
          % (ds[0], ds[-1], len(ds), fixed, bad))
    print("CORE 成本：手續費 %.4f%%（定額單筆最低 %d 元）、證交稅 %.1f%%、滑價每邊 %.1f%%；挑選期 %s～%s、驗證期 %s～%s"
          % (FEE * 100, FEE_MIN, TAX * 100, SLIP * 100, SEL[0], SEL[1], VAL[0], VAL[1]))
    out = {}
    for per, pl in ((SEL, "挑選期"), (VAL, "驗證期")):
        for mode, ml in MODES:
            for rate in (0.0, 0.015):
                res = run_period(ds, AO, AC, M, per, pl, mode, rate)
                out[(pl, mode, rate)] = res
                fmt_table(res, "%s %s～%s｜%s成交｜現金利息 %.1f%%" % (pl, per[0], min(per[1], ds[-1]), ml, rate * 100))
    # 事先定好的挑選
    base = out[("挑選期", "open", 0.0)]
    mar = {k: base[k]["ret"] / abs(base[k]["mdd"]) for k in TIMING}
    pick = max(TIMING, key=lambda k: mar[k])
    print("CORE ── 挑選（挑選期、隔天開盤、現金 0%%，MAR＝年化÷|最大跌幅|）：%s → 選 %s"
          % ("、".join("%s %.2f" % (k, v) for k, v in mar.items()), pick))
    print("CORE   參考：長抱 MAR %.2f" % (base["a 一直長抱"]["ret"] / abs(base["a 一直長抱"]["mdd"])))
    for mode, ml in MODES:
        for rate in (0.0, 0.015):
            v = out[("驗證期", mode, rate)]
            h = v["a 一直長抱"]
            for k in ("b 200日線(現行)", pick) if pick != "b 200日線(現行)" else ("b 200日線(現行)",):
                lo, hi = boot_diff(v[k]["daily"], h["daily"], v[k]["yrs"])
                print("CORE 驗證期 %s 利息%.1f%%：%s 年化 %+.1f 個百分點（vs 長抱，90%%區間 %+.1f～%+.1f）、最大跌幅 %+.1f 個百分點"
                      % (ml, rate * 100, k, v[k]["ret"] - h["ret"], lo, hi, v[k]["mdd"] - h["mdd"]))
    if unsealed():
        for per, pl in ((HOLD, "封存期"), (FULL, "全期2014起")):
            for mode, ml in MODES:
                res = run_period(ds, AO, AC, M, per, pl, mode, 0.0)
                fmt_table(res, "%s %s～%s｜%s成交｜現金利息 0%%（只看不挑）" % (pl, per[0], ds[-1], ml))
        # 對帳網站：照 sus_model.long_0050_stats 的算法，分別用 Yahoo adjclose 原樣、和本程式修正後的還原價
        J = json.load(open(DATA, encoding="utf-8"))
        raw = [(D.fromisoformat(r[0]), r[3]) for r in J["rows"] if r[3]]
        rawc = [(D.fromisoformat(r[0]), r[2]) for r in J["rows"]]
        for lab, rows in (("Yahoo close 不含息（網站實際用的：YAHOO 網址 includeAdjustedClose=false，拿不到 adjclose 就退回 close）", rawc),
                          ("Yahoo adjclose 原樣", raw), ("修正後還原價", list(zip(ds, AC)))):
            print("CORE 對帳 網站算法＋%s：%s" % (lab, site_calc(rows)))
    else:
        print("CORE （封存期 %s 以後不用；驗收才用 SUS_UNSEAL=1 列出）" % HOLDOUT_FROM)


if __name__ == "__main__":
    main()

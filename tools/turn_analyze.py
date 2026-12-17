"""大盤轉折研究：轉折點前後的成交量、融資、外資長什麼樣子？用它們當「提早訊號」會不會比
現在的月線＋季線判斷（模型的多頭／空頭）早、而且不會太多假訊號？
用法：python tools/turn_analyze.py [research/turn_data.json]"""
import datetime, json, os, sys

P = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "research", "turn_data.json")
D = json.load(open(P, encoding="utf-8"))

days = sorted(d for d in D.get("idx", {}) if D["idx"][d])
# 封存驗證期（holdout.py）：研究只准用封存線以前的資料；驗收時才用 SUS_UNSEAL=1 打開
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from holdout import HOLDOUT_FROM, unsealed
if not unsealed():
    days = [d for d in days if d < str(HOLDOUT_FROM)]
    print("（封存期 %s 以後的資料不用；驗收才用 SUS_UNSEAL=1 打開）" % HOLDOUT_FROM)
C = [D["idx"][d] for d in days]
TV = [(D["turnover"].get(d) or 0) / 1e8 for d in days]          # 億
N = len(days)

def ma(a, n, i):
    return sum(a[i - n + 1:i + 1]) / n if i >= n - 1 else None

# 融資（千元 → 億），週資料往後補
M, last = [], None
mk = sorted(D.get("margin", {}))
j = 0
for d in days:
    while j < len(mk) and mk[j] <= d:
        last = D["margin"][mk[j]] / 1e5; j += 1
    M.append(last)

def foreign(ym):
    r = D.get("inst", {}).get(ym) or {}
    for k, v in r.items():
        if k.startswith("外資及陸資") and v is not None:
            return v / 1e8
    return None

MA20 = [ma(C, 20, i) for i in range(N)]
MA60 = [ma(C, 60, i) for i in range(N)]
T5 = [ma(TV, 5, i) for i in range(N)]
T20 = [ma(TV, 20, i) for i in range(N)]
T60 = [ma(TV, 60, i) for i in range(N)]

def state(i):
    if MA60[i] is None:
        return None
    a, b = C[i] >= MA20[i], C[i] >= MA60[i]
    return "多" if a and b else ("空" if not a and not b else "震")

S = [state(i) for i in range(N)]

def tr(i):        # 20 日均量 ÷ 過去一年 20 日均量最高
    w = [x for x in T20[max(0, i - 250):i + 1] if x]
    return T20[i] / max(w) if w and T20[i] else None

def mdd(i):       # 融資 ÷ 過去一年最高 - 1
    w = [x for x in M[max(0, i - 250):i + 1] if x]
    return (M[i] / max(w) - 1) * 100 if w and M[i] else None

def mchg(i, n=60):
    return (M[i] / M[i - n] - 1) * 100 if i >= n and M[i] and M[i - n] else None

def hi(i, n):
    return max(C[max(0, i - n + 1):i + 1])

def lo(i, n):
    return min(C[max(0, i - n + 1):i + 1])

# ---- 轉折點（zigzag）
def zigzag(th):
    piv, mode, ext, ei = [], None, C[0], 0
    for i in range(1, N):
        c = C[i]
        if mode in (None, "up"):
            if c > ext: ext, ei = c, i
            elif c <= ext * (1 - th):
                if mode == "up" or mode is None: piv.append(("峰", ei))
                mode, ext, ei = "down", c, i
        if mode == "down":
            if c < ext: ext, ei = c, i
            elif c >= ext * (1 + th):
                piv.append(("谷", ei)); mode, ext, ei = "up", c, i
    return piv

def first(i0, cond, lim=250):
    for k in range(i0, min(N, i0 + lim)):
        if cond(k):
            return k
    return None

def f(x, p=1):
    return "—" if x is None else ("%.*f" % (p, x))

def fwd(i, n):
    """訊號第 i 天收盤才知道 → 從第 i+1 天收盤算起"""
    return (C[i + 1 + n] / C[i + 1] - 1) * 100 if i + 1 + n < N else None

def report_turns(th):
    piv = [p for p in zigzag(th) if p[1] >= 60]
    print("\n=== 轉折點（指數反轉 ≥%d%%）共 %d 個 ===" % (th * 100, len(piv)))
    print("類型 日期 指數 | 模型確認(多/空)晚幾天 已漲跌% 佔整段% | 20日均量 vs一年高 | 5日/60日量 | 融資 vs一年高 | 融資60日變化 | 當月外資(億)")
    rows = []
    for n_, (t, i) in enumerate(piv):
        nxt = piv[n_ + 1][1] if n_ + 1 < len(piv) else N - 1
        want = "多" if t == "谷" else "空"
        k = first(i, lambda k: S[k] == want)
        k2 = first(i, lambda k: S[k] != ("空" if t == "谷" else "多"))   # 先離開空頭（進震盪＝半量出手）/ 先離開多頭
        rows_k2 = (k2 - i, (C[k2] / C[i] - 1) * 100) if k2 is not None else (None, None)
        lag = (k - i) if k is not None else None
        moved = (C[k] / C[i] - 1) * 100 if k is not None else None
        leg = (C[nxt] / C[i] - 1) * 100
        share = (moved / leg * 100) if (moved is not None and leg) else None
        rows.append(dict(t=t, i=i, k=k, lag=lag, moved=moved, leg=leg, share=share, lag2=rows_k2[0], moved2=rows_k2[1]))
        print("%s %s %s | 震盪%s天 %s%% | %s天 %s%% %s%% | %s | %s | %s%% | %s%% | %s" % (
            t, days[i], f(C[i], 0), f(rows_k2[0], 0), f(rows_k2[1]), f(lag, 0), f(moved), f(share, 0), f(tr(i), 2), f(T5[i] / T60[i] if T60[i] else None, 2),
            f(mdd(i)), f(mchg(i)), f(foreign(days[i][:7].replace("-", "")), 0)))
    for t in ("谷", "峰"):
        r = [x for x in rows if x["t"] == t and x["lag"] is not None]
        if r:
            print("平均：%s 之後模型 %s 天才確認，指數已%s %.1f%%（佔整段 %.0f%%）" % (
                t, f(sum(x["lag"] for x in r) / len(r), 0), "漲" if t == "谷" else "跌", sum(abs(x["moved"]) for x in r) / len(r),
                sum(x["share"] for x in r if x["share"] is not None) / max(1, len([x for x in r if x["share"] is not None]))))
            r2 = [x for x in r if x["lag2"] is not None]
            print("      先轉成震盪（%s）：平均 %s 天、指數已%s %.1f%%" % ("半量出手" if t == "谷" else "減量", f(sum(x["lag2"] for x in r2) / len(r2), 0), "漲" if t == "谷" else "跌", sum(abs(x["moved2"]) for x in r2) / len(r2)))
    return piv, rows

def signals(cond, gap=20):
    """條件「由否轉是」（前 gap 天都沒成立）的日子"""
    out, lastok = [], -999
    for i in range(61, N):
        if cond(i):
            if i - lastok > gap:
                out.append(i)
            lastok = i
    return out

def eval_rule(name, cond, bull, piv):
    sig = signals(cond)
    r20 = [fwd(i, 20) for i in sig if fwd(i, 20) is not None]
    r60 = [fwd(i, 60) for i in sig if fwd(i, 60) is not None]
    good = lambda x: x > 0 if bull else x < 0
    # 每個轉折點：這條規則比模型早幾天
    leads = []
    for t, i in piv:
        if (t == "谷") != bull:
            continue
        base = first(i, lambda k: S[k] == ("多" if bull else "空"))
        hit = [s for s in sig if i - 10 <= s <= (base if base is not None else i + 120)]
        if base is not None and hit:
            leads.append(base - hit[0])
        elif base is not None:
            leads.append(None)
    lv = [x for x in leads if x is not None]
    print("%-38s 次數 %3d｜20天後%s比例 %s%% 平均 %s%%｜60天後 %s%% 平均 %s%%｜轉折點抓到 %d/%d、平均比模型早 %s 天" % (
        name, len(sig), "漲" if bull else "跌", f(sum(map(good, r20)) * 100 / len(r20) if r20 else None, 0), f(sum(r20) / len(r20) if r20 else None),
        f(sum(map(good, r60)) * 100 / len(r60) if r60 else None, 0), f(sum(r60) / len(r60) if r60 else None),
        len(lv), len(leads), f(sum(lv) / len(lv) if lv else None, 0)))
    return sig

def ok(*xs):
    return all(x is not None for x in xs)


SPLIT = "2021-01-01"

SW_COST = 0.002      # 每次換倉成本（0050 手續費＋證交稅＋價差，單邊約 0.2%）
DIV_YIELD = 0.035    # 加權指數是價格指數，持有時每天補上股息（年殖利率約 3.5%）

def strat(enter, exit_):
    """多空切換測試：第 i 天收盤後才知道訊號，第 i+1 天收盤才進出場（不用訊號當天的收盤價成交）；
    換倉扣成本、持有時補股息。回傳 (挑選期, 驗證期) 的 年化%、最大回落%、持有天數比例"""
    pos, want, eq, out = 0, 0, 1.0, {}
    for i in range(61, N):
        if pos and i > 61:
            eq *= C[i] / C[i - 1] * (1 + DIV_YIELD / 245)
        if want != pos:                       # 昨天收盤決定的，今天收盤成交
            pos = want; eq *= (1 - SW_COST)
        per = "train" if days[i] < SPLIT else "valid"
        o = out.setdefault(per, dict(eq0=eq, peak=eq, dd=0.0, n=0, on=0))
        o["peak"] = max(o["peak"], eq); o["dd"] = min(o["dd"], eq / o["peak"] - 1); o["n"] += 1; o["on"] += pos; o["eq1"] = eq
        if pos and exit_(i): want = 0
        elif not pos and enter(i): want = 1
        else: want = pos
    res = {}
    for k, o in out.items():
        yrs = o["n"] / 245
        res[k] = ((o["eq1"] / o["eq0"]) ** (1 / yrs) - 1) * 100, o["dd"] * 100, o["on"] * 100 / o["n"]
    return res

def show_strat(name, enter, exit_, base=None):
    r = strat(enter, exit_)
    t, v = r.get("train"), r.get("valid")
    print("%-40s 2013-20：年化 %5.1f%% 最大回落 %5.1f%% 持有 %3.0f%%｜2021-26：年化 %5.1f%% 最大回落 %5.1f%% 持有 %3.0f%%" % ((name,) + t + v))
    return r

def long_below_cross(n):
    """前 n 個交易日都收在月線下，今天第一次收在月線上（久跌後第一次站回月線）"""
    def f(i):
        if i < n + 61 or not ok(MA20[i]) or C[i] < MA20[i]:
            return False
        return all(ok(MA20[k]) and C[k] < MA20[k] for k in range(i - n, i))
    return f

def report_cross():
    print("\n=== 久跌後第一次站回月線（12/16 第二版預警候選）：門檻穩定度 ===")
    up, dn = (lambda i: S[i] == "多"), (lambda i: S[i] == "空")
    for n in (5, 10, 15, 20, 30):
        fn = long_below_cross(n)
        eval_rule("月線下 %d 天後第一次站回" % n, fn, True, zigzag(0.10)[1:] if False else [p for p in zigzag(0.10) if p[1] >= 60])
        show_strat("提早進：月線下 %d 天後第一次站回" % n, (lambda fn: lambda i: up(i) or fn(i))(fn), dn)
    fn = long_below_cross(20)
    for th in (10, 15, 20):
        g = (lambda th: lambda i: fn(i) and ok(mdd(i)) and mdd(i) <= -th)(th)
        eval_rule("月線下 20 天後站回＋融資少 %d%%" % th, g, True, [p for p in zigzag(0.10) if p[1] >= 60])
        show_strat("提早進：月線下 20 天後站回＋融資少 %d%%" % th, (lambda g: lambda i: up(i) or g(i))(g), dn)
    # 分段看訊號勝率（挑選期／驗證期）
    for n in (10, 20):
        fn = long_below_cross(n)
        sig = [i for i in range(61, N) if fn(i)]
        for lab, cond in (("2013-20", lambda i: days[i] < SPLIT), ("2021-26", lambda i: days[i] >= SPLIT)):
            r = [fwd(i, 20) for i in sig if cond(i) and fwd(i, 20) is not None]
            if r:
                print("  月線下 %d 天後站回 %s：%d 次，20 天後上漲 %.0f%%、平均 %+.1f%%" % (n, lab, len(r), sum(x > 0 for x in r) * 100 / len(r), sum(r) / len(r)))
    i = N - 1
    k = next((k for k in range(i, 0, -1) if ok(MA20[k]) and C[k] >= MA20[k]), None)
    print("  現在：已連續 %d 個交易日收在月線下" % (i - k if k is not None else -1))

def main():
    print("資料：%s ~ %s，%d 個交易日；融資 %d 週；外資 %d 個月" % (days[0], days[-1], N, len(D.get("margin", {})), len(D.get("inst", {}))))
    piv15, _ = report_turns(0.15)
    piv10, _ = report_turns(0.10)
    piv = piv10
    base_up = lambda i: S[i] == "多"
    base_dn = lambda i: S[i] == "空"
    print("\n=== 提早轉多訊號（對照：模型的多頭＝站上月線和季線）===")
    eval_rule("對照：模型轉多頭", base_up, True, piv)
    eval_rule("A 站回月線（不等季線）", lambda i: ok(MA20[i]) and C[i] >= MA20[i] and C[i - 1] < MA20[i - 1], True, piv)
    eval_rule("B 融資比一年高點少 20%+ 且站回月線", lambda i: ok(mdd(i), MA20[i]) and mdd(i) <= -20 and C[i] >= MA20[i], True, piv)
    eval_rule("C 融資比一年高點少 15%+ 且站回月線", lambda i: ok(mdd(i), MA20[i]) and mdd(i) <= -15 and C[i] >= MA20[i], True, piv)
    eval_rule("D 量縮到一年高的 65% 以下後站回月線", lambda i: ok(MA20[i]) and min([tr(k) or 9 for k in range(i - 20, i + 1)]) <= 0.65 and C[i] >= MA20[i], True, piv)
    eval_rule("E 量縮後量增（5日量 > 60日量 1.2 倍）且站回月線", lambda i: ok(MA20[i], T60[i]) and min([tr(k) or 9 for k in range(i - 40, i + 1)]) <= 0.7 and T5[i] >= T60[i] * 1.2 and C[i] >= MA20[i], True, piv)
    eval_rule("F 從 60 日低點反彈 8% 且融資減 15%+", lambda i: ok(mdd(i)) and C[i] >= lo(i, 60) * 1.08 and mdd(i) <= -15, True, piv)
    eval_rule("G 融資減 15%+、量縮 0.7 以下、站回月線", lambda i: ok(mdd(i), MA20[i]) and mdd(i) <= -15 and min([tr(k) or 9 for k in range(i - 20, i + 1)]) <= 0.7 and C[i] >= MA20[i], True, piv)
    print("\n=== 提早轉空訊號（對照：模型的空頭＝跌破月線和季線）===")
    eval_rule("對照：模型轉空頭", base_dn, False, piv)
    eval_rule("H 跌破月線（不等季線）", lambda i: ok(MA20[i]) and C[i] < MA20[i] and C[i - 1] >= MA20[i - 1], False, piv)
    eval_rule("I 融資 60 日增 15%+ 後跌破月線", lambda i: ok(MA20[i]) and max([mchg(k) or -99 for k in range(i - 20, i + 1)]) >= 15 and C[i] < MA20[i], False, piv)
    eval_rule("J 近一年高點附近量縮（5日/60日<0.85）後跌破月線", lambda i: ok(MA20[i], T60[i]) and C[i] < MA20[i] and hi(i, 20) >= hi(i, 250) * 0.97 and T5[i] < T60[i] * 0.85, False, piv)
    eval_rule("K 從 60 日高點跌 8%", lambda i: C[i] <= hi(i, 60) * 0.92, False, piv)
    eval_rule("L 從 60 日高點跌 8% 且融資還在一年高點附近（-5%內）", lambda i: ok(mdd(i)) and C[i] <= hi(i, 60) * 0.92 and mdd(i) >= -5, False, piv)

    print("\n=== 實戰測試：用訊號切換「持有大盤／空手」（2013-2020 挑、2021-2026 驗證）===")
    up, dn = (lambda i: S[i] == "多"), (lambda i: S[i] == "空")
    show_strat("一直持有", lambda i: True, lambda i: False)
    show_strat("對照：模型（多頭進、空頭出）", up, dn)
    above20 = lambda i: ok(MA20[i]) and C[i] >= MA20[i]
    below20 = lambda i: ok(MA20[i]) and C[i] < MA20[i]
    rising20 = lambda i: ok(MA20[i], MA20[i - 5]) and MA20[i] > MA20[i - 5]
    falling20 = lambda i: ok(MA20[i], MA20[i - 5]) and MA20[i] < MA20[i - 5]
    E = {
        "站回月線": above20,
        "站回月線且月線上彎": lambda i: above20(i) and rising20(i),
        "融資減15%+站回月線": lambda i: ok(mdd(i)) and mdd(i) <= -15 and above20(i),
        "融資減20%+站回月線": lambda i: ok(mdd(i)) and mdd(i) <= -20 and above20(i),
        "量縮0.7後站回月線": lambda i: above20(i) and min([tr(k) or 9 for k in range(i - 20, i + 1)]) <= 0.7,
        "60日低點反彈10%": lambda i: C[i] >= lo(i, 60) * 1.10,
        "創20日新高": lambda i: C[i] >= hi(i, 20),
        "外資上月買超且站回月線": lambda i: above20(i) and (foreign((datetime.date.fromisoformat(days[i][:8] + "01") - datetime.timedelta(days=1)).strftime("%Y%m")) or 0) > 0,
    }
    X = {
        "跌破月線": below20,
        "跌破月線且月線下彎": lambda i: below20(i) and falling20(i),
        "融資60日增15%+後跌破月線": lambda i: below20(i) and max([mchg(k) or -99 for k in range(i - 20, i + 1)]) >= 15,
        "高檔量縮跌破月線": lambda i: below20(i) and hi(i, 20) >= hi(i, 250) * 0.97 and ok(T60[i]) and T5[i] < T60[i] * 0.85,
        "60日高點跌8%": lambda i: C[i] <= hi(i, 60) * 0.92,
        "60日高點跌10%": lambda i: C[i] <= hi(i, 60) * 0.90,
        "創20日新低": lambda i: C[i] <= lo(i, 20),
        "外資上月賣超且跌破月線": lambda i: below20(i) and (foreign((datetime.date.fromisoformat(days[i][:8] + "01") - datetime.timedelta(days=1)).strftime("%Y%m")) or 0) < 0,
    }
    print("-- 提早進場（出場仍用模型空頭）--")
    for k, fn in E.items():
        show_strat("提早進：" + k, (lambda fn: lambda i: up(i) or fn(i))(fn), dn)
    print("-- 提早出場（進場仍用模型多頭）--")
    for k, fn in X.items():
        show_strat("提早出：" + k, up, (lambda fn: lambda i: dn(i) or fn(i))(fn))
    print("-- 兩邊都提早（各取前幾名組合）--")
    for a in ("站回月線且月線上彎", "融資減15%+站回月線", "60日低點反彈10%"):
        for b in ("跌破月線且月線下彎", "60日高點跌8%", "融資60日增15%+後跌破月線"):
            show_strat("進:%s／出:%s" % (a, b), (lambda fa: lambda i: up(i) or fa(i))(E[a]), (lambda fb: lambda i: dn(i) or fb(i))(X[b]))
    report_cross()
    # 現在的狀況
    i = N - 1
    print("\n=== 現在（%s）===" % days[i])
    print("指數 %s，月線 %s，季線 %s → 模型 %s" % (f(C[i], 0), f(MA20[i], 0), f(MA60[i], 0), S[i]))
    print("成交金額：今天 %s 億，20日均 %s 億，一年內 20日均最高 %s 億（現在是 %s）" % (f(TV[i], 0), f(T20[i], 0), f(max(x for x in T20[max(0, i - 250):i + 1] if x), 0), f(tr(i), 2)))
    print("融資：%s 億，比一年高點 %s%%，60 日變化 %s%%" % (f(M[i], 0), f(mdd(i)), f(mchg(i))))
    print("外資：本月 %s 億，上月 %s 億" % (f(foreign(days[i][:7].replace("-", "")), 0), f(foreign((datetime.date.fromisoformat(days[i][:8] + "01") - datetime.timedelta(days=1)).strftime("%Y%m")), 0)))
    print("最近 60 天高點 %s（%s），從高點 %s%%；60 天低點 %s，從低點 %s%%" % (
        f(hi(i, 60), 0), days[max(range(i - 59, i + 1), key=lambda k: C[k])], f((C[i] / hi(i, 60) - 1) * 100), f(lo(i, 60), 0), f((C[i] / lo(i, 60) - 1) * 100)))

main()

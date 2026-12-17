"""0050 核心規則研究：「跌破 200 日線轉現金、站回再買回」 vs 一直持有。
用加權指數當 0050 的代理（0050 追蹤台灣前 50 大，走勢接近加權指數），持有時補股息、空手時算活存利息，
訊號第 i 天收盤後才知道 → 第 i+1 天收盤才進出場，每次換倉扣成本。只做研究，不改網站規則。
用法：python tools/core_analyze.py [research/turn_data.json]"""
import json, os, sys

P = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "research", "turn_data.json")
D = json.load(open(P, encoding="utf-8"))
days = sorted(d for d in D["idx"] if D["idx"][d])
# 封存驗證期（holdout.py）：研究只准用封存線以前的資料；驗收時才用 SUS_UNSEAL=1 打開
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from holdout import HOLDOUT_FROM, unsealed
if not unsealed():
    days = [d for d in days if d < str(HOLDOUT_FROM)]
    print("（封存期 %s 以後的資料不用；驗收才用 SUS_UNSEAL=1 打開）" % HOLDOUT_FROM)
C = [D["idx"][d] for d in days]
N = len(days)
DIV, CASH, COST = 0.035, 0.012, 0.002     # 股息殖利率、活存年利率、單邊換倉成本（0050 手續費＋證交稅＋價差）
SPLIT = "2021-01-01"

def ma(n, i):
    return sum(C[i - n + 1:i + 1]) / n if i >= n - 1 else None

def run(rule, start=250):
    """rule(i, holding) → 想不想持有。回傳各期 年化%、最大回落%、持有%、換倉次數"""
    pos, want, eq, out, sw = 1, 1, 1.0, {}, 0
    for i in range(start, N):
        if i > start:
            eq *= (C[i] / C[i - 1] * (1 + DIV / 245)) if pos else (1 + CASH / 245)
        if want != pos:
            pos = want; eq *= (1 - COST); sw += 1
        per = "2014-20" if days[i] < SPLIT else "2021-26"
        o = out.setdefault(per, dict(eq0=eq, peak=eq, dd=0.0, n=0, on=0, sw0=sw))
        o["peak"] = max(o["peak"], eq); o["dd"] = min(o["dd"], eq / o["peak"] - 1); o["n"] += 1; o["on"] += pos; o["eq1"] = eq; o["sw1"] = sw
        want = 1 if rule(i, pos) else 0
    res = {}
    for k, o in out.items():
        yrs = o["n"] / 245
        res[k] = (((o["eq1"] / o["eq0"]) ** (1 / yrs) - 1) * 100, o["dd"] * 100, o["on"] * 100 / o["n"], o["sw1"] - o["sw0"])
    return res

def band(n, pct, confirm=1):
    """跌破 n 日線 pct% 以下（連 confirm 天）才賣；站回 n 日線 pct% 以上（連 confirm 天）才買"""
    def f(i, holding):
        m_ = [ma(n, k) for k in range(i - confirm + 1, i + 1)]
        if any(x is None for x in m_):
            return holding
        if holding:
            return not all(C[k] < m_[j] * (1 - pct / 100) for j, k in enumerate(range(i - confirm + 1, i + 1)))
        return all(C[k] > m_[j] * (1 + pct / 100) for j, k in enumerate(range(i - confirm + 1, i + 1)))
    return f

RULES = [
    ("一直持有", lambda i, h: True),
    ("現行規則：跌破 200 日線賣、站回買", band(200, 0)),
    ("200 日線，上下 2% 緩衝", band(200, 2)),
    ("200 日線，上下 3% 緩衝", band(200, 3)),
    ("200 日線，連 3 天確認", band(200, 0, 3)),
    ("200 日線，2% 緩衝＋連 3 天", band(200, 2, 3)),
    ("120 日線", band(120, 0)),
    ("250 日線", band(250, 0)),
]

def main():
    print("資料：%s ~ %s（加權指數當 0050 代理；持有補股息 %.1f%%、空手活存 %.1f%%、換倉單邊 %.1f%%、隔天收盤才進出）" % (days[250], days[-1], DIV * 100, CASH * 100, COST * 100))
    print("%-30s %-44s %s" % ("規則", "2014-20：年化 最大回落 持有 換倉次數", "2021-26：年化 最大回落 持有 換倉次數"))
    for name, r in RULES:
        res = run(r)
        a, b = res["2014-20"], res["2021-26"]
        print("%-30s 年化 %5.1f%% 回落 %6.1f%% 持有 %3.0f%% 換 %3d 次｜年化 %5.1f%% 回落 %6.1f%% 持有 %3.0f%% 換 %3d 次" % ((name,) + a + b))
    # 大跌段：現行規則在幾次大跌中少跌多少
    print("\n大跌段（加權指數從高點跌 20% 以上）：一直持有 vs 現行 200 日線規則")
    hold, rule = run(lambda i, h: True), None
    peak, pk = C[250], 250
    segs, i = [], 251
    while i < N:
        if C[i] > peak:
            peak, pk = C[i], i
        elif C[i] <= peak * 0.8:
            lo = min(range(i, min(N, i + 400)), key=lambda k: C[k])
            j = next((k for k in range(lo, N) if C[k] >= peak), N - 1)
            segs.append((pk, lo, j)); i = j; peak, pk = C[j], j
        i += 1
    for pk, lo, j in segs:
        def eqpath(rule):
            pos, want, eq, path = 1, 1, 1.0, {}
            for k in range(250, N):
                if k > 250:
                    eq *= (C[k] / C[k - 1] * (1 + DIV / 245)) if pos else (1 + CASH / 245)
                if want != pos:
                    pos = want; eq *= (1 - COST)
                path[k] = eq
                want = 1 if rule(k, pos) else 0
            return path
        ph, pr = eqpath(lambda k, h: True), eqpath(band(200, 0))
        print("  %s 高點 %.0f → %s 低點 %.0f（%+.0f%%）｜從高點到低點：一直持有 %+.1f%%、200 日線規則 %+.1f%%｜%s：一直持有 %+.1f%%、200 日線規則 %+.1f%%" % (
            days[pk], C[pk], days[lo], C[lo], (C[lo] / C[pk] - 1) * 100,
            (ph[lo] / ph[pk] - 1) * 100, (pr[lo] / pr[pk] - 1) * 100,
            ("到收復前高 " + days[j]) if C[j] >= C[pk] else ("尚未收復，到 " + days[j]),
            (ph[j] / ph[pk] - 1) * 100, (pr[j] / pr[pk] - 1) * 100))
    i = N - 1
    print("\n現在（%s）：加權 %.0f，200 日線 %.0f（%+.1f%%）→ 現行規則%s" % (days[i], C[i], ma(200, i), (C[i] / ma(200, i) - 1) * 100, "持有" if C[i] >= ma(200, i) else "空手"))

main()

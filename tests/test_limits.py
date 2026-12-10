"""漲跌停價測試：用 Decimal 獨立算法，逐一比對 1~3000 元每個合法價位的 limit_up / limit_down。
執行：python tests/test_limits.py（改到價格相關程式前後都要跑）"""
import os, sys, importlib.util
from decimal import Decimal as D
HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("m", os.path.join(HERE, "..", "sus_model.py"))
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)

BANDS = [(D("0"), D("10"), D("0.01")), (D("10"), D("50"), D("0.05")), (D("50"), D("100"), D("0.1")),
         (D("100"), D("500"), D("0.5")), (D("500"), D("1000"), D("1")), (D("1000"), D("100000"), D("5"))]

def grid(lo, hi):
    """lo~hi 之間所有合法價位（台股升降單位）"""
    out = []
    for a, b, t in BANDS:
        p = max(a, lo)
        p = (p / t).to_integral_value(rounding="ROUND_CEILING") * t
        while p < b and p <= hi:
            if p >= lo: out.append(p)
            p += t
    return out

ALL = grid(D("0.01"), D("3500"))
def ref_up(prev):   # 不超過 prev×1.1 的最大合法價
    lim = prev * D("1.1")
    return max(p for p in ALL if p <= lim)
def ref_down(prev): # 不低於 prev×0.9 的最小合法價
    lim = prev * D("0.9")
    return min(p for p in ALL if p >= lim)

# 交易所公布的實際漲跌停價（證交所 MIS 即時行情 y=昨收、u=漲停、w=跌停）
REAL = [
    # (昨收, 漲停, 跌停, 來源)
    (24.2, 26.6, 21.8, "1101 台泥 2026-12-11 MIS"),
    (24.1, 26.5, 21.7, "2406 2026-12-11 MIS"),
    (15.9, 17.45, 14.35, "4155 2026-12-11 MIS"),
    (30.6, 33.65, 27.55, "7821 2026-12-11 MIS"),
    (43.8, 48.15, 39.45, "3684 2026-12-11 MIS"),
    (31.95, 35.1, 28.8, "6242 2026-12-11 MIS"),
]

def main():
    import bisect
    prices = [p for p in ALL if D("1") <= p <= D("3000")]
    bad = 0
    for prev in prices:
        lim_u, lim_d = prev * D("1.1"), prev * D("0.9")
        u = ALL[bisect.bisect_right(ALL, lim_u) - 1]
        dn = ALL[bisect.bisect_left(ALL, lim_d)]
        gu, gd = D(str(m.limit_up(float(prev)))), D(str(m.limit_down(float(prev))))
        if gu != u or gd != dn:
            bad += 1
            if bad <= 20: print("不符：昨收 %s 程式 %s/%s 標準 %s/%s" % (prev, gu, gd, u, dn))
    print("漲跌停價測試：%d 個合法價位（1~3000 元），不符 %d 個" % (len(prices), bad))
    rb = 0
    for y, u, w, src in REAL:
        gu, gd = m.limit_up(y), m.limit_down(y)
        ok = abs(gu - u) < 1e-9 and abs(gd - w) < 1e-9
        rb += not ok
        print("實際：%s 昨收 %s → 漲停 %s 跌停 %s，程式 %s/%s %s" % (src, y, u, w, gu, gd, "OK" if ok else "不符"))
    print("交易所實際價對照：%d 筆，不符 %d 筆" % (len(REAL), rb))
    sys.exit(1 if bad or rb else 0)

if __name__ == "__main__":
    main()

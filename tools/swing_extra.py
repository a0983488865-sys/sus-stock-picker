# -*- coding: utf-8 -*-
"""波段研究：補充分析（2026-12-23 執行長審核要求；在看過主結果之後才寫＝事後分析，不改登記的判定）

1. 下市保守處理：持有中下市「全部當 0 元」（主口徑是最後收盤）。
2. 低流動性占比：選到的股票前 20 日平均成交值落在 2,000 萬～5,000 萬元的比例。
3. 斷點與異常：持有中遇到斷點、或還原後單日漲跌超過限制＋1.2% 的格子，列筆數並「剔除這些格子」重算。
4. 同一股票池等權重（同樣的買不到／順延／成本規則）的報酬，分開「選股」和「小型股／等權重」效果。
5. 年化差距（策略 − 0050）的區塊抽樣 95% 信賴區間（以不重疊的期為單位，每區塊 4 期，抽 5,000 次）；
   Bonferroni（3 條）用 98.33% 區間。挑選期（2008～2010）和驗證期（2011～2026-06）分開列。
封存期（2026-07-01 以後出場的期）不列。

用法：python tools/swing_extra.py    → research/swing/extra_report.md
"""
import os, sys, math, json
import numpy as np
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import swing_research as R
import swing_data as sd

HERE = R.HERE
rng = np.random.default_rng(20261223)
FRAUD = {"3662", "6452"}     # 持有中因弊案停牌後下市（其他持有中下市都是合併或公開收購）


def cagr(ps, key):
    yrs = (ps[-1]["d1"] - ps[0]["d0"]).days / 365.25
    return float(np.prod([1 + p[key] for p in ps])) ** (1 / yrs) - 1


def boot_gap(ps, key="r", B=5000, block=4):
    n = len(ps); out = []
    yrs = (ps[-1]["d1"] - ps[0]["d0"]).days / 365.25
    rs = np.array([p[key] for p in ps]); rb = np.array([p["rb"] for p in ps])
    nb = math.ceil(n / block)
    for _ in range(B):
        st = rng.integers(0, n - block + 1, nb)
        idx = np.concatenate([np.arange(s, s + block) for s in st])[:n]
        out.append(np.prod(1 + rs[idx]) ** (1 / yrs) - np.prod(1 + rb[idx]) ** (1 / yrs))
    out = np.array(out)
    return np.percentile(out, [2.5, 97.5]), np.percentile(out, [0.833, 99.167])


def pct(x, nd=1):
    return "-" if x is None else ("%+." + str(nd) + "f%%") % (x * 100)


def main():
    lab = R.Lab()
    start = R.MIN_AGE + 10
    T = lab.T
    # 異常日：還原後單日漲跌超過限制＋1.2%（上市滿 6 個有成交日後）
    with np.errstate(all="ignore"):
        ret = lab.TR[1:] / lab.TR[:-1] - 1
    lim = np.array([0.10 if d >= sd.D(2015, 6, 1) else 0.07 for d in lab.dates[1:]])[:, None]
    JMP = np.vstack([np.zeros((1, lab.N)), (np.abs(np.nan_to_num(ret)) > lim + 0.012) & (lab.age[1:] > 6)])
    val20 = lambda t: (lab.cs_val[t + 1] - lab.cs_val[max(0, t - 19)]) / min(20, t + 1)
    L = []; P = L.append
    P("# 波段研究：補充分析（事後，不改登記的判定）\n")
    P("2026-12-23 執行長審核要求的補充項目，在看過主結果之後才寫，所以只當敏感度和說明，不拿來改判定、不加假設。封存期（2026-07-01 以後出場）不列。\n")
    rows = {}
    for h in ("H1", "H2", "H3"):
        wf, choice, fixed = R.walk_forward(lab, h, start)
        oos = [p for p in wf if p["d1"] < R.CLEAN_END]
        wf0, _, fixed0 = R.walk_forward(lab, h, start, delist="zero")
        oos0 = [p for p in wf0 if p["d1"] < R.CLEAN_END]
        sel = {H: [p for p in fixed[H] if p["d1"].year <= 2010] for H in R.HOLDS}
        # 低流動性、異常
        nslot = nlow = nanom = 0
        adj = []
        for p in oos:
            v = val20(p["t"]); keep = []
            for (j, r, x) in p["slots"]:
                nslot += 1
                if v[j] < 5e7: nlow += 1
                bad = x is not None and (lab.BRK[p["i"] + 1:x + 1, j].sum() > 0 or JMP[p["i"] + 1:x + 1, j].sum() > 0)
                if bad: nanom += 1
                else: keep.append(r)
            q = dict(p); q["r"] = float(np.mean(keep)) if keep else 0.0
            adj.append(q)
        # 同股票池等權
        ew = []
        for p in oos:
            e = lab.eligible(p["t"]); idx = np.where(e)[0]
            q = lab.period(idx, p["t"], p["hold"])
            if q is None: continue
            q["r"] = q["r"] * R.N_PICK / len(idx)       # period() 以 20 格為分母，改回等權平均
            ew.append(q)
        # 保守分類：持有中下市的逐筆看過（列在報告），合併／公開收購（最後收盤≈收購價）用最後收盤，
        # 弊案停牌後下市（樂陞 3662、康友-KY 6452）當 0 元
        cons, dl = [], []
        for p in oos:
            q = dict(p); rr = []
            for (j, r, x) in p["slots"]:
                c = lab.codes[j]
                if x is not None and lab.last_trade[j] < lab.T - 1 - R.DELIST_GAP and lab.last_trade[j] < p["e"]:
                    dl.append((c, lab.meta["names"].get(c, c), p["d0"], lab.dates[lab.last_trade[j]], r))
                    if c in FRAUD:
                        r = -1.0
                rr.append(r)
            q["r"] = float(np.sum(rr) / R.N_PICK)
            cons.append(q)
        ci95, cib = boot_gap(oos)
        rows[h] = dict(cons=cons, dl=dl, oos=oos, oos0=oos0, adj=adj, ew=ew, sel=sel, ci95=ci95, cib=cib, nslot=nslot, nlow=nlow, nanom=nanom)
    P("## 1. 驗證期（2011-01 ～ 2026-06）年化差距與信賴區間\n")
    P("| 假設 | 期數 | 年化 策略 | 年化 0050 | 差距 | 95% 區間（區塊抽樣） | Bonferroni 98.3% 區間 | 最大回落 策略 | 最大回落 0050 |")
    P("|---|---|---|---|---|---|---|---|---|")
    for h, z in rows.items():
        o = z["oos"]; a, b = cagr(o, "r"), cagr(o, "rb")
        P("| %s | %d | %s | %s | %s | %s ～ %s | %s ～ %s | %s | %s |" % (h, len(o), pct(a), pct(b), pct(a - b), pct(z["ci95"][0]), pct(z["ci95"][1]),
          pct(z["cib"][0]), pct(z["cib"][1]), pct(R.mdd([p["curve"] for p in o])), pct(R.mdd([p["bcurve"] for p in o]))))
    P("\n## 2. 挑選期（2008～2010，固定持有天數，樣本內，只供對照）\n")
    P("| 假設 | 持有 | 期數 | 年化 策略 | 年化 0050 | 最大回落 策略 | 最大回落 0050 |")
    P("|---|---|---|---|---|---|---|")
    for h, z in rows.items():
        for H, ps in z["sel"].items():
            if ps:
                P("| %s | %d | %d | %s | %s | %s | %s |" % (h, H, len(ps), pct(cagr(ps, "r")), pct(cagr(ps, "rb")), pct(R.mdd([p["curve"] for p in ps])), pct(R.mdd([p["bcurve"] for p in ps]))))
    P("\n## 3. 敏感度（驗證期年化）\n")
    P("| 假設 | 主口徑（下市用最後收盤） | 保守分類（合併用最後收盤、弊案下市當 0） | 下市全部當 0 元 | 剔除斷點／異常格子 | 同股票池等權重 | 0050 |")
    P("|---|---|---|---|---|---|---|")
    for h, z in rows.items():
        P("| %s | %s | %s | %s | %s | %s | %s |" % (h, pct(cagr(z["oos"], "r")), pct(cagr(z["cons"], "r")), pct(cagr(z["oos0"], "r")), pct(cagr(z["adj"], "r")),
          pct(cagr(z["ew"], "r")) if z["ew"] else "-", pct(cagr(z["oos"], "rb"))))
    P("\n## 4. 筆數\n")
    P("| 假設 | 下單格子 | 低流動性（20 日均成交值 <5,000 萬元） | 持有中遇到斷點或還原後超過漲跌幅 | 持有中下市 |")
    P("|---|---|---|---|---|")
    for h, z in rows.items():
        P("| %s | %d | %d（%.1f%%） | %d | %d |" % (h, z["nslot"], z["nlow"], z["nlow"] * 100 / max(1, z["nslot"]), z["nanom"], sum(p["delisted"] for p in z["oos"])))
    P("\n持有中下市的每一筆（驗證期）：")
    for h, z in rows.items():
        P("- %s：%s" % (h, "；".join("%s %s（%s 買、%s 最後交易、主口徑 %s%s）" % (c, n, a, b, pct(r), "，弊案→0" if c in FRAUD else "") for c, n, a, b, r in z["dl"])))
    P("\n說明：")
    P("- 主口徑的下市是用最後收盤出場（2026-12-23 登記時就這樣寫，結果出來後不能改）。執行長要求的保守主口徑（合併依換股價值、其他從嚴）這次無法事前登記，所以用「全部當 0 元」當最壞情況（下界）：結論只會更差。")
    P("- 買不到：隔天開盤價在漲停價（含一字鎖漲停）或零成交（沒有開盤價）都算買不到；賣出日開盤在跌停價或零成交就順延。2015-06-01 以前用 7%。")
    P("- 等權重股票池用同樣的成交、順延、成本規則，每期全部可選股票等權；差距＝選股效果，等權池本身 vs 0050＝小型股／等權重效果。")
    open(os.path.join(HERE, "research", "swing", "extra_report.md"), "w", encoding="utf-8").write("\n".join(L) + "\n")
    print("\n".join(L))


if __name__ == "__main__":
    main()

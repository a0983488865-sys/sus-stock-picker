# -*- coding: utf-8 -*-
"""波段研究第二關：隔天開盤買、抱 20～60 個交易日，扣成本後樣本外有沒有贏同期含息 0050、大跌時賠得比較少？

假設、預設值和判定標準在 research/swing/registration.md 登記（那個 commit 推送在看任何結果之前），這裡照抄常數。
資料：tools/swing_data.py 組好的全市場日K（含下市股、用當時掛牌名單、還原除權息／減資／分割）。

用法：python tools/swing_research.py        寫 research/swing/report.md 和 research/swing/results.json
"""
import os, sys, math, json, datetime, warnings
import numpy as np
warnings.filterwarnings("ignore", category=RuntimeWarning)

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "tools"))
import swing_data as sd

D = datetime.date
# ---------------- 登記的常數（不要改；改了就是新研究，要重新登記）
N_PICK = 20                       # 每期等權買 20 檔
MIN_PRICE = 10.0                  # 形成日收盤 ≥10 元
MIN_VALUE = 2e7                   # 前 20 日平均成交金額 ≥ 2,000 萬元
MIN_AGE = 250                     # 形成日以前至少 250 個有成交的交易日
MIN_ACTIVE = 200                  # 最近 250 個交易日至少 200 天有成交
FEE, TAX, SLIP = 0.001425, 0.003, 0.001
BUY_COST = FEE + SLIP             # 0.2425%
SELL_COST = FEE + TAX + SLIP      # 0.5425%（合計約 0.785%；現股 0.585% ＋ 每邊滑價 0.1%）
HOLDS = (20, 60)                  # 每條假設的兩個預設值：持有 20 或 60 個交易日
WF_FIRST_OOS_YEAR = 2011          # 2008～2010 當起始挑選期，之後每年用之前所有已結束的期挑預設值
CLEAN_END = D(2026, 7, 1)         # 出場日在這天以前的期＝乾淨樣本外；之後的別的研究看過，只列參考
Z_BONF = 2.128                    # 單邊 α＝0.05/3（3 條假設 Bonferroni）
Z95 = 1.645
DELIST_GAP = 20                   # 最後一次成交在資料結束前 20 個交易日以前＝已下市

HYP = {
    "H1": "接近一年高點（錨定、反應不足）：還原收盤 ÷ 過去 250 日還原最高價，取最高 20 檔",
    "H2": "低波動（彩券偏好、槓桿限制）：過去 60 日還原日報酬標準差，取最低 20 檔",
    "H3": "高殖利率（價值、收入型資金）：過去 250 日官方除權息公告的配發 ÷ 除權息前收盤合計，取最高 20 檔（>0）",
}


def build_panel():
    dates, S, meta = sd.load()
    codes = sorted(c for c in S if sd.is_common(c)) + ["0050"]
    di = {d: i for i, d in enumerate(dates)}
    T, N = len(dates), len(codes)
    O, Hh, C, V, REF, A, DIV = (np.full((T, N), np.nan) for _ in range(7))
    BRK = np.zeros((T, N))
    for j, code in enumerate(codes):
        s = S[code]
        a = 1.0
        for d, o, h, c, v, ref, m, src in zip(s["d"], s["o"], s["h"], s["c"], s["v"], s["ref"], s["m"], s["src"]):
            i = di[d]
            if c is not None:
                a *= m
                O[i, j] = o if o else c; Hh[i, j] = h if h else c; C[i, j] = c; V[i, j] = v or 0
                if src.endswith("div") and m > 1:
                    DIV[i, j] = 1 - 1 / m
                if src == "break":
                    BRK[i, j] = 1
            REF[i, j] = ref if ref else np.nan
            A[i, j] = a
    # 還原因子往後補（沒成交的日子沿用）
    for j in range(N):
        col = A[:, j]; last = np.nan
        for i in range(T):
            if np.isnan(col[i]): col[i] = last
            else: last = col[i]
    # 參考價缺的日子用前一個有成交日的收盤（平常日的參考價就是前收）
    lastc = np.full(N, np.nan)
    for i in range(T):
        miss = np.isnan(REF[i])
        REF[i, miss] = lastc[miss]
        ok = ~np.isnan(C[i]); lastc[ok] = C[i, ok]
    return dates, codes, dict(O=O, H=Hh, C=C, V=V, REF=REF, A=A, DIV=DIV, BRK=BRK), meta


def limits(ref, d):
    up = np.full_like(ref, np.nan); dn = np.full_like(ref, np.nan)
    for k in np.where(~np.isnan(ref))[0]:
        up[k], dn[k] = sd.limit_prices(float(ref[k]), d)
    return up, dn


class Lab:
    def __init__(self):
        self.dates, self.codes, P, self.meta = build_panel()
        for k, v in P.items():
            setattr(self, k, v)
        self.T, self.N = self.C.shape
        self.j50 = self.codes.index("0050")
        self.TR = self.C * self.A
        self.TRH = self.H * self.A
        self.TRO = self.O * self.A
        traded = ~np.isnan(self.C)
        self.age = np.cumsum(traded, axis=0)
        cs = np.vstack([np.zeros((1, self.N)), np.cumsum(traded, axis=0)])
        self.cs_tr = cs
        self.cs_brk = np.vstack([np.zeros((1, self.N)), np.cumsum(self.BRK, axis=0)])
        val = np.nan_to_num(self.C * self.V)
        self.cs_val = np.vstack([np.zeros((1, self.N)), np.cumsum(val, axis=0)])
        last = np.full(self.N, -1)
        for i in range(self.T):
            last[traded[i]] = i
        self.last_trade = last
        lr = np.log(self.TR[1:] / self.TR[:-1])
        self.lr = np.vstack([np.full((1, self.N), np.nan), lr])
        self.notes = []

    # ---------------- 形成日 t（收盤後才算，隔天 t+1 開盤下單）
    def eligible(self, t):
        a = max(0, t - 249)
        act = self.cs_tr[t + 1] - self.cs_tr[a]
        val20 = (self.cs_val[t + 1] - self.cs_val[max(0, t - 19)]) / min(20, t + 1)
        nbrk = self.cs_brk[t + 1] - self.cs_brk[a]
        e = (~np.isnan(self.C[t])) & (self.C[t] >= MIN_PRICE) & (self.age[t] >= MIN_AGE) & (act >= MIN_ACTIVE) & (val20 >= MIN_VALUE) & (nbrk == 0)
        e[self.j50] = False
        return e

    def signal(self, h, t):
        e = self.eligible(t)
        a = max(0, t - 249)
        if h == "H1":
            with np.errstate(all="ignore"):
                hi = np.nanmax(self.TRH[a:t + 1], axis=0)
                s = self.TR[t] / hi
            order = -s
        elif h == "H2":
            w = self.lr[max(1, t - 59):t + 1]
            cnt = np.sum(~np.isnan(w), axis=0)
            with np.errstate(all="ignore"):
                s = np.nanstd(w, axis=0, ddof=1)
            e &= cnt >= 50
            order = s
        else:
            s = np.nansum(self.DIV[a:t + 1], axis=0)
            e &= s > 0
            order = -s
        e &= ~np.isnan(order)
        idx = np.where(e)[0]
        idx = idx[np.lexsort((idx, order[idx]))]
        return idx[:N_PICK], int(e.sum())

    # ---------------- 一期：t+1 開盤買，t+1+H 開盤賣
    def period(self, picks, t, hold, delist="last", lock="open"):
        i, e = t + 1, t + 1 + hold
        if e >= self.T:
            return None
        d_i = self.dates[i]
        up, _ = limits(self.REF[i, picks], d_i)
        res, daily = [], []
        days = list(range(i, e))
        stats = dict(unfilled=0, locked=0, deferred=0, delisted=0, halted=0, brk=0)
        for k, j in enumerate(picks):
            o = self.O[i, j]
            if np.isnan(o):
                stats["unfilled"] += 1; stats["halted"] += 1
                res.append(0.0); daily.append(np.ones(len(days))); continue
            lockup = o >= up[k] - 1e-9 if lock == "open" else (o >= up[k] - 1e-9 and self.H[i, j] <= o + 1e-9 and self.C[i, j] >= up[k] - 1e-9)
            if lockup:
                stats["unfilled"] += 1; stats["locked"] += 1
                res.append(0.0); daily.append(np.ones(len(days))); continue
            ent = self.TRO[i, j] * (1 + BUY_COST)
            x = e
            exitv = None
            while x < self.T:
                ox = self.O[x, j]
                if not np.isnan(ox):
                    _, dn = sd.limit_prices(float(self.REF[x, j]), self.dates[x])
                    if ox > dn + 1e-9:
                        exitv = self.TRO[x, j]; break
                x += 1
            if x > e:
                stats["deferred"] += 1
            if self.BRK[i + 1:min(x, self.T - 1) + 1, j].sum() > 0:
                stats["brk"] += 1          # 持有中遇到斷點（參考價不明的減資等）：當作價值不變
            if exitv is None:
                if self.last_trade[j] < self.T - 1 - DELIST_GAP:
                    stats["delisted"] += 1
                    exitv = self.TR[self.last_trade[j], j] if delist == "last" else 0.0
                else:
                    return None           # 資料結束時還賣不掉：這一期不完整，不算
            r = exitv * (1 - SELL_COST) / ent - 1
            res.append(r)
            tr = self.TR[i:e, j].copy()
            for q in range(1, len(tr)):
                if np.isnan(tr[q]): tr[q] = tr[q - 1]
            if np.isnan(tr[0]): tr[0] = self.TRO[i, j]
            daily.append(tr / ent)
        n = len(picks)
        if n == 0:
            return None
        r_p = float(np.mean(res)) if n == N_PICK else float(np.sum(res) / N_PICK)
        dv = np.sum(daily, axis=0) / N_PICK + (N_PICK - n) / N_PICK if n else np.ones(len(days))
        b = self.j50
        r_b = self.TRO[e, b] / self.TRO[i, b] - 1
        bd = self.TR[i:e, b] / self.TRO[i, b]
        return dict(t=t, i=i, e=e, hold=hold, d0=self.dates[i], d1=self.dates[e], r=r_p, rb=float(r_b), x=r_p - float(r_b),
                    curve=list(dv) + [1 + r_p], bcurve=list(bd) + [1 + r_b], n=n, **stats)

    def run_fixed(self, h, hold, start, **kw):
        out, t = [], start
        while t + 1 + hold < self.T:
            picks, ne = self.signal(h, t)
            p = self.period(picks, t, hold, **kw)
            if p:
                p["elig"] = ne
                out.append(p)
            t += hold
        return out


# ---------------- 統計
def norm20(p):
    return p["x"] * 20.0 / p["hold"]


def lb(xs, z):
    n = len(xs)
    if n < 2:
        return None
    m = float(np.mean(xs)); s = float(np.std(xs, ddof=1))
    return m - z * s / math.sqrt(n)


def wilson(k, n, z):
    if n == 0:
        return None
    p = k / n
    return (p + z * z / (2 * n) - z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / (1 + z * z / n)


def mdd(curves):
    v, peak, worst = 1.0, 1.0, 0.0
    for c in curves:
        base = v
        for x in c:
            v = base * x
            peak = max(peak, v); worst = min(worst, v / peak - 1)
    return worst


def summarize(ps):
    if not ps:
        return dict(n=0)
    xs = [norm20(p) for p in ps]
    k = sum(1 for p in ps if p["x"] > 0)
    yrs = (ps[-1]["d1"] - ps[0]["d0"]).days / 365.25
    cs = float(np.prod([1 + p["r"] for p in ps])); cb = float(np.prod([1 + p["rb"] for p in ps]))
    down = [p for p in ps if p["rb"] < 0]
    worst = sorted(ps, key=lambda p: p["rb"])[:max(1, len(ps) // 10)]
    ac = float(np.corrcoef(xs[:-1], xs[1:])[0, 1]) if len(xs) > 3 else None
    return dict(
        n=len(ps), first=str(ps[0]["d0"]), last=str(ps[-1]["d1"]),
        mean_r=float(np.mean([p["r"] for p in ps])), mean_rb=float(np.mean([p["rb"] for p in ps])),
        mean_x20=float(np.mean(xs)), lb95=lb(xs, Z95), lb_bonf=lb(xs, Z_BONF), ac1=ac,
        win=k / len(ps), win_lb=wilson(k, len(ps), Z_BONF),
        cagr=cs ** (1 / yrs) - 1 if yrs > 0 else None, cagr_b=cb ** (1 / yrs) - 1 if yrs > 0 else None,
        mdd=mdd([p["curve"] for p in ps]), mdd_b=mdd([p["bcurve"] for p in ps]),
        n_down=len(down), down_r=float(np.mean([p["r"] for p in down])) if down else None,
        down_rb=float(np.mean([p["rb"] for p in down])) if down else None,
        worst10_r=float(np.mean([p["r"] for p in worst])), worst10_rb=float(np.mean([p["rb"] for p in worst])),
        unfilled=sum(p["unfilled"] for p in ps), locked=sum(p["locked"] for p in ps), deferred=sum(p["deferred"] for p in ps),
        delisted=sum(p["delisted"] for p in ps), slots=sum(p["n"] for p in ps), brk=sum(p["brk"] for p in ps),
        avg_elig=float(np.mean([p["elig"] for p in ps])))


def walk_forward(lab, h, start, **kw):
    """每年年初，用之前已結束（出場日 < 年初）的期，挑「每 20 日超額下界」較高的持有天數，用在當年形成的期。
    期與期首尾相接不重疊（下一期的形成日＝上一期出場日的前一天）。"""
    fixed = {H: lab.run_fixed(h, H, start, **kw) for H in HOLDS}
    choice = {}
    out, t = [], start
    while True:
        y = lab.dates[t].year
        if y < WF_FIRST_OOS_YEAR:
            t += 1
            if t >= lab.T: break
            continue
        if y not in choice:
            y0 = D(y, 1, 1); best = None
            for H in HOLDS:
                past = [norm20(p) for p in fixed[H] if p["d1"] < y0]
                v = lb(past, Z95)
                if v is not None and (best is None or v > best[1]):
                    best = (H, v, len(past))
            choice[y] = best or (HOLDS[0], None, 0)     # 之前沒有任何已結束的期：用 20 天（只會發生在沒有訊號時）
        H = choice[y][0]
        if t + 1 + H >= lab.T:
            break
        picks, ne = lab.signal(h, t)
        p = lab.period(picks, t, H, **kw)
        if p is None:
            if len(picks) == 0:
                t += H
                continue
            break
        p["elig"] = ne
        out.append(p)
        t += H
    return out, choice, fixed


def pct(x, nd=2):
    return "-" if x is None else ("%+." + str(nd) + "f%%") % (x * 100)


def main():
    lab = Lab()
    start = MIN_AGE + 10
    R, lines = {}, []
    P = lines.append
    P("# 波段研究：隔天開盤買、抱 20～60 個交易日，有沒有贏同期含息 0050？（研究報告）\n")
    P("資料：%s ～ %s（%d 個交易日），普通股 %d 檔（含期間下市）；第一次形成日 %s。" % (
        lab.dates[0], lab.dates[-1], lab.T, lab.N - 1, lab.dates[start]))
    P("假設和判定標準在 `research/swing/registration.md` 預先登記（登記 commit 先推送，之後才跑這份）。重跑：`python tools/swing_research.py`。\n")
    verdict = {}
    for h in ("H1", "H2", "H3"):
        wf, choice, fixed = walk_forward(lab, h, start)
        clean = [p for p in wf if p["d1"] < CLEAN_END]
        dirty = [p for p in wf if p["d1"] >= CLEAN_END]
        wf_d, _, _ = walk_forward(lab, h, start, delist="zero")
        clean_d = [p for p in wf_d if p["d1"] < CLEAN_END]
        wf_l, _, _ = walk_forward(lab, h, start, lock="oneword")
        clean_l = [p for p in wf_l if p["d1"] < CLEAN_END]
        S = summarize(clean)
        Sd = summarize(clean_d); Sl = summarize(clean_l)
        insample = {H: summarize([p for p in fixed[H] if p["d1"] < CLEAN_END]) for H in HOLDS}
        a = S.get("lb_bonf") is not None and S["lb_bonf"] > 0
        b = S.get("mdd") is not None and S["mdd"] > S["mdd_b"]
        c = S.get("down_r") is not None and S["down_r"] > S["down_rb"]
        dv = Sd.get("mean_x20") is not None and Sd["mean_x20"] > 0
        ok = a and b and c and dv
        verdict[h] = ok
        R[h] = dict(summary=S, delist_zero=Sd, oneword=Sl, insample=insample, unclean=summarize(dirty),
                    choice={str(k): v for k, v in choice.items()}, pass_=dict(a=a, b=b, c=c, d=dv, all=ok),
                    years={})
        yrs = {}
        for p in clean:
            yrs.setdefault(p["d0"].year, []).append(p)
        R[h]["years"] = {y: (float(np.prod([1 + p["r"] for p in v]) - 1), float(np.prod([1 + p["rb"] for p in v]) - 1)) for y, v in yrs.items()}
    # ---------------- 報告
    P("## 結論\n")
    if any(verdict.values()):
        P("**通過預先登記標準的假設：%s。**（仍要看下面的限制）\n" % "、".join(h for h in verdict if verdict[h]))
    else:
        P("**沒有任何一條假設通過預先登記的標準。** 找不到「扣成本後樣本外穩定贏含息 0050、而且大跌時賠得比較少」的訊號。\n")
    P("| 假設 | (a) 每 20 日超額下界 >0（Bonferroni） | (b) 最大跌幅比 0050 小 | (c) 0050 下跌的期平均賠得比較少 | (d) 下市算 −100% 仍平均超額 >0 | 判定 |")
    P("|---|---|---|---|---|---|")
    for h in R:
        q = R[h]["pass_"]; S = R[h]["summary"]
        P("| %s | %s（%s） | %s（%s vs %s） | %s（%s vs %s） | %s（%s） | %s |" % (
            h, "✓" if q["a"] else "✗", pct(S.get("lb_bonf")), "✓" if q["b"] else "✗", pct(S.get("mdd"), 1), pct(S.get("mdd_b"), 1),
            "✓" if q["c"] else "✗", pct(S.get("down_r")), pct(S.get("down_rb")), "✓" if q["d"] else "✗", pct(R[h]["delist_zero"].get("mean_x20")),
            "**通過**" if q["all"] else "不通過"))
    P("\n## 1. 滾動驗證（樣本外，乾淨：出場日 < %s）\n" % CLEAN_END)
    P("每年年初用之前已結束的期挑持有 20 或 60 天（挑「每 20 日超額」95% 單邊下界較高的），2008～2010 是起始挑選期，2011 起才算樣本外。")
    P("期與期首尾相接、不重疊，所以每一期是一個獨立期間；統計都以「期」為單位。超額＝扣成本淨報酬 − 同期含息 0050（0050 不扣成本，對策略保守）。\n")
    P("| 假設 | 期數 | 期間 | 每期淨報酬 | 同期 0050 | 每 20 日超額 | 95% 下界 | Bonferroni 下界 | 贏 0050 期比例（Wilson 下界） | 年化：策略 | 年化：0050 | 最大跌幅：策略 | 最大跌幅：0050 | 超額自我相關 |")
    P("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for h in R:
        S = R[h]["summary"]
        if not S.get("n"):
            P("| %s | 0 |" % h); continue
        P("| %s | %d | %s～%s | %s | %s | %s | %s | %s | %.0f%%（%.0f%%） | %s | %s | %s | %s | %s |" % (
            h, S["n"], S["first"], S["last"], pct(S["mean_r"]), pct(S["mean_rb"]), pct(S["mean_x20"]), pct(S["lb95"]), pct(S["lb_bonf"]),
            S["win"] * 100, (S["win_lb"] or 0) * 100, pct(S["cagr"], 1), pct(S["cagr_b"], 1), pct(S["mdd"], 1), pct(S["mdd_b"], 1),
            "%.2f" % S["ac1"] if S["ac1"] is not None else "-"))
    P("\n各年挑到的持有天數：")
    for h in R:
        P("- %s：%s" % (h, "、".join("%s:%s" % (y, v[0] if v else "-") for y, v in sorted(R[h]["choice"].items()))))
    P("\n### 大跌時\n")
    P("| 假設 | 0050 下跌的期數 | 那些期策略平均 | 那些期 0050 平均 | 0050 最差 10% 的期：策略 | 0050 | ")
    P("|---|---|---|---|---|---|")
    for h in R:
        S = R[h]["summary"]
        if S.get("n"):
            P("| %s | %d | %s | %s | %s | %s |" % (h, S["n_down"], pct(S["down_r"]), pct(S["down_rb"]), pct(S["worst10_r"]), pct(S["worst10_rb"])))
    P("\n### 成交與下市\n")
    P("| 假設 | 下單檔次 | 開盤漲停買不到 | 停牌沒開盤 | 跌停／停牌順延賣出 | 持有中下市 | 持有中遇到斷點 | 平均可選股票數 |")
    P("|---|---|---|---|---|---|---|---|")
    for h in R:
        S = R[h]["summary"]
        if S.get("n"):
            P("| %s | %d | %d | %d | %d | %d | %d | %.0f |" % (h, S["slots"], S["locked"], S["unfilled"] - S["locked"], S["deferred"], S["delisted"], S["brk"], S["avg_elig"]))
    P("\n### 敏感度（不用來判定，只看結論會不會翻）\n")
    P("| 假設 | 主口徑每 20 日超額 | 下市算 −100% | 只有一字漲停才算買不到（較寬鬆） |")
    P("|---|---|---|---|")
    for h in R:
        P("| %s | %s | %s | %s |" % (h, pct(R[h]["summary"].get("mean_x20")), pct(R[h]["delist_zero"].get("mean_x20")), pct(R[h]["oneword"].get("mean_x20"))))
    P("\n### 各年（樣本外，依形成年份；策略 vs 0050 同期複利）\n")
    ys = sorted({y for h in R for y in R[h]["years"]})
    P("| 年 | " + " | ".join("%s 策略 | %s 0050" % (h, h) for h in R) + " |")
    P("|---|" + "---|---|" * len(R))
    for y in ys:
        P("| %d | " % y + " | ".join("%s | %s" % ((pct(R[h]["years"][y][0], 1), pct(R[h]["years"][y][1], 1)) if y in R[h]["years"] else ("-", "-")) for h in R) + " |")
    P("\n## 2. 參考：固定持有天數、整段（2008 起到 %s，含起始挑選期＝樣本內，不能當證據）\n" % CLEAN_END)
    P("| 假設 | 持有 | 期數 | 每 20 日超額 | 95% 下界 | 年化策略 | 年化 0050 | 最大跌幅策略 | 最大跌幅 0050 |")
    P("|---|---|---|---|---|---|---|---|---|")
    for h in R:
        for H, S in R[h]["insample"].items():
            if S.get("n"):
                P("| %s | %d | %d | %s | %s | %s | %s | %s | %s |" % (h, H, S["n"], pct(S["mean_x20"]), pct(S["lb95"]), pct(S["cagr"], 1), pct(S["cagr_b"], 1), pct(S["mdd"], 1), pct(S["mdd_b"], 1)))
    P("\n## 3. %s 以後（不是乾淨的考試：別的研究已經看過這段資料，只列參考）\n" % CLEAN_END)
    P("| 假設 | 期數 | 每期淨報酬 | 同期 0050 | 每 20 日超額 |")
    P("|---|---|---|---|---|")
    for h in R:
        S = R[h]["unclean"]
        P("| %s | %d | %s | %s | %s |" % (h, S.get("n", 0), pct(S.get("mean_r")), pct(S.get("mean_rb")), pct(S.get("mean_x20"))))
    open(os.path.join(HERE, "research", "swing", "report_body.md"), "w", encoding="utf-8").write("\n".join(lines) + "\n")

    def clean_json(o):
        if isinstance(o, dict): return {str(k): clean_json(v) for k, v in o.items()}
        if isinstance(o, (list, tuple)): return [clean_json(v) for v in o]
        if isinstance(o, (np.floating, float)): return None if (o != o) else round(float(o), 6)
        if isinstance(o, (np.integer,)): return int(o)
        if isinstance(o, np.bool_): return bool(o)
        if isinstance(o, datetime.date): return str(o)
        return o
    json.dump(clean_json(R), open(os.path.join(HERE, "research", "swing", "results.json"), "w"), ensure_ascii=False, indent=1)
    print("\n".join(lines))


if __name__ == "__main__":
    main()

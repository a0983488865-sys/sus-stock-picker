# -*- coding: utf-8 -*-
"""成長股長抱研究：月營收成長篩選 vs 0050（2015 起）
- 只用「當時已公布」的月營收：月底選股時，只看到上個月（含）以前的營收（每月10日前公布）。
- 股價：Yahoo 日K（只含目前仍上市櫃 → 存活者偏差；另算「全市場等權」當對照組來估計偏差大小）。
- 成本：買 0.1425%，賣 0.1425%+0.3%。
"""
import os, sys, re, json, math, time, datetime, urllib.request
from concurrent.futures import ThreadPoolExecutor
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE)); sys.path.insert(0, HERE)
import sus_model as S
from long_term import yahoo_full

OUT = os.path.join(HERE, "out"); DATA = os.path.join(HERE, "data")
os.makedirs(OUT, exist_ok=True); os.makedirs(DATA, exist_ok=True)
LOG = []
def log(*a):
    s = " ".join(str(x) for x in a); print(s, flush=True); LOG.append(s)

BUY = 0.001425; SELL = 0.001425 + 0.003
START_Y = 2011   # 營收從 2011 抓，2014 底起就有三年資料可算成長

# ------------------------------------------------------------ 月營收
HOSTS = ["https://mopsov.twse.com.tw", "https://mops.twse.com.tw"]
ROW = re.compile(r"<td[^>]*>\s*(\d{4})\s*</td>\s*<td[^>]*>[^<]*</td>\s*<td[^>]*>\s*([\d,]+)\s*</td>", re.S)
def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()
DEBUGGED = []
def fetch_rev_month(y, m):
    out = {}
    for mkt in ("sii", "otc"):
        ok = False
        for h in HOSTS:
            url = "%s/nas/t21/%s/t21sc03_%d_%d_0.html" % (h, mkt, y - 1911, m)
            for _ in range(2):
                try:
                    txt = get(url).decode("cp950", errors="ignore")
                    rows = ROW.findall(txt)
                    if not rows and not DEBUGGED:
                        DEBUGGED.append(1); i = txt.find("<tr align=right")
                        log("  解析失敗樣本 %s：%s" % (url, txt[i:i + 600] if i >= 0 else txt[:600]))
                    if rows:
                        for c, v in rows: out[c] = int(v.replace(",", ""))
                        ok = True; break
                except Exception as e:
                    err = e; time.sleep(1)
            if ok: break
        if not ok: log("  營收抓不到 %d-%02d %s" % (y, m, mkt))
        time.sleep(0.2)
    return out

def load_revenue():
    f = os.path.join(DATA, "revenue.json")
    rev = json.load(open(f)) if os.path.exists(f) else {}
    today = datetime.date.today()
    y, m = START_Y, 1
    while (y, m) < (today.year, today.month):
        k = "%d-%02d" % (y, m)
        # 上個月營收在本月10日才公布齊
        avail = datetime.date(y + (m == 12), m % 12 + 1, 11)
        if k not in rev and avail <= today:
            r = fetch_rev_month(y, m)
            if r: rev[k] = r
            log("營收 %s：%d 家" % (k, len(r)))
            if len(rev) % 12 == 0: json.dump(rev, open(f, "w"))
            if len(rev) <= 1 and not r:
                log("第一個月就抓不到，停止"); break
        m += 1
        if m == 13: y, m = y + 1, 1
    json.dump(rev, open(f, "w"))
    return rev

# ------------------------------------------------------------ 股價（月）
def monthly(bars):
    """-> {YYYY-MM: (月底還原價, 月底收盤, 當月日均成交值)}，還原價異常時改用收盤價報酬"""
    out = {}; prev_key = None
    for b in bars:
        k = "%d-%02d" % (b["d"].year, b["d"].month)
        o = out.setdefault(k, [None, None, 0.0, 0])
        o[0] = b["a"]; o[1] = b["c"]; o[2] += b["c"] * b["v"]; o[3] += 1
    res = {}
    for k, (a, c, val, n) in out.items():
        res[k] = (a, c, val / max(n, 1))
    return res

def mret(mp, k0, k1):
    """月 k0 底 → k1 底 報酬；還原價和收盤價差太多(>30個百分點)時用收盤價"""
    a0, c0, _ = mp[k0]; a1, c1, _ = mp[k1]
    ra = a1 / a0 - 1 if a0 else None; rc = c1 / c0 - 1 if c0 else 0
    if ra is None or abs(ra - rc) > 0.3: return rc
    return ra

def months_between(a, b):
    ks = []; y, m = map(int, a.split("-"))
    while "%d-%02d" % (y, m) <= b:
        ks.append("%d-%02d" % (y, m)); m += 1
        if m == 13: y, m = y + 1, 1
    return ks

def prev_month(k, n=1):
    y, m = map(int, k.split("-")); m -= n
    while m <= 0: y, m = y - 1, m + 12
    return "%d-%02d" % (y, m)

def stats(rets, per_year=12):
    nav = 1; pk = 1; mdd = 0
    for r in rets:
        nav *= 1 + r; pk = max(pk, nav); mdd = min(mdd, nav / pk - 1)
    yrs = len(rets) / per_year
    return dict(cagr=nav ** (1 / yrs) - 1, mdd=mdd, final=nav)

def main():
    t0 = time.time()
    rev = load_revenue()
    log("月營收月份數：%d" % len(rev))
    if len(rev) < 30:
        log("月營收資料不足，停止"); write(); return
    snap, _ = S.fetch_snapshot()
    codes = sorted(c for c, s in snap.items() if S.is_stock(c) and (s["v"] or 0) >= 50000)
    mk = {c: snap[c]["mkt"] for c in codes}
    def job(c):
        for m in (["TWO", "TW"] if mk.get(c) == "TWO" else ["TW", "TWO"]):
            try:
                b = yahoo_full("%s.%s" % (c, m))
                if len(b) > 200: return c, monthly(b)
            except Exception:
                pass
        return None
    P = {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        for i, r in enumerate(ex.map(job, codes), 1):
            if r: P[r[0]] = r[1]
            if i % 400 == 0: log("  股價 %d/%d" % (i, len(codes)))
    log("股價 %d 檔" % len(P))
    # 0050（2014 前 Yahoo 有錯，這裡從 2014 起用；異常月改用指數）
    e50 = monthly(yahoo_full("0050.TW")); tw = monthly(yahoo_full("%5ETWII"))
    today = datetime.date.today()
    last_full = prev_month("%d-%02d" % (today.year, today.month))   # 最後一個完整月
    T = months_between("2014-12", last_full)        # 月底序列；第一個選股日 2014-12 底
    def r50(k0, k1):
        r = mret(e50, k0, k1) if k0 in e50 and k1 in e50 else None
        ri = tw[k1][1] / tw[k0][1] - 1 + 0.03 / 12
        return ri if r is None or abs(r - ri) > 0.05 else r
    bench = [r50(T[i], T[i + 1]) for i in range(len(T) - 1)]

    # 營收特徵：在月底 k 可用的最新營收 = k 那個月的上一個月（k 月 10 日前已公布）
    def feat(c, k):
        km = prev_month(k)  # 最新可用營收月份
        def s(n0, n):
            vals = []
            for j in range(n0, n0 + n):
                v = rev.get(prev_month(km, j), {}).get(c)
                if v is None: return None
                vals.append(v)
            return sum(vals)
        r3 = s(0, 3); r3p = s(12, 3); r12 = s(0, 12); r12p = s(12, 12); r12pp = s(24, 12)
        if not (r3 and r3p and r12 and r12p): return None
        return dict(y3=r3 / r3p - 1, y12=r12 / r12p - 1, y12p=(r12p / r12pp - 1) if r12pp else None)

    def eligible(k):
        out = []
        for c, mp in P.items():
            if k not in mp: continue
            a, cl, val = mp[k]
            if val < 3e7 or cl < 10: continue      # 日均成交值≥3千萬、股價≥10元
            out.append(c)
        return out

    def momentum(c, k, n):
        mp = P[c]; k0 = prev_month(k, n)
        if k0 not in mp: return None
        return mp[k][1] / mp[k0][1] - 1

    def pick(k, rule, N=20):
        cands = []
        for c in eligible(k):
            f = feat(c, k)
            if not f: continue
            if rule == "all": cands.append((0, c)); continue
            if rule == "rev":       # 營收成長：近3月年增率排名，且近12月年增>10%
                if f["y12"] > 0.10 and f["y3"] > 0.20: cands.append((f["y3"], c))
            elif rule == "steady":  # 穩定成長：近12月、前12月 都年增>15%
                if f["y12"] > 0.15 and f["y12p"] is not None and f["y12p"] > 0.15: cands.append((f["y12"], c))
            elif rule == "rev_mom": # 營收成長＋股價強（近6月漲、站上年線概念）
                m6 = momentum(c, k, 6); m12 = momentum(c, k, 12)
                if f["y12"] > 0.10 and f["y3"] > 0.20 and m6 is not None and m12 is not None and m6 > 0 and m12 > 0:
                    cands.append((f["y3"] + m6, c))
        cands.sort(reverse=True)
        return [c for _, c in (cands if rule == "all" else cands[:N])]

    def backtest(rule, H, N=20):
        """每 H 個月換一次股，等權；回傳月報酬序列"""
        rets = []; hold = {}; nav_w = {}
        for i in range(len(T) - 1):
            k0, k1 = T[i], T[i + 1]
            cost = 0.0
            if i % H == 0:
                new = pick(k0, rule, N)
                if new:
                    tot = sum(nav_w.values()) or 1.0
                    old = {c: w / tot for c, w in nav_w.items()}
                    tgt = {c: 1 / len(new) for c in new}
                    sold = sum(max(0, old.get(c, 0) - tgt.get(c, 0)) for c in set(old) | set(tgt))
                    bought = sum(max(0, tgt.get(c, 0) - old.get(c, 0)) for c in set(old) | set(tgt))
                    cost = sold * SELL + bought * BUY
                    nav_w = dict(tgt)
            if not nav_w: rets.append(0.0); continue
            tot = sum(nav_w.values()); g = 0.0; nw = {}
            for c, w in nav_w.items():
                mp = P[c]
                r = mret(mp, k0, k1) if (k0 in mp and k1 in mp) else 0.0
                g += w / tot * r; nw[c] = w * (1 + r)
            nav_w = nw
            rets.append(g - cost)
        return rets

    res = {}
    def add(key, name, rets):
        st = stats(rets); st["name"] = name; st["rets"] = rets; res[key] = st
    add("b50", "0050 長抱（含息）", bench)
    add("all", "對照組：全部股票等權、每年調整（看存活者偏差有多大）", backtest("all", 12))
    for rule, nm in (("rev", "營收成長股"), ("rev_mom", "營收成長＋股價強勢"), ("steady", "連兩年穩定成長")):
        for H, hn in ((1, "每月換股"), (3, "每季換股"), (12, "每年換股"), (36, "抱3年才換"), (60, "抱5年才換")):
            add("%s_%d" % (rule, H), "%s 20檔，%s" % (nm, hn), backtest(rule, H))
    # 持股樣本
    for k in (T[0], T[len(T) // 2], T[-2]):
        log("  %s 底 營收成長股：%s" % (k, " ".join(pick(k, "rev")[:20])))

    # 長抱世代：每年1月初選一次，抱 3/5 年，和同期 0050 比
    coh = {}
    for Hy in (1, 3, 5):
        rows = []
        for i, k in enumerate(T):
            if not k.endswith("-12") or i + 12 * Hy >= len(T): continue
            for rule in ("rev", "rev_mom", "steady"):
                sel = pick(k, rule)
                if not sel: continue
                vs = []
                for c in sel:
                    mp = P[c]; v = 1.0 - BUY
                    for j in range(i, i + 12 * Hy):
                        a, b = T[j], T[j + 1]
                        if a in mp and b in mp: v *= 1 + mret(mp, a, b)
                    vs.append(v * (1 - SELL))
                port = sum(vs) / len(vs)
                bm = 1.0
                for j in range(i, i + 12 * Hy): bm *= 1 + bench[j]
                rows.append((k, rule, port, bm, sum(v < 1 for v in vs), len(vs)))
        coh[Hy] = rows

    lines = ["# 成長股長抱 vs 0050 回測", "",
             "期間 %s 底 ~ %s 底（%.1f 年），月營收只用當時已公布的資料；成本：買0.1425%%、賣0.4425%%。股票池＝目前仍上市櫃、日均成交值≥3千萬、股價≥10元。" % (T[0], T[-1], (len(T) - 1) / 12), "",
             "| 方案 | 年化報酬 | 最大回落(月底) | 1元變成 |", "|---|---|---|---|"]
    for k, v in res.items():
        lines.append("| %s | %.1f%% | %.1f%% | %.2f |" % (v["name"], v["cagr"] * 100, v["mdd"] * 100, v["final"]))
    names = {"rev": "營收成長", "rev_mom": "營收成長＋股價強", "steady": "連兩年穩定成長"}
    for Hy, rows in coh.items():
        lines += ["", "## 每年年初選股、抱 %d 年（不換股）vs 同期 0050" % Hy, "", "| 選股日 | 方法 | 組合報酬 | 0050 | 贏? | 賠錢檔數 |", "|---|---|---|---|---|---|"]
        for k, rule, p, b, nl, n in rows:
            lines.append("| %s 底 | %s | %+.0f%% | %+.0f%% | %s | %d/%d |" % (k, names[rule], (p - 1) * 100, (b - 1) * 100, "贏" if p > b else "輸", nl, n))
        for rule in names:
            rr = [r for r in rows if r[1] == rule]
            if rr:
                lines.append("")
                lines.append("- %s：%d 次裡贏 0050 %d 次，平均每段 %+.0f%% vs 0050 %+.0f%%" % (names[rule], len(rr), sum(r[2] > r[3] for r in rr), 100 * (sum(r[2] for r in rr) / len(rr) - 1), 100 * (sum(r[3] for r in rr) / len(rr) - 1)))
    # 逐年
    keys = ["b50", "all", "rev_1", "rev_12", "rev_mom_1", "rev_mom_12", "steady_12", "rev_60"]
    lines += ["", "## 逐年報酬", "", "| 年 | " + " | ".join(res[k]["name"] for k in keys) + " |", "|---|" + "---|" * len(keys)]
    years = sorted(set(T[i + 1][:4] for i in range(len(T) - 1)))
    for y in years:
        cells = []
        for k in keys:
            v = 1.0
            for i in range(len(T) - 1):
                if T[i + 1][:4] == y: v *= 1 + res[k]["rets"][i]
            cells.append("%.0f%%" % ((v - 1) * 100))
        lines.append("| %s | " % y + " | ".join(cells) + " |")
    lines += ["", "## 紀錄", ""] + ["    " + s for s in LOG]
    log("耗時 %.0f 秒" % (time.time() - t0))
    open(os.path.join(OUT, "growth.md"), "w", encoding="utf-8").write("\n".join(lines))
    print("\n".join(lines))

def write():
    open(os.path.join(OUT, "growth.md"), "w", encoding="utf-8").write("\n".join(LOG))

if __name__ == "__main__":
    main()

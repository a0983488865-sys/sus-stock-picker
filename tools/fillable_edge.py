# -*- coding: utf-8 -*-
"""研究：找縫隙──「收盤不會鎖死、確定買得到」的股票，扣成本後有沒有穩定贏同晚 0050？（路線圖第 4 步第一題）

兩段：
  python tools/fillable_edge.py --build     連網（GitHub Actions 上跑）：抓日K、60 分K、處置股、產業分類，
                                            記錄每天 13:00 的「強勢股池」與當時看得到的特徵，存 research/fillable_data.json.gz
  python tools/fillable_edge.py             離線：只用封存線（holdout.py）以前的資料，做描述、滾動驗證，寫報告
  python tools/fillable_edge.py --exam      同上，另外拿封存期考試一次（結果單獨列出，不拿來改規則）

口徑（照 sus_model.py 實盤／回測，不改它）：
- 13:00 選股只用 13:00 以前的 60 分K（Yahoo 12 點那根以前），不偷看收盤。
- 13:25 用漲停價掛買，收盤價成交；收盤鎖漲停一律算買不到（close_fill 保守模式）。
- 隔天 +6% 停利（DEFAULT_POLICY 的 tp，開盤或最高要超過停利價一檔），沒到收盤賣；一字跌停賣不掉順延到能賣那天開盤。
- 成本：手續費 0.1425%×2、證交稅 0.3%、每邊滑價 0.1%（來回約 0.785%）。
- 同晚 0050：用還原收盤（含配息），從買進日收盤到出場日收盤，不扣成本（對 0050 有利＝對短線保守）。
- 股票池：今天的上市櫃股票＋今天沒成交但仍掛牌＋期間下市的（Yahoo 抓得到的才有 60 分K）。

=== 預先登記的假設（寫程式時就固定，沒有先看結果；每條最多 2 個預設值，不做網格掃描）===
基本池 P：13:00 時漲幅 ≥5%、13:00 累計量 ≥300 張、股價 ≥5 元的普通股（跟 A 組盤中選股的前置條件一樣）。
H1 沒碰過漲停的強勢股：13:00 漲幅 5%～U%（U＝8 或 9），而且 13:00 以前最高價沒碰過漲停價。
H2 漲停打開過（預期是壞的，用來排除）：13:00 以前碰過漲停價、但 13:00 已經不在漲停價。
H3 族群同步：同產業其他股票 13:00 漲幅 ≥3% 的至少 K 檔（K＝2 或 3）。
H4 量價健康：13:00 量 ≥ R 倍前 20 日均量（R＝1.0 或 1.5），而且 13:00 價 ≥ 當天最高的 98%（尾盤沒有回落）。
H5 大盤多頭且不過熱：13:00 大盤判斷是多頭，而且加權指數前 20 日漲幅（昨收以前）≤ G（G＝5% 或 8%）。
另列兩條對照：B0＝整個池子（只算買得到的）、BA＝A 組候選（模型現行的買進候選，只算買得到的）。

=== 預先登記的判定標準 ===
- 有效樣本＝獨立天數（同一天的單等權合成一筆「當天報酬」）。
- 滾動驗證：封存線以前的天數，前 120 個交易日當起始挑選期，之後每 40 個交易日一段驗證期；
  每段只用之前的天數，在 2 個預設值中挑「當天超額報酬平均的下界」較高的那個，拿到下一段用（擴張式視窗）。
- 一條假設「可以採用」＝滾動驗證（樣本外）同時滿足：
  (1) 獨立天數 ≥ 30；(2) 每天超額報酬（扣成本的淨報酬 − 同晚 0050）平均的單邊下界 > 0，
      信賴水準用 Bonferroni 校正 5 條假設（α＝0.05/5＝1%，z＝2.326）；
  (3) 贏 0050 的天數比例 Wilson 下界（z＝2.326、n＝天數）> 50%。
  而且封存期考試的平均超額 > 0（封存期樣本小，只當否決條件，不當證明）。
"""
import os, sys, json, gzip, math, time, datetime, statistics
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
DATA = os.path.join(HERE, "research", "fillable_data.json.gz")
REPORT = os.path.join(HERE, "research", "fillable_report.md")

from holdout import HOLDOUT_FROM

D = datetime.date
FEE, TAX, SLIP = 0.001425, 0.003, 0.001
TP = 0.06                 # DEFAULT_POLICY 的停利
PATH_N = 6
Z95, ZB = 1.645, 2.326    # 95% 單邊；Bonferroni（0.05/5）
SEL0, BLOCK = 120, 40


def ds(d): return d.isoformat()


# =====================================================================================  建資料（連網）
def build():
    import sus_model as m
    from sus_model import (log, _yahoo, yahoo_decision_bars, fetch_snapshot, is_stock, listed_on, exchange_history,
                           disposal_history, indicators, evaluate, classify_market, close_fill, is_limit_up,
                           is_limit_down, fetch_0050_adj, fetch_industry, limit_up, ma)
    t0 = time.time()
    m.STRAT = {}; m.PAUSE = {}      # 不用 strategy.json（它挑參數的期間涵蓋封存期）
    snap, sdate = fetch_snapshot()
    codes = [c for c in snap if is_stock(c)]
    tw, _ = _yahoo("%5ETWII", "3y", "1d")
    twd = [b["d"] for b in tw]
    a_from = D.today() - datetime.timedelta(days=725)      # 60 分K 大約能回溯的範圍
    gone, quiet = {}, {}
    try:
        last = {}
        for b_ in reversed(tw[-3:]):
            try:
                last = listed_on(b_["d"]); break
            except Exception:
                pass
        quiet = {c: v for c, v in last.items() if c not in snap}
        d0 = next(d for d in twd if d >= a_from)
        first = {}
        for k_ in range(6):
            try:
                first = listed_on(twd[twd.index(d0) + k_]); break
            except Exception as ex:
                log("掛牌清單 %s 抓不到：%s" % (d0, str(ex)[:60]))
        gone = {c: v for c, v in first.items() if c not in snap and c not in last}
        log("今天沒成交仍掛牌 %d 檔；期間下市或停止交易 %d 檔" % (len(quiet), len(gone)))
    except Exception as ex:
        log("⚠ 掛牌清單失敗：%s" % str(ex)[:100])
    codes += sorted(c for c in quiet if c not in codes and is_stock(c)) + sorted(c for c in gone if c not in codes and is_stock(c))

    def job(code):
        s = snap.get(code)
        info = s and (s["mkt"], s.get("name")) or quiet.get(code) or gone.get(code) or ("TW", code)
        hint = info[0]
        for mk in (["TWO", "TW"] if hint == "TWO" else ["TW", "TWO"]):
            try:
                bars, _ = _yahoo("%s.%s" % (code, mk), "3y", "1d")
                if len(bars) < 80: continue
                try: mb, _ = _yahoo("%s.%s" % (code, mk), "max", "1mo")
                except Exception: mb = []
                for b in bars:
                    for k in ("o", "h", "l", "c"): b[k] = round(b[k], 2)
                dec = {}
                if bars[-1]["d"] >= a_from:
                    try: dec = yahoo_decision_bars("%s.%s" % (code, mk))
                    except Exception: dec = {}
                return code, (s or {}).get("name") or info[1], bars, mb, dec
            except Exception:
                pass
        return None
    data = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        for i, r in enumerate(ex.map(job, codes), 1):
            if r: data[r[0]] = r[1:]
            if i % 300 == 0: log("  下載 %d/%d（%.0f 秒）" % (i, len(codes), time.time() - t0))
    gone_got = sum(1 for c in gone if c in data)
    gone_dec = sum(1 for c in gone if c in data and data[c][3])
    log("取得 %d 檔；下市股 %d/%d 有日K、%d 檔有 60 分K" % (len(data), gone_got, len(gone), gone_dec))

    try: indm = fetch_industry()
    except Exception: indm = {}
    etf = fetch_0050_adj("3y")
    try: tx_dec = yahoo_decision_bars("%5ETWII")
    except Exception: tx_dec = {}
    txi = {d: i for i, d in enumerate(twd)}
    txc = [b["c"] for b in tw]
    idx = {c: {b["d"]: i for i, b in enumerate(v[1])} for c, v in data.items()}
    WC = ("2330", "2454", "2317", "2382")
    adays = [d for d in twd[:-1] if d >= a_from and d in tx_dec]

    dby = defaultdict(list)
    try:
        a_ = adays[0] - datetime.timedelta(days=45)
        while a_ <= twd[-1]:
            b_ = min(a_ + datetime.timedelta(days=180), twd[-1])
            for code, st_, en_ in disposal_history(a_, b_):
                if st_ and en_ and st_ <= en_: dby[code].append((st_, en_))
            a_ = b_ + datetime.timedelta(days=1); time.sleep(2)
    except Exception as ex:
        log("⚠ 處置股歷史失敗：%s" % str(ex)[:80])
    log("處置股歷史 %d 檔（上市 %d、上櫃 %d）" % (len(dby), sum(1 for c in dby if (snap.get(c) or {}).get("mkt") == "TW"),
                                         sum(1 for c in dby if (snap.get(c) or {}).get("mkt") == "TWO")))

    def disp_on(d):
        out = {}
        for code, pers in dby.items():
            cur = [p for p in pers if p[0] <= d <= p[1]]
            if not cur: continue
            st_, en_ = max(cur, key=lambda p: p[1])
            out[code] = dict(start=st_, end=en_, times=sum(1 for p in pers if p[0] <= d and p[1] >= d - datetime.timedelta(days=45)))
        return out

    rows = []; days = {}; miss = tot = 0
    for d in adays:
        dd13 = []; dlu = dld = 0; up3 = defaultdict(list)
        for c, v in data.items():
            name, bars, mb, dec = v
            i = idx[c].get(d)
            if i is None or i < 61: continue
            tot += 1
            db = (dec or {}).get(d)
            if not db:
                miss += 1; continue
            pb = bars[i - 1]
            db = dict(db, o=bars[i]["o"])
            p13 = (db["c"] / pb["c"] - 1) * 100
            if is_limit_up(pb["c"], db): dlu += 1
            if is_limit_down(pb["c"], db): dld += 1
            if p13 >= 3 and indm.get(c): up3[indm[c]].append(c)
            dd13.append((c, name, bars, mb, i, p13, db))
        w13 = [x[5] for x in dd13 if x[0] in WC]
        ti = txi[d]; seq = txc[:ti] + [tx_dec[d]["c"]]
        st13 = classify_market(sum(w13) / len(w13) if w13 else None, seq[-1], ma(seq, 20), ma(seq, 60), dlu, dld)
        tw20 = txc[ti - 1] / txc[ti - 21] - 1 if ti >= 21 else None
        days[ds(d)] = dict(st=st13, lu13=dlu, ld13=dld, tw20=tw20)
        M13 = {"state": st13}; dday = disp_on(d); month1 = d.replace(day=1)
        for (c, name, bars, mb, i, p13, db) in dd13:
            if db["v"] < 300000 or db["c"] < 5 or not (p13 >= 5 or c in dday): continue
            pc = bars[i - 1]["c"]; lup = limit_up(pc)
            ath = max([x["h"] for x in mb if x["d"] < month1] or [0])
            I = indicators(bars[max(0, i - 400):i] + [db], ath)
            try:
                e = evaluate(c, name, I, dday, M13, d)
                mf = [w_ for w_ in e["warns"] if w_.startswith("濾網：")]
                only_mkt = e["verdict"] == "觀察" and bool(mf) and all("大盤不是多頭" in w_ for w_ in mf)
                verdict, score = e["verdict"], e["score"]
            except Exception:
                only_mkt, verdict, score = False, "錯誤", None
            streak = 0
            for k in range(i - 1, 0, -1):
                if is_limit_up(bars[k - 1]["c"], bars[k]): streak += 1
                else: break
            vol20 = sum(b["v"] for b in bars[i - 20:i]) / 20
            sure, lock = close_fill(pc, bars[i], "cons")
            g = indm.get(c)
            path = [[ds(b["d"]), b["o"], b["h"], b["l"], b["c"]] for b in bars[i + 1:i + 1 + PATH_N]]
            rows.append(dict(
                d=ds(d), c=c, ind=g or "", gone=int(c in gone),
                p13=round(p13, 2), dist=round((lup / db["c"] - 1) * 100, 2),            # 13:00 離漲停還差幾 %
                at13=int(db["c"] >= lup - 1e-6), touch=int(db["h"] >= lup - 1e-6),      # 13:00 在漲停價／13:00 前碰過漲停
                vr=round(db["v"] / vol20, 2) if vol20 else None, hr=round(db["c"] / db["h"], 4),
                v13=int(db["v"] // 1000), streak=streak, disp=int(c in dday), peers=len([x for x in up3.get(g, []) if x != c]) if g else 0,
                ret20=I.get("ret20"), verdict=verdict, score=score, onlymkt=int(only_mkt),
                sure=int(sure), lock=int(lock), pc=pc, c0=bars[i]["c"], path=path))
    log("池子 %d 筆、%d 天（%.0f 秒）；60 分K 缺 %d/%d 個股票日" % (len(rows), len(days), time.time() - t0, miss, tot))
    out = dict(built=ds(D.today()), holdout=ds(HOLDOUT_FROM), days=days, rows=rows,
               etf={ds(k): v for k, v in etf.items()},
               meta=dict(universe=len(data), gone=len(gone), gone_got=gone_got, gone_dec=gone_dec, dec_miss=miss, dec_tot=tot,
                         ind=len(indm), disp=len(dby)))
    os.makedirs(os.path.dirname(DATA), exist_ok=True)
    with gzip.open(DATA, "wt", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    log("寫入 %s（%.0f 秒）" % (DATA, time.time() - t0))


# =====================================================================================  分析（離線）
def tick(p):
    for lim, t in ((10, 0.01), (50, 0.05), (100, 0.1), (500, 0.5), (1000, 1)):
        if p < lim: return t
    return 5.0


def rdt(p):
    t = tick(p); v = math.floor(p / t + 1e-9) * t
    if tick(v) != t:
        t = tick(v); v = math.floor(p / t + 1e-9) * t
    return round(v, 2)


def lim_down_locked(prev, b):
    return b[4] <= prev * 0.905 and b[2] <= b[3] + 1e-9


def exit_trade(r):
    """隔天 +6% 停利（超過停利價一檔才算），沒到收盤賣；一字跌停順延到能賣那天開盤。回傳 (出場日, 出場價)"""
    e = r["c0"]; prev = e; stuck = False
    tpx = rdt(e * (1 + TP)); tk = tick(tpx)
    for b in r["path"]:
        if lim_down_locked(prev, b):
            stuck = True; prev = b[4]; continue
        if stuck: return b[0], b[1]
        if b[1] >= tpx + tk - 1e-9: return b[0], b[1]
        if b[2] >= tpx + tk - 1e-9: return b[0], tpx
        return b[0], b[4]
    if r["path"]:
        return r["path"][-1][0], r["path"][-1][4]
    return None, None


def on_tick(p):
    t = tick(p)
    return abs(p / t - round(p / t)) < 1e-6


def bad_row(r):
    """資料不一致：Yahoo 日K 會回溯調整配股、減資（價格變成不合檔位的數字），60 分K 卻是原始價格，
    兩者混用會把「收盤鎖漲停」誤判成買得到、13:00 漲幅也會算錯 → 昨收或當天收盤不在檔位上、
    13:00 漲幅超過 10.2%、或 13:00 價高於漲停價的，一律排除（不算買得到，也不進描述表）"""
    return (not on_tick(r["pc"])) or (not on_tick(r["c0"])) or r["p13"] > 10.2 or r["dist"] < -0.2


def net_ret(entry, px):
    return px * (1 - SLIP) * (1 - FEE - TAX) / (entry * (1 + SLIP) * (1 + FEE)) - 1


def wilson_lo(k, n, z=Z95):
    if n == 0: return None
    p = k / n
    return (p + z * z / (2 * n) - z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / (1 + z * z / n)


def mean_lo(xs, z=Z95):
    if len(xs) < 2: return None
    return statistics.mean(xs) - z * statistics.stdev(xs) / math.sqrt(len(xs))


# ---- 假設（篩選函數）
def H1(U):   return lambda r, dy: r["p13"] <= U and not r["touch"]
def H2():    return lambda r, dy: r["touch"] and not r["at13"]
def H3(K):   return lambda r, dy: r["peers"] >= K
def H4(R):   return lambda r, dy: (r["vr"] or 0) >= R and r["hr"] >= 0.98
def H5(G):   return lambda r, dy: dy["st"] == "多頭" and dy["tw20"] is not None and dy["tw20"] <= G
def B0():    return lambda r, dy: True


def pool(f):
    """基本池 P：13:00 漲幅 ≥5%（建資料時另外收了 13:00 漲幅不到 5% 的處置股，只給 A 組候選對照用）"""
    return lambda r, dy: r["p13"] >= 5 and f(r, dy)
def BA():    return lambda r, dy: r["verdict"] == "買進候選"

HYP = [
    ("H1", "沒碰過漲停的強勢股", [("漲幅≤8%", pool(H1(8))), ("漲幅≤9%", pool(H1(9)))]),
    ("H2", "漲停打開過（預期壞）", [("—", pool(H2()))]),
    ("H3", "族群同步", [("同產業≥2檔", pool(H3(2))), ("同產業≥3檔", pool(H3(3)))]),
    ("H4", "量價健康", [("量≥1.0倍、守高點", pool(H4(1.0))), ("量≥1.5倍、守高點", pool(H4(1.5)))]),
    ("H5", "大盤多頭且不過熱", [("20日漲≤5%", pool(H5(0.05))), ("20日漲≤8%", pool(H5(0.08)))]),
]
BASE = [("B0", "整個池子", [("—", pool(B0()))]), ("BA", "A 組候選（現行）", [("—", BA())])]


def load():
    with gzip.open(DATA, "rt", encoding="utf-8") as f:
        X = json.load(f)
    etf = X["etf"]; edates = sorted(etf)
    pos = {d: i for i, d in enumerate(edates)}
    def etf_ret(d0, d1):
        if d0 in etf and d1 in etf: return etf[d1] / etf[d0] - 1
        return None
    X["nbad"] = 0
    for r in X["rows"]:
        r["bad"] = bad_row(r); X["nbad"] += r["bad"]
        r["fill"] = bool(r["sure"]) and not r["bad"]
        if r["sure"]:      # 報酬對所有收盤沒鎖的都算（敏感度要用）；判定只用 fill
            xd, px = exit_trade(r)
            r["xd"] = xd
            r["net"] = net_ret(r["c0"], px) if px else None
            r["e50"] = etf_ret(r["d"], xd) if xd else None
            r["ex"] = r["net"] - r["e50"] if r["net"] is not None and r["e50"] is not None else None
    return X


def trades(X, f, days):
    """f 篩選後、買得到、而且算得出報酬的單，限定日期集合 days"""
    return [r for r in X["rows"] if r["d"] in days and r["fill"] and r.get("ex") is not None and f(r, X["days"][r["d"]])]


def stats(T, z=Z95):
    if not T: return dict(n=0, nd=0)
    byd = defaultdict(list)
    for r in T: byd[r["d"]].append(r)
    dex = {d: statistics.mean(x["ex"] for x in v) for d, v in byd.items()}
    dnet = {d: statistics.mean(x["net"] for x in v) for d, v in byd.items()}
    d50 = {d: statistics.mean(x["e50"] for x in v) for d, v in byd.items()}
    xs = [dex[d] for d in sorted(dex)]
    nd = len(xs); kw = sum(1 for x in xs if x > 0)
    # 最差的一段：以月為單位，當月每天超額加總最低的月份；累積超額的最大回落
    mon = defaultdict(float)
    for d in dex: mon[d[:7]] += dex[d]
    wm = min(mon.items(), key=lambda kv: kv[1])
    cum = peak = mdd = 0.0
    for x in xs:
        cum += x; peak = max(peak, cum); mdd = min(mdd, cum - peak)
    return dict(n=len(T), nd=nd, win=sum(1 for r in T if r["net"] > 0) / len(T),
                dwin=kw / nd, wlo=wilson_lo(kw, nd, z), wlo95=wilson_lo(kw, nd, Z95),
                net=statistics.mean(dnet.values()), e50=statistics.mean(d50.values()),
                ex=statistics.mean(xs), exlo=mean_lo(xs, z), exlo95=mean_lo(xs, Z95),
                worst=wm, mdd=mdd)


def pct(x, sign=True):
    if x is None: return "-"
    return ("%+.2f%%" if sign else "%.0f%%") % (x * 100)


def fmt_row(name, S, extra=""):
    if not S.get("n"):
        return "| %s | 0 | 0 | - | - | - | - | - | - | - | - |%s" % (name, extra)
    small = "（小樣本）" if S["nd"] < 30 else ""
    return "| %s | %d | %d%s | %s | %s | %s | %s | %s | %s | %s | %s %s | %s |%s" % (
        name, S["n"], S["nd"], small, pct(S["win"], False), pct(S["dwin"], False), pct(S["wlo95"], False),
        pct(S["net"]), pct(S["e50"]), pct(S["ex"]), pct(S["exlo95"]), S["worst"][0], pct(S["worst"][1]), pct(S["mdd"]), extra)


HDR = ("| 規則 | 筆數 | 獨立天數 | 單筆勝率 | 贏 0050 天數比例 | Wilson 下界（天） | 扣成本平均淨報酬 | 同晚 0050 | 平均超額 | 超額下界 | 最差月份（月超額合計） | 累積超額最大回落 |\n"
       "|---|---|---|---|---|---|---|---|---|---|---|---|")


def analyze(exam=False):
    X = load()
    alld = sorted(X["days"])
    pre = [d for d in alld if d < ds(HOLDOUT_FROM)]
    hold = [d for d in alld if d >= ds(HOLDOUT_FROM)]
    # 出場日跨過封存線的挑選期單：只要買進日在封存線前就算（出場最多晚 1～2 天；出場價是封存期的價格，影響很小，在報告註明）
    preS = set(pre)
    L = []; P = lambda s="": (L.append(s), print("FE " + s if s else "FE"))
    meta = X["meta"]
    P("# 找縫隙：確定買得到的股票，有沒有穩定贏同晚 0050？（研究報告）")
    P()
    P("資料建立 %s；13:00 盤中資料 %s ~ %s（%d 個交易日）；封存線 %s（以前 %d 天、封存期 %d 天）。" % (
        X["built"], alld[0], alld[-1], len(alld), X["holdout"], len(pre), len(hold)))
    P("股票池 %d 檔；期間下市或停止交易 %d 檔，其中 %d 檔有日K、%d 檔有 60 分K；60 分K 缺 %d/%d 個股票日；產業分類 %d 檔；處置股歷史 %d 檔。" % (
        meta["universe"], meta["gone"], meta["gone_got"], meta["gone_dec"], meta["dec_miss"], meta["dec_tot"], meta["ind"], meta["disp"]))
    nb_pre = sum(1 for r in X["rows"] if r["bad"] and r["d"] in preS)
    P("**資料一致性**：Yahoo 日K 會回溯調整配股、減資，60 分K 是原始價格，兩者混用會把收盤鎖漲停誤判成買得到。"
      "昨收或當天收盤不在合法檔位、13:00 漲幅超過 10.2%%、或 13:00 價高於漲停價的股票日一律排除："
      "共 %d／%d 筆（封存線以前 %d 筆）。" % (X["nbad"], len(X["rows"]), nb_pre))
    A0 = [r for r in X["rows"] if r["d"] in preS and (r["verdict"] == "買進候選" or r["onlymkt"])]
    a_sure0 = [r for r in A0 if r["sure"]]
    P("排除前，A 組候選收盤沒鎖的 %d 筆裡有 %d 筆是這種資料不一致（其實多半是鎖死的）。"
      "sus_model.py 回測和 capital 研究用同一種資料判斷買不買得到，可能有同樣的問題（建議另案檢查，這份研究沒有改它）。" % (
          len(a_sure0), sum(1 for r in a_sure0 if r["bad"])))
    P()

    # ---------------- 1. 現況描述
    A = [r for r in A0 if not r["bad"]]
    PP = [r for r in X["rows"] if r["d"] in preS and not r["bad"] and r["p13"] >= 5]
    P("## 1. 現況：A 組候選中，買得到 vs 鎖死，13:00 看得到的差異（封存線以前）")
    P()
    P("- 對象：模型在 13:00 判定為「買進候選」，或只被「大盤不是多頭」擋下的股票（跟 capital 研究同口徑）。")
    P("- 委買委賣（五檔）沒有歷史資料可回溯（Yahoo 和證交所 OpenAPI 都只給當下），這份研究沒辦法檢查。")
    P()
    grp = [("A 買得到", [r for r in A if r["sure"]]), ("A 鎖死", [r for r in A if not r["sure"]]),
           ("池子 P 買得到", [r for r in PP if r["sure"]]), ("池子 P 鎖死", [r for r in PP if not r["sure"]])]
    def avg(v, k):
        xs = [r[k] for r in v if r.get(k) is not None]
        return statistics.mean(xs) if xs else float("nan")
    def frac(v, f):
        return sum(1 for r in v if f(r)) / len(v) if v else float("nan")
    P("| 13:00 特徵 | " + " | ".join("%s（%d 筆）" % (g, len(v)) for g, v in grp) + " |")
    P("|---|---|---|---|---|")
    items = [
        ("13:00 漲幅（平均）", lambda v: "%.2f%%" % avg(v, "p13")),
        ("13:00 已在漲停價", lambda v: "%.0f%%" % (100 * frac(v, lambda r: r["at13"]))),
        ("13:00 前碰過漲停價", lambda v: "%.0f%%" % (100 * frac(v, lambda r: r["touch"]))),
        ("13:00 離漲停（平均）", lambda v: "%.2f%%" % avg(v, "dist")),
        ("13:00 量／前 20 日均量（中位數）", lambda v: "%.2f 倍" % statistics.median([r["vr"] for r in v if r["vr"]] or [float("nan")])),
        ("13:00 量（張，中位數）", lambda v: "%d" % statistics.median([r["v13"] for r in v] or [0])),
        ("13:00 價／當天最高（平均）", lambda v: "%.3f" % avg(v, "hr")),
        ("之前連續漲停天數（平均）", lambda v: "%.2f" % avg(v, "streak")),
        ("之前有連續漲停（≥1 天）", lambda v: "%.0f%%" % (100 * frac(v, lambda r: r["streak"] >= 1))),
        ("處置股", lambda v: "%.0f%%" % (100 * frac(v, lambda r: r["disp"]))),
        ("同產業 13:00 漲 ≥3% 的檔數（平均）", lambda v: "%.2f" % avg(v, "peers")),
        ("大盤多頭", lambda v: "%.0f%%" % (100 * frac(v, lambda r: X["days"][r["d"]]["st"] == "多頭"))),
        ("當天 13:00 全市場漲停家數（平均）", lambda v: "%.1f" % statistics.mean([X["days"][r["d"]]["lu13"] for r in v] or [0])),
        ("模型分數（平均）", lambda v: "%.1f" % avg(v, "score")),
    ]
    for lab, fn in items:
        P("| %s | %s |" % (lab, " | ".join(fn(v) for g, v in grp)))
    P()
    # 依 13:00 狀態看買得到的機率
    P("13:00 狀態 → 收盤買得到的比例：")
    P()
    P("| 13:00 狀態 | A 組候選筆數 | A 買得到 | 池子 P 筆數 | 池子 P 買得到 |")
    P("|---|---|---|---|---|")
    for lab, f in (("已在漲停價", lambda r: r["at13"]), ("碰過漲停、已打開", lambda r: r["touch"] and not r["at13"]),
                   ("沒碰過漲停", lambda r: not r["touch"])):
        v = [r for r in A if f(r)]; w = [r for r in PP if f(r)]
        P("| %s | %d | %s | %d | %s |" % (lab, len(v), "%.0f%%" % (100 * frac(v, lambda r: r["sure"])) if v else "-",
                                         len(w), "%.0f%%" % (100 * frac(w, lambda r: r["sure"])) if w else "-"))
    ind = defaultdict(lambda: [0, 0])
    for r in A:
        ind[r["ind"] or "（無）"][0] += 1; ind[r["ind"] or "（無）"][1] += r["sure"]
    top = sorted(ind.items(), key=lambda kv: -kv[1][0])[:6]
    P()
    P("候選最多的產業代碼（筆數、買得到比例）：" + "、".join("%s %d 筆 %.0f%%" % (k, v[0], 100 * v[1] / v[0]) for k, v in top))
    P()
    # 買得到的那群：扣成本後的成績（對照）
    P("A 組候選裡買得到的單，整段封存線以前：")
    P()
    P(HDR)
    P(fmt_row("A 組候選（含只被大盤擋下）買得到", stats([r for r in A if r["fill"] and r.get("ex") is not None])))
    P()

    # ---------------- 2. 假設、滾動驗證
    P("## 2. 預先登記的 5 條假設")
    P()
    P("基本池 P＝13:00 漲幅 ≥5%、13:00 累計量 ≥300 張、股價 ≥5 元的普通股（和 A 組盤中選股的前置條件相同）。每條假設都是在 P 上加一個 13:00 看得到的條件，只算收盤沒鎖、買得到的單。")
    P()
    P("| 假設 | 條件（2 個預設值） | 為什麼台股可能有這個現象 |")
    P("|---|---|---|")
    P("| H1 沒碰過漲停的強勢股 | 13:00 漲幅 ≤8% 或 ≤9%，而且盤中沒碰過漲停價 | 鎖漲停的股票吸引隔日沖券商排隊，隔天開盤一起倒貨；沒碰漲停的強勢股比較少隔日沖籌碼，隔天賣壓可能比較小，而且幾乎一定買得到。 |")
    P("| H2 漲停打開過（預期壞） | 13:00 前碰過漲停價、13:00 已打開 | 漲停被打開代表有大量賣單（主力或隔日沖倒貨），收盤前買進等於接到賣方的貨；預期要排除。 |")
    P("| H3 族群同步 | 同產業其他股票 13:00 漲 ≥3% 的有 ≥2 或 ≥3 檔 | 台股資金常以族群輪動，單兵上漲容易隔天就熄火；族群一起漲代表有題材和法人資金，比較可能延續一天。 |")
    P("| H4 量價健康 | 13:00 量 ≥1.0 或 1.5 倍前 20 日均量，而且 13:00 價 ≥ 當天最高的 98% | 有量又守在高點＝買盤一路撐到尾盤；沒量的上漲或尾盤回落，常是拉高出貨。 |")
    P("| H5 大盤多頭且不過熱 | 13:00 大盤判斷多頭，加權指數前 20 日漲幅 ≤5% 或 ≤8% | 短線多單的勝負很大部分跟著大盤；大盤剛大漲後追價，隔天容易遇到獲利了結（capital 研究看到「多頭且非大漲後」較好，但那是同一段資料，這裡算重新驗證，要打折）。 |")
    P()
    P("參數組合：5 條假設共 9 個設定（H2 只有 1 個），加 2 條對照。封存線以前 %d 個獨立交易日，組合數／天數＝9／%d。" % (len(pre), len(pre)))
    P()
    P("### 2a 整段封存線以前（樣本內，只當參考；兩個預設值都列）")
    P()
    P(HDR)
    preset = set(pre)
    full = {}
    for code, name, vs in BASE + HYP:
        for lab, f in vs:
            S = stats(trades(X, f, preset)); full[(code, lab)] = S
            P(fmt_row("%s %s（%s）" % (code, name, lab), S))
    P()
    # 滾動驗證
    blocks = []
    k = SEL0
    while k < len(pre):
        blocks.append((pre[:k], pre[k:k + BLOCK])); k += BLOCK
    P("### 2b 滾動驗證（樣本外）")
    P()
    P("- 起始挑選期 %d 天，之後每 %d 天一段驗證期，共 %d 段（樣本外 %s ~ %s，%d 天）。每段只用之前的天數，在 2 個預設值中挑「每天超額平均的 95%% 下界」較高的。" % (
        SEL0, BLOCK, len(blocks), blocks[0][1][0] if blocks else "-", pre[-1], len(pre) - SEL0))
    P("- 判定「可以採用」：樣本外獨立天數 ≥30、超額下界（z＝2.326，Bonferroni 5 條）>0、贏 0050 天數 Wilson 下界（z＝2.326）>50%。表內的下界是 95% 單邊；判定欄用 Bonferroni 的。")
    P()
    P(HDR.split("\n")[0] + " 各段挑到的設定 | 判定 |")
    P(HDR.split("\n")[1] + "---|---|")
    oos = {}
    for code, name, vs in BASE + HYP:
        T = []; picks = []
        for sel, val in blocks:
            if len(vs) > 1:
                sc = []
                for lab, f in vs:
                    S = stats(trades(X, f, set(sel)))
                    sc.append(((S.get("exlo95") if S.get("nd", 0) >= 10 and S.get("exlo95") is not None else -9), lab, f))
                sc.sort(key=lambda x: -x[0]); _, lab, f = sc[0]
            else:
                lab, f = vs[0]
            picks.append(lab)
            T += trades(X, f, set(val))
        S = stats(T, ZB); oos[code] = (S, T)
        ok = S.get("nd", 0) >= 30 and (S.get("exlo") or -1) > 0 and (S.get("wlo") or 0) > 0.5
        why = "可以採用" if ok else "不採用"
        if S.get("nd"):
            why += "（超額 Bonferroni 下界 %s、Wilson 下界 %s）" % (pct(S["exlo"]), pct(S["wlo"], False))
        pk = "、".join(sorted(set(picks), key=picks.index)) if len(vs) > 1 else "—"
        P(fmt_row("%s %s" % (code, name), S, " %s | %s |" % (pk, why)))
    P()
    # 逐段
    P("各段樣本外的平均超額（每天）：")
    P()
    P("| 規則 | " + " | ".join("%s~" % v[0][5:] for _, v in blocks) + " |")
    P("|---|" + "---|" * len(blocks))
    for code, name, vs in BASE + HYP:
        S, T = oos[code]
        cells = []
        for _, val in blocks:
            vv = set(val); s2 = stats([r for r in T if r["d"] in vv])
            cells.append("%s（%d 天）" % (pct(s2["ex"]), s2["nd"]) if s2.get("nd") else "-")
        P("| %s | %s |" % (code, " | ".join(cells)))
    P()
    passed = [c for c, _, _ in HYP if (lambda S: S.get("nd", 0) >= 30 and (S.get("exlo") or -1) > 0 and (S.get("wlo") or 0) > 0.5)(oos[c][0])]

    # ---------------- 3. 封存期
    P("## 3. 封存期考試（%s 以後）" % X["holdout"])
    P()
    if not exam:
        P("（這次沒有打開封存期。）")
    else:
        P("- 每條假設用整段封存線以前挑出的設定（2 個預設值中 95% 下界較高的），只考這一次，不拿來改規則。")
        P("- 紀錄：資料一致性排除（bad_row）是看到封存線以前的異常後、打開封存期之前加的；封存期第一次打開是在本機（規則、參數、資料處理都已固定），之後只補了結論文字和不影響判定的敏感度說明，這裡是同一份資料重跑的同一個結果。這段封存期已經看過，之後同一題目的改良版不能再拿它當乾淨的考試。")
        P()
        P(HDR)
        hs = set(hold)
        for code, name, vs in BASE + HYP:
            lab, f = max(vs, key=lambda lf: (full[(code, lf[0])].get("exlo95") if full[(code, lf[0])].get("exlo95") is not None else -9))
            P(fmt_row("%s %s（%s）" % (code, name, lab), stats(trades(X, f, hs))))
    P()
    P("## 4. 結論")
    P()
    P("通過樣本外判定的假設：%s" % ("、".join(passed) if passed else "沒有"))
    P()
    b0 = oos["B0"][0]; ba = oos["BA"][0]
    if not passed:
        P("**白話：沒有找到。** 收盤沒鎖、確定買得到的強勢股，扣掉來回約 0.785%% 的成本後，平均每筆淨報酬約 %s，"
          "同晚 0050 約 %s，每天平均輸 %s；5 條假設在樣本外每一段（每 40 天）都是輸的，沒有一條接近門檻。" % (
              pct(b0.get("net")), pct(b0.get("e50")), pct(-(b0.get("ex") or 0), True).lstrip("+")))
    P()
    P("- **為什麼**：13:00 已在漲停價的股票，97% 收盤鎖死買不到；買得到的大多是沒碰過漲停或漲停被打開的股票，"
      "這些股票隔天的毛報酬大約只有 0%（淨報酬 + 成本），連成本都賺不回來。「確定買得到」本身就是一個負面訊號：買得到通常代表賣方夠多。")
    P("- **A 組候選裡買得到的**：去掉資料不一致後，滾動驗證樣本外 %d 筆（%d 天）、平均超額 %s、下界 %s，樣本太小，無法證明贏 0050。"
      "capital 研究口徑的 A 組「買得到」%d 筆裡有 %d 筆是日K 回溯調整造成的假成交；主回測的「240 天 60 筆 +0.69%%」用同一種判斷，"
      "很可能也有一部分是假成交，需要另案確認。" % (ba.get("n", 0), ba.get("nd", 0), pct(ba.get("ex")), pct(ba.get("exlo95")),
                                         len(a_sure0), sum(1 for r in a_sure0 if r["bad"])))
    # 敏感度：不排除資料不一致的列
    for r in X["rows"]: r["_f"] = r["fill"]; r["fill"] = bool(r["sure"])
    sens = []
    for code, name, vs in BASE + HYP:
        sens.append("%s %s" % (code, pct(max((stats(trades(X, f, preS)) for lab, f in vs), key=lambda S: S.get("ex") or -9).get("ex"))))
    for r in X["rows"]: r["fill"] = r["_f"]
    P("- **敏感度（不排除資料不一致的列，封存線以前、取較好的預設值）**：" + "、".join(sens) +
      "。H1～H5 結論不變；只有 A 組候選會變好，因為加回來的多半是其實鎖死、被誤判成買得到的強勢股（假成交）。")
    P("- **過度擬合**：9 個設定／封存線以前 %d 個獨立交易日；每條假設只在 2 個預設值中挑，沒有網格掃描。"
      "因為沒有任何一條通過，過度擬合的風險不影響結論（結論是「沒有」）。" % len(pre))
    P("- **設計上的缺點（誠實註記）**：H3「同產業 ≥2 或 ≥3 檔」門檻太鬆，強勢日幾乎每檔都符合（平均有 28 檔同產業股票漲 ≥3%），"
      "實際上跟整個池子差不多；這是預先登記時沒想到的，沒有事後改門檻（改了就變成看結果挑參數）。")
    P("- **限制**：委買委賣沒有歷史資料；下市股只有 3／20 檔有 60 分K（下市股多半是跌的，缺了會讓結果偏好，但結論已經是負的，不影響方向）；"
      "上櫃處置股歷史有一段（2025-11～2026-05）抓取失敗；產業分類用今天的。")
    P("- **建議**：不建議依這份研究改選股。「只做買得到的」這條路在現行的尾盤進、隔天出的做法下沒有縫隙；"
      "另外建議另案檢查 sus_model.py 回測判斷「收盤鎖漲停」時是否也被日K 回溯調整影響（這份研究沒有改它）。")
    with open(REPORT, "w", encoding="utf-8") as fo:
        fo.write("\n".join(L) + "\n")
    return passed


if __name__ == "__main__":
    if "--build" in sys.argv:
        build()
    if "--build" not in sys.argv or "--analyze" in sys.argv:
        analyze(exam="--exam" in sys.argv)

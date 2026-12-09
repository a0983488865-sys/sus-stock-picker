# -*- coding: utf-8 -*-
"""長期方案研究：0050 買進持有 vs 擇時 / 正2 / 核心-衛星（短線模型簡化版）
在 GitHub Actions 執行（雲端容器連不到 Yahoo）。結果寫到 research/out/。
"""
import os, sys, json, math, datetime, time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sus_model as S  # 重用 http_json / fetch_snapshot / is_stock

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "out")
os.makedirs(OUT, exist_ok=True)
LOG = []
def log(*a):
    s = " ".join(str(x) for x in a)
    print(s, flush=True); LOG.append(s)

TZ8 = datetime.timezone(datetime.timedelta(hours=8))
YURL = "https://query{h}.finance.yahoo.com/v8/finance/chart/{sym}?period1=0&period2=9999999999&interval=1d&includeAdjustedClose=true&events=div,split"

def yahoo_full(sym):
    last = None
    for h in (1, 2, 1):
        try:
            j = S.http_json(YURL.format(h=h, sym=sym), tries=2)
            res = j["chart"]["result"][0]
            ts = res.get("timestamp") or []
            q = res["indicators"]["quote"][0]
            adj = (res["indicators"].get("adjclose") or [{}])[0].get("adjclose") or [None] * len(ts)
            out = []
            for i, t in enumerate(ts):
                c = q["close"][i]; hi = q["high"][i]; lo = q["low"][i]; o = q["open"][i]
                if c is None or hi is None or lo is None or c <= 0: continue
                d = datetime.datetime.fromtimestamp(t, tz=TZ8).date()
                if out and out[-1]["d"] == d: out.pop()
                out.append(dict(d=d, o=o or c, h=hi, l=lo, c=c, a=adj[i] or c, v=q["volume"][i] or 0))
            return out
        except Exception as e:
            last = e; time.sleep(1)
    raise RuntimeError("%s %s" % (sym, last))

# ------------------------------------------------------------ 成本
ETF_RT = 0.001425 * 2 + 0.001      # ETF 來回：手續費*2 + 證交稅0.1%（不打折，保守）
STK_RT = 0.001425 * 2 + 0.003      # 股票隔日沖來回（非當沖，稅0.3%）
CASH_Y = 0.01                      # 現金年利率

def stats(dates, rets):
    nav = 1.0; peak = 1.0; mdd = 0.0; navs = []
    for r in rets:
        nav *= 1 + r; peak = max(peak, nav); mdd = min(mdd, nav / peak - 1); navs.append(nav)
    yrs = (dates[-1] - dates[0]).days / 365.25
    cagr = nav ** (1 / yrs) - 1 if yrs > 0 else 0
    n = len(rets); m = sum(rets) / n
    sd = math.sqrt(sum((r - m) ** 2 for r in rets) / max(n - 1, 1)) * math.sqrt(252)
    return dict(cagr=cagr, mdd=mdd, vol=sd, final=nav, sharpe=(cagr - CASH_Y) / sd if sd else 0, navs=navs)

def yearly(dates, rets):
    ys = {}
    for d, r in zip(dates, rets):
        ys.setdefault(d.year, 1.0); ys[d.year] *= 1 + r
    return {y: v - 1 for y, v in ys.items()}

def timing(dates, sig_close, asset_ret, ma_n, band=0.0, cost=ETF_RT, off_ret=None, start=0):
    """收盤看訊號（價格 vs N日均線），隔天收盤執行（保守延遲一天）。
    off_ret: 空手時的報酬序列（預設現金）"""
    n = len(dates); pos = [0.0] * n; s = 0
    run = 0.0; buf = []
    for t in range(n):
        buf.append(sig_close[t])
        if len(buf) > ma_n: buf.pop(0)
        if len(buf) == ma_n:
            m = sum(buf) / ma_n
            if s == 0 and sig_close[t] > m * (1 + band): s = 1
            elif s == 1 and sig_close[t] < m * (1 - band): s = 0
        if t + 2 < n: pos[t + 2] = s
    rets = []; trades = 0
    for t in range(n):
        p = pos[t]; pp = pos[t - 1] if t else p
        off = off_ret[t] if off_ret else CASH_Y / 252
        r = p * asset_ret[t] + (1 - p) * off
        if p != pp:
            r -= cost / 2 if off_ret is None else cost  # 換到現金只付單邊；換到另一檔ETF付來回
            trades += 1
        rets.append(r)
    return rets[start:], trades, pos[start:]

def main():
    t0 = time.time()
    e50 = yahoo_full("0050.TW")
    try:
        e2x = yahoo_full("00631L.TW")
    except Exception as e:
        log("00631L 失敗", e); e2x = []
    try:
        einv = yahoo_full("00632R.TW")
    except Exception as e:
        log("00632R 失敗", e); einv = []
    tw = yahoo_full("%5ETWII")
    log("0050: %s~%s %d 筆；00631L: %s；加權指數: %s~%s" % (e50[0]["d"], e50[-1]["d"], len(e50),
        ("%s~%s" % (e2x[0]["d"], e2x[-1]["d"])) if e2x else "無", tw[0]["d"], tw[-1]["d"]))
    # 資料檢查：大跳動
    for name, ser in (("0050", e50), ("00631L", e2x)):
        for i in range(1, len(ser)):
            r = ser[i]["a"] / ser[i - 1]["a"] - 1
            if abs(r) > 0.12: log("  注意 %s %s 單日 %.1f%%（可能是分割未調整）" % (name, ser[i]["d"], r * 100))

    # --------- 以 0050 交易日為主軸
    dates = [b["d"] for b in e50]
    r50 = [0.0] + [e50[i]["a"] / e50[i - 1]["a"] - 1 for i in range(1, len(e50))]
    # 修正明顯的分割錯誤（>|25%|）
    for i, r in enumerate(r50):
        if abs(r) > 0.25:
            log("  修正 0050 %s %.1f%% → 0" % (dates[i], r * 100)); r50[i] = 0.0
    c50 = [1.0]
    for r in r50[1:]: c50.append(c50[-1] * (1 + r))
    m2x = {b["d"]: b for b in e2x}
    act2 = {}
    for i in range(1, len(e2x)):
        r = e2x[i]["a"] / e2x[i - 1]["a"] - 1
        if abs(r) > 0.3: r = None
        act2[e2x[i]["d"]] = r
    # 校準模擬正2：r2 = 2*r50 - drag
    pairs = [(r50[i], act2[d]) for i, d in enumerate(dates) if act2.get(d) is not None and i > 0]
    if pairs:
        drag = sum(2 * a - b for a, b in pairs) / len(pairs)
        te = math.sqrt(sum((2 * a - drag - b) ** 2 for a, b in pairs) / len(pairs)) * math.sqrt(252)
        sim_y = 1.0; act_y = 1.0
        for a, b in pairs: sim_y *= 1 + 2 * a - drag; act_y *= 1 + b
        log("正2 校準：每年損耗 %.2f%%，追蹤誤差 %.1f%%/年；重疊期 模擬總倍數 %.2f vs 實際 %.2f" % (drag * 252 * 100, te * 100, sim_y, act_y))
    else:
        drag = 0.03 / 252
    r2 = []
    for i, d in enumerate(dates):
        if act2.get(d) is not None: r2.append(act2[d])
        else: r2.append(2 * r50[i] - drag)
    r2[0] = 0.0

    # 反1（00632R）：實際資料；之前用 -r50 - 損耗 模擬
    actI = {}
    for i in range(1, len(einv)):
        r = einv[i]["a"] / einv[i - 1]["a"] - 1
        actI[einv[i]["d"]] = r if abs(r) < 0.3 else None
    pi = [(r50[i], actI[d]) for i, d in enumerate(dates) if actI.get(d) is not None and i > 0]
    dragI = sum(-a - b for a, b in pi) / len(pi) if pi else 0.02 / 252
    if pi:
        sy = 1.0; ay = 1.0
        for a, b in pi: sy *= 1 - a - dragI; ay *= 1 + b
        log("反1 校準：每年損耗 %.2f%%；重疊期 模擬總倍數 %.2f vs 實際 %.2f（%s起）" % (dragI * 252 * 100, sy, ay, einv[0]["d"]))
    rI = [actI[d] if actI.get(d) is not None else -r50[i] - dragI for i, d in enumerate(dates)]
    rI[0] = 0.0

    START = 200 + 2   # 讓均線暖機
    D = dates[START:]
    res = {}
    def add(key, name, rets, trades=None, note=""):
        st = stats(D, rets); st["name"] = name; st["trades"] = trades; st["note"] = note
        st["yearly"] = yearly(D, rets); res[key] = st
    add("bh50", "0050 買進持有", r50[START:])
    add("bh2x", "正2 買進持有（2014前為模擬）", r2[START:])
    cash = [CASH_Y / 252] * len(dates)
    for n in (60, 120, 200):
        rr, tr, _ = timing(dates, c50, r50, n, start=START)
        add("t50_%d" % n, "0050 在%d日線上持有、跌破轉現金" % n, rr, tr)
        rr, tr, _ = timing(dates, c50, r2, n, start=START)
        add("t2x_%d" % n, "正2 在%d日線上持有、跌破轉現金" % n, rr, tr)
        rr, tr, _ = timing(dates, c50, r2, n, start=START, off_ret=r50)
        add("t2x50_%d" % n, "%d日線上持有正2、跌破換回0050" % n, rr, tr)
    add("bhinv", "反1 買進持有（長期放空，2014前為模擬）", rI[START:])
    for n in (60, 200):
        rr, tr, _ = timing(dates, c50, r50, n, start=START, off_ret=rI)
        add("t50inv_%d" % n, "放空版：%d日線上0050、跌破改抱反1" % n, rr, tr)
        rr, tr, _ = timing(dates, c50, r2, n, start=START, off_ret=rI)
        add("t2xinv_%d" % n, "放空版：%d日線上正2、跌破改抱反1" % n, rr, tr)
    rr, tr, _ = timing(dates, c50, r50, 200, band=0.02, start=START)
    add("t50_200b", "0050 200日線±2%緩衝擇時", rr, tr)
    rr, tr, _ = timing(dates, c50, r2, 200, band=0.02, start=START)
    add("t2x_200b", "正2 200日線±2%緩衝、跌破轉現金", rr, tr)
    # 50/50 0050+正2 每月再平衡
    def mix(wa, ra, rb, monthly=True):
        out = []; a = wa; b = 1 - wa; lastm = None
        for t in range(START, len(dates)):
            if monthly and dates[t].month != lastm and lastm is not None:
                tot = a + b; turn = abs(a / tot - wa)
                a, b = wa * tot * (1 - turn * ETF_RT), (1 - wa) * tot * (1 - turn * ETF_RT)
            lastm = dates[t].month
            tot0 = a + b
            a *= 1 + ra[t]; b *= 1 + rb[t]
            out.append((a + b) / tot0 - 1)
        return out
    add("mix_50_2x", "一半0050＋一半正2（每月再平衡，約1.5倍）", mix(0.5, r50, r2))

    # 長歷史（1997起）：加權指數＋估計股息3%/年
    twd = [b["d"] for b in tw]; twr = [0.0] + [tw[i]["c"] / tw[i - 1]["c"] - 1 + 0.03 / 252 for i in range(1, len(tw))]
    twc = [b["c"] for b in tw]
    if len(tw) > 400:
        Dl = twd[202:]
        bh = stats(Dl, twr[202:])
        tt, trn, _ = timing(twd, twc, twr, 200, start=202)
        tm = stats(Dl, tt)
        t2s = [2 * r - drag for r in twr]
        bh2 = stats(Dl, t2s[202:])
        tt2, _, _ = timing(twd, twc, t2s, 200, start=202)
        tm2 = stats(Dl, tt2)
        res["long"] = dict(span="%s~%s" % (Dl[0], Dl[-1]), rows=[
            ("加權報酬指數(估) 買進持有", bh["cagr"], bh["mdd"]),
            ("加權 200日線擇時", tm["cagr"], tm["mdd"]),
            ("模擬正2 買進持有", bh2["cagr"], bh2["mdd"]),
            ("模擬正2 200日線擇時", tm2["cagr"], tm2["mdd"])])

    # ------------------------------------------------ 短線模型（簡化版）長期回測
    st_res = shortterm(dates, r50, START)
    for k, v in st_res.items():
        add(k, v[0], v[1], v[2], v[3] if len(v) > 3 else "")

    # 輸出
    lines = []
    span = "%s ~ %s（%.1f 年）" % (D[0], D[-1], (D[-1] - D[0]).days / 365.25)
    lines.append("# 長期方案回測結果\n\n期間：%s，含手續費0.1425%%(不打折)、ETF證交稅0.1%%、股票0.3%%，現金年息1%%；均線訊號收盤判斷、隔天收盤執行。\n" % span)
    lines.append("| 方案 | 年化報酬 | 最大回撤 | 年化波動 | 夏普 | 1元變成 | 換手次數 |")
    lines.append("|---|---|---|---|---|---|---|")
    for k, v in res.items():
        if k == "long": continue
        lines.append("| %s | %.1f%% | %.1f%% | %.1f%% | %.2f | %.1f | %s |" % (v["name"], v["cagr"] * 100, v["mdd"] * 100, v["vol"] * 100, v["sharpe"], v["final"], v["trades"] if v["trades"] is not None else "-"))
    if "long" in res:
        lines.append("\n## 1997起長歷史（含2000、2008崩盤；股息以每年3%估計）%s\n" % res["long"]["span"])
        for nm, c, m in res["long"]["rows"]:
            lines.append("- %s：年化 %.1f%%，最大回撤 %.1f%%" % (nm, c * 100, m * 100))
    keys = [k for k in ("bh50", "t50_200", "t50inv_200", "bh2x", "t2x_200", "t2x50_200", "mix_50_2x", "st_idle50", "cs70", "cs70_half") if k in res]
    lines.append("\n## 逐年報酬\n")
    lines.append("| 年 | " + " | ".join(res[k]["name"] for k in keys) + " |")
    lines.append("|---|" + "---|" * len(keys))
    for y in sorted(res["bh50"]["yearly"]):
        lines.append("| %d | " % y + " | ".join("%.1f%%" % (res[k]["yearly"].get(y, 0) * 100) for k in keys) + " |")
    lines.append("\n## 紀錄\n")
    lines += ["    " + s for s in LOG]
    open(os.path.join(OUT, "results.md"), "w", encoding="utf-8").write("\n".join(lines))
    js = {k: {kk: vv for kk, vv in v.items() if kk != "navs"} for k, v in res.items()}
    js["_dates"] = [str(d) for d in D]
    for k in keys: js[k]["nav_month"] = [round(v["navs"][i], 4) for i in range(len(D)) if i == len(D) - 1 or D[i].month != D[i + 1].month]
    js["_month_dates"] = [str(D[i]) for i in range(len(D)) if i == len(D) - 1 or D[i].month != D[i + 1].month]
    json.dump(js, open(os.path.join(OUT, "results.json"), "w", encoding="utf-8"), ensure_ascii=False, default=str)
    print("\n".join(lines))
    log("耗時 %.0f 秒" % (time.time() - t0))

def lim_pct(d):
    return 0.10 if d >= datetime.date(2015, 6, 1) else 0.07

def shortterm(dates, r50, START):
    """短線 v2 濾網的簡化版：收漲停(收最高)、連續漲停≤3、收盤創250日新高、量≥300張、大盤多頭
    → 當天尾盤收盤價買，隔天：開盤≥+6%賣開盤、盤中觸+6%賣、否則收盤賣。"""
    try:
        snap, sdate = S.fetch_snapshot()
        codes = sorted(c for c, s in snap.items() if S.is_stock(c) and (s["v"] or 0) >= 50000)
        mk = {c: snap[c]["mkt"] for c in codes}
    except Exception as e:
        log("股票清單失敗", e); return {}
    log("股票池 %d 檔（只含目前仍上市櫃 → 有存活者偏差）" % len(codes))
    def job(c):
        for m in (["TWO", "TW"] if mk.get(c) == "TWO" else ["TW", "TWO"]):
            try:
                b = yahoo_full("%s.%s" % (c, m))
                if len(b) > 300: return c, b
            except Exception:
                pass
        return None
    data = {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        for i, r in enumerate(ex.map(job, codes), 1):
            if r: data[r[0]] = r[1]
            if i % 300 == 0: log("  下載 %d/%d" % (i, len(codes)))
    log("取得 %d 檔長期日K" % len(data))
    tw = yahoo_full("%5ETWII"); txd = {b["d"]: i for i, b in enumerate(tw)}; txc = [b["c"] for b in tw]
    didx = {d: i for i, d in enumerate(dates)}
    # 每天：漲停/跌停家數、權值股漲幅、候選
    from collections import defaultdict
    day_lu = defaultdict(int); day_ld = defaultdict(int); day_w = defaultdict(list)
    cand = defaultdict(list)   # d -> [(value, ret_trade)]
    allhit = defaultdict(list) # 不看大盤
    for c, bars in data.items():
        n = len(bars); hmax = []
        streak = 0
        for i in range(1, n - 1):
            b, pb, nb = bars[i], bars[i - 1], bars[i + 1]
            pct = b["c"] / pb["c"] - 1; L = lim_pct(b["d"])
            lu = pct >= L - 0.006 and b["c"] >= b["h"] * 0.999
            ld = pct <= -(L - 0.006) and b["c"] <= b["l"] * 1.001
            if lu: day_lu[b["d"]] += 1
            if ld: day_ld[b["d"]] += 1
            if c in ("2330", "2454", "2317", "2382"): day_w[b["d"]].append(pct * 100)
            streak = streak + 1 if lu else 0
            if not lu or i < 251 or streak > 3: continue
            if b["v"] < 300000 or b["c"] < 10: continue
            h250 = max(x["h"] for x in bars[i - 250:i])
            if b["c"] < h250: continue
            if (nb["d"] - b["d"]).days > 10: continue   # 停牌等
            c0 = b["c"]; tp = c0 * 1.06
            sp = nb["o"] if nb["o"] >= tp else (tp if nb["h"] >= tp else nb["c"])
            r = sp / c0 - 1 - STK_RT
            allhit[b["d"]].append((b["c"] * b["v"], r, nb["d"]))
    # 大盤狀態
    state = {}
    for d in set(list(day_lu.keys()) + list(allhit.keys())):
        ti = txd.get(d)
        if ti is None or ti < 60: continue
        w = day_w.get(d)
        tx20 = sum(txc[ti - 19:ti + 1]) / 20; tx60 = sum(txc[ti - 59:ti + 1]) / 60
        state[d] = S.classify_market(sum(w) / len(w) if w else None, txc[ti], tx20, tx60, day_lu[d], day_ld[d])
    trades = [(d, x) for d, xs in allhit.items() for x in xs]
    bull = [(d, x) for d, x in trades if state.get(d) == "多頭"]
    def summ(tt, label):
        if not tt: log(label, "無"); return
        rs = [x[1] for _, x in tt]
        log("%s：%d 筆，勝率 %.0f%%，平均每筆(扣成本) %+.2f%%" % (label, len(rs), 100 * sum(r > 0 for r in rs) / len(rs), 100 * sum(rs) / len(rs)))
    summ(trades, "短線簡化版 全部（不看大盤）")
    summ(bull, "短線簡化版 大盤多頭時")
    summ([t for t in trades if state.get(t[0]) == "空頭"], "短線簡化版 大盤空頭時（模型不做）")
    for y in sorted(set(d.year for d, _ in bull)):
        summ([t for t in bull if t[0].year == y], "  %d年" % y)
    # 投組模擬：衛星資金每天最多5檔、每檔20%；閒置停0050或現金
    K = 5
    sat_cash = [0.0] * len(dates); sat_50 = [0.0] * len(dates); dep = [0.0] * len(dates)
    for t in range(len(dates) - 1):
        d = dates[t]
        xs = sorted([x for x in allhit.get(d, []) if state.get(d) == "多頭" and x[2] == dates[t + 1]], key=lambda x: -x[0])[:K]
        w = len(xs) / K
        g = sum(x[1] for x in xs) / K
        dep[t + 1] = w
        sat_cash[t + 1] = g + (1 - w) * CASH_Y / 252
        # 閒置停0050：投入部分要先賣0050、隔天再買回 → 付0050來回成本
        sat_50[t + 1] = g + (1 - w) * r50[t + 1] - w * ETF_RT
    used = sum(1 for x in dep[START:] if x > 0)
    log("衛星資金有出手的天數：%d / %d（%.0f%%），平均投入 %.0f%%" % (used, len(dates) - START, 100 * used / (len(dates) - START), 100 * sum(dep[START:]) / (len(dates) - START)))
    out = {}
    out["st_cash"] = ("短線簡化版 100%（閒置放現金）", sat_cash[START:], None)
    out["st_idle50"] = ("短線簡化版 100%（閒置停0050）", sat_50[START:], None)
    # 核心衛星：70% 0050 + 30% 短線(閒置停0050)，每月再平衡 —— 等同 0050 + 30%衛星超額
    def cs(wc, sat, haircut=1.0):
        out_ = []; a = wc; b = 1 - wc; lastm = None
        for t in range(START, len(dates)):
            if dates[t].month != lastm and lastm is not None:
                tot = a + b; turn = abs(a / tot - wc)
                a, b = wc * tot * (1 - turn * ETF_RT), (1 - wc) * tot * (1 - turn * ETF_RT)
            lastm = dates[t].month
            tot0 = a + b
            sr = sat[t]
            if haircut != 1.0:  # 短線超額只拿到一部分（買不到漲停、存活者偏差）
                sr = r50[t] + (sat[t] - r50[t]) * haircut
            a *= 1 + r50[t]; b *= 1 + sr
            out_.append((a + b) / tot0 - 1)
        return out_
    out["cs70"] = ("核心衛星：70% 0050＋30% 短線（閒置停0050）", cs(0.7, sat_50), None)
    out["cs70_half"] = ("核心衛星，但短線超額只打5折（較保守）", cs(0.7, sat_50, 0.5), None)
    out["cs70_zero"] = ("核心衛星，若短線超額為0（扣掉換手成本）", cs(0.7, sat_50, 0.0), None)
    return out

if __name__ == "__main__":
    main()

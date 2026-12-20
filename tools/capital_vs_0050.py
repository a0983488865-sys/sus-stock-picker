# -*- coding: utf-8 -*-
"""研究：同一筆錢，短線／波段 vs 0050（董事長 2026-12-19 要的研究）

兩段：
  python tools/capital_vs_0050.py --build   連網（GitHub Actions 上跑）：抓日K、60 分K、處置股，
                                            產生 A 尾盤候選、C 波段換股、0050 還原價等，存 research/capital_data.json.gz
  python tools/capital_vs_0050.py           離線：讀上面的檔，算三份報告（資金曲線、情境、操作規則），
                                            印出 CAP 開頭的行，並寫 research/capital_report.md

重點規則（都照 sus_model.py 的實盤／回測定義，不改它）：
- A 尾盤：13:00 以前的 60 分K 選股（不偷看收盤），13:25 漲停價掛買、收盤價成交。
  收盤鎖漲停的一律當作「買不到」（只算確定買得到的），隔天停利（本週機制）或收盤賣；一字跌停賣不掉順延。
  震盪時照實盤做「減量 AR」（只被「大盤不是多頭」擋下的最強漲停股），部位減半。
- C 波段：每 20 個交易日，60 日漲幅最大、站上季線、量 ≥500 張的 10 檔，訊號隔天開盤買、20 天後隔天開盤賣。
- 0050 用 Yahoo 還原收盤（含配息再投入、分割）。
- 成本：手續費 0.1425%（每筆最低 20 元，零股一樣）、證交稅（股票 0.3%、ETF 0.1%）、每邊滑價 0.1%。
- 閒置現金放活存（年利率見 DEPOSIT_RATE，粗估）。
- 封存期（holdout.py HOLDOUT_FROM 以後）：只在第 3 部分「拿挑好的規則考試」和資金曲線的「封存期考試」單獨列出。
"""
import os, sys, json, gzip, math, time, datetime, traceback
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
DATA = os.path.join(HERE, "research", "capital_data.json.gz")
REPORT = os.path.join(HERE, "research", "capital_report.md")

from holdout import HOLDOUT_FROM, is_sealed

D = datetime.date
FEE_RATE, FEE_MIN, SLIP = 0.001425, 20, 0.001
TAX_STOCK, TAX_ETF = 0.003, 0.001
LUMP = 1_000_000
MONTHLY = 10_000
A_SLOTS = 3            # 實盤 SAT_MAXN：每天最多 3 檔；同一筆錢全力做短線 → 每檔 1/3 資產，AR 減半
C_N, C_HOLD = 10, 20
# 活存年利率（台灣大型銀行活存，粗估；只影響閒置現金）
DEPOSIT_RATE = [(D(2000, 1, 1), 0.002), (D(2022, 4, 1), 0.004), (D(2023, 1, 1), 0.007)]
BIG_MOVE = 0.08        # 大跌後／大漲後：加權指數前 20 個交易日跌／漲超過 8%
PATH_N = 12            # 每筆 A 候選記錄之後 12 天的日K（第 3 部分規則比較用）


def rate_on(d):
    r = DEPOSIT_RATE[0][1]
    for k, v in DEPOSIT_RATE:
        if d >= k: r = v
    return r


def ds(d): return d.isoformat()
def dd(s): return D.fromisoformat(s)


# =====================================================================================  建資料（連網）
def build():
    import sus_model as m
    from sus_model import (log, _yahoo, yahoo_decision_bars, fetch_snapshot, is_stock, listed_on, exchange_history,
                           disposal_history, indicators, evaluate, classify_market, close_fill, is_limit_up, is_limit_down,
                           sell_next, policy_tp, fetch_0050_adj, ma)
    t0 = time.time()
    # strategy.json 是 2026-12-16 用 2025-12～2026-12 的資料挑的（涵蓋封存期）→ 這份研究不用它，
    # 一律用程式裡固定的 DEFAULT_POLICY（不是用這段資料挑的），封存期考試才是真的樣本外
    m.STRAT = {}; m.PAUSE = {}
    log("A 參數：固定 DEFAULT_POLICY %s（不用 strategy.json）" % m.DEFAULT_POLICY)
    RNG = os.environ.get("CAP_RANGE", "10y")
    snap, sdate = fetch_snapshot()
    codes = [c for c in snap if is_stock(c)]
    tw, _ = _yahoo("%5ETWII", RNG, "1d")
    twd = [b["d"] for b in tw]
    a_from = D.today() - datetime.timedelta(days=725)     # 60 分K 大約能回溯的範圍
    # 倖存者偏差：兩個時間點的掛牌清單（10 年起點、A 起點），今天已不在的也納入
    gone, quiet = {}, {}
    cov = {}
    try:
        last = {}
        for b_ in reversed(tw[-3:]):
            try:
                last = listed_on(b_["d"]); break
            except Exception:
                pass
        quiet = {c: v for c, v in last.items() if c not in snap}
        for tag, d0 in (("10y", twd[0]), ("A", next(d for d in twd if d >= a_from))):
            for k_ in range(6):   # 起點那天可能抓不到，往後找幾天
                try:
                    first = listed_on(twd[twd.index(d0) + k_]); break
                except Exception as ex:
                    first = {}; log("掛牌清單 %s 抓不到：%s" % (d0, str(ex)[:60]))
            g = {c: v for c, v in first.items() if c not in snap and c not in last}
            cov[tag] = len(g)
            for c, v in g.items(): gone.setdefault(c, (v, tag))
        log("今天沒成交仍掛牌 %d 檔；期間下市或停止交易：10 年起點 %d 檔、A 起點 %d 檔" % (len(quiet), cov.get("10y", 0), cov.get("A", 0)))
    except Exception as ex:
        log("⚠ 掛牌清單失敗：%s" % str(ex)[:100])
    codes += sorted(c for c in quiet if c not in codes) + sorted(c for c in gone if c not in codes)

    def job(code):
        s = snap.get(code)
        hint = s["mkt"] if s else (quiet.get(code) or (gone.get(code) or (("TW",),))[0])[0]
        for mk in (["TWO", "TW"] if hint == "TWO" else ["TW", "TWO"]):
            try:
                bars, _ = _yahoo("%s.%s" % (code, mk), RNG, "1d")
                if len(bars) < 80: continue
                try: mb, _ = _yahoo("%s.%s" % (code, mk), "max", "1mo")
                except Exception: mb = []
                for b in bars:
                    for k in ("o", "h", "l", "c"): b[k] = round(b[k], 2)
                dec = {}
                if bars[-1]["d"] >= a_from:
                    try: dec = yahoo_decision_bars("%s.%s" % (code, mk))
                    except Exception: dec = {}
                name = (s or {}).get("name") or (quiet.get(code) or (gone.get(code) or ((0, code),))[0])[1]
                return code, name, bars, mb, dec, "Yahoo"
            except Exception:
                pass
        return None
    data = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        for i, r in enumerate(ex.map(job, codes), 1):
            if r: data[r[0]] = r[1:]
            if i % 300 == 0: log("  下載 %d/%d（%.0f 秒）" % (i, len(codes), time.time() - t0))
    # Yahoo 沒有的下市股：A 起點那批用交易所月資料補（有時間上限）
    budget = float(os.environ.get("CAP_GONE_BUDGET", "1500")); tg = time.time(); ex_ok = 0
    for c, ((mk_, name_), tag) in sorted(gone.items()):
        if c in data or tag != "A" or time.time() - tg > budget: continue
        try:
            bars = exchange_history(c, mk_, a_from - datetime.timedelta(days=430), D.today())
            if len(bars) >= 80:
                data[c] = (name_, bars, [], {}, "交易所"); ex_ok += 1
        except Exception:
            pass
    gone_got = sum(1 for c in gone if c in data)
    log("取得 %d 檔歷史；下市股取得 %d/%d（交易所補 %d）；有 60 分K 的 %d 檔" % (len(data), gone_got, len(gone), ex_ok, sum(1 for v in data.values() if v[3])))

    etf = fetch_0050_adj(RNG)
    try: tx_dec = yahoo_decision_bars("%5ETWII")
    except Exception: tx_dec = {}
    txi = {d: i for i, d in enumerate(twd)}
    txc = [b["c"] for b in tw]
    alld = twd
    idx = {c: {b["d"]: i for i, b in enumerate(v[1])} for c, v in data.items()}
    WC = ("2330", "2454", "2317", "2382")
    # ---- 每天的大盤狀態（收盤判斷，情境分析用）
    state = {}
    for d in alld:
        lu = ld = 0; w = []
        for c, v in data.items():
            i = idx[c].get(d)
            if i is None or i < 1: continue
            b, pb = v[1][i], v[1][i - 1]
            if is_limit_up(pb["c"], b): lu += 1
            if is_limit_down(pb["c"], b): ld += 1
            if c in WC: w.append((b["c"] / pb["c"] - 1) * 100)
        ti = txi[d]
        if ti < 60: continue
        state[d] = classify_market(sum(w) / len(w) if w else None, txc[ti], ma(txc[:ti + 1], 20), ma(txc[:ti + 1], 60), lu, ld)
    log("大盤狀態 %d 天（%.0f 秒）" % (len(state), time.time() - t0))

    # ---- C 波段：每 20 個交易日換股（從有 61 根日K 的第一天開始）
    C = []
    cdays = alld[61:]
    for t in range(0, len(cdays) - 1, C_HOLD):
        d0 = cdays[t]; d1 = cdays[min(t + C_HOLD, len(cdays) - 1)]
        sc = []
        for c, v in data.items():
            bars = v[1]; i = idx[c].get(d0)
            if i is None or i < 61 or bars[i]["v"] < 500000: continue
            if bars[i]["c"] < sum(b["c"] for b in bars[i - 59:i + 1]) / 60: continue
            sc.append((bars[i]["c"] / bars[i - 60]["c"] - 1, c, i))
        sc.sort(reverse=True)
        picks = []
        for _, c, i in sc[:C_N]:
            bars = data[c][1]
            if i + 1 >= len(bars): continue
            j1 = idx[c].get(d1)
            if j1 is None:     # 中途下市／停牌：用最後一根收盤（下市股多半是跌下去的，這樣算偏樂觀但不會漏）
                j1 = max(k for k in range(i, len(bars)) if bars[k]["d"] <= d1)
            # 開盤一字漲停買不到 → 放現金
            nb = bars[i + 1]
            if is_limit_up(bars[i]["c"], nb) and nb["l"] >= nb["h"]:
                picks.append(dict(c=c, skip=1)); continue
            seg = bars[i + 1:min(j1 + 2, len(bars))]
            picks.append(dict(c=c, gone=int(c in gone), px=[[ds(b["d"]), b["o"], b["c"]] for b in seg], pc=bars[i]["c"]))
        C.append(dict(d0=ds(d0), d1=ds(d1), picks=picks))
    log("C 波段 %d 期（%.0f 秒）" % (len(C), time.time() - t0))

    # ---- A 尾盤：照 run_backtest 的 A 組（13:00 盤中選股）
    A = []
    dcov = dict(days=0, miss=0)
    adays = [d for d in alld[:-1] if d >= a_from and d in tx_dec]
    from collections import defaultdict
    dby = defaultdict(list)
    try:
        a_ = adays[0] - datetime.timedelta(days=45)
        while a_ <= alld[-1]:
            b_ = min(a_ + datetime.timedelta(days=180), alld[-1])
            for code, st_, en_ in disposal_history(a_, b_):
                if st_ and en_ and st_ <= en_: dby[code].append((st_, en_))
            a_ = b_ + datetime.timedelta(days=1); time.sleep(2)
    except Exception as ex:
        log("⚠ 處置股歷史失敗：%s" % str(ex)[:80])
    def disp_on(d):
        out = {}
        for code, pers in dby.items():
            cur = [p for p in pers if p[0] <= d <= p[1]]
            if not cur: continue
            st_, en_ = max(cur, key=lambda p: p[1])
            out[code] = dict(start=st_, end=en_, times=sum(1 for p in pers if p[0] <= d and p[1] >= d - datetime.timedelta(days=45)))
        return out
    for d in adays:
        dday13 = []; dlu = dld = 0
        for c, v in data.items():
            name, bars, mb, dec, src = v
            i = idx[c].get(d)
            if i is None or i < 61 or i + 1 >= len(bars): continue
            dcov["days"] += 1
            db = (dec or {}).get(d)
            if not db:
                dcov["miss"] += 1; continue
            pb = bars[i - 1]
            db = dict(db, o=bars[i]["o"])
            if is_limit_up(pb["c"], db): dlu += 1
            if is_limit_down(pb["c"], db): dld += 1
            dday13.append((c, name, bars, mb, i, (db["c"] / pb["c"] - 1) * 100, db))
        w13 = [x[5] for x in dday13 if x[0] in WC]
        ti = txi[d]; seq = txc[:ti] + [tx_dec[d]["c"]]
        st13 = classify_market(sum(w13) / len(w13) if w13 else None, seq[-1], ma(seq, 20), ma(seq, 60), dlu, dld)
        M13 = {"state": st13}; dday = disp_on(d); month1 = d.replace(day=1)
        for (c, name, bars, mb, i, dp, db) in dday13:
            if db["v"] < 300000 or db["c"] < 5 or not (dp >= 5 or c in dday): continue
            ath = max([x["h"] for x in mb if x["d"] < month1] or [0])
            I = indicators(bars[max(0, i - 400):i] + [db], ath)
            e = evaluate(c, name, I, dday, M13, d)
            mf = [w_ for w_ in e["warns"] if w_.startswith("濾網：")]
            only_mkt = e["verdict"] == "觀察" and bool(mf) and all("大盤不是多頭" in w_ for w_ in mf)
            if e["verdict"] != "買進候選" and not only_mkt: continue
            mode = "A" if e["verdict"] == "買進候選" else ("AR" if st13 == "震盪" else "pre")
            c0, pc = bars[i]["c"], bars[i - 1]["c"]
            sure, q = close_fill(pc, bars[i], "cons")
            got, _ = close_fill(pc, bars[i], "opt")
            path = []
            for k in range(i + 1, min(i + 1 + PATH_N, len(bars))):
                b = bars[k]
                m20 = sum(x["c"] for x in bars[k - 19:k + 1]) / 20
                path.append([ds(b["d"]), b["o"], b["h"], b["l"], b["c"], round(m20, 3)])
            A.append(dict(d=ds(d), c=c, mode=mode, st=st13, sc=e["score"], sure=int(sure), lock=int(q), got=int(got),
                          c0=c0, pc=pc, tp=policy_tp(st13 if st13 != "空頭" else "多頭"), path=path))
    log("A 候選 %d 筆（%.0f 秒）；60 分K 缺 %d/%d 個股票日" % (len(A), time.time() - t0, dcov["miss"], dcov["days"]))
    out = dict(built=ds(D.today()), rng=RNG, a_from=ds(adays[0]) if adays else None, holdout=ds(HOLDOUT_FROM),
               dates=[ds(d) for d in alld], twii=txc, state={ds(k): v for k, v in state.items()},
               etf={ds(k): v for k, v in etf.items()}, A=A, C=C,
               meta=dict(universe=len(data), gone=len(gone), gone_got=gone_got, gone_ex=ex_ok, gone_cov=cov,
                         dec_miss=dcov["miss"], dec_days=dcov["days"], strategy="固定 DEFAULT_POLICY %s" % m.DEFAULT_POLICY))
    os.makedirs(os.path.dirname(DATA), exist_ok=True)
    with gzip.open(DATA, "wt", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)
    log("寫入 %s（%.0f 秒）" % (DATA, time.time() - t0))


# =====================================================================================  共用：成本、成交
def round_tick(p):
    """台股檔位，往下取"""
    for lim, t in ((10, 0.01), (50, 0.05), (100, 0.1), (500, 0.5), (1000, 1)):
        if p < lim: return math.floor(p / t + 1e-9) * t, t
    return math.floor(p / 5 + 1e-9) * 5, 5


def lim_down(prev, b):
    """一字跌停（整天鎖跌停，賣不掉）：跌幅約 10% 且最高＝最低"""
    return b[4] <= prev * 0.905 and b[2] <= b[3] + 1e-9


def lim_up_locked_open(prev, b):
    return b[1] >= prev * 1.095 and b[2] <= b[3] + 1e-9


def buy_fill(amount, px, etf=False):
    """用 amount 元（含手續費）買，回傳 (股數(可零股), 實付)"""
    if amount <= FEE_MIN * 2: return 0.0, 0.0
    p = px * (1 + SLIP)
    fee = max(FEE_MIN, amount * FEE_RATE)
    if amount - fee <= 0: return 0.0, 0.0
    return (amount - fee) / p, amount


def sell_fill(sh, px, etf=False):
    gross = sh * px * (1 - SLIP)
    if gross <= 0: return 0.0
    return gross - max(FEE_MIN, gross * FEE_RATE) - gross * (TAX_ETF if etf else TAX_STOCK)


# =====================================================================================  A：一筆的出場（第 1 部分用本週機制；第 3 部分用各種規則）
def exit_default(t):
    """跟回測一樣：隔天 +tp 停利（開盤或最高超過停利價一檔），沒到收盤賣；一字跌停順延到能賣那天開盤。
    回傳 (出場日, 出場價, 出場前每天收盤[(日,收)])"""
    prev = t["c0"]; stuck = False; marks = []
    tpx, tk = round_tick(t["c0"] * (1 + t["tp"]))
    for b in t["path"]:
        if lim_down(prev, b):
            stuck = True; marks.append((b[0], b[4])); prev = b[4]; continue
        if stuck: return b[0], b[1], marks
        if b[1] >= tpx + tk - 1e-9: return b[0], b[1], marks
        if b[2] >= tpx + tk - 1e-9: return b[0], tpx, marks
        return b[0], b[4], marks
    if t["path"]:     # 一直跌停到資料結束：最後一根收盤算（不丟掉）
        b = t["path"][-1]; return b[0], b[4], marks[:-1]
    return None, None, marks


def exit_rule(t, R):
    """第 3 部分：R = dict(tp=None|0.04|0.06, trail=None|0.05, sl=None|0.05|0.07|0.10|'ma20', hold=天數, fast=bool)
    日K 的限制：同一天碰到停利和停損時，假設先停損（保守）。跌破月線、虧損擴大這類收盤才知道的訊號 → 隔天開盤賣。
    回傳 (報酬(未扣成本的價格比), 持有天數, 是否停損出場)"""
    e = t["c0"]; prev = e; peak = e; stuck = False; pend = None
    for n, b in enumerate(t["path"], 1):
        o, h, l, c = b[1], b[2], b[3], b[4]
        if lim_down(prev, b):
            stuck = True; prev = c; continue
        if stuck or pend:
            return o / e, n, bool(pend and pend != "time") or stuck
        stop = None
        if isinstance(R["sl"], float): stop = e * (1 - R["sl"])
        if R["trail"]: stop = max(stop or 0, peak * (1 - R["trail"]))
        if stop and o <= stop: return o / e, n, True
        if R["tp"]:
            tpx, tk = round_tick(e * (1 + R["tp"]))
            if o >= tpx + tk - 1e-9: return o / e, n, False
        if stop and l <= stop: return stop / e, n, True
        if R["tp"] and h >= tpx + tk - 1e-9: return tpx / e, n, False
        peak = max(peak, h)
        if n >= R["hold"]: return c / e, n, False
        if R["sl"] == "ma20" and c < b[5]: pend = "ma20"
        if R["fast"] and c < e and c < prev: pend = "fast"     # 收盤虧損、而且比前一天更虧 → 隔天開盤走
        prev = c
    if t["path"]:     # 路徑用完（含挑選期的單被切在封存線前）：最後一根收盤出場，不把卡住的爛單丟掉
        return t["path"][-1][4] / e, len(t["path"]), stuck
    return None, None, False


def cost_rt(amount):
    fee = max(FEE_MIN, amount * FEE_RATE)
    return 2 * fee / amount + TAX_STOCK + 2 * SLIP


# =====================================================================================  第 1 部分：資金曲線
class Acct:
    def __init__(s): s.cash = 0.0; s.etf = 0.0; s.pos = []; s.flows = []; s.nav = []; s.units = 0.0; s.ntr = 0; s.fees0 = 0

    def contrib(s, d, amt, val_before):
        # 時間加權用：新錢按當下淨值買單位
        p = val_before / s.units if s.units > 0 else 1.0
        s.units += amt / p; s.cash += amt; s.flows.append((d, -amt))


def simulate(X, strat, d_from, d_to, mode):
    """mode='lump'：起點投入 LUMP；'month'：每月第一個交易日投入 MONTHLY。回傳結果 dict"""
    dates = [d for d in X["D"] if d_from <= d <= d_to]
    if len(dates) < 20: return None
    etf = X["etf"]; ma200 = X["ma200"]; dd250 = X["dd250"]
    ac = Acct(); last = None; mon = None
    lumpbuy = []    # 單筆分 12 個月的定期定額
    a_by_d = X["A_by_d"]; c_by_d = X["C_by_d"]
    cstate = None   # C 的持股
    hold_px = X["px"]
    inmkt = None
    def etf_val(d): return ac.etf * etf[d]
    def pos_val(d):
        v = 0.0
        for p in ac.pos:
            v += p["sh"] * hold_px.get((p["c"], d), p["last"])
        return v
    for d in dates:
        if last:
            ac.cash *= (1 + rate_on(d)) ** ((d - last).days / 365.0)
        # 先處理今天到期的 A 部位（隔天賣）與 C 換股（開盤）
        keep = []
        for p in ac.pos:
            if p.get("xd") == d:
                ac.cash += sell_fill(p["sh"], p["xp"])
                if strat == "mix":   # 賣掉後收盤買回 0050
                    sh, paid = buy_fill(ac.cash, etf[d], True); ac.etf += sh; ac.cash -= paid
            else:
                if (p["c"], d) in hold_px: p["last"] = hold_px[(p["c"], d)]
                keep.append(p)
        ac.pos = keep
        val0 = ac.cash + etf_val(d) + pos_val(d)
        newm = (mon != (d.year, d.month))
        if mode == "lump" and last is None:
            ac.contrib(d, LUMP, val0)
        elif mode == "month" and newm:
            ac.contrib(d, MONTHLY, val0)
        mon = (d.year, d.month)
        # 策略動作（都在收盤或開盤，訊號只用前一天以前或 13:00 的資訊）
        if strat == "etf_lump":
            sh, paid = buy_fill(ac.cash, etf[d], True) if ac.cash > 1000 else (0, 0); ac.etf += sh; ac.cash -= paid
        elif strat == "etf_dca":
            if mode == "month":
                if newm:
                    sh, paid = buy_fill(min(ac.cash, MONTHLY), etf[d], True); ac.etf += sh; ac.cash -= paid
            elif newm and len(lumpbuy) < 12:
                lumpbuy.append(d); amt = ac.cash / (13 - len(lumpbuy))
                sh, paid = buy_fill(amt, etf[d], True); ac.etf += sh; ac.cash -= paid
        elif strat == "etf_vdca":
            if newm:
                base = MONTHLY if mode == "month" else LUMP / 12.0
                x = dd250.get(d, 0)          # 前一天收盤離一年高點跌了多少
                mlt = 0.5 if x < 0.05 else (1.0 if x < 0.10 else (2.0 if x < 0.20 else 3.0))
                amt = min(ac.cash, base * mlt)
                if amt > 1000:
                    sh, paid = buy_fill(amt, etf[d], True); ac.etf += sh; ac.cash -= paid
        elif strat == "etf_ma200":
            sig = ma200.get(d)               # 前一天收盤在 200 日線上？今天收盤動作
            if sig is not None:
                if sig and ac.cash > 1000:
                    sh, paid = buy_fill(ac.cash, etf[d], True); ac.etf += sh; ac.cash -= paid
                elif not sig and ac.etf > 0:
                    ac.cash += sell_fill(ac.etf, etf[d], True); ac.etf = 0; ac.ntr += 1
        elif strat in ("A", "mix"):
            if strat == "mix" and ac.cash > 1000:
                sh, paid = buy_fill(ac.cash, etf[d], True); ac.etf += sh; ac.cash -= paid
            picks = a_by_d.get(d) or []
            if picks:
                eq = ac.cash + etf_val(d) + pos_val(d)
                for t in picks[:A_SLOTS]:
                    if not t["sure"] or not t["_xd"]: continue        # 收盤鎖漲停 → 沒買到
                    amt = eq / A_SLOTS * (0.5 if t["mode"] == "AR" else 1.0)
                    if strat == "mix" and ac.cash < amt and ac.etf > 0:
                        need = min(ac.etf, (amt - ac.cash) / etf[d] / (1 - SLIP - FEE_RATE - TAX_ETF) * 1.0005)
                        ac.cash += sell_fill(need, etf[d], True); ac.etf -= need
                    amt = min(amt, ac.cash)
                    sh, paid = buy_fill(amt, t["c0"])
                    if sh <= 0: continue
                    ac.cash -= paid; ac.ntr += 1
                    ac.pos.append(dict(c=t["c"], sh=sh, last=t["c0"], xd=t["_xd"], xp=t["_xp"]))
                    for (md, mc) in t["_marks"]: hold_px[(t["c"], md)] = mc
        elif strat == "C":
            per = c_by_d.get(d)          # 今天開盤換股（前一天收盤選好的）
            if per is not None:
                eq = ac.cash      # 上一期的持股已在出場日（＝今天）開盤賣掉
                for pk in per:
                    if pk.get("skip"): continue
                    sh, paid = buy_fill(eq / C_N, pk["o"]);
                    if sh <= 0: continue
                    ac.cash -= paid; ac.ntr += 1
                    ac.pos.append(dict(c=pk["c"], sh=sh, last=pk["o"], xd=pk["xd"], xp=pk["xo"]))
        v = ac.cash + etf_val(d) + pos_val(d)
        ac.nav.append((d, v, v / ac.units if ac.units else 1.0))
        last = d
    d_end, v_end, _ = ac.nav[-1]
    invested = -sum(a for _, a in ac.flows)
    navs = [x[2] for x in ac.nav]; pk = navs[0]; mdd = 0.0
    for x in navs:
        pk = max(pk, x); mdd = min(mdd, x / pk - 1)
    return dict(final=v_end, invested=invested, irr=xirr(ac.flows + [(d_end, v_end)]), mdd=mdd, n=ac.ntr,
                years=(d_end - dates[0]).days / 365.25)


def xirr(flows):
    def npv(r): return sum(a / (1 + r) ** ((d - flows[0][0]).days / 365.0) for d, a in flows)
    lo, hi = -0.99, 5.0
    if npv(lo) * npv(hi) > 0: return None
    for _ in range(200):
        mid = (lo + hi) / 2
        if npv(lo) * npv(mid) <= 0: hi = mid
        else: lo = mid
    return (lo + hi) / 2


def prep(J):
    X = {}
    X["D"] = [dd(s) for s in J["dates"]]
    etf = {dd(k): v for k, v in J["etf"].items()}
    # 0050 沒資料的日子沿用前一天
    out = {}; lastv = None
    for d in X["D"]:
        if d in etf: lastv = etf[d]
        if lastv: out[d] = lastv
    X["D"] = [d for d in X["D"] if d in out]
    X["etf"] = out
    seq = [out[d] for d in X["D"]]
    X["ma200"] = {}; X["dd250"] = {}
    for i, d in enumerate(X["D"]):
        if i >= 201:
            X["ma200"][d] = seq[i - 1] >= sum(seq[i - 200:i]) / 200   # 前一天收盤 vs 前一天的 200 日線（只用前一天以前）
        if i >= 1:
            hi = max(seq[max(0, i - 251):i]); X["dd250"][d] = 1 - seq[i - 1] / hi
    X["px"] = {}
    # A：先算出場
    A = [t for t in J["A"] if t["mode"] in ("A", "AR")]
    by = {}
    for t in A:
        xd, xp, marks = exit_default(t)
        t["_xd"] = dd(xd) if xd else None; t["_xp"] = xp; t["_marks"] = [(dd(a), b) for a, b in marks]
        by.setdefault(dd(t["d"]), []).append(t)
    for d in by: by[d].sort(key=lambda t: -t["sc"])
    X["A_by_d"] = by
    # C：換股日＝訊號隔天開盤
    cb = {}
    for per in J["C"]:
        picks = []; ed = None
        for pk in per["picks"]:
            if pk.get("skip"): picks.append(dict(skip=1)); continue
            px = pk["px"]
            ed = ed or dd(px[0][0])
            for a, o, c in px: X["px"][(pk["c"], dd(a))] = c
            picks.append(dict(c=pk["c"], o=px[0][1], xd=dd(px[-1][0]), xo=px[-1][1] if len(px) > 1 else px[-1][2]))
        if ed: cb[ed] = picks
    X["C_by_d"] = cb
    X["state"] = {dd(k): v for k, v in J["state"].items()}
    tw = dict(zip([dd(s) for s in J["dates"]], J["twii"]))
    X["tw"] = tw
    return X


NAMES = [("A", "A 尾盤短線"), ("C", "C 波段"), ("etf_dca", "0050 定期定額"), ("etf_vdca", "0050 定期不定額（跌多多買）"),
         ("etf_lump", "0050 單筆"), ("etf_ma200", "0050＋200 日線"), ("mix", "混合：抱 0050，短線出手才挪錢")]


def part1(J, X, P):
    hold = HOLDOUT_FROM
    pre_end = max(d for d in X["D"] if d < hold)
    last = X["D"][-1]
    a0 = dd(J["a_from"]) if J.get("a_from") else None
    P("## 1. 資金曲線：同一筆錢，七種做法")
    P("")
    P("- 單筆＝起點投入 100 萬；每月＝每月第一個交易日投入 1 萬（所有做法拿到的錢完全一樣）。")
    P("- 單筆模式的「定期定額／不定額」＝把 100 萬分 12 個月買（不定額依離一年高點的跌幅買 0.5～3 倍，錢用完為止）；每月模式的單筆和定期定額相同，所以單筆只列在單筆模式。")
    P("- 年化＝資金加權（XIRR）；最大跌幅用時間加權淨值算（不被新投入的錢稀釋）。期間短（例如封存期 5 個多月）時年化會把數字放大，請看總報酬。")
    P("- 單筆模式的定期定額在起點較晚的期間買不完 12 期，沒買的錢留在活存（會讓它在短期間看起來偏低）。")
    P("- A 尾盤用固定的預設參數（DEFAULT_POLICY：多頭 45 分以上、連續漲停 ≤3、停利 6%），不用每週優化的 strategy.json（它挑參數的期間涵蓋封存期）。")
    P("- C 波段的個股價格沒含配息（Yahoo 只調整分割），報酬約低估每年 2～3%；但 10 年前就掛牌、之後下市的股票大多抓不到，又會讓 C 偏高。兩者方向相反，C 的數字要打折看。")
    P("")
    out = {}
    def table(title, starts, end, strats, modes=("lump", "month")):
        P("### " + title)
        for mode in modes:
            P("")
            P("**%s**（起點 %s；終點 %s）" % ("單筆 100 萬" if mode == "lump" else "每月 1 萬", "、".join(s.strftime("%Y-%m") for s in starts), end))
            P("")
            P("| 做法 | 起點數 | 最終資產（中位數） | 投入 | 總報酬（中位數） | 年化（中位數） | 最差起點年化 | 最差起點 | 最大跌幅（最糟） | 交易次數（中位數） |")
            P("|---|---|---|---|---|---|---|---|---|---|")
            for k, nm in strats:
                if mode == "month" and k == "etf_lump": continue
                rs = []
                for s in starts:
                    r = simulate(X, k, s, end, mode)
                    if r and r["irr"] is not None: rs.append((s, r))
                if not rs: continue
                fin = sorted(r["final"] for _, r in rs); irr = sorted(r["irr"] for _, r in rs)
                ws, wr = min(rs, key=lambda x: x[1]["irr"])
                inv = sorted(r["invested"] for _, r in rs)
                med = lambda a: a[len(a) // 2]
                tot = sorted(r["final"] / r["invested"] - 1 for _, r in rs)
                P("| %s | %d | %s | %s | %+.1f%% | %+.1f%% | %+.1f%% | %s | %.0f%% | %d |" % (nm, len(rs), format(round(med(fin)), ","), format(round(med(inv)), ","), med(tot) * 100,
                  med(irr) * 100, wr["irr"] * 100, ws.strftime("%Y-%m"), min(r["mdd"] for _, r in rs) * 100, med(sorted(r["n"] for _, r in rs))))
                out[(title, mode, k)] = dict(irr=med(irr), worst=wr["irr"], mdd=min(r["mdd"] for _, r in rs), final=med(fin))
                print("CAP P1 %s|%s|%s irr_med=%.3f worst=%.3f(%s) mdd=%.3f final=%d n=%d" % (title[:6], mode, k, med(irr), wr["irr"], ws, min(r["mdd"] for _, r in rs), med(fin), len(rs)))
            P("")
    years = sorted(set(d.year for d in X["D"]))
    ystarts = [min(d for d in X["D"] if d.year == y) for y in years]
    ystarts = [s for s in ystarts if s >= X["D"][205] and s < pre_end - datetime.timedelta(days=200)]
    table("1a 長期（約 %d 年，A 尾盤沒有盤中資料、不能比）" % len(ystarts), ystarts, pre_end, [x for x in NAMES if x[0] not in ("A", "mix")])
    if a0:
        qst = [min(d for d in X["D"] if d >= a0)]
        for d in X["D"]:
            if qst[-1] < d < pre_end - datetime.timedelta(days=120) and d.month in (1, 4, 7, 10) and (d.year, d.month) != (qst[-1].year, qst[-1].month):
                qst.append(d)
        table("1b 近期（A 有盤中資料的期間，每季一個起點）", qst, pre_end, NAMES)
        ho = [d for d in X["D"] if d >= hold]
        if len(ho) > 20:
            table("1c 封存期考試（%s 以後，只看一次）" % hold, [ho[0]], last, NAMES)
    return out


# =====================================================================================  第 2 部分：情境
def wilson(k, n, z=1.64):
    if not n: return 0.0
    p = k / n; d = 1 + z * z / n; c = p + z * z / (2 * n)
    return (c - z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / d


def part2(J, X, P):
    P("## 2. 情境分析：短線在什麼時候贏 0050？")
    P("")
    P("- 每筆交易跟「同一段時間抱 0050」（還原含配息、不扣成本）比；短線報酬已扣手續費、稅、滑價。贏＝短線那筆的淨報酬比同期 0050 高。")
    P("- 大盤狀態用模型自己的判斷（A 用 13:00 盤中判斷，C 用換股日收盤）；大跌後／大漲後＝加權指數前 20 個交易日跌／漲超過 %d%%（前一天收盤以前的資料）。" % round(BIG_MOVE * 100))
    P("- A 這裡用「不看大盤濾網時會是候選」的全部確定買得到的單（樣本比較多，含空頭、震盪時模型本來不買的），只用封存期以前。")
    P("- 勝率下界＝Wilson 95% 單邊下界；低於 50% 代表「不能確定贏 0050」。樣本少於 30 筆的請打折看。")
    P("")
    etf = X["etf"]; tw = X["tw"]; Ds = X["D"]; pos = {d: i for i, d in enumerate(Ds)}
    def big(d):
        i = pos.get(d)
        if i is None or i < 21: return None
        r = tw[Ds[i - 1]] / tw[Ds[i - 21]] - 1
        return "大跌後" if r <= -BIG_MOVE else ("大漲後" if r >= BIG_MOVE else None)
    rows = []
    for t in J["A"]:
        d = dd(t["d"])
        if is_sealed(d) or not t["sure"]: continue
        xd, xp, _ = exit_default(t)
        if not xd: continue
        r = xp / t["c0"] - 1 - cost_rt(LUMP / A_SLOTS)
        xd = dd(xd)
        if d not in etf or xd not in etf: continue
        rows.append(("A", t["st"], big(d), r, etf[xd] / etf[d] - 1, d))
    for per in J["C"]:
        d0 = dd(per["d0"])
        if is_sealed(d0): continue
        for pk in per["picks"]:
            if pk.get("skip"): continue
            px = pk["px"]; ed, xd = dd(px[0][0]), dd(px[-1][0])
            xo = px[-1][1] if len(px) > 1 else px[-1][2]
            if is_sealed(xd) or ed not in pos: continue
            pe = Ds[pos[ed] - 1]    # 0050 用前一天收盤 → 出場日開盤附近（用前一天收盤近似）
            px_ = Ds[pos[xd] - 1] if xd in pos else None
            if not px_: continue
            r = xo / px[0][1] - 1 - cost_rt(LUMP / C_N)
            rows.append(("C", X["state"].get(d0, "?"), big(d0), r, etf[px_] / etf[pe] - 1, d0))
    for strat in ("A", "C"):
        P("### %s" % ("A 尾盤短線（每筆抱一晚左右）" if strat == "A" else "C 波段（每筆抱 20 天）"))
        P("")
        P("（同一天／同一期的單會一起漲跌，不是獨立樣本；「獨立天數」才是真正的事件數，下界要再打折）")
        P("")
        P("| 情境 | 筆數（獨立天數） | 贏 0050 的比例 | 勝率下界 | 平均淨報酬 | 同期 0050 | 平均多賺 |")
        P("|---|---|---|---|---|---|---|")
        R = [x for x in rows if x[0] == strat]
        groups = [("全部", R)] + [(s, [x for x in R if x[1] == s]) for s in ("多頭", "震盪", "空頭")] + \
                 [(s, [x for x in R if x[2] == s]) for s in ("大跌後", "大漲後")] + \
                 [("多頭且非大漲後", [x for x in R if x[1] == "多頭" and x[2] != "大漲後"])]
        for nm, G in groups:
            n = len(G)
            if not n:
                P("| %s | 0 | - | - | - | - | - |" % nm); continue
            k = sum(1 for x in G if x[3] > x[4])
            ar = sum(x[3] for x in G) / n; ae = sum(x[4] for x in G) / n
            nd = len(set(x[5] for x in G))
            P("| %s | %d（%d）%s | %.0f%% | %.0f%% | %+.2f%% | %+.2f%% | %+.2f%% |" % (nm, n, nd, "（小樣本）" if nd < 30 else "", k * 100 / n, wilson(k, n) * 100, ar * 100, ae * 100, (ar - ae) * 100))
            print("CAP P2 %s %s n=%d days=%d beat=%.2f lb=%.2f avg=%.4f etf=%.4f" % (strat, nm, n, nd, k / n, wilson(k, n), ar, ae))
        P("")


# =====================================================================================  第 3 部分：操作規則
def rule_grid():
    G = []
    for tp, trail in ((None, None), (0.04, None), (0.06, None), (None, 0.05)):
        for sl in (None, 0.05, 0.07, 0.10, "ma20"):
            for hold in (1, 2, 3, 5, 10):
                for fast in ((False, True) if hold > 1 else (False,)):
                    for pause in (False, True):
                        G.append(dict(tp=tp, trail=trail, sl=sl, hold=hold, fast=fast, pause=pause))
    return G


def rname(R):
    a = ("停利+%d%%" % round(R["tp"] * 100)) if R["tp"] else ("移動停利5%" if R["trail"] else "不停利")
    b = {None: "不停損", "ma20": "破月線停損"}.get(R["sl"]) if not isinstance(R["sl"], float) else "停損-%d%%" % round(R["sl"] * 100)
    s = "%s／%s／最多抱%d天" % (a, b, R["hold"])
    if R["fast"]: s += "／虧損擴大就走"
    if R["pause"]: s += "／連虧2筆休5天"
    return s


def run_rule(trades, R, Ds_pos):
    """連虧休息只看「今天進場以前已經出場」的單（依出場順序），不偷看還沒結束的單"""
    out = []; done = []; streak = 0; pause_until = -1; seen = 0
    for t in trades:
        i = Ds_pos.get(t["_d"], -1)
        if R["pause"]:
            done.sort()
            while seen < len(done) and done[seen][0] < i:
                xi, r_ = done[seen]; seen += 1
                streak = streak + 1 if r_ < 0 else 0
                if streak >= 2: pause_until = xi + 5; streak = 0
            if i <= pause_until: continue
        g, n, stopped = exit_rule(t, R)
        if g is None: continue
        r = g - 1 - cost_rt(LUMP / A_SLOTS)
        out.append((t["_d"], r, n)); done.append((i + n, r))
    return out


def stat(rs):
    n = len(rs)
    if n < 2: return dict(n=n, avg=0, lb=-9, win=0, wlb=0, perday=0, lbd=-9)
    a = [x[1] for x in rs]; m_ = sum(a) / n
    sd = math.sqrt(sum((x - m_) ** 2 for x in a) / (n - 1))
    k = sum(1 for x in a if x > 0)
    return dict(n=n, avg=m_, lb=m_ - 1.645 * sd / math.sqrt(n), win=k / n, wlb=wilson(k, n), perday=m_ / (sum(x[2] for x in rs) / n),
                lbd=(m_ - 1.645 * sd / math.sqrt(n)) / (sum(x[2] for x in rs) / n))


def part3(J, X, P):
    P("## 3. 操作規則比較（A 尾盤、只算確定買得到的單）")
    P("")
    G = rule_grid()
    Ds_pos = {d: i for i, d in enumerate(X["D"])}
    T = []
    for t in J["A"]:
        if t["mode"] in ("A", "AR") and t["sure"]:
            t = dict(t); t["_d"] = dd(t["d"]); T.append(t)
    T.sort(key=lambda t: (t["_d"], -t["sc"]))
    pre = [t for t in T if not is_sealed(t["_d"])]; ho = [t for t in T if is_sealed(t["_d"])]
    for t in pre: t["path"] = [b for b in t["path"] if not is_sealed(dd(b[0]))]
    pre = [t for t in pre if t["path"]]
    P("- 樣本：封存期以前 %d 筆（挑規則用）、封存期 %d 筆（考試用）。規則組合 %d 種 → 組合數比樣本數多很多，**很容易挑到運氣好的**，所以：" % (len(pre), len(ho), len(G)))
    P("  - 挑法不用平均報酬，用「每持有一天報酬的 95% 單邊下界」＝平均每筆報酬的下界 ÷ 平均持有天數（樣本少、波動大就扣比較多；抱越久占用資金越久），而且至少要 30 筆。")
    P("  - 挑出來的前 3 名和現行做法（隔天 +停利或收盤賣）一起拿去封存期考試，只看一次。")
    P("- 停損紀律（巨人傑公開講過的）：「虧損擴大就快停損」＝收盤虧損、而且比前一天更虧就隔天開盤賣；「兩邊都停損就休息」＝這裡只做多，改成「連續 2 筆虧損就休息 5 個交易日」。")
    P("- 日K 看不到盤中先後：同一天同時碰到停利和停損一律當作先停損；跌破月線、虧損擴大這種收盤才知道的，隔天開盤才賣。")
    P("")
    res = []
    for R in G:
        s = stat(run_rule(pre, R, Ds_pos)); res.append((R, s))
    ok = [x for x in res if x[1]["n"] >= 30]
    ok.sort(key=lambda x: -x[1]["lbd"])
    base = dict(tp=0.06, trail=None, sl=None, hold=1, fast=False, pause=False)   # ＝這份研究 A 用的固定 DEFAULT_POLICY（停利 6%、隔天賣）
    P("### 3a 單一規則的效果（其他條件固定在「停利+6%／不停損／最多抱 1 天」，封存期以前）")
    P("")
    P("| 規則 | 筆數 | 勝率 | 勝率下界 | 平均每筆 | 平均下界 | 每持有一天 |")
    P("|---|---|---|---|---|---|---|")
    singles = [base, dict(base, tp=0.04), dict(base, tp=None), dict(base, tp=None, trail=0.05)]
    for h in (2, 3, 5, 10): singles.append(dict(base, hold=h))
    for sl in (0.05, 0.07, 0.10, "ma20"): singles.append(dict(base, hold=5, sl=sl))
    singles += [dict(base, hold=5, fast=True), dict(base, pause=True), dict(base, hold=5, fast=True, pause=True)]
    for R in singles:
        s = stat(run_rule(pre, R, Ds_pos))
        P("| %s | %d | %.0f%% | %.0f%% | %+.2f%% | %+.2f%% | %+.2f%% |" % (rname(R), s["n"], s["win"] * 100, s["wlb"] * 100, s["avg"] * 100, s["lb"] * 100, s["perday"] * 100))
        print("CAP P3S %s n=%d win=%.2f avg=%.4f lb=%.4f" % (rname(R), s["n"], s["win"], s["avg"], s["lb"]))
    P("")
    P("### 3b 全部 %d 種組合挑出的前 5 名（封存期以前）與封存期考試" % len(G))
    P("")
    P("| 排名 | 規則 | 挑選期筆數 | 挑選期平均每筆 | 每天下界 | 封存期筆數 | 封存期勝率 | 封存期勝率下界 | 封存期平均 |")
    P("|---|---|---|---|---|---|---|---|---|")
    for k, (R, s) in enumerate(ok[:5], 1):
        h = stat(run_rule(ho, R, Ds_pos)) if k <= 3 else None
        P("| %d | %s | %d | %+.2f%% | %+.2f%% | %s | %s | %s | %s |" % (k, rname(R), s["n"], s["avg"] * 100, s["lbd"] * 100,
          h["n"] if h else "（沒考）", ("%.0f%%" % (h["win"] * 100)) if h and h["n"] else "-", ("%.0f%%" % (h["wlb"] * 100)) if h and h["n"] else "-",
          ("%+.2f%%" % (h["avg"] * 100)) if h and h["n"] >= 2 else "-"))
        print("CAP P3T #%d %s pre_n=%d pre_avg=%.4f pre_lb=%.4f ho=%s" % (k, rname(R), s["n"], s["avg"], s["lb"], ("n=%d avg=%.4f win=%.2f" % (h["n"], h["avg"], h["win"])) if h else "-"))
    sb = stat(run_rule(pre, base, Ds_pos)); hb = stat(run_rule(ho, base, Ds_pos))
    P("| 現行 | %s | %d | %+.2f%% | %+.2f%% | %d | %.0f%% | %.0f%% | %+.2f%% |" % (rname(base), sb["n"], sb["avg"] * 100, sb["lbd"] * 100, hb["n"], hb["win"] * 100, hb["wlb"] * 100, hb["avg"] * 100))
    print("CAP P3T base pre_n=%d pre_avg=%.4f ho_n=%d ho_avg=%.4f ho_win=%.2f" % (sb["n"], sb["avg"], hb["n"], hb["avg"], hb["win"]))
    P("")
    neg = sum(1 for _, s in ok if s["lbd"] <= 0)
    P("- 至少 30 筆的組合 %d 種裡，每天報酬下界 ≤ 0（不能確定賺錢）的有 %d 種。" % (len(ok), neg))
    P("")


def analyze():
    with gzip.open(DATA, "rt", encoding="utf-8") as f:
        J = json.load(f)
    lines = []
    def P(s): lines.append(s)
    m_ = J["meta"]
    P("# 同一筆錢：短線／波段 vs 0050（研究報告）")
    P("")
    P('> **執行長審核結論（2026-12-20）**：C 波段的長期數字為「未確認」（股票池幾乎只有現存股票、個股價格可能沒還原減資），不能對外引用，也不能據此調整規則。另外三點註記：A 用的 DEFAULT_POLICY 查不到是用哪段資料定的；封存期已經看過兩次（第一次執行後才改成 DEFAULT_POLICY）；這次上市處置股的歷史資料抓不到。')
    P("")
    P("資料建立 %s；日K %s（%s ~ %s）；A 尾盤盤中資料從 %s 開始；封存線 %s。" % (J["built"], J["rng"], J["dates"][0], J["dates"][-1], J.get("a_from"), J["holdout"]))
    P("股票池 %d 檔，期間下市或停止交易 %d 檔中取得 %d 檔（交易所補 %d）；60 分K 缺 %d/%d 個股票日；本週機制 %s。" % (
        m_["universe"], m_["gone"], m_["gone_got"], m_["gone_ex"], m_["dec_miss"], m_["dec_days"], m_.get("strategy")))
    P("")
    print("CAP META universe=%d gone=%d got=%d A=%d C=%d a_from=%s" % (m_["universe"], m_["gone"], m_["gone_got"], len(J["A"]), len(J["C"]), J.get("a_from")))
    X = prep(J)
    for fn in (part1, part2, part3):
        try:
            fn(J, X, P)
        except Exception:
            print("CAP ERR " + traceback.format_exc()[-800:])
    with open(REPORT, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print("CAP REPORT_BEGIN")
    print("\n".join(lines))
    print("CAP REPORT_END")


if __name__ == "__main__":
    if "--build" in sys.argv:
        build()
    if "--build" not in sys.argv or "--analyze" in sys.argv:
        analyze()

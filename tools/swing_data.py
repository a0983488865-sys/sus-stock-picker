# -*- coding: utf-8 -*-
"""波段研究第一關：把 research/swing/raw/ 的每日全市場行情組成「當時掛牌名單」的日K，算還原因子，並驗證。

還原方法（只用當天以前就公告的資訊，事件當天開盤前已知）：
- 官方公告（除權息 TWT49U／exDailyQ、減資 TWTAUU／revivt、面額變更 TWTB8U）有的日子：
  還原倍數 m＝公告的「前收盤價 ÷ 參考價」。
- 其他日子：參考價＝收盤 − 漲跌價差，m＝前一個有成交日的收盤 ÷ 參考價（平常 m＝1）。
- 兩者都沒有（「X 不比價」又不在公告裡）：m＝1，記為缺口。
總報酬指數 TR_t＝收盤_t × Π(到 t 為止的 m)。報酬一律用 TR 的比值（含息、還原減資、分割）。

用法：python tools/swing_data.py --gate1   寫 research/swing/gate1_report.md
"""
import os, sys, re, json, gzip, math, time, datetime, argparse
from collections import defaultdict, Counter

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RAW = os.path.join(HERE, "research", "swing", "raw")
D = datetime.date


def roc(s):
    s = str(s).strip()
    m = re.match(r"^(\d{2,3})年(\d{1,2})月(\d{1,2})日$", s) or re.match(r"^(\d{2,3})/(\d{1,2})/(\d{1,2})$", s) \
        or re.match(r"^(\d{3})(\d{2})(\d{2})$", s)
    if not m:
        return None
    return D(int(m.group(1)) + 1911, int(m.group(2)), int(m.group(3)))


def fnum(x):
    try:
        return float(str(x).replace(",", "").strip())
    except ValueError:
        return None


def tick(p):
    if p < 10: return 0.01
    if p < 50: return 0.05
    if p < 100: return 0.1
    if p < 500: return 0.5
    if p < 1000: return 1.0
    return 5.0


def limit_prices(ref, d):
    """當天漲停、跌停價（2015-06-01 起 10%，以前 7%）"""
    pct = 0.10 if d >= D(2015, 6, 1) else 0.07
    up = ref * (1 + pct); t = tick(up); up = math.floor(up / t + 1e-9) * t
    if tick(up) != t:
        t = tick(up); up = math.floor(ref * (1 + pct) / t + 1e-9) * t
    dn = ref * (1 - pct); t = tick(dn); dn = math.ceil(dn / t - 1e-9) * t
    return round(up, 2), round(dn, 2)


def load_events():
    """{(代號, 日期): (前收, 參考價, 種類)}"""
    ev = {}
    for fn in sorted(os.listdir(RAW)):
        if not fn.startswith("events_"):
            continue
        j = json.load(open(os.path.join(RAW, fn), encoding="utf-8"))
        spec = dict(tw_div=("資料日期", "股票代號", "除權息前收盤價", "除權息參考價"),
                    tw_cut=("恢復買賣日期", "股票代號", "停止買賣前收盤價格", "恢復買賣參考價"),
                    tw_par=("恢復買賣日期", "股票代號", "停止買賣前收盤價格", "恢復買賣參考價"),
                    two_div=("除權息日期", "代號", "除權息前收盤價", "除權息參考價"),
                    two_cut=("恢復買賣日期", "股票代號", "最後交易日之收盤價格", "減資恢復買賣開始日參考價格"))
        for k, (fd, fc, fp, fr) in spec.items():
            t = j.get(k) or {}
            f = [x.strip() for x in (t.get("fields") or [])]
            if not f or fd not in f:
                continue
            for r in t.get("data") or []:
                d = roc(r[f.index(fd)]); code = str(r[f.index(fc)]).strip()
                p, q = fnum(r[f.index(fp)]), fnum(r[f.index(fr)])
                if d and p and q and p > 0 and q > 0:
                    ev[(code, d)] = (p, q, k)
    return ev


def load(years=None):
    """回傳 dates（全部交易日）、S{代號: dict(mkt, d[], o[], h[], l[], c[], v[], ref[], m[], tr[], src[])}、meta"""
    files = sorted(f for f in os.listdir(RAW) if re.match(r"^\d{4}\.jsonl\.gz$", f))
    if years:
        files = [f for f in files if int(f[:4]) in years]
    dates, raw, names, missing = [], defaultdict(list), {}, []
    for fn in files:
        with gzip.open(os.path.join(RAW, fn), "rt", encoding="utf-8") as f:
            for ln in f:
                j = json.loads(ln)
                if "names" in j:
                    names.update(j["names"]); missing += j.get("missing") or []
                    continue
                d = D.fromisoformat(j["d"]); dates.append(d)
                if j.get("TWO") is None:
                    missing.append((j["d"], "TWO", "整天缺"))
                for mk in ("TW", "TWO"):
                    for r in j.get(mk) or []:
                        r = list(r) + [None] * (10 - len(r))
                        if len(r) < 8:
                            continue
                        for q in (1, 2, 3, 4):           # 櫃買舊資料沒成交時收盤寫 0.00
                            if r[q] is not None and r[q] <= 0:
                                r[q] = None
                        raw[r[0]].append((d, mk) + tuple(r[1:10]))
    alld = sorted(set(dates)); gi = {d: i for i, d in enumerate(alld)}
    # 公告日期剛好停市（颱風假等）：事件套到下一個交易日
    import bisect
    ev = {}
    for (code, d), v in load_events().items():
        k = bisect.bisect_left(alld, d)
        if k < len(alld) and (alld[k] - d).days <= 10:
            ev.setdefault((code, alld[k]), v)
    S, gaps, checks, rejected = {}, [], [], []
    for code, rows in raw.items():
        rows.sort()
        s = dict(mkt=[], d=[], o=[], h=[], l=[], c=[], v=[], ref=[], m=[], src=[], name=names.get(code, code))
        lastc, A, pend, lasti, plim = None, 1.0, None, -9, None
        for (d, mk, o, h, l, c, v, ref, flag, nu, nd) in rows:
            if s["d"] and s["d"][-1] == d:        # 同一天兩個市場都有（轉板當天），保留有成交的
                if c is None:
                    continue
                for k in ("mkt", "d", "o", "h", "l", "c", "v", "ref", "m", "src"):
                    s[k].pop()
            m, src = 1.0, ""
            e = ev.get((code, d))
            if e is None and pend is not None and c is not None:
                e = pend                          # 事件日當天沒成交：套用到下一個有成交的日子
            if c is None and e is not None:
                pend = e
            elif c is not None:
                pend = None
            if c is not None and lastc is not None:
                pm = lastc / ref if ref else None
                inband = lambda rf: rf and limit_prices(rf, d)[1] - 0.011 <= c <= limit_prices(rf, d)[0] + 0.011
                if e and not inband(e[1]) and e[2].endswith("div"):
                    # 公告的參考價和當天實際成交對不上（收盤超出用它算的漲跌停範圍），例如現金增資除權公告後沒照表交易：
                    # 不採用公告；用「收盤−漲跌」，或當天成交還在前收的漲跌停範圍內就當沒有事件，都不行才標斷點
                    rejected.append((code, d, e[2], lastc, e[1], c))
                    e = None
                    if pm is None and not inband(lastc):
                        m, src = lastc / c, "break"
                        gaps.append((code, d, mk, lastc, c))
                    elif pm is not None and abs(pm - 1) > 1e-6:
                        m, src = pm, "price"
                    else:
                        src = "rejected"
                elif e:
                    m, src = e[0] / e[1], e[2]
                    if pm is not None:
                        checks.append((code, d, e[2], m, pm))
                    elif plim and plim[0] == gi[d] - 1:
                        checks.append((code, d, e[2] + "／漲跌停中點", m, lastc / ((plim[1] + plim[2]) / 2)))
                elif src:
                    pass
                elif pm is None and abs(c / lastc - 1) > (0.10 if d >= D(2015, 6, 1) else 0.07) + 0.01:
                    # 參考價不明（X 不比價／停牌後恢復），公告裡也沒有，收盤又超過漲跌幅限制：多半是 2011 年以前沒有公告表的減資。
                    # 標成斷點：倍數設成讓還原價前後相等（假設價值不變），研究時回看期間含斷點的股票不選
                    m, src = lastc / c, "break"
                    gaps.append((code, d, mk, lastc, c))
                elif lasti != gi[d] - 1 and (pm is None or abs(pm - 1) <= 0.10):
                    # 前一個交易日沒成交：櫃買／證交所這時的參考價不一定是最後收盤（實測只有冷門股、差 1～2 檔），
                    # 也不在除權息／減資公告裡 → 視為沒有事件。差超過 10%（例如停牌分割、減資後恢復交易）仍當事件（src＝price）。
                    src = "notrade"
                elif pm is not None:
                    m = pm
                    if abs(pm - 1) > 1e-6:
                        src = "price"
                elif plim and plim[0] == gi[d] - 1:
                    # 櫃買：前一天公布的次日漲跌停價中點≈今天的參考價（tick 誤差約 ±0.5%，差不到 0.6% 視為沒事件）
                    est = (plim[1] + plim[2]) / 2
                    m = lastc / est
                    if abs(m - 1) < 0.006:
                        m, src = 1.0, "limits0"
                    else:
                        src = "limits"; ref = est
                else:
                    src = "gap"
                    gaps.append((code, d, mk, lastc, c))
            if c is not None and lastc is None and e:
                m, src = 1.0, e[2]
            plim = (gi[d], nu, nd) if (nu and nd and nu < 9000 and nd > 0.02) else None
            if c is not None:
                A *= m
                lastc = c
                lasti = gi[d]
            s["mkt"].append(mk); s["d"].append(d); s["o"].append(o); s["h"].append(h); s["l"].append(l); s["c"].append(c)
            s["v"].append(v); s["ref"].append(ref if not e else (e[1] if c is not None else ref)); s["m"].append(m); s["src"].append(src)
        # 總報酬指數
        A, tr = 1.0, []
        for c, m in zip(s["c"], s["m"]):
            if c is None:
                tr.append(None)
            else:
                A *= m; tr.append(c * A)
        s["tr"] = tr
        S[code] = s
    # 事件日以外、參考價需要從前收推算的日子：補 ref
    return alld, S, dict(names=names, missing=missing, events=ev, gaps=gaps, checks=checks, rejected=rejected)


def is_common(code):
    return bool(re.match(r"^[1-9]\d{3}$", code)) and not code.startswith("91")


# ===================================================================================== 第一關檢查
DELISTED_SAMPLE = [("2384", "勝華"), ("6702", "復興航空"), ("3662", "樂陞"), ("5346", "力晶"), ("2475", "華映"),
                   ("3519", "綠能"), ("2448", "晶電（併入富采）"), ("1337", "再生-KY"), ("2311", "日月光（換股成立日月光投控）"), ("8299", "群聯（對照：仍上市）")]
ACTION_SAMPLE = [("3073", D(2020, 1, 13), "減資"), ("3086", D(2020, 1, 13), "減資"), ("3557", D(2020, 1, 20), "減資"),
                 ("3682", D(2020, 1, 20), "減資"), ("8070", D(2020, 8, 17), "面額變更 10→1 元"), ("6531", D(2021, 10, 18), "面額變更"),
                 ("0050", D(2025, 6, 18), "分割 1 拆 4"), ("2330", None, "對照：配息"), ("5274", D(2020, 6, 4), "上櫃除息")]


# 上市、上櫃各種產業、有配股／減資／分割的公司都抽一些（名單在看結果之前寫好）
YAHOO_SAMPLE = ["2330", "2317", "2454", "2882", "1101", "2002", "2603", "2609", "3008", "2412", "1301", "2884",
                "8070", "6531", "3557", "5274", "8299", "6488", "3105", "5347", "6147", "4105", "3293", "8069", "5483", "1565"]


def gate1():
    dates, S, meta = load()
    out = []
    P = out.append
    P("# 波段研究 第一關：資料檢查報告\n")
    P("產生時間 %s；資料：證交所 MI_INDEX（全部不含權證）＋櫃買每日收盤行情（不含權證），每天一份，" % datetime.datetime.now().strftime("%Y-%m-%d %H:%M"))
    P("期間 %s ～ %s，共 %d 個交易日。程式：`tools/swing_fetch.py`（抓）、`tools/swing_data.py --gate1`（本報告）。\n" % (dates[0], dates[-1], len(dates)))
    # 1 每年天數與每天檔數
    P("## 1. 每年交易日與每天檔數（普通股，代號 1xxx～9xxx、排除 91xx 存託憑證）\n")
    P("| 年 | 交易日 | 上市每天檔數（中位數） | 上櫃每天檔數（中位數） | 上櫃整天缺 | 這年有交易的普通股 | 這年最後一次交易後就不再出現 |")
    P("|---|---|---|---|---|---|---|")
    byday = defaultdict(Counter)
    last_seen, first_seen = {}, {}
    for code, s in S.items():
        if not is_common(code):
            continue
        ds = [d for d, c in zip(s["d"], s["c"]) if c is not None]
        if not ds:
            continue
        first_seen[code], last_seen[code] = ds[0], ds[-1]
        for d, mk, c in zip(s["d"], s["mkt"], s["c"]):
            byday[d][mk] += 1
    miss_two = Counter(m[0][:4] for m in meta["missing"] if m[1] == "TWO" and m[2] == "整天缺")
    end = dates[-1]
    for y in sorted({d.year for d in dates}):
        dy = [d for d in dates if d.year == y]
        tw = sorted(byday[d]["TW"] for d in dy); two = sorted(byday[d]["TWO"] for d in dy)
        act = sum(1 for c in first_seen if first_seen[c].year <= y <= last_seen[c].year)
        gone = sum(1 for c in last_seen if last_seen[c].year == y and last_seen[c] < end - datetime.timedelta(days=20))
        P("| %d | %d | %d | %d | %d | %d | %d |" % (y, len(dy), tw[len(tw) // 2], two[len(two) // 2], miss_two.get(str(y), 0), act, gone))
    tot = len(first_seen); still = sum(1 for c in last_seen if last_seen[c] >= end - datetime.timedelta(days=20))
    P("\n普通股合計 %d 檔，其中最近 20 天內還有交易 %d 檔、之前就消失（下市、合併、轉成其他代號）%d 檔（%.0f%%）。\n" % (tot, still, tot - still, (tot - still) * 100 / tot))
    thin = [d for d in dates if byday[d]["TWO"] < 300 or byday[d]["TW"] < 500]
    if thin:
        P("上市 <500 或上櫃 <300 檔的日子 %d 天（多半是櫃買舊資料沒有）：%s ～ %s；例：%s\n" % (len(thin), thin[0], thin[-1], "、".join(str(d) for d in thin[:8])))
    now_miss = sorted({m[0] for m in meta["missing"] if m[2] == "整天缺"})
    hist = sorted({(m[0], m[1]) for m in meta["missing"] if m[2] != "整天缺"})
    dset = {str(d) for d in dates}
    P("抓取時曾失敗的日子 %d 個（之後都已補抓成功的不算缺）：%s。**目前仍缺**：櫃買整天缺 %d 天%s；上市整天缺 %d 天%s。\n" % (
        len(hist), "、".join("%s %s" % h for h in hist[:20]), len(now_miss), ("（" + "、".join(now_miss) + "）") if now_miss else "",
        sum(1 for h in hist if h[1] == "TW" and h[0] not in dset), ""))
    # 2 還原事件
    ev, checks, gaps = meta["events"], meta["checks"], meta["gaps"]
    P("## 2. 還原因子：官方公告 vs 由「收盤−漲跌」推算\n")
    kinds = Counter(k for (_, _, k) in ev.values())
    P("官方公告事件數：%s。\n" % "、".join("%s %d" % (k, n) for k, n in sorted(kinds.items())))
    srcs = Counter(src for s in S.values() for src in s["src"] if src and src != "notrade")
    P("實際用到的還原來源（日數）：%s。前一天沒成交、又不在公告裡的日子視為沒有事件（倍數 1）：%d 個股票日。\n" % ("、".join("%s %d" % (k, n) for k, n in srcs.most_common()), sum(1 for s in S.values() for x in s["src"] if x == "notrade")))
    ok = sum(1 for c in checks if abs(c[3] / c[4] - 1) < 0.005)
    P("兩種方法都有的事件日 %d 個，差距 <0.5%% 的 %d 個（%.1f%%）。差最多的 10 個：\n" % (len(checks), ok, ok * 100 / max(1, len(checks))))
    P("| 代號 | 日期 | 公告種類 | 公告倍數 | 推算倍數 |")
    P("|---|---|---|---|---|")
    for c in sorted(checks, key=lambda c: -abs(math.log(c[3] / c[4])))[:10]:
        P("| %s | %s | %s | %.4f | %.4f |" % (c[0], c[1], c[2], c[3], c[4]))
    rj = [r for r in meta["rejected"] if is_common(r[0])]
    P("公告的參考價和當天實際成交對不上（收盤超出用公告參考價算的漲跌停範圍）、改用成交資料判斷的除權息事件：普通股 %d 個。例：%s\n" % (
        len(rj), "、".join("%s %s（前收 %.2f、公告參考價 %.2f、收盤 %.2f）" % (r[0], r[1], r[3], r[4], r[5]) for r in rj[:8])))
    gc = [g for g in gaps if is_common(g[0])]
    P("\n**缺口**（X 不比價或沒有漲跌值、又不在官方公告裡，只能假設沒有除權息）：普通股 %d 個股票日。依年份：%s。" % (
        len(gc), "、".join("%s:%d" % kv for kv in sorted(Counter(str(g[1].year) for g in gc).items()))))
    brk = [(code, d) for code, s in S.items() if is_common(code) for d, src in zip(s["d"], s["src"]) if src == "break"]
    P("其中收盤超過漲跌幅限制、標成**斷點**（價值不變、研究時回看期間含斷點不選）%d 個；依年份：%s；例：%s\n" % (
        len(brk), "、".join("%s:%d" % kv for kv in sorted(Counter(str(b[1].year) for b in brk).items())),
        "、".join("%s %s" % (b[0], b[1]) for b in brk[:25])))
    # 3 跳動檢查：還原後單日漲跌超過漲跌幅限制
    P("## 3. 還原後還超過漲跌幅限制的日子（可能是沒還原到的事件）\n")
    jumps = []
    for code, s in S.items():
        if not is_common(code):
            continue
        prev, n = None, 0
        for d, c, tr, src in zip(s["d"], s["c"], s["tr"], s["src"]):
            if tr is None:
                continue
            n += 1
            if prev is not None and n > 6 and src != "break":
                lim = 0.10 if d >= D(2015, 6, 1) else 0.07
                r = tr / prev - 1
                if abs(r) > lim + 0.012:
                    jumps.append((code, d, r))
            prev = tr
    P("上市滿 6 個交易日後、還原後單日報酬超過限制＋1.2%%（tick 誤差）的股票日：%d 個（全部約 %d 個股票日）。" % (
        len(jumps), sum(sum(1 for c in s["c"] if c is not None) for k, s in S.items() if is_common(k))))
    P("依年份：%s。前 20 個：%s\n" % ("、".join("%s:%d" % kv for kv in sorted(Counter(str(j[1].year) for j in jumps).items())),
                                  "、".join("%s %s %+.1f%%" % (j[0], j[1], j[2] * 100) for j in sorted(jumps, key=lambda j: -abs(j[2]))[:20])))
    # 4 抽樣：下市股
    P("## 4. 抽樣：下市（或改代號）股票\n")
    P("| 代號 | 名稱 | 第一天 | 最後一天有成交 | 最後收盤 | 有成交天數 | 市場 |")
    P("|---|---|---|---|---|---|---|")
    for code, nm in DELISTED_SAMPLE:
        s = S.get(code)
        if not s:
            P("| %s | %s | 沒有資料 | | | | |" % (code, nm)); continue
        ds = [(d, c, mk) for d, c, mk in zip(s["d"], s["c"], s["mkt"]) if c is not None]
        P("| %s | %s | %s | %s | %.2f | %d | %s |" % (code, nm, ds[0][0], ds[-1][0], ds[-1][1], len(ds), "/".join(sorted(set(x[2] for x in ds)))))
    # 5 抽樣：減資、分割
    P("\n## 5. 抽樣：減資、面額變更、分割、除息（事件前後原始收盤 vs 還原報酬）\n")
    for code, d0, what in ACTION_SAMPLE:
        s = S.get(code)
        if not s:
            P("- %s %s：沒有資料" % (code, what)); continue
        if d0 is None:
            ix = [i for i, src in enumerate(s["src"]) if src.endswith("div")]
            if not ix:
                continue
            i = ix[-1]
        else:
            cand = [i for i, d in enumerate(s["d"]) if d >= d0 and s["c"][i] is not None]
            if not cand:
                P("- %s %s：事件後沒有成交" % (code, what)); continue
            i = cand[0]
        j = max(k for k in range(i) if s["c"][k] is not None) if any(s["c"][k] is not None for k in range(i)) else i
        P("- %s %s（%s）：前一個成交日 %s 收 %.2f → %s 收 %.2f（原始 %+.1f%%）；參考價 %s、還原倍數 %.4f（來源 %s）→ 還原後報酬 %+.2f%%" % (
            code, s["name"], what, s["d"][j], s["c"][j], s["d"][i], s["c"][i], (s["c"][i] / s["c"][j] - 1) * 100,
            s["ref"][i], s["m"][i], s["src"][i] or "平常日", (s["tr"][i] / s["tr"][j] - 1) * 100))
    # 6 0050 含息報酬 vs 外部（Yahoo 還原收盤）
    P("\n## 6. 0050 含息總報酬的交叉檢查\n")
    s = S.get("0050")
    yah = None
    try:
        sys.path.insert(0, HERE)
        from sus_model import fetch_0050_adj
        yah = fetch_0050_adj("20y")     # Yahoo 每日還原收盤（2009 起）
    except Exception as e:
        P("Yahoo 還原收盤抓不到（%s），略過外部比對。\n" % str(e)[:80])
    if s:
        pts = [(d, tr) for d, tr in zip(s["d"], s["tr"]) if tr]
        evs = [(d, m) for d, m, src in zip(s["d"], s["m"], s["src"]) if abs(m - 1) > 1e-6]
        P("0050 還原事件 %d 次（配息＋2025 分割）。各年含息報酬（本資料）%s：\n" % (len(evs), "vs Yahoo 還原收盤" if yah else ""))
        P("| 年 | 本資料 | Yahoo |")
        P("|---|---|---|")
        for y in sorted({d.year for d, _ in pts}):
            py = [x for x in pts if x[0].year == y]
            prev = [x for x in pts if x[0].year < y]
            a = prev[-1] if prev else py[0]
            r = py[-1][1] / a[1] - 1
            yr = ""
            if yah:
                ya = yah.get(a[0]); yb = yah.get(py[-1][0])
                yr = "%+.1f%%" % ((yb / ya - 1) * 100) if ya and yb else "-"
            P("| %d | %+.1f%% | %s |" % (y, r * 100, yr))
    # 7 個股含息總報酬 vs Yahoo 還原收盤（抽樣，2014 年起 Yahoo 的配息資料才比較完整）
    P("\n## 7. 抽樣個股：各年含息報酬 vs Yahoo 還原收盤（2014 起）\n")
    try:
        sys.path.insert(0, HERE)
        from sus_model import YAHOO, http_json
        tz = datetime.timezone(datetime.timedelta(hours=8))
        rows, diffs = [], []
        for code in YAHOO_SAMPLE:
            s = S.get(code)
            if not s:
                continue
            sym = "%s.%s" % (code, "TWO" if s["mkt"][-1] == "TWO" else "TW")
            url = YAHOO.replace("includeAdjustedClose=false", "includeAdjustedClose=true").format(h=1, sym=sym, rng="15y", itv="1d")
            try:
                res = http_json(url, tries=2)["chart"]["result"][0]
            except Exception:
                continue
            ya = {}
            for t, a in zip(res.get("timestamp") or [], ((res.get("indicators") or {}).get("adjclose") or [{}])[0].get("adjclose") or []):
                if a:
                    ya[datetime.datetime.fromtimestamp(t, tz=tz).date()] = a
            pts = [(d, tr) for d, tr in zip(s["d"], s["tr"]) if tr]
            for y in range(2014, dates[-1].year + 1):
                a = [x for x in pts if x[0].year < y]; b = [x for x in pts if x[0].year == y]
                if not a or not b or a[-1][0] not in ya or b[-1][0] not in ya:
                    continue
                r1 = b[-1][1] / a[-1][1] - 1; r2 = ya[b[-1][0]] / ya[a[-1][0]] - 1
                diffs.append(abs(r1 - r2)); rows.append((code, s["name"], y, r1, r2))
            time.sleep(1)
        n = len(diffs)
        if n:
            P("%d 檔、%d 個股票年；差距 <1 個百分點 %d 個（%.0f%%）、<3 個百分點 %d 個（%.0f%%）。差最多的 12 個：\n" % (
                len({r[0] for r in rows}), n, sum(d < 0.01 for d in diffs), sum(d < 0.01 for d in diffs) * 100 / n,
                sum(d < 0.03 for d in diffs), sum(d < 0.03 for d in diffs) * 100 / n))
            P("| 代號 | 名稱 | 年 | 本資料 | Yahoo |")
            P("|---|---|---|---|---|")
            for r in sorted(rows, key=lambda r: -abs(r[3] - r[4]))[:12]:
                P("| %s | %s | %d | %+.1f%% | %+.1f%% |" % (r[0], r[1], r[2], r[3] * 100, r[4] * 100))
    except Exception as e:
        P("Yahoo 比對失敗：%s" % str(e)[:100])
    open(os.path.join(HERE, "research", "swing", "gate1_report.md"), "w", encoding="utf-8").write("\n".join(out) + "\n")
    print("\n".join(out))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--gate1", action="store_true")
    a = ap.parse_args()
    if a.gate1:
        gate1()

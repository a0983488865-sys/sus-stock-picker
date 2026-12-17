"""模擬單帳本與漲停判斷的離線測試（不連網，網路呼叫全部換成假資料）。
執行：python tests/test_paper.py（改到 update_paper / merge_today / indicators 前後都要跑）"""
import os, sys, copy, datetime, importlib.util
HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("m", os.path.join(HERE, "..", "sus_model.py"))
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
m.log = lambda *a, **k: None
D = datetime.date
FAIL = []

def check(name, cond):
    print(("OK   " if cond else "FAIL ") + name)
    if not cond: FAIL.append(name)

def bar(d, o, h, l, c, v=1000000):
    return dict(d=d, o=o, h=h, l=l, c=c, v=v)

def fake_net(ledger, intraday, etf=None):
    def http_json(url, tries=3, wait=1.0):
        if url.endswith("paper.json"): return copy.deepcopy(ledger)
        if url.endswith("intraday.json"): return copy.deepcopy(intraday)
        raise RuntimeError("offline")
    def yahoo(sym, rng, itv):
        if etf is None: raise RuntimeError("offline")
        return etf, {}
    m.http_json = http_json; m._yahoo = yahoo
    m.fetch_history = lambda code, mkt_hint=None: (_ for _ in ()).throw(RuntimeError("offline"))

def new_ledger(orders):
    return dict(orders=orders, start="2026-12-09", mom_last="2026-12-09", mom_prev="2026-12-09", seeds=["ar_1214"])

# 1) 隔天中午延遲重跑「前一天」清單：intraday.json 已是今天的 → 前一天記的 AR 單不能被刪
m.BARS.clear()
m.BARS["6690"] = [bar(D(2026, 12, 11), 300, 310, 299, 309), bar(D(2026, 12, 14), 310, 340, 309, 327.5)]
ar = dict(d0="2026-12-14", d1="2026-12-14", code="6690", name="安碁資訊", ref=327.5, lim=None, sc=79, mode="AR", lock=True, st="filled", buy=327.5)
fake_net(new_ledger([ar]), dict(date="2026-12-15", picks=[], picks_r=[]))
led = m.update_paper([], D(2026, 12, 14))
check("延遲重跑前一天清單時保留前一天的 AR 單", any(o["code"] == "6690" and o["mode"] == "AR" for o in led["orders"]))

# 2) 同一天重跑、今天的盤中版還在 → A 單先刪再重記，不會重複
m.BARS["7767"] = [bar(D(2026, 12, 14), 70, 75.4, 69, 75.4), bar(D(2026, 12, 15), 76, 82.9, 75.9, 82.9)]
a_old = dict(d0="2026-12-15", d1="2026-12-15", code="7767", name="仁大資訊", ref=82.9, lim=None, sc=94, st="filled", buy=82.9, mode="A", lock=False)
intra = dict(date="2026-12-15", picks=[dict(code="7767", name="仁大資訊", c=82.9, s=94, lock=False)], picks_r=[])
fake_net(new_ledger([a_old]), intra)
led = m.update_paper([], D(2026, 12, 15))
check("同一天重跑 A 單不重複", sum(1 for o in led["orders"] if o["code"] == "7767" and o["mode"] == "A") == 1)

# 3) 隔天盤中碰到 +6% → 以 +6% 價位賣出結算
m.BARS["7767"].append(bar(D(2026, 12, 16), 83, 90, 82, 84))
fake_net(new_ledger([dict(a_old)]), dict(date="2026-12-16", picks=[], picks_r=[]))
led = m.update_paper([], D(2026, 12, 16))
o = next(o for o in led["orders"] if o["code"] == "7767")
tp = m.round_down_tick(82.9 * 1.06)
check("隔天盤中 +6%% 賣在 %s" % tp, o["st"] == "closed" and abs(o["sell"] - tp) < 1e-9 and o["how"].startswith("盤中"))

# 4) 0050 對照：延遲重跑時不能用到清單日期之後（今天盤中）的價格
etf = [bar(D(2026, 12, 9), 90, 91, 89, 90.0), bar(D(2026, 12, 14), 86, 87, 85, 86.0), bar(D(2026, 12, 15), 85, 86, 84, 85.0)]
fake_net(new_ledger([]), dict(date="2026-12-15", picks=[], picks_r=[]), etf)
led = m.update_paper([], D(2026, 12, 14))
check("0050 對照只到清單日期", led["etf"]["d1"] == "2026-12-14" and led["etf"]["p1"] == 86.0)

# 5) 除權息日：官方參考價低於昨收，收在真正漲停價也要算漲停
hist = [bar(D(2026, 7, 1) + datetime.timedelta(days=k), 100, 101, 99, 100.0) for k in range(80)]
snap = dict(code="9999", c=104.5, h=104.5, l=96, o=96, v=2000000, date=hist[-1]["d"] + datetime.timedelta(days=1), prev=95.0)
bars = m.merge_today([dict(b) for b in hist], snap)
I = m.indicators(bars, None)
check("除權息日收漲停 104.5（參考價 95）算漲停", I["limit_up"] and abs(I["pct"] - 10.0) < 0.01)
bars = m.merge_today([dict(b) for b in hist], dict(snap, prev=None))
check("沒有參考價時退回用昨收（不算漲停）", not m.indicators(bars, None)["limit_up"])

# 6) 即時行情並行抓：每一檔都要拿到；第一次失敗的批次要在補抓那輪拿回來
import tempfile, threading
base = {"%04d" % (1101 + k): dict(mkt="TW" if k % 2 else "TWO") for k in range(250)}
calls = {}; lock = threading.Lock()
def mis_json(url, tries=3, wait=1.0):
    q = url.split("ex_ch=")[1].split("&")[0]
    with lock:
        calls[q] = calls.get(q, 0) + 1; n = calls[q]
    if q.startswith("otc_1101") and n == 1:
        raise RuntimeError("timeout")
    rows = [dict(c=x.split("_")[1].split(".")[0], y="100", z="105", d="20261216", n="x", v="10", u="110", w="90", a="105.5_", b="105_") for x in q.split("|")]
    return dict(msgArray=rows)
m.http_json = mis_json; m.time.sleep = lambda s: None
live, ld = m.fetch_live(base)
check("即時行情並行抓到全部 250 檔（含補抓）", len(live) == 250 and ld == D(2026, 12, 16))
check("失敗的那一批有補抓", calls.get(next(k for k in calls if k.startswith("otc_1101"))) == 2)
n_calls = [0]
def mis_down(url, tries=3, wait=1.0):
    with lock: n_calls[0] += 1
    raise RuntimeError("證交所擋人")
m.http_json = mis_down
live, ld = m.fetch_live(base)
check("證交所大部分批次都失敗 → 不再補抓（只打第一輪 4 批）", n_calls[0] == 4 and not live)
m.LIVE_BUDGET = -1; n_calls[0] = 0
live, ld = m.fetch_live(base)
check("超過時間上限 → 一批都不再打", n_calls[0] == 0)
m.LIVE_BUDGET = 360

# 7) 產業分類每月快取：有快取就不再連網
m.CACHE_DIR = tempfile.mkdtemp()
m._fetch_industry = lambda: {"%04d" % k: "24" for k in range(1000, 2600)}
first = m.fetch_industry()
m._fetch_industry = lambda: (_ for _ in ()).throw(RuntimeError("不該連網"))
check("產業分類第二次讀本月快取", m.fetch_industry() == first and len(first) == 1600)

# 8) Yahoo 盤中缺前一個交易日（…12/14、12/16 盤中）：清單日期 12/15 要用證交所即時行情的昨收補上
yb = [bar(D(2026, 12, 11), 1, 1, 1, 37500.0), bar(D(2026, 12, 14), 1, 1, 1, 37028.2), bar(D(2026, 12, 16), 1, 1, 1, 36500.0)]
m._yahoo = lambda sym, rng, itv: ([dict(b) for b in yb], {})
m.http_json = lambda url, tries=3, wait=1.0: dict(msgArray=[dict(d="20261216", z="36500.0", y="36102.1")])
b_ = m.daily_upto("%5ETWII", "tse_t00.tw", D(2026, 12, 15), "加權指數")
check("缺 12/15 時用即時行情昨收補上", b_[-1]["d"] == D(2026, 12, 15) and b_[-1]["c"] == 36102.1 and len(b_) == 3)
m.http_json = lambda url, tries=3, wait=1.0: dict(msgArray=[dict(d="20261215", z="36102.1", y="37028.2")])
b_ = m.daily_upto("%5ETWII", "tse_t00.tw", D(2026, 12, 15), "加權指數")
check("即時行情就是 12/15 時用成交價補上", b_[-1]["d"] == D(2026, 12, 15) and b_[-1]["c"] == 36102.1)
m.http_json = lambda url, tries=3, wait=1.0: (_ for _ in ()).throw(RuntimeError("offline"))
b_ = m.daily_upto("%5ETWII", "tse_t00.tw", D(2026, 12, 14), "加權指數")
check("Yahoo 有那一天就不補、也不含之後的盤中K", b_[-1]["d"] == D(2026, 12, 14) and len(b_) == 2)

# 9) 做空研究冒煙測試：一路跌的股票，空頭時放空要賺錢
import io, contextlib, json as _json
days = [D(2026, 1, 1) + datetime.timedelta(days=k) for k in range(120)]
px = [100 * (0.97 ** k) for k in range(120)]
fb = [bar(d_, p_ * 1.01, p_ * 1.02, p_ * 0.99, round(p_, 2), 1000000) for d_, p_ in zip(days, px)]
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    m.research_short({"9999": ("測試", fb, [])}, days[70:110], {d_: "空頭" for d_ in days}, fb)
sj = _json.loads(next(l for l in buf.getvalue().splitlines() if l.startswith("SHORTJSON "))[10:])
k3 = next(k for k in sj if k.startswith("S3") and "5天" in k)
check("一路跌的股票：跌不停放空抱 5 天有賺", sj[k3]["空頭"]["r"] > 0 and sj[k3]["空頭"]["w"] == 100)

# 10) 處置剩餘天數扣掉休市日：處置到 2/12（五），2/8~2/11 休市 → 2/5（五）時只剩 1 個交易日（後天出關）
hist = [bar(D(2026, 12, 1) + datetime.timedelta(days=k), 100, 101, 99, 100.0) for k in range(70)]
I = m.indicators(hist, None)
disp = {"9999": dict(end=D(2027, 2, 12), times=1)}
m.HOLIDAYS.clear(); m.HOLIDAYS.update({D(2027, 2, 8), D(2027, 2, 9), D(2027, 2, 10), D(2027, 2, 11)})
e_ = m.evaluate("9999", "測試", I, disp, {"state": "多頭"}, D(2027, 2, 5))
check("春節休市時處置剩 1 個交易日", e_["disp"]["days_left"] == 1)
m.HOLIDAYS.clear()
e_ = m.evaluate("9999", "測試", I, disp, {"state": "多頭"}, D(2027, 2, 5))
check("沒有休市資料時退回只扣週末（剩 5 天）", e_["disp"]["days_left"] == 5)

# 11) S 做空試跑：空頭時記錄收跌停（沒一字鎖死）的股票；隔天跌到 -6% 回補；一字漲停順延
m.BARS.clear()
sb = [bar(D(2026, 12, 14), 100, 101, 99, 100.0), bar(D(2026, 12, 15), 98, 99, 90, 90.0)]
m.BARS["8888"] = [dict(b) for b in sb]
ev = [dict(code="8888", name="跌停股", score=0, verdict="避開", disp=None, I=dict(limit_down=True, h=99, l=90, c=90.0, v=5000000, date=D(2026, 12, 15)))]
fake_net(new_ledger([]), dict(date="2026-12-15", picks=[], picks_r=[]))
led = m.update_paper(ev, D(2026, 12, 15), "空頭")
so = [o for o in led["orders"] if o["mode"] == "S"]
check("空頭時記錄 1 筆做空", len(so) == 1 and so[0]["sell"] == 90.0)
led2 = m.update_paper(ev, D(2026, 12, 15), "震盪")
check("不是空頭不做空", not any(o["mode"] == "S" for o in led2["orders"]))
m.BARS["8888"].append(bar(D(2026, 12, 16), 88, 89, 83, 85.0))
fake_net(new_ledger(so), dict(date="2026-12-16", picks=[], picks_r=[]))
led = m.update_paper([], D(2026, 12, 16), "空頭")
o = next(o for o in led["orders"] if o["mode"] == "S")
tp = m.round_up_tick(90 * 0.94)
check("隔天盤中跌到 -6%% 在 %s 回補" % tp, o["st"] == "closed" and o["buy"] == tp and abs(o["ret"] - round((1 - tp / 90 - m.COST_SHORT) * 100, 2)) < 1e-9)
m.BARS["8888"] = [dict(b) for b in sb] + [bar(D(2026, 12, 16), 99, 99, 99, 99.0), bar(D(2026, 12, 17), 100, 104, 95, 97.0)]
fake_net(new_ledger([dict(so[0])]), dict(date="2026-12-17", picks=[], picks_r=[]))
led = m.update_paper([], D(2026, 12, 17), "空頭")
o = next(o for o in led["orders"] if o["mode"] == "S")
check("隔天一字漲停軋空 → 順延到再隔天開盤 100 回補（虧損）", o["st"] == "closed" and o["buy"] == 100 and o["ret"] < 0)

# 12) 每週自動優化（挑參數標準 v2）：只看確定買得到、扣成本後平均的按日分群下界；鎖漲停（買不到）的再好也不影響；policy 讀得到機制檔
tdays = [D(2025, 9, 1) + datetime.timedelta(days=k) for k in range(200)]   # 全部在封存線以前
def _v2_samples(locked_r=6.0, b_shift=0.0):
    out = []
    for k, d_ in enumerate(tdays):
        # A：50 分、確定買得到、扣成本後平均 −0.5%
        ra = 0.5 if k % 2 else -1.5
        out.append(dict(d=d_, state="多頭", sc=50, streak=1, nh=False, ld1=False, sure=True, r={0.04: ra, 0.06: ra, 0.08: ra}))
        # B：60 分、確定買得到：停利 4% 勝率最高（87.5%）但平均最低；停利 8% 勝率 75%、平均 +2.25%（最好）
        out.append(dict(d=d_, state="多頭", sc=60, streak=1, nh=False, ld1=False, sure=True,
                        r={0.04: (1.0 if k % 8 else -2.0) + b_shift, 0.06: (1.5 if k % 5 else -2.5) + b_shift, 0.08: (4.0 if k % 4 else -3.0) + b_shift}))
        # C、D：收盤鎖漲停（假設買得到，實際多半買不到）
        out.append(dict(d=d_, state="多頭", sc=70, streak=1, nh=True, ld1=False, sure=False, r={tp_: locked_r for tp_ in m.OPT_TPS}))
        out.append(dict(d=d_, state="多頭", sc=40, streak=2, nh=False, ld1=False, sure=False, r={tp_: 3.0 for tp_ in m.OPT_TPS}))
        out.append(dict(d=d_, state="震盪", sc=70, streak=1, nh=True, ld1=True, sure=bool(k % 2), r={0.04: -2.0, 0.06: -2.0, 0.08: -2.0}))
    return out
samp = _v2_samples()
_load_strategy0 = m.load_strategy   # 真的讀 STRAT_PATH（新的暫存檔，寫入前是空的）
m.STRAT_PATH = os.path.join(tempfile.mkdtemp(), "strategy.json")
_paused = m.OPT_WRITE_PAUSED
with contextlib.redirect_stdout(io.StringIO()):
    m.optimize_strategy(samp, tdays, write=True)
check("每週優化暫停寫入時，write=True 也不寫 strategy.json", bool(_paused) and not os.path.exists(m.STRAT_PATH))
_s0 = m.STRAT; m.STRAT = dict(updated="2026-12-16", period=["2025-12-18", "2026-12-15"], policy={}, stats={})
check("網站本週機制卡片標示暫停寫入", "暫停寫入" in m.strategy_html({"state": "多頭"}))
m.STRAT = _s0
m.OPT_WRITE_PAUSED = None   # 下面測寫入流程本身
with contextlib.redirect_stdout(io.StringIO()):
    out = m.optimize_strategy(samp, tdays, write=True)
m.OPT_WRITE_PAUSED = _paused
pb = out["policy"]["多頭"]; sb = out["stats"]["多頭"]
check("v2：多頭挑平均最好的（60 分以上、停利 8%），不是勝率最高的停利 4%", pb["on"] and pb["min_score"] == 55 and pb["tp"] == 0.08)
check("v2：主數字只算確定買得到的（200 筆、平均 +2.25%、下界 > 0）", sb["sure"]["n"] == 200 and abs(sb["sure"]["avg"] - 2.25) < 1e-9 and sb["sure"]["lb"] > 0 and out["crit"] == "v2")
check("v2：格子 9 組（分數 45／55／65 × 停利 4／6／8%）", len(m.opt_combos()) == 9 and all(P["max_streak"] == 3 and not P["need_high"] for P in m.opt_combos()))
check("震盪確定買得到的全部虧損 → 不出手", out["policy"]["震盪"]["on"] is False and "不出手" in out["stats"]["震盪"]["why"])
with contextlib.redirect_stdout(io.StringIO()):
    out_b = m.optimize_strategy(_v2_samples(locked_r=-10.0), tdays)
check("v2：鎖漲停（買不到）的樣本從 +6% 改成 −10%，挑到的參數和主數字完全一樣", out_b["policy"] == out["policy"] and out_b["stats"]["多頭"]["sure"] == sb["sure"])
with contextlib.redirect_stdout(io.StringIO()):
    out_c = m.optimize_strategy(_v2_samples(b_shift=-2.6), tdays)
check("v2：確定買得到的平均扣成本後不顯著大於 0 → 不出手（寧可少做）", out_c["policy"]["多頭"]["on"] is False)
m.STRAT = _load_strategy0()
check("policy() 讀到機制檔；空頭一律不買", m.policy("多頭")["min_score"] == 55 and m.policy("多頭")["tp"] == 0.08 and not m.policy("震盪")["on"] and not m.policy("空頭")["on"])
html_ = m.strategy_html({"state": "多頭"})
check("本週機制卡片（v2）：主數字是確定買得到的平均和下界，假設買得到只當參考", "保守下界" in html_ and "確定買得到 200 筆" in html_ and "參考：假設收盤鎖漲停也買得到" in html_)
hist = [bar(D(2026, 7, 1) + datetime.timedelta(days=k), 100, 101, 99, 100.0 + k * 0.2) for k in range(80)]
hist.append(bar(hist[-1]["d"] + datetime.timedelta(days=1), 117, 127.5, 116, 127.5, 5000000))
I = m.indicators(hist, None)
e_ = m.evaluate("9999", "測試", I, {}, {"state": "震盪"}, I["date"])
check("震盪不出手時不列買進候選、也不進減量名單", e_["verdict"] != "買進候選" and not m.mark_reduce([e_], {"state": "震盪"}))
m.STRAT = {}
e_ = m.evaluate("9999", "測試", I, {}, {"state": "震盪"}, I["date"])
check("沒有機制檔時維持舊規則（74 分漲停股在震盪進減量名單）", e_["score"] >= 45 and bool(m.mark_reduce([e_], {"state": "震盪"})))

# 12b) opt_select v2 的規則：樣本門檻、明顯更好才換、現行參數當基準、平手才看假設買得到、下界 > 0 才出手
check("t 分位數：自由度 19 → 1.729、很大 → 1.645", abs(m.t_q(19) - 1.729) < 0.002 and abs(m.t_q(100000) - 1.645) < 0.001 and m.t_q(0) == float("inf"))
_cd = [D(2025, 10, 1) + datetime.timedelta(days=k) for k in range(10)]
_cs = m.clus_stats([dict(d=d, v=(1.0 if k % 2 else -1.0)) for k, d in enumerate(_cd) for _ in range(3)], lambda x: x["v"])
_iid = 1.0 * (30 / 29) ** 0.5 / 30 ** 0.5
check("按日分群：同一天 3 筆一起漲跌 → 標準誤比當成 30 筆獨立的大（約 √3 倍）", _cs["n"] == 30 and _cs["days"] == 10 and _cs["se"] > 1.6 * _iid)
_noise = [2.0, -1.0, 1.0, -2.0, 0.5, -0.5, 1.5, -1.5]
_od = [D(2025, 10, 1) + datetime.timedelta(days=k) for k in range(100)]
def _rows(n=100, shift=0.0, locked=False, days=None):
    out = []
    for k in range(n):
        z = _noise[k % 8]
        d_ = (days or _od)[k % len(days or _od)]
        out.append(dict(d=d_, state="多頭", sc=60, streak=1, nh=False, ld1=False, sure=True,
                        r={0.06: 0.5 + z + shift, 0.08: 0.7 + z + shift, 0.04: 0.9 + z + shift}))
        if locked:   # 50 分、鎖漲停：只在 45 分門檻裡，讓「假設買得到」的下界變差
            out.append(dict(d=d_, state="多頭", sc=50, streak=1, nh=False, ld1=False, sure=False, r={tp_: -9.0 for tp_ in m.OPT_TPS}))
    return out
_C = m.opt_combos(); _DF = dict(m.DEFAULT_POLICY)
c1, s1, a1, w1, k1 = m.opt_select(_rows(), [], _C, _DF)
check("v2：新組合（停利 4%）下界比預設高 0.4 個百分點（≥0.3）→ 換", c1["on"] and c1["tp"] == 0.04 and c1["min_score"] == 45 and "明顯更好" in w1)
c2, s2, a2, w2, k2 = m.opt_select(_rows(), [], _C, dict(_DF, tp=0.08))
check("v2：現行參數（停利 8%）比預設好 0.2，新組合只比現行好 0.2（<0.3）→ 維持現行（穩定）", c2["on"] and c2["tp"] == 0.08 and "現行" in w2)
c3, s3, a3, w3, k3 = m.opt_select(_rows(locked=True), [], _C, _DF)
check("v2：45 分和 55 分的確定買得到成績平手 → 才看假設買得到（45 分多了虧損的鎖漲停單）→ 選 55 分", c3["tp"] == 0.04 and c3["min_score"] == 55)
check("v2：沒有平手要分時，選比較接近書上預設的（45 分）", c1["min_score"] == 45)
c4, s4, a4, w4, k4 = m.opt_select(_rows(shift=-1.0), [], _C, _DF)
check("v2：最好的一組下界 ≤ 0 → 不出手", not c4["on"] and "不出手" in w4)
c5, s5, a5, w5, k5 = m.opt_select(_rows(n=25), [], _C, _DF)
check("v2：確定買得到只有 25 筆（<30）→ 樣本不足、不出手", not c5["on"] and "樣本不足" in w5 and not k5)
c6, s6, a6, w6, k6 = m.opt_select(_rows(n=40, days=_od[:10]), [], _C, _DF)
check("v2：40 筆但只分布在 10 天（<20）→ 樣本不足、不出手", not c6["on"] and "樣本不足" in w6)
c7, s7, a7, w7, k7 = m.opt_select(_rows()[:60], _rows()[60:], _C, _DF)
check("v2：挑選期＋驗證期合併算（分開傳結果一樣）", c7 == c1 and s7 == s1)
def _rows_tie():
    out = []
    for k in range(100):
        z = _noise[k % 8]; d_ = _od[k]
        out.append(dict(d=d_, state="多頭", sc=60, streak=1, nh=False, ld1=False, sure=True, r={0.06: 0.5 + z, 0.08: 0.82 + z, 0.04: 0.78 + z}))
        out.append(dict(d=d_, state="多頭", sc=60, streak=1, nh=False, ld1=False, sure=False, r={0.04: 5.0, 0.06: -5.0, 0.08: -5.0}))
    return out
c8, s8, a8, w8, k8 = m.opt_select(_rows_tie(), [], _C, _DF)
check("v2：停利 8% 比預設高 0.32（≥0.3）就要換；停利 4% 只高 0.28、假設買得到比較好也不能搶走（平手只在明顯更好的組合之間比）",
      c8["on"] and c8["tp"] == 0.08 and c8["min_score"] == 45 and "明顯更好" in w8)
check("t 分位數：自由度小時查表（1 → 6.314、雙邊 95% 自由度 2 → 4.303、30 → 1.697），31 以上用近似", m.t_q(1) == 6.314 and m.t_q(2, 1.96) == 4.303 and m.t_q(30) == 1.697 and abs(m.t_q(31) - 1.696) < 0.002)

# 13) 舊標準 v1 的遞迴自我修正（v2 不用，只留給 v1 對照）：連續高估 → 門檻變嚴；算準 → 放寬回預設；上下限
hi = [dict(expected=75, n=10, win=55)] * 3
m1 = m.meta_adjust({}, hi)
check("預期高估 20 個百分點 → 驗證門檻 55→60、換參數 2→3", m1["min_vwin"] == 60 and m1["switch"] == 3)
mx = {}
for _ in range(10): mx = m.meta_adjust(mx, hi)
check("一直高估也不超過上限 70%", mx["min_vwin"] == 70 and mx["switch"] == 6)
m2 = m.meta_adjust(mx, [dict(expected=65, n=10, win=64)] * 3)
check("算準了 → 往預設放寬一步", m2["min_vwin"] == 65 and m2["switch"] == 5)
check("真實結果不夠 → 用預設", m.meta_adjust({}, [dict(expected=70, n=2, win=0)])["min_vwin"] == 55)

# 14) 緊急煞車：最近 6 筆勝不到 3 筆 → 暫停；解除不依賴每週優化「寫入」新參數
m.HOLIDAYS.clear()
_P55 = dict(on=True, min_score=55, max_streak=3, need_high=False, tp=0.04)
m.STRAT = dict(updated="2026-12-01", policy={"多頭": dict(_P55)})
led = dict(orders=[dict(d0="2026-12-%02d" % (2 + k), mode="A", st="closed", ret=(2.0 if k < 2 else -1.0)) for k in range(6)], start="2026-12-01")
m.update_brake(led, D(2026, 12, 9))
check("多頭最近 6 筆只勝 2 筆 → 暫停（記下暫停時的參數）", "多頭" in led["pause"] and led["pause"]["多頭"]["policy"]["min_score"] == 55)
m.PAUSE.clear(); m.PAUSE.update(led["pause"])
check("暫停中 policy 不出手", not m.policy("多頭")["on"] and m.policy("震盪")["on"])
m.update_brake(led, D(2026, 12, 15))   # 12/10、11、14、15＝4 個交易日
check("暫停寫入期間（機制檔沒更新）：暫停 4 個交易日還在暫停", "多頭" in led["pause"])
m.update_brake(led, D(2026, 12, 16))   # 第 5 個交易日
check("暫停寫入期間（機制檔沒更新）：暫停滿 5 個交易日自動解除，記下解除日", "多頭" not in led["pause"] and led["brake_reset"]["多頭"] == "2026-12-16")
m.PAUSE.clear(); m.PAUSE.update(led["pause"])
check("解除後 policy 恢復出手", m.policy("多頭")["on"])
m.update_brake(led, D(2026, 12, 17))
check("解除後同一批虧損的單不會一解除就又觸發（要重新累積 6 筆）", "多頭" not in led["pause"])
led["orders"] += [dict(d0="2026-12-%02d" % (17 + k), mode="A", st="closed", ret=-1.0) for k in range(6)]
m.update_brake(led, D(2026, 12, 24))
check("解除後重新累積的 6 筆又很差 → 再暫停", "多頭" in led["pause"] and led["pause"]["多頭"]["since"] == "2026-12-24")
check("交易日：12/30（不含）~ 1/6 平常 5 天", m.trading_days_after("2026-12-30", "2027-01-06") == 5)
m.HOLIDAYS.add(D(2027, 1, 1))
check("交易日：1/1 休市不算 → 4 天", m.trading_days_after("2026-12-30", "2027-01-06") == 4)
m.HOLIDAYS.clear()
led2 = dict(orders=[dict(d0="2026-12-%02d" % (2 + k), mode="A", st="closed", ret=-1.0) for k in range(6)], start="2026-12-01")
m.STRAT = dict(updated="2026-12-01", policy={"多頭": dict(_P55)})
m.update_brake(led2, D(2026, 12, 9))
m.PAUSE.clear(); m.PAUSE.update(led2["pause"])
m.STRAT = dict(updated="2026-12-12", policy={"多頭": dict(_P55)})
check("每週優化只是重寫同一組參數 → 還在暫停（舊規則週五觸發、週六就解除，等於沒暫停）", not m.policy("多頭")["on"])
m.update_brake(led2, D(2026, 12, 14))
check("每週優化重寫同一組參數、暫停還沒滿 5 個交易日 → 帳本裡也還在暫停", "多頭" in led2["pause"])
m.STRAT = dict(updated="2026-12-12", policy={"多頭": dict(_P55, min_score=65)})
check("每週優化換了這種盤的參數 → 馬上恢復", m.policy("多頭")["on"])
m.update_brake(led2, D(2026, 12, 14))
check("換參數後帳本裡的暫停也清掉（新機制之後還沒有 6 筆）", "多頭" not in led2["pause"])
m.STRAT = dict(updated="2026-12-12", policy={})
m.PAUSE.clear(); m.PAUSE.update({"多頭": dict(since="2026-12-09", why="舊格式")})
check("舊格式的暫停（沒記參數）：照舊規則，機制檔更新日期在暫停之後就解除", m.policy("多頭")["on"])
m.STRAT = dict(updated="2026-12-01", policy={})
check("舊格式的暫停：機制檔沒更新 → 還在暫停", not m.policy("多頭")["on"])
led3 = dict(orders=[dict(d0="2026-12-%02d" % (2 + k), mode="A", st="closed", ret=-1.0) for k in range(6)], start="2026-12-01")
m.STRAT = dict(updated="2026-12-01", policy={"多頭": dict(_P55)})
m.update_brake(led3, D(2026, 12, 9))
m.STRAT = dict(updated="2026-12-12", policy={"多頭": dict(_P55, min_score=65)})   # 週六換參數 → 週一盤中就恢復出手
led3["orders"] += [dict(d0="2026-12-14", mode="A", st="closed", ret=-1.0)]
m.update_brake(led3, D(2026, 12, 14))
check("換參數解除時，解除日記成機制檔更新日（週六），週一新機制的單也算", led3["brake_reset"]["多頭"] == "2026-12-12" and "多頭" not in led3["pause"])
led3["orders"] += [dict(d0="2026-12-%02d" % (15 + k), mode="A", st="closed", ret=-1.0) for k in range(5)]
m.update_brake(led3, D(2026, 12, 21))
check("換參數後新機制的 6 筆（含週一那筆）都虧 → 再暫停", "多頭" in led3["pause"] and led3["pause"]["多頭"]["since"] == "2026-12-21")
_s0 = m.STRAT; m.STRAT = dict(updated="2026-12-16", period=["2025-12-18", "2026-12-15"], policy={}, stats={})
check("網站卡片：暫停中寫明滿 5 個交易日自動恢復", "暫停滿 5 個交易日" in m.strategy_html({"state": "多頭"}))
m.STRAT = _s0
m.PAUSE.clear(); m.STRAT = {}

# 14b) 每週檢討紀錄（forward）：同一天同一種盤只留最新一筆；既有資料也修好
fw0 = [dict(date="2026-12-16", state="多頭", expected=68.8), dict(date="2026-12-16", state="震盪", expected=86.0),
       dict(date="2026-12-16", state="多頭", expected=77.8), dict(date="2026-12-16", state="震盪", expected=88.2)]
dd_ = m.forward_dedupe(fw0)
check("forward 去重：同日同盤勢只留最新一筆", [(f["state"], f["expected"]) for f in dd_] == [("多頭", 77.8), ("震盪", 88.2)])
check("forward 加一筆：同日同盤勢的舊紀錄先拿掉", [(f["state"], f["expected"]) for f in m.forward_add(dd_, dict(date="2026-12-16", state="多頭", expected=80.0))] == [("震盪", 88.2), ("多頭", 80.0)])
import json as _json2
_sj = _json2.load(open(os.path.join(HERE, "..", "data", "strategy.json"), encoding="utf-8"))
for _k, _key in (("forward", ("date", "state")), ("short_hist", ("date",)), ("bear_forward", ("date", "name")), ("history", ("date", "state"))):
    _ks = [tuple(f.get(x) for x in _key) for f in (_sj.get(_k) or [])]
    check("data/strategy.json 的 %s 沒有同一天重複的紀錄" % _k, len(_ks) == len(set(_ks)))
check("data/strategy.json 的參數沒動（多頭 55／震盪 35／+4%、更新日 12/16）", _sj["updated"] == "2026-12-16" and _sj["policy"]["多頭"]["min_score"] == 55 and _sj["policy"]["震盪"]["min_score"] == 35)
_pre = D(2026, 6, 1)
_fs = [dict(d=_pre + datetime.timedelta(days=k), state="多頭", sc=60, streak=1, nh=False, ld1=False, sure=bool(k % 2), r={tp_: 1.0 for tp_ in m.OPT_TPS}) for k in range(20)]
_fdays = sorted(set(x["d"] for x in _fs))
_old = dict(updated=str(_pre), holdout_from=str(m.HOLDOUT_FROM), crit="v2", policy={"多頭": dict(_P55)}, stats={"多頭": {"sure": dict(n=50, win=60.0, avg=0.8, lb=0.1)}}, forward=list(fw0))
m.load_strategy = lambda: _old
with contextlib.redirect_stdout(io.StringIO()):
    of1 = m.optimize_strategy(_fs, _fdays)
_old2 = dict(_old, forward=of1["forward"])
m.load_strategy = lambda: _old2
with contextlib.redirect_stdout(io.StringIO()):
    of2 = m.optimize_strategy(_fs, _fdays)
_today = str(m.tw_now().date())
_rec = [f for f in of2["forward"] if f["date"] == _today and f["state"] == "多頭"]
check("每週優化同一天跑兩次：檢討紀錄同日同盤勢只有一筆，舊的重複也清掉", len(_rec) == 1 and len([f for f in of2["forward"] if f["date"] == "2026-12-16"]) == 2)
check("檢討紀錄記確定買得到的真實成績（之後 10 筆確定買得到、平均 +1%）", _rec[0]["n_sure"] == 10 and abs(_rec[0]["avg_sure"] - 1.0) < 1e-9 and _rec[0]["exp_avg"] == 0.8)
m.load_strategy = lambda: dict(_old, updated=_today)
with contextlib.redirect_stdout(io.StringIO()):
    of3 = m.optimize_strategy(_fs, _fdays)
check("上次更新就是今天（同一天重跑）→ 不另記一筆 0 筆的檢討", not any(f["date"] == _today for f in of3["forward"]))
m.load_strategy = lambda: {}

# 15) 保守估計：勝率一樣時樣本多的排前面；小樣本 100% 不會贏過大樣本 80%
check("同勝率樣本多的保守估計較高", m.wilson_lb(79, 2156) > m.wilson_lb(79, 1184))
check("10 筆勝 9 筆的保守估計低於 2000 筆 80%", m.wilson_lb(90, 10) < m.wilson_lb(80, 2000))

# 16) 通知文字：有標的才產生 NOTIFY；沒有、太晚、空頭 → NOTIFY_NONE
logs = []
m.log = lambda msg: logs.append(msg)
m.STRAT = dict(updated="2026-12-16", policy={"多頭": dict(on=True, min_score=55, max_streak=3, need_high=False, tp=0.04)}, stats={"多頭": {"train": {"win": 79.0}}})
pk = [dict(code="7767", name="仁大資訊", score=94, lu_lock=False, I=dict(c=82.9, prev=75.4)), dict(code="6614", name="資拓宏宇", score=86, lu_lock=True, I=dict(c=67.5, prev=61.4))]
m.notify_lines({"state": "多頭"}, pk, [], D(2026, 12, 16), "13:05", False)
txt = "\n".join(l for l in logs if l.startswith("NOTIFY "))
check("多頭有候選 → 產生通知，含股數、+4% 賣法、鎖死提醒", "7767 仁大資訊" in txt and "+4%" in txt and "可能買不到" in txt and "約 144 股" in txt)
logs.clear(); m.notify_lines({"state": "空頭"}, pk, [], D(2026, 12, 16), "13:05", False)
check("空頭 → 不通知", logs and logs[0].startswith("NOTIFY_NONE"))
logs.clear(); m.notify_lines({"state": "多頭"}, pk, [], D(2026, 12, 16), "13:40", True)
check("太晚 → 不通知", logs and logs[0].startswith("NOTIFY_NONE"))
logs.clear(); m.notify_lines({"state": "多頭"}, [], [], D(2026, 12, 16), "13:05", False)
check("沒有候選 → 不通知", logs and logs[0].startswith("NOTIFY_NONE"))
m.log = lambda *a, **k: None; m.STRAT = {}

# 長線觀察名單：月營收、毛利率、本益比、不追高都要符合
def LI(c, ma60, ret20=5.0, vol20=1e6, ma240=None):
    return dict(c=c, ma60=ma60, ret20=ret20, vol20=vol20, ma240=ma240)
evs = [dict(code="A1", name="好公司", I=LI(100, 95), disp=False),
       dict(code="A2", name="太貴", I=LI(100, 95), disp=False),
       dict(code="A3", name="追高", I=LI(130, 100), disp=False),
       dict(code="A4", name="虧損", I=LI(100, 95), disp=False),
       dict(code="A5", name="上櫃無本益比", I=LI(50, 48), disp=False)]
rv = lambda yoy, cum: dict(ym="11511", rev=1, yoy=yoy, cum=cum, ind="半導體業", name="")
F = dict(rev={k: rv(20, 30) for k in ("A1", "A2", "A3", "A4", "A5")},
         inc={"A1": dict(y="115", q=3, gm=45, om=20, op=1, eps=6), "A2": dict(y="115", q=3, gm=45, om=20, op=1, eps=3),
              "A3": dict(y="115", q=3, gm=45, om=20, op=1, eps=6), "A4": dict(y="115", q=3, gm=45, om=-5, op=-1, eps=-1),
              "A5": dict(y="115", q=3, gm=40, om=15, op=1, eps=3)},
         pe={"A1": dict(pe=15, dy=3, pb=2), "A2": dict(pe=30, dy=1, pb=5), "A3": dict(pe=15, dy=3, pb=2), "A4": dict(pe=None, dy=0, pb=1)})
hist = m.update_rev_hist({"A1": {"11509": 5.0, "11510": 8.0}}, F["rev"])
L_, nchk = m.long_screen(evs, F, hist)
codes = [x["code"] for x in L_]
check("長線名單：好公司入選、太貴／追高／虧損剔除", "A1" in codes and not {"A2", "A3", "A4"} & set(codes) and nchk == 5)
a5 = next((x for x in L_ if x["code"] == "A5"), None)
check("上櫃讀不到官方本益比 → 用今年 EPS 年化（50÷4 = 12.5 倍）並標註", a5 and a5["pe"] == 12.5 and a5["pe_est"])
a1 = next(x for x in L_ if x["code"] == "A1")
check("月營收連續年增 3 個月（9、10、11 月）", a1["stk"] == 3 and m.yoy_streak({"11511": 3, "11509": 2}, "11511") == 1)
check("18 倍價＝收盤÷本益比×18", a1["p18"] == 120.0)
html_ = m.long_html(L_, nchk, F)
evs2 = evs + [dict(code="2408", name="南亞科", I=LI(100, 95), disp=False)]
F["rev"]["2408"] = rv(80, 90); F["inc"]["2408"] = dict(y="115", q=3, gm=50, om=40, op=1, eps=10); F["pe"]["2408"] = dict(pe=8, dy=1, pb=1)
L2, _ = m.long_screen(evs2, F, hist)
check("記憶體股另列，不搶主名單第一名", L2[0]["code"] != "2408" and L2[-1]["code"] == "2408" and L2[-1]["cyc"])
check("記憶體另列區塊", "記憶體股 1 檔" in m.long_html(L2, 6, F))
check("長線名單網頁有表格和只看電子", "長線觀察名單" in html_ and "lelec" in html_ and "好公司" in html_)

# 做空試跑每週檢討
mk = lambda r: dict(mode="S", st="closed", ret=r)
check("S 少於 10 筆 → 繼續試跑", m.short_review(dict(orders=[mk(2)] * 5))["verdict"] == "watch")
check("S 20 筆勝率 75%、平均 +2% → 紙上達標（仍不自動出手）", m.short_review(dict(orders=[mk(3.3)] * 15 + [mk(-2)] * 5))["verdict"] == "ready")
check("S 12 筆勝率 33% → 停止", m.short_review(dict(orders=[mk(2)] * 4 + [mk(-3)] * 8))["verdict"] == "stop")
check("S 只算已結算的", m.short_review(dict(orders=[mk(2)] * 3 + [dict(mode="S", st="filled")] * 20))["n"] == 3)
_st = _json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "strategy_sample.json"), encoding="utf-8"))
m.STRAT = dict(_st, short=m.short_review(dict(orders=[mk(2)] * 4 + [mk(-3)] * 8)))
check("本週機制卡片的空頭列顯示做空試跑", "做空試跑（S 組" in m.strategy_html({"state": "空頭"}))
m.STRAT = {}
# 空頭實驗室：做多和做空用同一套標準比
import itertools as _it
D0 = D(2025, 11, 3)   # 整段要在封存期（holdout.HOLDOUT_FROM）以前
days_ = [D0 + datetime.timedelta(days=k) for k in range(200)]
cut_ = days_[150]
samp = [dict(d=d, state="空頭", sc=60, streak=1, nh=False, ld1=False, r={0.04: (3.0 if k % 3 else -2.0), 0.06: -1.0, 0.08: -1.0}) for k, d in enumerate(days_)]
srows = [dict(key="S9 測試做空", d=d, r=(-1.0 if k % 2 else 0.5)) for k, d in enumerate(days_)]
combos_ = [dict(zip(list(m.OPT_GRID), v)) for v in _it.product(*(m.OPT_GRID[k] for k in m.OPT_GRID))]
lab, fw_ = m.bear_lab(samp, srows, cut_, combos_, 55, {}, "2026-12-19")
check("空頭實驗室：做多（勝率 67%、+1.3%）排在虧錢的做空前面且過關", lab[0]["side"] == "做多" and lab[0]["pass"] and not lab[-1]["pass"])
old_ = dict(updated=str(days_[180]), bear_pick=dict(name="做空：S9 測試做空", side="做空", key="S9 測試做空", expected=60))
lab, fw_ = m.bear_lab(samp, srows, cut_, combos_, 55, old_, "2026-12-19")
check("空頭實驗室：上次第一名的事後檢討只算之後的日子", fw_ and fw_["n"] == 19)
m.STRAT = dict(_st, bear_lab=[{k: x[k] for k in ("name", "side", "train", "valid", "lb", "pass")} for x in lab], bear_pick=None)
check("本週機制卡片顯示空頭實驗室", "空頭實驗室" in m.strategy_html({"state": "空頭"}) and "做多：" in m.strategy_html({"state": "空頭"}))
m.STRAT = {}

# 融資、成交金額解析（證交所格式）
_u = []
def _fk(u, tries=3, wait=1.0, timeout=25):
    _u.append(u)
    if "MI_MARGN" in u: return {"tables": [{"data": [["融資(交易單位)", "1", "2", "3", "4", "5"], ["融資金額(仟元)", "1", "2", "3", "420,000,000", "410,000,000"]]}]}
    return {"data": [["115/12/16", "1", "650,000,000,000", "1", "36500", "1"]]}
m.http_json = _fk
_H = m.fetch_market_hist(D(2026, 12, 16), dict(margin={"2025-01-01": 1.0}, turnover={}))
check("融資餘額 4,100 億、成交金額 6,500 億、舊資料清掉、網址正確", _H["margin"] == {"2026-12-16": 4100.0} and _H["turnover"] == {"2026-12-16": 6500.0} and _u[1].endswith("date=20261201&response=json"))
# 轉多預警（第二版）：月線下至少 20 個交易日後站回月線才成立；融資只當參考
H_ = dict(margin={"2026-03-06": 6000.0, "2026-10-02": 6400.0, "2026-12-15": 4180.0},
          turnover={(D(2026, 1, 1) + datetime.timedelta(days=k)).isoformat(): (14000.0 if k < 200 else 6000.0) for k in range(349)})
up40 = [100.0 + k for k in range(40)]                       # 一路漲：都在月線上
def down_then(nd, tail):
    """先漲 40 天，再跌 nd 天（收在月線下），最後接 tail"""
    return up40 + [up40[-1] - 3 * (k + 1) for k in range(nd)] + tail
cl25 = down_then(25, [])
check("轉多預警：連續月線下天數算對（跌 25 天，前 2 天還在月線上 → 23 天）", m.below_above_runs(cl25) == (0, 23))
cl25u = down_then(25, [200.0, 201.0])
check("轉多預警：站回 2 天、之前月線下 23 天", m.below_above_runs(cl25u) == (2, 23))
T_ = m.turn_alert(dict(taiex=cl25[-1], taiex_ma20=sum(cl25[-20:]) / 20, taiex_closes=cl25), H_, D(2026, 12, 15))
check("轉多預警：月線下 25 天、還沒站回 → 準備中、未成立；融資照算", not T_["on"] and T_["below_run"] == 23 and abs(T_["m_dd"] + 34.7) < 0.2 and T_["washed"])
check("轉多預警卡片：準備中只差站回月線、融資只列參考", "只差站回月線" in m.turn_html(T_, "空頭") and "參考：融資" in m.turn_html(T_, "空頭"))
check("轉多預警：量縮比例算得出來", T_["tr"] is not None and T_["tr"] < 0.7)
T_ = m.turn_alert(dict(taiex=cl25u[-1], taiex_ma20=sum(cl25u[-20:]) / 20, taiex_closes=cl25u), H_, D(2026, 12, 15))
check("轉多預警：月線下 25 天後站回 → 成立", T_["on"] and "轉多預警成立" in m.turn_html(T_, "震盪"))
cl10u = down_then(10, [200.0])
T_ = m.turn_alert(dict(taiex=cl10u[-1], taiex_ma20=sum(cl10u[-20:]) / 20, taiex_closes=cl10u), H_, D(2026, 12, 15))
check("轉多預警：月線下只有 10 天就站回 → 不成立（融資洗清也一樣）", not T_["on"] and T_["washed"])
T_ = m.turn_alert(dict(taiex=cl25u[-1], taiex_ma20=sum(cl25u[-20:]) / 20, taiex_closes=cl25u), dict(margin={"2026-10-02": 6400.0, "2026-12-15": 6300.0}, turnover={}), D(2026, 12, 15))
check("轉多預警：融資沒洗清也成立（融資只當參考）", T_["on"] and not T_["washed"])
check("轉多預警：一年前的融資高點不算", not m.turn_alert(dict(taiex=39500, taiex_ma20=39024), dict(margin={"2025-06-01": 9000.0, "2026-12-15": 6000.0}, turnover={}), D(2026, 12, 15))["washed"])
check("轉多預警：沒有指數歷史就不成立", not m.turn_alert(dict(taiex=39500, taiex_ma20=39024), H_, D(2026, 12, 15))["on"])
# T 組：預警成立且非多頭 → 照多頭濾網記收漲停股，隔天結算
m.STRAT = dict(policy={"多頭": dict(on=True, min_score=55, max_streak=3, need_high=False, tp=0.04)})
def EV(code, sc, lu=True, streak=1, h=110, l=101, c=110):
    return dict(code=code, name="測" + code, score=sc, verdict="觀察", disp=None,
                I=dict(limit_up=lu, date=D(2026, 12, 17), lu_streak=streak, new_high_250=False, left_mountain=False, c=c, h=h, l=l, v=1e6))
evs = [EV("1111", 80), EV("2222", 50), EV("3333", 90, streak=5), EV("4444", 70, lu=False), EV("5555", 60, h=110, l=110)]
m.BARS.clear(); m.BARS["1111"] = [bar(D(2026, 12, 17), 101, 110, 101, 110)]
fake_net(new_ledger([]), dict(date="2026-12-17", picks=[], picks_r=[]))
led = m.update_paper(evs, D(2026, 12, 17), "空頭", turn_on=True)
T1 = [o for o in led["orders"] if o.get("mode") == "T"]
check("T 組只記符合多頭濾網的收漲停股（分數、連漲停、要收漲停）", sorted(o["code"] for o in T1) == ["1111", "5555"])
check("T 組一字鎖死記成未成交、停利用多頭 +4%", next(o for o in T1 if o["code"] == "5555")["st"] == "unfilled" and all(o["tp"] == 0.04 for o in T1))
led2 = m.update_paper(evs, D(2026, 12, 17), "多頭", turn_on=True)
check("模型已是多頭時 T 組不記", not any(o.get("mode") == "T" for o in led2["orders"]))
led3 = m.update_paper(evs, D(2026, 12, 17), "空頭", turn_on=False)
check("預警沒成立時 T 組不記", not any(o.get("mode") == "T" for o in led3["orders"]))
m.BARS["1111"].append(bar(D(2026, 12, 18), 111, 115, 108, 112))
o1 = dict(next(o for o in T1 if o["code"] == "1111"))
fake_net(new_ledger([o1]), dict(date="2026-12-18", picks=[], picks_r=[]))
led4 = m.update_paper([], D(2026, 12, 18), "空頭")
o1 = next(o for o in led4["orders"] if o["code"] == "1111")
check("T 組隔天碰到 +4%% 賣在 %s" % m.round_down_tick(110 * 1.04), o1["st"] == "closed" and abs(o1["sell"] - m.round_down_tick(110 * 1.04)) < 1e-9)
check("模擬單區顯示 T 組", "T 轉多預警試跑" in m.paper_html(led4))
m.STRAT = {}

# 8) 尾盤 13:25 漲停價掛買的成交規則（回測與模擬單共用）
prev = 50.0   # 漲停 55.0
check("收盤低於漲停：以收盤價成交", m.close_fill(prev, bar(D(2026, 12, 1), 52, 55, 51, 53.5)) == (True, False))
check("收盤鎖漲停（盤中打開過）：保守當作買不到", m.close_fill(prev, bar(D(2026, 12, 1), 52, 55, 51, 55)) == (False, True))
check("收盤鎖漲停（盤中打開過）：樂觀當作買得到", m.close_fill(prev, bar(D(2026, 12, 1), 52, 55, 51, 55), "opt") == (True, True))
check("一字漲停：樂觀也買不到", m.close_fill(prev, bar(D(2026, 12, 1), 55, 55, 55, 55), "opt") == (False, True))

# 9) 回測的 13:00 盤中K：只用 13:00 以前的 60 分 K，不含 13:00 那根和收盤競價
tz8 = datetime.timezone(datetime.timedelta(hours=8))
def ts(h, mi=0): return int(datetime.datetime(2026, 12, 1, h, mi, tzinfo=tz8).timestamp())
hours = [(9, 0), (10, 0), (11, 0), (12, 0), (13, 0), (13, 30)]
fake_q = dict(open=[50, 52, 54, 55, 55, 53], high=[52, 54, 55, 55, 55, 53], low=[49.5, 51, 53, 55, 52, 53], close=[52, 54, 55, 55, 53, 53], volume=[100, 200, 300, 400, 500, 0])
m.http_json = lambda url, tries=3, wait=1.0: dict(chart=dict(result=[dict(timestamp=[ts(*x) for x in hours], indicators=dict(quote=[fake_q]))]))
db = m.yahoo_decision_bars("9999.TW")[D(2026, 12, 1)]
check("13:00 盤中K＝9:00~12:59（收 55、量 1000、最低 49.5），沒偷看收盤的 53", (db["c"], db["v"], db["l"], db["h"]) == (55, 1000, 49.5, 55))

# 10) 模擬單：尾盤單收盤鎖漲停 → 標 qlu；主要成績和回測一樣假設買得到，另列「確定買得到」
m.BARS.clear()
m.BARS["7001"] = [bar(D(2026, 12, 14), 48, 50, 47, 50.0), bar(D(2026, 12, 15), 51, 55, 50.5, 55.0), bar(D(2026, 12, 16), 56, 58, 54, 57)]   # 收在漲停 55
m.BARS["7002"] = [bar(D(2026, 12, 14), 48, 50, 47, 50.0), bar(D(2026, 12, 15), 51, 55, 50.5, 53.0), bar(D(2026, 12, 16), 53, 54, 52, 53.5)]  # 盤中漲停、收 53
orders = [dict(d0="2026-12-15", d1="2026-12-15", code=c_, name=c_, ref=55, lim=None, sc=80, st="filled", buy=b_, mode="A", lock=False, tp=0.06)
          for c_, b_ in (("7001", 55.0), ("7002", 53.0))]
fake_net(new_ledger(orders), dict(date="2026-12-16", picks=[], picks_r=[]))
led = m.update_paper([], D(2026, 12, 16))
q1 = next(o for o in led["orders"] if o["code"] == "7001"); q2 = next(o for o in led["orders"] if o["code"] == "7002")
check("收盤鎖漲停的 A 單標 qlu，收盤打開的不標", q1.get("qlu") is True and q2.get("qlu") is False)
check("A 組主要成績兩筆都算（假設買得到，和回測同口徑）", led["summaryA"]["n"] == 2)
check("確定買得到只算收盤打開那筆", led["summarySure"]["A"]["n"] == 1 and abs(led["summarySure"]["A"]["avg"] - q2["ret"]) < 1e-9)
check("模擬單區同時列確定買得到的成績", "收盤鎖在漲停的，排隊多半買不到" in m.paper_html(led) and "只算確定買得到的" in m.paper_html(led))

# 11) 真實成交紀錄 data/real_fills.json：算出真實成交率（分收盤鎖漲停／沒鎖）
rf_path = os.path.join(tempfile.mkdtemp(), "real_fills.json")
with open(rf_path, "w", encoding="utf-8") as f:
    f.write('{"_說明": "x", "2026-12-15": {"7001": "沒成交", "7002": "成交", "9999": "看不懂"}}')
rf = m.load_real_fills(rf_path)
check("讀真實成交紀錄（略過說明和看不懂的值）", rf == {("2026-12-15", "7001"): False, ("2026-12-15", "7002"): True})
m.apply_real_fills(led, rf)
R = led["summaryReal"]
check("真實成交率：2 筆成交 1 筆；鎖漲停 1 筆成交 0 筆", (R["n"], R["filled"], R["nq"], R["filled_q"]) == (2, 1, 1, 0))
check("真的買到的那筆有算成績", R["closed"] == 1 and abs(R["avg"] - q2["ret"]) < 1e-9)
fake_net(new_ledger([dict(o) for o in led["orders"] if o["code"] in ("7001", "7002")]), dict(date="2026-12-16", picks=[], picks_r=[]))
m.REAL_FILLS_PATH = rf_path
led_r = m.update_paper([], D(2026, 12, 16))
check("真實紀錄說沒成交的，不算進主要成績", led_r["summaryA"]["n"] == 1 and next(o for o in led_r["orders"] if o["code"] == "7001")["real"] is False)
with open(rf_path, "w", encoding="utf-8") as f:
    f.write('{"2026-12-15": {"7002": "成交"}}')
m.apply_real_fills(led_r, m.load_real_fills(rf_path))
check("紀錄檔刪掉的那筆，帳本也清掉", "real" not in next(o for o in led_r["orders"] if o["code"] == "7001"))
# 緊急煞車：6 筆鎖漲停（qlu）的 A 單虧損也要能觸發
m.STRAT = dict(updated="2026-12-01", policy={})
bad = [dict(d0="2026-12-%02d" % (2 + k), code="80%02d" % k, name="x", mode="A", st="closed", ret=-3.0, qlu=True) for k in range(6)]
lb = dict(orders=bad, start="2026-12-01")
m.update_brake(lb, D(2026, 12, 10))
check("鎖漲停的 A 單連虧也會觸發緊急煞車", "多頭" in lb.get("pause", {}))
m.STRAT = {}
check("模擬單區顯示真實下單紀錄", "真實下單紀錄" in m.paper_html(led) and "real_fills.json" in m.paper_html(led))
check("沒有紀錄檔時是空的", m.load_real_fills(rf_path + ".none") == {})

# 12c) 每週自動優化 v2：確定買得到的單集中在少數幾天（40 筆只在 10 天）→ 樣本不足、不出手；舊格式（v1）的機制檔網站照舊顯示
m.STRAT_PATH = os.path.join(tempfile.mkdtemp(), "strategy.json")
m.load_strategy = lambda: {}
days = [D(2026, 1, 1) + datetime.timedelta(days=k) for k in range(100)]
smp = [dict(d=days[k % 100], state="多頭", sc=70, streak=1, nh=True, ld1=False, sure=(k % 10 == 0),
            r={tp_: (3.0 if k % 4 else -2.0) for tp_ in m.OPT_TPS}) for k in range(400)]
with contextlib.redirect_stdout(io.StringIO()):
    out = m.optimize_strategy(smp, days)
su = out["stats"]["多頭"]["sure"]
check("v2：確定買得到 40 筆但只在 10 天 → 樣本不足、不出手", not out["policy"]["多頭"]["on"] and su["n"] == 40 and su["days"] == 10 and "樣本不足" in out["stats"]["多頭"]["why"])
check("v2：假設買得到的樣本再多（400 筆）也只當參考", out["stats"]["多頭"]["assume"]["n"] == 400)
m.STRAT = dict(updated="2026-12-16", period=["2025-12-18", "2026-12-15"], valid_from="2026-10-20", policy={"多頭": dict(on=True, min_score=55, max_streak=3, need_high=False, tp=0.04)},
               stats={"多頭": dict(train=dict(n=1486, win=76.9, avg=2.19), valid=dict(n=9, win=77.8, avg=3.0), sure=dict(n=42, win=66.7, avg=0.75), why="舊標準")})
html_ = m.strategy_html({"state": "多頭"})
check("舊格式（v1）的機制檔：網站卡片照舊顯示兩種回測數字", "假設收盤鎖漲停也買得到" in html_ and "全期只算確定買得到的 42 筆" in html_)
m.STRAT = {}
# 13) 成本：手續費每筆最低 20 元、證交稅、每邊滑價；部位小時成本變高
check("12,000 元部位來回成本約 0.83%", abs(m.trade_cost(12000) - (40 / 12000 + 0.003 + 0.002)) < 1e-12)
check("6,000 元部位來回成本約 1.17%", abs(m.trade_cost(6000) - (40 / 6000 + 0.003 + 0.002)) < 1e-12)
check("大部位不受最低手續費影響（0.785%）", abs(m.trade_cost(1000000) - 0.00785) < 1e-12)
check("震盪減量（AR）用一半金額", m.pos_amount("AR") == 6000 and m.pos_amount("A") == 12000 and m.pos_amount("震盪") == 6000)

# 14) 隔天停利：最高價要超過停利價一檔才算賣到
e_ = 100.0   # +4% → 104.0，檔位 0.5
check("最高價剛好碰到停利價 → 收盤賣", m.sell_next(bar(D(2026, 12, 2), 101, 104.0, 100, 102), e_, 0.04) == (102, "收盤賣"))
check("最高價超過停利價一檔 → 停利價賣到", m.sell_next(bar(D(2026, 12, 2), 101, 104.5, 100, 102), e_, 0.04)[0] == 104.0)
check("開盤就超過 → 開盤價", m.sell_next(bar(D(2026, 12, 2), 105, 106, 103, 104), e_, 0.04) == (105, "開盤達標"))
check("開盤剛好等於停利價、盤中沒超過 → 收盤賣", m.sell_next(bar(D(2026, 12, 2), 104.0, 104.0, 102, 103), e_, 0.04) == (103, "收盤賣"))
m.BARS.clear()
m.BARS["7004"] = [bar(D(2026, 12, 14), 48, 50, 47, 50.0), bar(D(2026, 12, 15), 51, 55, 50.5, 53.0),
                  bar(D(2026, 12, 16), 47.7, 47.7, 47.7, 47.7), bar(D(2026, 12, 17), 46, 48, 45, 47)]   # 12/16 一字跌停
a7 = dict(d0="2026-12-15", d1="2026-12-15", code="7004", name="x", ref=53, lim=None, sc=80, st="filled", buy=53.0, mode="A", lock=False, tp=0.04)
fake_net(new_ledger([dict(a7)]), dict(date="2026-12-16", picks=[], picks_r=[]))
led = m.update_paper([], D(2026, 12, 16))
check("模擬單隔天一字跌停：當天不結算", next(o for o in led["orders"] if o["code"] == "7004")["st"] == "filled")
fake_net(new_ledger([dict(a7)]), dict(date="2026-12-17", picks=[], picks_r=[]))
led = m.update_paper([], D(2026, 12, 17))
o7 = next(o for o in led["orders"] if o["code"] == "7004")
check("模擬單一字跌停順延到隔天開盤賣", o7["st"] == "closed" and o7["sell"] == 46 and o7["d2"] == "2026-12-17")
m.BARS.clear()
m.BARS["7003"] = [bar(D(2026, 12, 14), 48, 50, 47, 50.0), bar(D(2026, 12, 15), 51, 55, 50.5, 53.0), bar(D(2026, 12, 16), 53, 55.0, 52, 54.0)]
ar_ = dict(d0="2026-12-15", d1="2026-12-15", code="7003", name="x", ref=53, lim=None, sc=80, st="filled", buy=53.0, mode="AR", lock=False, tp=0.04)
fake_net(new_ledger([ar_]), dict(date="2026-12-16", picks=[], picks_r=[]))
m.REAL_FILLS_PATH = rf_path + ".none"
led = m.update_paper([], D(2026, 12, 16))
o_ = next(o for o in led["orders"] if o["code"] == "7003")
# 停利 53×1.04=55.12 → 55.1（檔位 0.05），最高 55.0 沒到 → 收盤 54 賣；成本用 6,000 元部位
check("模擬單 AR：沒超過停利價收盤賣、扣 6,000 元部位的成本", o_["sell"] == 54.0 and abs(o_["ret"] - round((54 / 53 - 1 - m.trade_cost(6000)) * 100, 2)) < 1e-9)

# 15) 倖存者偏差：回測首日的掛牌清單、下市股用交易所月資料
_hj, _sl = m.http_json, m.time.sleep
def fake_hj(url, tries=3, wait=1.0, timeout=25):
    if "MI_INDEX" in url:
        rows = [["%04d" % (1101 + k), "上市%d" % k] + [""] * 14 for k in range(600)] + [["0050", "ETF"] + [""] * 14]
        return {"tables": [{"fields": ["指數"], "data": []}, {"fields": ["證券代號", "證券名稱"], "data": rows}]}
    if "afterTrading/otc" in url:
        return {"tables": [{"data": [["%04d" % (3101 + k), "上櫃%d" % k] for k in range(500)]}]}
    if "tradingStock" in url:   # 櫃買：成交張數；2026/02 以後沒資料（已下市）
        if "2026%2F01" in url:
            return {"tables": [{"data": [["115/01/05", "1,200", "36,000", "30.00", "31.00", "29.50", "30.50", "0.5", "800"],
                                          ["115/01/06", "0", "0", "--", "--", "--", "--", "0.00", "0"]]}]}
        return {"tables": [{"data": []}]}
    if "STOCK_DAY" in url:      # 證交所：成交股數
        return {"data": [["115/01/05", "350,000", "3,500,000", "10.00", "10.50", "9.90", "10.20", "+0.2", "100", ""]]} if "20260101" in url else {"data": []}
    raise AssertionError(url)
m.http_json = fake_hj; m.time.sleep = lambda s: None
lst = m.listed_on(D(2026, 1, 5))
check("掛牌清單：上市上櫃普通股都在、ETF 不算", lst["1101"] == ("TW", "上市0") and lst["3101"][0] == "TWO" and "0050" not in lst and len(lst) == 1100)
hb = m.exchange_history("3999", "TWO", D(2025, 12, 1), D(2026, 12, 16))
check("櫃買月資料：張數換成股數、沒成交的日子略過", len(hb) == 1 and hb[0]["v"] == 1200000 and hb[0]["c"] == 30.5 and hb[0]["d"] == D(2026, 1, 5))
hs = m.exchange_history("1999", "TW", D(2025, 12, 1), D(2026, 12, 16))
check("證交所月資料：成交股數照用", len(hs) == 1 and hs[0]["v"] == 350000 and hs[0]["o"] == 10.0)
def bad_hj(url, tries=3, wait=1.0, timeout=25):
    if "MI_INDEX" in url: return {"tables": [{"fields": ["證券代號"], "data": [["1101", "x"]]}]}
    return {"tables": []}
m.http_json = bad_hj
try:
    m.listed_on(D(2026, 1, 5)); ok_ = False
except RuntimeError:
    ok_ = True
check("掛牌清單不完整時報錯（不要只納入一部分）", ok_)
m.http_json, m.time.sleep = _hj, _sl

# ---- 計分板（只讀帳本做統計，不改模擬單規則）
lo_, hi_ = m.wilson_ci(8, 10)
check("Wilson 95%% 區間 8/10 ≈ 49.0~94.3（%s~%s）" % (lo_, hi_), abs(lo_ - 49.0) < 0.2 and abs(hi_ - 94.3) < 0.2 and m.wilson_ci(0, 0) == (0.0, 100.0))
def SO(code, mode, d0, d2, ret, **kw):
    return dict(dict(d0=d0, d1=d0, code=code, name=code, mode=mode, st="closed", buy=10, sell=10, d2=d2, ret=ret), **kw)
sb_orders = [SO("1", "A", "2026-12-10", "2026-12-11", 2.0, qlu=False),           # 確定買得到
             SO("2", "A", "2026-12-10", "2026-12-11", 5.0, qlu=True),            # 收盤鎖漲停 → 只進參考
             SO("3", "A", "2026-12-11", "2026-12-14", 3.0),                      # 還沒判斷 → 只進參考、算未確認
             SO("4", "A", "2026-12-11", "2026-12-14", -1.0, qlu=False, real=True), # 沒鎖、你記了有成交 → 確定
             SO("4b", "A", "2026-12-11", "2026-12-14", 6.0, qlu=True, real=True), # 鎖漲停但你記了有成交 → 只進參考、另外列
             SO("5", "A", "2026-12-11", "2026-12-14", 4.0, qlu=False, real=False), # 你記了沒成交 → 都不算
             dict(d0="2026-12-15", d1="2026-12-15", code="6", name="6", mode="A", st="filled", buy=10, qlu=False),  # 進行中不算
             SO("7", "B", "2026-12-10", "2026-12-11", 10.0), SO("8", "B", "2026-12-11", "2026-12-12", -20.0), SO("9", "B", "2026-12-11", "2026-12-12", 0.0)]
etf_sb = [bar(D(2026, 12, 9), 100, 100, 100, 100.0), bar(D(2026, 12, 11), 100, 100, 100, 110.0), bar(D(2026, 12, 12), 99, 99, 99, 99.0),
          bar(D(2026, 12, 15), 105, 105, 105, 104.5), bar(D(2026, 12, 16), 300, 300, 300, 300.0)]   # 12/16 在統計日之後，不能用到
SB = m.build_scoreboard(dict(orders=sb_orders, start="2026-12-09", updated="2026-12-15"), {}, {}, etf_sb, now="t")
GA = next(g for g in SB["groups"] if g["mode"] == "A"); GB = next(g for g in SB["groups"] if g["mode"] == "B")
check("計分板 A 主數字只算確定買得到的（2 筆、平均 +0.50%）", GA["main"]["n"] == 2 and abs(GA["main"]["avg"] - 0.5) < 1e-9 and GA["main"]["win"] == 1)
check("計分板 A 參考＝假設鎖漲停也買得到（5 筆，排除你記了沒成交的；鎖漲停但記了有成交的另外列）", GA["ref"]["n"] == 5 and GA["locked"] == 1 and GA["real_yes_locked"] == 1 and GA["unknown"] == 1 and GA["real_no"] == 1)
check("計分板 進行中的單不算", GA["open"] == 1)
check("計分板 累積＝同日平分、逐日複利（+10%，再 -10% → -1%），最大回落 10%", GB["main"]["cum"] == -1.0 and GB["main"]["mdd"] == 10.0)
check("計分板 同期 0050：選出日沒有K線時用前一天收盤、只到統計日（不用之後的價格）、回落用收盤算", GB["etf"]["start"] == "2026-12-09" and GB["etf"]["end"] == "2026-12-15" and GB["etf"]["ret"] == 4.5 and GB["etf"]["mdd"] == 10.0)
check("計分板 不足 20 筆標樣本不足、不判斷失準", GA["main"]["small"] and GA["cmp"]["flag"] in ("small", "none"))
many = [SO(str(100 + k), "A", "2026-12-%02d" % (1 + k % 20), "2026-12-%02d" % (2 + k % 20), 2.0 if k < 16 else -1.0, qlu=False) for k in range(25)]
SB2 = m.build_scoreboard(dict(orders=many, start="2026-12-01", updated="2026-12-22"), {"stats": {"多頭": {"sure": dict(n=40, win=95.0, avg=0.92)}}}, {}, [], now="t")
GA2 = SB2["groups"][0]; G2 = SB2["gate"]
check("計分板 n≥20、回測預期勝率在實際 Wilson 區間外 → 失準", GA2["cmp"]["flag"] == "off" and "勝率比回測差" in GA2["cmp"]["status"])
check("計分板 真錢門檻：25 筆、勝率 64% 過，平均 +0.92% 沒過（還差 0.08）", G2["items"][0]["ok"] and G2["items"][1]["ok"] and not G2["items"][2]["ok"]
      and "0.08" in G2["items"][2]["gap"] and not G2["passed"])
pg = m.scoreboard_page(SB)
check("計分板網頁可產生，標示確定買得到和樣本不足", "確定買得到" in pg and "樣本不足" in pg and "真錢門檻" in pg)

# A／AR 模擬單的停利用 13:00 盤中版當時的（intraday.json 的 state／tp），不是收盤後的大盤狀態（和通知、回測一致）
m.PAUSE.clear()
m.STRAT = dict(policy={"多頭": dict(on=True, min_score=55, max_streak=3, need_high=False, tp=0.08),
                       "震盪": dict(on=True, min_score=35, max_streak=3, need_high=False, tp=0.04)})
m.BARS["8101"] = [bar(D(2026, 12, 15), 50, 50, 50, 50.0), bar(D(2026, 12, 16), 52, 55, 52, 55.0)]
m.BARS["8102"] = [bar(D(2026, 12, 15), 40, 40, 40, 40.0), bar(D(2026, 12, 16), 41, 44, 41, 44.0)]
m.BARS["8103"] = [bar(D(2026, 12, 15), 30, 30, 30, 30.0), bar(D(2026, 12, 16), 33, 33, 33, 33.0)]   # 一字鎖死
pk = [dict(code="8101", name="x", c=55, s=80, lock=False), dict(code="8103", name="z", c=33, s=80, lock=True)]
pr = [dict(code="8102", name="y", c=44, s=70, lock=False)]
fake_net(new_ledger([]), dict(date="2026-12-16", state="多頭", tp=0.08, picks=pk, picks_r=pr))
led = m.update_paper([], D(2026, 12, 16), "震盪")   # 收盤後變成震盪（震盪停利 +4%）
new = [o for o in led["orders"] if o["d0"] == "2026-12-16" and o["mode"] in ("A", "AR")]
check("A／AR 停利沿用 13:00 盤中版的 +8%（收盤後大盤變震盪也不改）", len(new) == 3 and all(o["tp"] == 0.08 for o in new))
fake_net(new_ledger([]), dict(date="2026-12-16", state="多頭", picks=pk, picks_r=pr))
led = m.update_paper([], D(2026, 12, 16), "震盪")
check("盤中版只記了大盤狀態 → 用那個狀態的停利（多頭 +8%）", all(o["tp"] == 0.08 for o in led["orders"] if o["d0"] == "2026-12-16" and o["mode"] in ("A", "AR")))
fake_net(new_ledger([]), dict(date="2026-12-16", picks=pk, picks_r=pr))
led = m.update_paper([], D(2026, 12, 16), "震盪")
check("舊格式盤中版沒記 → 退回用收盤狀態（震盪 +4%）", all(o["tp"] == 0.04 for o in led["orders"] if o["d0"] == "2026-12-16" and o["mode"] in ("A", "AR")))
check("空頭時的盤中版停利照 policy_tp 用多頭的", m.intra_tp(dict(state="空頭"), "震盪") == 0.08)
m.BARS["8101"].append(bar(D(2026, 12, 17), 56, 60, 55, 57.0))
a8 = dict(d0="2026-12-16", d1="2026-12-16", code="8101", name="x", ref=55, lim=None, sc=80, st="filled", buy=55.0, mode="A", lock=False, tp=0.08)
fake_net(new_ledger([a8]), dict(date="2026-12-17", picks=[], picks_r=[]))
o = next(o for o in m.update_paper([], D(2026, 12, 17), "震盪")["orders"] if o["code"] == "8101")
check("隔天用記下的 +8%% 停利賣在 %s（不是震盪的 +4%%）" % m.round_down_tick(55 * 1.08), o["st"] == "closed" and abs(o["sell"] - m.round_down_tick(55 * 1.08)) < 1e-9)
m.STRAT = {}

# ---- 封存驗證期（holdout.py）：每週優化、滾動驗證、研究程式都不准用封存線以後的資料
import holdout as HO
HF = HO.HOLDOUT_FROM
check("封存線：sus_model 用的是 holdout.py 的同一條", m.HOLDOUT_FROM == HF)
check("封存線只能往後移、最後一筆紀錄就是現在的封存線", [x[1] for x in HO.HOLDOUT_LOG] == sorted(x[1] for x in HO.HOLDOUT_LOG) and HO.HOLDOUT_LOG[-1][1] == str(HF))
check("封存期至少已累積約 %d 個交易日才算數（封存線不能設在最近）" % HO.HOLDOUT_MIN_DAYS, (datetime.date.today() - HF).days >= HO.HOLDOUT_MIN_DAYS * 7 // 5)
_env = dict(os.environ)
os.environ["SUS_UNSEAL"] = "1"; os.environ["SUS_OPT_WRITE"] = "1"
check("寫入每週機制時就算設了 SUS_UNSEAL 也不打開封存期", not HO.unsealed())
os.environ.pop("SUS_OPT_WRITE")
check("只有驗收（SUS_UNSEAL=1、不寫入）才打開", HO.unsealed())
os.environ.clear(); os.environ.update(_env)
try:
    HO.assert_no_holdout([dict(d=HF)], "x"); _raised = False
except RuntimeError:
    _raised = True
check("挑參數防呆：樣本有封存期的日子就停下來", _raised)
# 每週優化：封存期的樣本再好也不能影響挑出來的參數和成績
m.load_strategy = lambda: {}
pre_days = [HF - datetime.timedelta(days=200 - k) for k in range(200)]
hold_ = [HF + datetime.timedelta(days=k) for k in range(60)]
base_ = [dict(d=pre_days[k % 200], state="多頭", sc=50, streak=1, nh=False, ld1=False, sure=(k % 5 == 0),
              r={0.04: (2.0 if k % 4 else -2.0), 0.06: (2.0 if k % 4 else -2.0), 0.08: (2.2 if k % 4 else -1.8)}) for k in range(600)]
leak_ = [dict(d=hold_[k % 60], state="多頭", sc=70, streak=1, nh=True, ld1=False, sure=True,
              r={tp_: (9.0 if tp_ == 0.08 else -5.0) for tp_ in m.OPT_TPS}) for k in range(600)]
with contextlib.redirect_stdout(io.StringIO()):
    o1 = m.optimize_strategy(base_, pre_days)
    o2 = m.optimize_strategy(base_ + leak_, pre_days + hold_)
check("每週優化：加了封存期的樣本，挑到的參數和成績完全一樣", o1["policy"] == o2["policy"] and o1["stats"] == o2["stats"] and o1["monthly"] == o2["monthly"])
check("每週優化：期間和驗證期都在封存線以前，並記下封存線", o2["period"][1] < str(HF) and o2["valid_from"] < str(HF) and o2["holdout_from"] == str(HF))
check("v2：停利 8% 只比預設好 0.2 個百分點（<0.3）→ 用預設參數出手", o1["policy"]["多頭"]["on"] and o1["policy"]["多頭"]["tp"] == 0.06 and "預設" in o1["stats"]["多頭"]["why"])
m.load_strategy = lambda: dict(updated=str(HF + datetime.timedelta(days=5)), policy={"多頭": dict(on=True, min_score=45, max_streak=3, need_high=False, tp=0.06)}, forward=[])
with contextlib.redirect_stdout(io.StringIO()):
    o3 = m.optimize_strategy(base_ + leak_, pre_days + hold_)
check("上次更新已在封存期 → 不做「之後真實」檢討（不偷看封存期）", o3["forward"] == [])
_oldP = dict(on=True, min_score=45, max_streak=3, need_high=False, tp=0.08)
m.load_strategy = lambda: dict(updated="2026-12-16", policy={"多頭": dict(_oldP)}, meta=dict(min_vwin=70, switch=6.0), forward=[])
with contextlib.redirect_stdout(io.StringIO()):
    o4 = m.optimize_strategy(base_, pre_days)
check("上次機制沒用同一條封存線挑 → 不沿用它的參數（現行參數用預設），門檻用 v2 的固定值", o4["policy"] == o1["policy"] and o4["meta"]["crit"] == "v2")
m.load_strategy = lambda: dict({k: v for k, v in o1.items() if k != "crit"}, policy={"多頭": dict(_oldP)})
with contextlib.redirect_stdout(io.StringIO()):
    o4b = m.optimize_strategy(base_, pre_days)
check("上次機制是舊標準 v1 挑的（同一條封存線）→ 也不沿用它的參數", o4b["policy"] == o1["policy"])
m.load_strategy = lambda: dict(o1, policy={"多頭": dict(_oldP)})
with contextlib.redirect_stdout(io.StringIO()):
    o5 = m.optimize_strategy(base_, pre_days)
check("上次機制是同一條封存線、v2 挑的 → 現行參數（停利 8%）比預設好、新組合沒有明顯更好 → 維持現行", o5["policy"]["多頭"]["tp"] == 0.08 and o5["policy"]["多頭"]["on"] and "現行" in o5["stats"]["多頭"]["why"])
# 滾動驗證：每一段只用之前的資料挑參數；改掉未來的樣本，不影響之前每一段挑到的參數（新舊標準都一樣）
wd = [HF - datetime.timedelta(days=400 - k) for k in range(400)]
def _ws(seed, locked=0.0):
    out = []
    for k, d in enumerate(wd):
        for j in range(4):
            good = (k * 7 + j * 3 + seed * (k > 300)) % 5 != 0
            out.append(dict(d=d, state="多頭" if k % 3 else "震盪", sc=40 + (j * 10), streak=1 + j % 3, nh=bool(j % 2), ld1=False, sure=(j % 2 == 1),
                            r={0.04: (1.5 if good else -2.5) + (locked if j % 2 == 0 else 0.0), 0.06: (2.0 if good and j % 2 else -3.0) + (locked if j % 2 == 0 else 0.0),
                               0.08: (3.0 if good and k < 200 else -4.0) + (locked if j % 2 == 0 else 0.0)}))
    return out
fA, tA = m.walk_forward(_ws(0), wd)
fB, tB = m.walk_forward(_ws(1), wd)
first_change = 300
eq_prefix = [a["policy"] == b["policy"] for a, b in zip(fA, fB) if a["start"] <= str(wd[first_change])]
check("滾動驗證（v2）：第 %d 天以後的資料不同，之前每一段的參數完全一樣（%d 段）" % (first_change, len(eq_prefix)), eq_prefix and all(eq_prefix))
fA1, tA1 = m.walk_forward(_ws(0), wd, crit="v1")
fB1, tB1 = m.walk_forward(_ws(1), wd, crit="v1")
eq_prefix1 = [a["policy"] == b["policy"] for a, b in zip(fA1, fB1) if a["start"] <= str(wd[first_change])]
check("滾動驗證（v1 對照）：第 %d 天以後的資料不同，之前每一段的參數完全一樣" % first_change, eq_prefix1 and all(eq_prefix1))
check("滾動驗證：每段挑參數的最後一天都早於該段第一天（空 1 天）", all(f["train"][1] < f["start"] and wd.index(datetime.date.fromisoformat(f["start"])) - wd.index(datetime.date.fromisoformat(f["train"][1])) == 1 + m.WF_EMBARGO for f in fA))
check("滾動驗證：樣本外的單都落在自己那一段、而且在第一段開始之後", tA and all(t["d"] >= datetime.date.fromisoformat(fA[0]["start"]) for t in tA))
check("滾動驗證（v2）：每段只用 9 組格子裡的參數、出手時下界 > 0", all((not f["policy"][st]["on"]) or (f["policy"][st]["sure_lb"] > 0 and f["policy"][st]["min_score"] in (45, 55, 65)) for f in fA for st in ("多頭", "震盪")))
fL, tL = m.walk_forward(_ws(0, locked=-20.0), wd)
check("滾動驗證（v2）：鎖漲停（買不到）的樣本報酬改掉，每段挑到的參數完全一樣", [f["policy"] for f in fL] == [f["policy"] for f in fA])
try:
    m.walk_forward(_ws(0), wd + [HF]); _raised = False
except RuntimeError:
    _raised = True
check("滾動驗證：日期含封存期就停下來", _raised)
S_ = m.wf_stats([dict(d=wd[0], r=2.0), dict(d=wd[0], r=-1.0), dict(d=wd[1], r=1.0)])
check("滾動驗證成績：平均、Wilson 下界、同日平分複利", S_["n"] == 3 and abs(S_["avg"] - 0.67) < 0.01 and S_["lb"] == m.wilson_lb(200 / 3, 3) and abs(S_["cum"] - round(((1.005) * 1.01 - 1) * 100, 1)) < 1e-9)
check("每天最多 3 檔：同一天分數高的先買", [t["sc"] for t in m.cap_per_day([dict(d=wd[0], sc=s_, r=0) for s_ in (50, 90, 70, 60)])] == [90, 70, 60])
_cap = [dict(d=wd[0], sc=s_, r=1.0, sure=su_) for s_, su_ in ((90, False), (80, False), (70, True), (60, True))] + [dict(d=wd[1], sc=50, r=1.0, sure=True)]
check("每天最多掛 3 檔：先照分數取前 3 檔、再看哪些買得到（第 4 名就算收盤沒鎖也不算）", [(t["d"], t["sc"]) for t in m.sure_after_cap(_cap)] == [(wd[0], 70), (wd[1], 50)])
check("同期 0050：前一個收盤買、到期末收盤（還原）", m.etf_period({wd[0]: 100.0, wd[1]: 101.0, wd[2]: 110.0}, wd[1], wd[2]) == 10.0)
_etf = {d: 100.0 * (1.001 ** k) for k, d in enumerate(wd)}
_win = m.wf_stats([dict(d=wd[k], r=1.1 + (0.05 if k % 2 else -0.05)) for k in range(30)], _etf, wd)
_los = m.wf_stats([dict(d=wd[k], r=-0.9 + (0.05 if k % 2 else -0.05)) for k in range(30)], _etf, wd)
_mix = m.wf_stats([dict(d=wd[k], r=(3.0 if k % 2 else -2.8)) for k in range(30)], _etf, wd)
check("和同晚 0050 的差距：每筆 − 同晚 0050（每晚 +0.1%）", abs(_win["etf_same_nights"] - 0.1) < 1e-6 and abs(_win["gap"] - 1.0) < 0.01)
check("差距的顯著性：穩定贏 → 顯著贏；穩定輸 → 顯著輸；忽大忽小 → 不顯著", _win["gap_sig"] == "顯著贏 0050" and _los["gap_sig"] == "顯著輸 0050" and _mix["gap_sig"] == "差距不顯著")
_few = m.wf_stats([dict(d=wd[k], r=1.1 + 0.01 * k) for k in range(4)], _etf, wd)
check("差距的顯著性：不到 5 天不判斷", _few["gap_sig"].startswith("天數太少"))
_lb5 = m.wf_stats([dict(d=wd[k], r=(1.0 if k % 2 else -1.0)) for k in range(5)])   # −1, 1, −1, 1, −1：平均 −0.2、標準誤 √(4.8×5/4)/5＝0.490
check("樣本外平均的下界用 t 分位數（5 天 → 自由度 4 → 2.132；常態 1.645 會是 −1.01）", _lb5["avg_lb"] == -1.24)
_n3 = m.wf_nights([dict(d=wd[0], r=3.0), dict(d=wd[2], r=-1.0)], {wd[0]: 100.0, wd[1]: 101.0, wd[2]: 102.01, wd[3]: 103.0301}, wd[:4], wd[0], wd[2])
check("累積：沒出手放現金／沒出手抱 0050／每晚抱 0050", _n3["nights"] == 3 and _n3["trade_nights"] == 2 and abs(_n3["cash"] - round((1.03 * 0.99 - 1) * 100, 1)) < 1e-9
      and abs(_n3["mix"] - round((1.03 * 1.01 * 0.99 - 1) * 100, 1)) < 1e-9 and abs(_n3["etf"] - round((1.01 ** 3 - 1) * 100, 1)) < 1e-9)
for _t in ("tools/turn_analyze.py", "tools/core_analyze.py"):
    _src = open(os.path.join(HERE, "..", _t), encoding="utf-8").read()
    check("研究程式 %s 只用封存線以前的資料" % _t, "from holdout import" in _src and "HOLDOUT_FROM" in _src)
m.load_strategy = lambda: {}

print("全部通過" if not FAIL else "失敗 %d 項" % len(FAIL))
sys.exit(1 if FAIL else 0)

# -*- coding: utf-8 -*-
"""
小誠誠短線選股模型 v1
- 依短線選股規則，自動抓台股公開免費資料，產出每日候選股清單，並可查詢單一股票。
- 只用 Python 標準函式庫，不需安裝套件。
用法：
  python sus_model.py              產生今日清單（報告存成 HTML 並自動打開）
  python sus_model.py 2330 3231    查詢指定股票
資料來源：證交所 OpenAPI、櫃買中心 OpenAPI（當日行情、處置股）、Yahoo 奇摩股市/Yahoo Finance 圖表資料（歷史日K）。
"""
import sys, os, json, re, time, math, datetime, html, webbrowser, traceback
import urllib.request, urllib.error, ssl
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from holdout import HOLDOUT_FROM, unsealed, is_sealed, before_holdout, assert_no_holdout
import core0050   # 0050 長期數字（含息重建、200 日線參考），研究和網站共用

VERSION = "v2 (2026-12-09)"
HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "報告")
CACHE_DIR = os.path.join(HERE, "暫存資料")
LOG = []
BARS = {}
ATH_STAT = dict(fetch=0, cache=0)
BACK_ONCE = True
# 衛星資金（短線）依大盤調整：多頭全量、震盪一半（只做被大盤濾網擋下的最強漲停股）、空頭不買
SAT_CAP = 36000          # 衛星資金（總資金約 12 萬的 30%）
SAT_POS = {"多頭": 12000, "震盪": 6000, "空頭": 0}   # 每檔金額
SAT_MAXN = 3             # 每天最多幾檔
OLD_RULES = False   # True＝2026-12-10 以前的大盤扣分（空頭 −10、震盪 −3），只給回測對照用
WEIGHT_SCORE = True # 4 大權值股平均計入大盤判斷（書中規則）。12/11 回測：拿掉後候選勝率持平、平均 −0.08%、隔天跌停 2%→3%，所以保留   # 「剛站回季線」只算突破當天
DUMP = os.environ.get("SUS_DUMP") == "1"

def log(msg):
    LOG.append(msg)
    try:
        print(msg, flush=True)
    except Exception:
        pass

# ---------------------------------------------------------------- 網路
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"

def tw_now():
    """台灣時間（不帶時區的 datetime），不受機器 TZ 設定影響"""
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(hours=8)

def http_json(url, tries=3, wait=1.0, timeout=25):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json,*/*"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
            txt = raw.decode("utf-8-sig", errors="replace").strip()
            return json.loads(txt)
        except Exception as e:
            last = e
            time.sleep(wait * (i + 1))
    raise RuntimeError("讀取失敗 %s : %s" % (url, last))

def num(x):
    if x is None:
        return None
    if isinstance(x, (int, float)):
        return float(x)
    s = str(x).replace(",", "").replace("+", "").strip()
    s = s.replace("X", "").replace("除權息", "").replace("除息", "").replace("除權", "")
    try:
        return float(s)
    except ValueError:
        return None

def roc_to_date(s):
    """'1151209' / '115/12/09' / '2026-12-09' / '20261209' -> date"""
    if s is None:
        return None
    s = str(s).strip()
    m = re.match(r"^(\d{2,3})[/\-.]?(\d{1,2})[/\-.]?(\d{1,2})$", s)
    if m and len(m.group(1)) <= 3 and int(m.group(1)) < 1000:
        y, mo, d = int(m.group(1)) + 1911, int(m.group(2)), int(m.group(3))
        try:
            return datetime.date(y, mo, d)
        except ValueError:
            return None
    m = re.match(r"^(\d{4})[/\-.]?(\d{1,2})[/\-.]?(\d{1,2})$", s)
    if m:
        try:
            return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    return None

def all_dates_in(s):
    out = []
    for m in re.finditer(r"(\d{2,4})[/\-.](\d{1,2})[/\-.](\d{1,2})", str(s)):
        y = int(m.group(1))
        if y < 1000:
            y += 1911
        try:
            out.append(datetime.date(y, int(m.group(2)), int(m.group(3))))
        except ValueError:
            pass
    return out

def pick(d, *keys):
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    # 模糊比對
    for k in keys:
        for kk in d:
            if k.lower() in kk.lower() and d[kk] not in (None, ""):
                return d[kk]
    return None

# ---------------------------------------------------------------- 台股價格規則
def tick(p):
    if p < 10: return 0.01
    if p < 50: return 0.05
    if p < 100: return 0.1
    if p < 500: return 0.5
    if p < 1000: return 1.0
    return 5.0

def round_down_tick(p):
    t = tick(p)
    v = math.floor(p / t + 1e-9) * t
    if tick(v) != t:  # 跨級距
        t = tick(v); v = math.floor(p / t + 1e-9) * t
    return round(v, 2)

def round_up_tick(p):
    t = tick(p)
    v = math.ceil(p / t - 1e-9) * t
    return round(v, 2)

def limit_up(prev):
    return round_down_tick(prev * 1.10)

def limit_down(prev):
    return round_up_tick(prev * 0.90)

def fmt(p):
    if p is None:
        return "-"
    if p >= 100:
        return ("%.1f" % p).rstrip("0").rstrip(".")
    return ("%.2f" % p).rstrip("0").rstrip(".")

# 書中提到的整數關卡（10/100/150/200/500/1000），另補常見關卡
ROUND_LEVELS = [10, 20, 30, 50, 100, 150, 200, 250, 300, 400, 500, 600, 700, 800, 900, 1000, 1500, 2000, 2500, 3000, 4000, 5000]

def level_above(p):
    for L in ROUND_LEVELS:
        if L > p:
            return L
    return None

def level_below_or_eq(p):
    r = None
    for L in ROUND_LEVELS:
        if L <= p:
            r = L
    return r

# ---------------------------------------------------------------- 資料抓取
TWSE_DAY_ALL = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
TPEX_DAY_ALL = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
TWSE_PUNISH = "https://openapi.twse.com.tw/v1/announcement/punish"
TPEX_PUNISH = "https://www.tpex.org.tw/openapi/v1/tpex_disposal_information"
YAHOO = "https://query{h}.finance.yahoo.com/v8/finance/chart/{sym}?range={rng}&interval={itv}&includeAdjustedClose=false"

def fetch_snapshot():
    """全市場當日行情 -> {code: dict}"""
    snap = {}
    date = None
    try:
        rows = http_json(TWSE_DAY_ALL)
        for r in rows:
            code = str(pick(r, "Code") or "").strip()
            c = num(pick(r, "ClosingPrice")); ch = num(pick(r, "Change"))
            if not code or c is None:
                continue
            d = roc_to_date(pick(r, "Date"))
            if d: date = date or d
            snap[code] = dict(code=code, name=str(pick(r, "Name") or "").strip(), mkt="TW",
                              o=num(pick(r, "OpeningPrice")), h=num(pick(r, "HighestPrice")),
                              l=num(pick(r, "LowestPrice")), c=c, chg=ch,
                              v=num(pick(r, "TradeVolume")) or 0, val=num(pick(r, "TradeValue")) or 0, date=d)
        log("上市行情：%d 檔" % len([s for s in snap.values() if s["mkt"] == "TW"]))
    except Exception as e:
        log("⚠ 上市行情抓取失敗：%s" % e)
    try:
        rows = http_json(TPEX_DAY_ALL)
        n = 0
        for r in rows:
            code = str(pick(r, "SecuritiesCompanyCode", "Code") or "").strip()
            c = num(pick(r, "Close", "ClosingPrice")); ch = num(pick(r, "Change"))
            if not code or c is None:
                continue
            d = roc_to_date(pick(r, "Date"))
            if d: date = date or d
            snap[code] = dict(code=code, name=str(pick(r, "CompanyName", "Name") or "").strip(), mkt="TWO",
                              o=num(pick(r, "Open")), h=num(pick(r, "High")), l=num(pick(r, "Low")), c=c, chg=ch,
                              v=num(pick(r, "TradingShares", "TradeVolume")) or 0,
                              val=num(pick(r, "TransactionAmount", "TradeValue")) or 0, date=d)
            n += 1
        log("上櫃行情：%d 檔" % n)
    except Exception as e:
        log("⚠ 上櫃行情抓取失敗：%s" % e)
    for s in snap.values():
        if s["chg"] is not None and s["c"]:
            prev = s["c"] - s["chg"]
            s["prev"] = prev if prev > 0 else None
        else:
            s["prev"] = None
        s["pct"] = (s["c"] / s["prev"] - 1) * 100 if s.get("prev") else None
    return snap, date

def fetch_disposal():
    """處置股 -> {code: {start, end, reason}}"""
    out = {}
    for url, mk in ((TWSE_PUNISH, "TW"), (TPEX_PUNISH, "TWO")):
        try:
            rows = http_json(url)
            for r in rows:
                code = str(pick(r, "Code", "SecuritiesCompanyCode") or "").strip()
                if not code:
                    continue
                period = pick(r, "DispositionPeriod", "Period")
                ds = all_dates_in(period) if period else []
                if len(ds) < 2:
                    # 從所有欄位找日期區間
                    ds = all_dates_in(" ".join(str(v) for v in r.values()))
                    ds = ds[-2:] if len(ds) >= 2 else ds
                start, end = (ds[0], ds[-1]) if len(ds) >= 2 else (None, None)
                reason = str(pick(r, "ReasonsOfDisposition", "DispositionReasons", "Reason") or "")
                name = str(pick(r, "Name", "CompanyName") or "")
                prev = out.get(code)
                if prev and prev.get("end") and end and prev["end"] >= end:
                    prev["times"] += 1
                    continue
                out[code] = dict(start=start, end=end, reason=reason[:60], name=name, mkt=mk,
                                 times=(prev["times"] + 1) if prev else 1)
            log("處置股公告（%s）：讀到 %d 筆" % ("上市" if mk == "TW" else "上櫃", len(rows)))
        except Exception as e:
            log("⚠ 處置股抓取失敗（%s）：%s" % (mk, e))
    return out

def _yahoo(sym, rng, itv, adj=False):
    """adj=True：另外附 ac＝還原收盤（含配息、分割；Yahoo adjclose）。兩天 ac 的比值＝這段期間含息報酬，
    只含兩天之間（含後一天）除息的配息：之後才除息的配息會把兩天同比例調整、比值不變，所以不會提前算進去"""
    last = None
    url = YAHOO.replace("includeAdjustedClose=false", "includeAdjustedClose=true") if adj else YAHOO
    for h in (1, 2):
        try:
            j = http_json(url.format(h=h, sym=sym, rng=rng, itv=itv), tries=2)
            res = j["chart"]["result"][0]
            ts = res.get("timestamp") or []
            q = res["indicators"]["quote"][0]
            ac = (((res.get("indicators") or {}).get("adjclose") or [{}])[0].get("adjclose") or []) if adj else []
            bars = []
            for i, t in enumerate(ts):
                o, hi, lo, c, v = q["open"][i], q["high"][i], q["low"][i], q["close"][i], q["volume"][i]
                if c is None or hi is None or lo is None:
                    continue
                d = datetime.datetime.fromtimestamp(t, tz=datetime.timezone(datetime.timedelta(hours=8))).date()
                bars.append(dict(d=d, o=o if o is not None else c, h=hi, l=lo, c=c, v=v or 0))
                if adj and i < len(ac) and ac[i]:
                    bars[-1]["ac"] = ac[i]
            return bars, res.get("meta", {})
        except Exception as e:
            last = e
    raise RuntimeError("Yahoo 無資料 %s : %s" % (sym, last))

DEC_HOUR = 13   # 回測的「盤中選股時點」：只用 13:00 以前的 60 分 K（實盤尾盤版 12:22、13:02 選股，13:25 下單）

def yahoo_decision_bars(sym, rng="2y", cutoff=DEC_HOUR):
    """Yahoo 60 分 K → {日期: 當天 9:00~cutoff 為止的開高低收量}。
    回測用它重建「13:00 盤中看得到的當日K」，選股不偷看收盤（收盤競價 13:25~13:30 的結果當時還不知道）。"""
    last = None
    for h in (1, 2):
        try:
            j = http_json(YAHOO.format(h=h, sym=sym, rng=rng, itv="60m"), tries=2)
            res = j["chart"]["result"][0]
            break
        except Exception as e:
            last = e
    else:
        raise RuntimeError("Yahoo 無 60 分 K %s : %s" % (sym, last))
    ts = res.get("timestamp") or []
    q = res["indicators"]["quote"][0]
    tz = datetime.timezone(datetime.timedelta(hours=8))
    out = {}; full = {}
    for i, t in enumerate(ts):
        dt = datetime.datetime.fromtimestamp(t, tz=tz)
        o, hi, lo, c, v = q["open"][i], q["high"][i], q["low"][i], q["close"][i], q["volume"][i]
        if c is None or hi is None or lo is None:
            continue
        # 整天（含 13:00 以後）的原始高低收：只拿來和日K比對，找出 Yahoo 日K 事後回溯調整的倍數（asof_levels），不進選股
        f_ = full.setdefault(dt.date(), [hi, lo, c])
        f_[0] = max(f_[0], hi); f_[1] = min(f_[1], lo); f_[2] = c
        if dt.hour >= cutoff:
            continue
        d = dt.date(); b = out.get(d)
        if b is None:
            out[d] = dict(d=d, o=round(o if o is not None else c, 2), h=round(hi, 2), l=round(lo, 2), c=round(c, 2), v=v or 0)
        else:
            b["h"] = max(b["h"], round(hi, 2)); b["l"] = min(b["l"], round(lo, 2)); b["c"] = round(c, 2); b["v"] += v or 0
    for d, b in out.items():
        b["fh"], b["fl"], b["fc"] = (round(x, 2) for x in full[d])
    return out

# ---------------------------------------------------------------- 價格口徑（日K 回溯調整 vs 60 分K 原始價）
# Yahoo 日K 會把「之後才發生」的配股、減資回溯調整到過去的價格（價格變成不在檔位上的數字），60 分K 卻是原始價格。
# 回測判斷漲停、收盤鎖漲停、買不買得到時，要用「當天看得到的價格」：
#   當天 d 的價格口徑＝只調整 d 以前（含 d）發生的事件＝Yahoo 現在的日K ÷（d 之後所有事件的倍數）。
# d 之後的倍數由同一天「60 分K 原始價 ÷ 日K」的比例估計。乘回這個倍數只是抵銷 Yahoo 事後的調整，
# 回到當天真正看到的價格（昨收＝當天的漲跌停基準價），之後才發生的事件不會影響當天的判斷。
ADJ_TOL = 0.0005   # 比例容許誤差（另加日K、60 分K 都四捨五入到 2 位小數造成的誤差）
ADJ_ONE = 0.0015   # 一段的倍數離 1 這麼近就當作沒調整

def _med(xs):
    s_ = sorted(xs); n_ = len(s_)
    return s_[n_ // 2] if n_ % 2 else (s_[n_ // 2 - 1] + s_[n_ // 2]) / 2

def asof_levels(bars, dec):
    """回傳和 bars 等長的倍數 R：第 j 根日K 乘上 R[j] ≈ 那天的原始價格。
    每天的比例＝60 分K 整天的高、低、收 ÷ 日K 的高、低、收（取中位數，至少兩個一致才採用）。
    倍數只會在配股、減資的除權日改變：由新到舊分段，連續兩個有資料的日子都偏離目前這段才算新的一段（避免單日雜訊）；
    每段取中位數，沒有 60 分K 的日子沿用後面（較新）那段。"""
    n = len(bars)
    raw = [None] * n; tol = [0.0] * n
    for j, b in enumerate(bars):
        x = (dec or {}).get(b["d"])
        if not x or "fh" not in x:
            continue
        rs = [x[k2] / b[k1] for k1, k2 in (("h", "fh"), ("l", "fl"), ("c", "fc")) if b.get(k1) and x.get(k2)]
        if len(rs) < 2:
            continue
        m_ = _med(rs); t_ = ADJ_TOL + 0.012 / max(b["c"], 0.01)
        if sum(1 for r in rs if abs(r / m_ - 1) <= t_) >= 2:
            raw[j] = m_; tol[j] = t_
    ks = [j for j in range(n - 1, -1, -1) if raw[j] is not None]
    gid = {}; members = [[]]; cur = None
    for p, j in enumerate(ks):
        r = raw[j]
        if cur is not None and abs(r / cur - 1) > tol[j]:
            nx = ks[p + 1] if p + 1 < len(ks) else None
            if nx is not None and abs(raw[nx] / r - 1) <= max(tol[j], tol[nx]) and abs(raw[nx] / cur - 1) > tol[nx]:
                members.append([])
            else:
                continue   # 單日雜訊：不採用
        members[-1].append(r); gid[j] = len(members) - 1; cur = _med(members[-1])
    lv = []
    for m_ in members:
        L = _med(m_) if m_ else 1.0
        lv.append(1.0 if abs(L - 1) <= ADJ_ONE else L)
    R = [1.0] * n; g = 0
    for j in range(n - 1, -1, -1):
        g = gid.get(j, g); R[j] = lv[g]
    return R

def snap_tick(p):
    t = tick(p)
    return round(round(p / t) * t, 2)

def asof_view(bars, mb, R, i, cache):
    """第 i 天的價格口徑（見上）：整串日K 乘 R[i]；倍數和第 i 天相同的日子（中間沒有配股減資）就是原始價格，對齊到檔位。
    月K 的最高價同樣乘 R[i]（算歷史新高用）。R[i]＝1 時原樣回傳。"""
    L = R[i] if R else 1.0
    if L == 1.0:
        return bars, mb
    if L not in cache:
        out = []
        for j, b in enumerate(bars):
            nb = dict(b)
            for k in ("o", "h", "l", "c"):
                v = b[k] * L
                nb[k] = snap_tick(v) if R[j] == L else round(v, 2)
            nb["v"] = int(round((b.get("v") or 0) / L))
            out.append(nb)
        cache[L] = (out, [dict(m, h=m["h"] * L) for m in (mb or [])])
    return cache[L]

def close_fill(prev_close, day_bar, mode="cons"):
    """13:25 用漲停價掛買（尾盤隔日沖的買法），收盤競價會不會成交：
    - 收盤價低於漲停價：委買價高於成交價，以收盤價成交 → True
    - 收盤鎖在漲停：買單在排隊，13:25 才掛的排在最後面，多半買不到
        mode="cons"（保守，預設）→ False；mode="opt"（樂觀，舊算法）→ 只有一字漲停（整天沒打開）才算買不到
    回傳 (成交與否, 是否收盤鎖漲停)"""
    at_lu = is_limit_up(prev_close, day_bar)
    if not at_lu:
        return True, False
    if mode == "opt":
        return day_bar["l"] < day_bar["c"] - 1e-6, True
    return False, True

def fetch_history(code, mkt_hint=None, asof=None):
    """回傳 (日K bars, 歷史最高價, 市場)。asof＝清單日期：「本月以前」要看清單日期的月份，不是執行當下的月份
    （2027-01-01 凌晨重跑 12/31 清單時，曾把 12 月當成「以前」，當天創的歷史新高被自己擋掉，4 檔各少 8 分）"""
    asof = asof or datetime.date.today()
    os.makedirs(CACHE_DIR, exist_ok=True)
    order = ["TW", "TWO"] if mkt_hint != "TWO" else ["TWO", "TW"]
    err = None
    for mk in order:
        sym = "%s.%s" % (code, mk)
        try:
            bars, meta = _yahoo(sym, "2y", "1d")
            if len(bars) < 30:
                raise RuntimeError("資料太少")
            # 歷史最高（月K，快取一天）
            # 歷史最高只看「本月以前」的月K，整個月都不會變 → 快取以月份為單位（GitHub Actions 用 actions/cache 保存）
            cf = os.path.join(CACHE_DIR, "ath_%s_%s.json" % (sym, asof.strftime("%Y-%m")))
            ath = None
            if os.path.exists(cf):
                try:
                    ath = json.load(open(cf, encoding="utf-8"))["ath"]
                except Exception:
                    ath = None
            if ath is None:
                try:
                    mb, _ = _yahoo(sym, "max", "1mo")
                    # 不含本月（避免本月含今天）
                    this_month = asof.replace(day=1)
                    ath = max([b["h"] for b in mb if b["d"] < this_month] or [0])
                    json.dump({"ath": ath}, open(cf, "w", encoding="utf-8"))
                    ATH_STAT["fetch"] += 1
                except Exception:
                    ath = None
            else:
                ATH_STAT["cache"] += 1
            for b in bars:
                for k in ("o", "h", "l", "c"):
                    b[k] = round(b[k], 2)
            return bars, ath, mk
        except Exception as e:
            err = e
    try:
        if mkt_hint == "TWO":
            raise RuntimeError("上櫃股無證交所備援")
        bars = twse_history(code)
        if len(bars) >= 30:
            log("  %s 改用證交所月資料" % code)
            return bars, None, "TW"
    except Exception as e2:
        err = "%s / 證交所：%s" % (err, e2)
    raise RuntimeError("找不到 %s 的歷史資料（%s）" % (code, err))

def twse_history(code, months=13):
    """備援：證交所個股月成交資訊（僅上市）"""
    bars = []
    d = datetime.date.today().replace(day=1)
    for k in range(months):
        y, mth = d.year, d.month - k
        while mth <= 0:
            mth += 12; y -= 1
        url = "https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY?date=%d%02d01&stockNo=%s&response=json" % (y, mth, code)
        j = http_json(url, tries=2)
        for r in j.get("data") or []:
            dd = roc_to_date(r[0]); o, h, l, c = num(r[3]), num(r[4]), num(r[5]), num(r[6])
            if dd and c:
                bars.append(dict(d=dd, o=o or c, h=h or c, l=l or c, c=c, v=num(r[1]) or 0))
        time.sleep(0.6)
    bars.sort(key=lambda b: b["d"])
    return bars

def merge_today(bars, s):
    """若 Yahoo 還沒更新今天，就把官方當日行情接上去"""
    if not s or not s.get("c") or not s.get("date"):
        return bars
    if bars and bars[-1]["d"] > s["date"]:
        # 盤中跑「前一天收盤」清單時，Yahoo 已有今天的盤中K → 切掉，個股價格和清單日期一致
        bars = [b for b in bars if b["d"] <= s["date"]]
    if bars and bars[-1]["d"] >= s["date"]:
        # 以官方收盤校正
        if bars[-1]["d"] == s["date"]:
            b = bars[-1]
            b["c"] = s["c"]; b["h"] = s["h"] or b["h"]; b["l"] = s["l"] or b["l"]; b["o"] = s["o"] or b["o"]
            if s["v"]: b["v"] = s["v"]
            if s.get("prev"): b["ref"] = s["prev"]
            if s.get("live") and s.get("prev"): b["base"] = s["prev"]
            if s.get("w"): b["w"] = s["w"]
        return bars
    bars.append(dict(d=s["date"], o=s["o"] or s["c"], h=s["h"] or s["c"], l=s["l"] or s["c"], c=s["c"], v=s["v"] or 0))
    if s.get("prev"): bars[-1]["ref"] = s["prev"]
    if s.get("live") and s.get("prev"): bars[-1]["base"] = s["prev"]   # 交易所即時行情的當天開盤基準價（除權息結算只信這個）
    if s.get("w"): bars[-1]["w"] = s["w"]
    return bars

def ref_price(bars, i):
    """第 i 根的漲跌停基準價：有官方參考價（除權息日會比昨收低）就用它，否則用前一根收盤"""
    return bars[i].get("ref") or bars[i - 1]["c"]

# ---------------------------------------------------------------- 指標
def ma(vals, n):
    if len(vals) < n:
        return None
    return sum(vals[-n:]) / n

def is_limit_up(prev, b):
    if not prev: return False
    return b["c"] >= limit_up(prev) - 1e-6

def is_limit_down(prev, b):
    """b["w"]＝交易所公布的當天跌停價（只有當天即時行情有）。現金增資除權那天，跌停價的基準和開盤基準不同，自己算會高一兩檔"""
    if not prev: return False
    return b["c"] <= (b.get("w") or limit_down(prev)) + 1e-6

def indicators(bars, ath_prior):
    """bars 最後一根 = 今天"""
    closes = [b["c"] for b in bars]
    vols = [b["v"] for b in bars]
    t = bars[-1]
    prev = ref_price(bars, len(bars) - 1) if len(bars) >= 2 else None
    I = dict(date=t["d"], c=t["c"], o=t["o"], h=t["h"], l=t["l"], v=t["v"], prev=prev)
    I["pct"] = (t["c"] / prev - 1) * 100 if prev else 0.0
    I["ma5"], I["ma20"], I["ma60"], I["ma240"] = ma(closes, 5), ma(closes, 20), ma(closes, 60), ma(closes, 240)
    I["ma60_prev"] = ma(closes[:-1], 60)
    I["ret20"] = (t["c"] / closes[-21] - 1) * 100 if len(closes) > 20 and closes[-21] else None
    I["vol20"] = ma(vols[:-1], 20) or 0
    I["vol_ratio"] = (t["v"] / I["vol20"]) if I["vol20"] else 0
    # 漲停、跌停、連續
    lu = []; ld = []
    for i in range(1, len(bars)):
        lu.append(is_limit_up(ref_price(bars, i), bars[i]))
        ld.append(is_limit_down(ref_price(bars, i), bars[i]))
    I["limit_up"] = bool(lu and lu[-1]); I["limit_down"] = bool(ld and ld[-1])
    k = 0
    for x in reversed(lu):
        if x: k += 1
        else: break
    I["lu_streak"] = k
    k = 0
    for x in reversed(ld):
        if x: k += 1
        else: break
    I["ld_streak"] = k
    I["lu_20"] = sum(lu[-20:]); I["lu_60"] = sum(lu[-60:])
    # 昨天是連續漲停、今天打開
    k = 0
    for x in reversed(lu[:-1]):
        if x: k += 1
        else: break
    I["lu_opened"] = (k >= 2 and not I["limit_up"])
    I["touched_lu"] = prev is not None and t["h"] >= limit_up(prev) - 1e-6
    # 新高新低
    hist = bars[:-1]
    I["high_60"] = max([b["h"] for b in hist[-60:]] or [0])
    I["high_120"] = max([b["h"] for b in hist[-120:]] or [0])
    I["high_250"] = max([b["h"] for b in hist[-250:]] or [0])
    I["low_250"] = min([b["l"] for b in hist[-250:]] or [1e9])
    allhist_high = max([b["h"] for b in hist] or [0])
    ath = max(ath_prior or 0, allhist_high)
    I["ath"] = ath
    I["new_ath"] = t["c"] > ath > 0
    I["new_high_250"] = t["c"] > I["high_250"] > 0
    I["new_high_120"] = t["c"] > I["high_120"] > 0
    I["new_high_60"] = t["c"] > I["high_60"] > 0
    I["new_low"] = t["c"] < I["low_250"]
    # 左邊有山：過去半年~1年(不含最近20天) 有更高的高點
    left = hist[-250:-20] if len(hist) > 20 else []
    I["left_peak"] = max([b["h"] for b in left] or [0])
    I["left_mountain"] = I["left_peak"] > t["c"] * 1.02 and not I["new_high_250"]
    # 距前高（一年內）
    I["gap_to_high"] = (I["high_250"] / t["c"] - 1) * 100 if t["c"] else 99
    # 漲不停（推定）：近10日漲幅≥20%且收在5日線上，或近5日至少4天收紅且累漲≥10%
    c10 = closes[-11] if len(closes) >= 11 else closes[0]
    c5 = closes[-6] if len(closes) >= 6 else closes[0]
    ups5 = sum(1 for i in range(max(1, len(closes) - 5), len(closes)) if closes[i] > closes[i - 1])
    I["ret10"] = (t["c"] / c10 - 1) * 100
    I["ret5"] = (t["c"] / c5 - 1) * 100
    I["nonstop"] = (I["ret10"] >= 20 and I["ma5"] and t["c"] >= I["ma5"]) or (ups5 >= 4 and I["ret5"] >= 10)
    # 跌不停
    downs5 = sum(1 for i in range(max(1, len(closes) - 5), len(closes)) if closes[i] < closes[i - 1])
    I["falling"] = downs5 >= 4 and I["ret5"] <= -10
    # 均線位置
    I["above_ma20"] = I["ma20"] is not None and t["c"] >= I["ma20"]
    I["above_ma60"] = I["ma60"] is not None and t["c"] >= I["ma60"]
    I["below_ma240"] = I["ma240"] is not None and t["c"] < I["ma240"]
    back = False
    if not BACK_ONCE and I["ma60"] and len(closes) >= 64:
        for j in range(1, 4):
            m_prev = ma(closes[:-j], 60)
            if m_prev and closes[-j - 1] < m_prev:
                back = True
        back = back and I["above_ma60"]
    elif I["ma60"] and len(closes) >= 62:
        # 只算「突破當天」：昨天收在季線下、今天站上季線（2026-12-10 起；之前是過去 3 天任一天在季線下都算，會連加三天）
        m_prev = ma(closes[:-1], 60)
        back = bool(m_prev and closes[-2] < m_prev and I["above_ma60"])
    I["back_ma60"] = back
    # 整數關卡
    I["lvl_above"] = level_above(t["c"])
    lb = level_below_or_eq(t["c"])
    I["lvl_cross"] = bool(prev and lb and prev < lb <= t["c"] and t["c"] >= lb + tick(lb))
    I["lvl_cross_level"] = lb if I["lvl_cross"] else None
    I["just_under_lvl"] = bool(I["lvl_above"] and t["c"] >= I["lvl_above"] * 0.95)
    # 波段高點回落
    I["drop_from_high60"] = (1 - t["c"] / max(I["high_60"], t["h"])) * 100 if I["high_60"] else 0
    return I

# ---------------------------------------------------------------- 大盤
def daily_upto(sym, mis_q, sd, label, rng="1y", adj=False):
    """Yahoo 日K，只取到 sd（清單的行情日期）為止。adj=True 時每根附 ac（還原收盤，含配息），見 _yahoo。
    盤中時 Yahoo 常常「多一根今天的盤中K、又缺前一個交易日那根」（12/16 實測：…12/14、12/16），
    缺 sd 那根時用證交所即時行情補：資料日 = sd 用成交價 z；資料日已是下一個交易日就用它的昨收 y（= sd 收盤）。"""
    bars, _ = _yahoo(sym, rng, "1d", adj=True) if adj else _yahoo(sym, rng, "1d")
    if not sd:
        return bars
    bars = [b for b in bars if b["d"] <= sd]
    if bars and bars[-1]["d"] < sd:
        try:
            j = http_json(MIS.format(q=mis_q, t=int(time.time() * 1000)), tries=2)
            r = (j.get("msgArray") or [{}])[0]
            d = roc_to_date(r.get("d")); z = num(r.get("z")); y = num(r.get("y"))
            px = z if d == sd else (y if d and d > sd else None)
            if px:
                log("%s：Yahoo 只到 %s，已用證交所即時行情補上 %s 的 %s" % (label, bars[-1]["d"], sd, fmt(px)))
                bars.append(dict(d=sd, o=px, h=px, l=px, c=px, v=0))
                if adj and bars[-2].get("ac"):   # 補的這根沒有還原價：沿用前一天的還原比例（假設這天沒除息；隔天 Yahoo 有資料就會更正）
                    bars[-1]["ac"] = px * bars[-2]["ac"] / bars[-2]["c"]
            else:
                log("⚠ %s：Yahoo 只到 %s，證交所即時行情也補不到 %s" % (label, bars[-1]["d"], sd))
        except Exception as e:
            log("⚠ 補 %s 失敗：%s" % (label, str(e)[:60]))
    return bars

TAIEX_HIST = "https://www.twse.com.tw/rwd/zh/TAIEX/MI_5MINS_HIST?date=%s01&response=json"

def fill_taiex_gaps(bars, months=2):
    """Yahoo 加權指數日K 偶爾中間缺一天（12/23 實測缺 12/22，漲跌幅變成跨兩天、月線下天數少一天）。
    用證交所官方歷史補本月和上個月缺的日子（涵蓋漲跌幅和月線）；只補「第一根和最後一根之間」的，不會加進清單日期之後的資料。抓不到就維持原樣並警告；
    盤中版 13:02 之後離下單時間很近，所以每次只等 8 秒、失敗一次就不再試。"""
    if len(bars) < 2:
        return bars
    end = bars[-1]["d"]; have = {b["d"] for b in bars}; add = []
    y, mo = end.year, end.month
    for _ in range(months):
        try:
            j = http_json(TAIEX_HIST % ("%d%02d" % (y, mo)), tries=1, timeout=8)
            if not j.get("data") and (y, mo) != (end.year, end.month):
                raise RuntimeError("官方沒有回傳資料（%s）" % j.get("stat"))
            if not j.get("data") and end.day > 1:
                log("⚠ 加權指數 %d-%02d 官方歷史是空的，沒辦法檢查這個月有沒有缺日" % (y, mo))
            for x in j.get("data") or []:
                d = roc_to_date(x[0]); o, hi, lo, c = [num(v) for v in x[1:5]]
                if d and c and bars[0]["d"] < d < end and d not in have:
                    have.add(d); add.append(dict(d=d, o=o or c, h=hi or c, l=lo or c, c=c, v=0))
        except Exception as e:
            log("⚠ 加權指數 %d-%02d 官方歷史抓不到，沒辦法檢查有沒有缺日：%s" % (y, mo, str(e)[:60]))
            break
        y, mo = (y, mo - 1) if mo > 1 else (y - 1, 12)
    if add:
        log("加權指數：Yahoo 缺 %s，已用證交所官方收盤補上" % "、".join("%s（%s）" % (b["d"], fmt(b["c"])) for b in sorted(add, key=lambda b: b["d"])))
    return sorted(bars + add, key=lambda b: b["d"])

def fresh_row(s, d):
    """這檔的行情是不是 d 那天的（停牌的股票會留著舊日期的行情，不能當今天的漲停或漲幅）"""
    return not d or not s.get("date") or s["date"] == d

WEIGHTS = [("2330", "台積電"), ("2454", "聯發科"), ("2317", "鴻海"), ("2382", "廣達")]

def market_state(snap):
    M = dict(weights=[], notes=[])
    pcts = []
    for code, name in WEIGHTS:
        s = snap.get(code)
        if s and s.get("pct") is not None:
            pcts.append(s["pct"]); M["weights"].append((code, name, s["c"], s["pct"]))
    M["w_avg"] = sum(pcts) / len(pcts) if pcts else None
    # 加權指數
    try:
        sd = max([x.get("date") for x in snap.values() if x.get("date")] or [None])
        M["snap_date"] = sd
        # 只用到行情日期為止；Yahoo 缺那一天就用證交所即時行情補（見 daily_upto）
        bars = fill_taiex_gaps(daily_upto("%5ETWII", "tse_t00.tw", sd, "加權指數"))
        cl = [b["c"] for b in bars]
        M["taiex_date"] = bars[-1]["d"]
        M["taiex"] = cl[-1]; M["taiex_pct"] = (cl[-1] / cl[-2] - 1) * 100
        M["taiex_ma20"] = ma(cl, 20); M["taiex_ma60"] = ma(cl, 60)
        M["taiex_closes"] = cl[-250:]       # 轉多預警用：連續幾天在月線上／下（窗口要夠長，站上很久後才不會把之前的月線下天數截短）
        if sd and M["taiex_date"] != sd:
            M["notes"].insert(0, "⚠ 加權指數資料只到 %s，和今天行情日期 %s 對不上，大盤判斷可能用到舊資料。" % (M["taiex_date"], sd))
    except Exception as e:
        M["taiex"] = None
        log("⚠ 加權指數抓取失敗：%s" % e)
    # 廣度
    lu = ld = 0
    for s in snap.values():
        if not re.match(r"^[1-9]\d{3}$", s["code"]) or not s.get("prev") or not fresh_row(s, M.get("snap_date")):
            continue
        b = dict(c=s["c"], w=s.get("w"))
        if is_limit_up(s["prev"], b): lu += 1
        if is_limit_down(s["prev"], b): ld += 1
    M["n_lu"], M["n_ld"] = lu, ld
    # 判斷
    score = 0
    if M.get("taiex") and M.get("taiex_ma60"):
        score += 1 if M["taiex"] >= M["taiex_ma60"] else -1
        score += 1 if M["taiex"] >= M["taiex_ma20"] else -1
    if WEIGHT_SCORE and M["w_avg"] is not None:
        if M["w_avg"] <= -3: score -= 2
        elif M["w_avg"] < -1: score -= 1
        elif M["w_avg"] > 1: score += 1
    if ld > lu and ld >= 10: score -= 1
    if lu > ld * 3 and lu >= 20: score += 1
    if score >= 2:
        M["state"] = "多頭"; M["advice"] = "可正常操作：先用 3 成資金，有獲利（帳戶淨值增加）才加碼。"
    elif score <= -2:
        M["state"] = "空頭"; M["advice"] = "只賣不買、暫停多單；持股降到 1/10，可用 0050 避險，等轉強再換飆股。"
    else:
        M["state"] = "震盪"; M["advice"] = "減量操作：買一檔就賣一檔（庫存不增加），多用低掛與零股試單。"
    if M.get("taiex"):
        lv = level_above(M["taiex"] / 1000.0)
        if lv and M["taiex"] >= lv * 1000 * 0.98:
            M["notes"].append("加權指數接近整數關卡 %d 點，容易震盪，要減量。" % (lv * 1000))
    if M["w_avg"] is not None and M["w_avg"] <= -3:
        M["notes"].append("4 大權值股重挫（平均 %.1f%%），不投入新資金、果斷減碼；只找逆勢漲停或不跌的股票。" % M["w_avg"])
    s2330 = snap.get("2330")
    if s2330 and s2330.get("pct") is not None and s2330["pct"] <= -9:
        M["notes"].append("領頭羊台積電跌近跌停，盡量不買。")
    return M

# ---------------------------------------------------------------- 交易日曆
TWSE_HOLIDAY = "https://openapi.twse.com.tw/v1/holidaySchedule/holidaySchedule"
HOLIDAYS = set()

def load_holidays():
    """證交所休市日（含春節、國定假日；「開始交易日／最後交易日」那幾列是有交易的，不算）。以月快取。"""
    cf = os.path.join(CACHE_DIR, "holidays_%s.json" % tw_now().strftime("%Y-%m"))
    try:
        with open(cf, encoding="utf-8") as f:
            ds = json.load(f)
    except Exception:
        ds = []
        try:
            for r in http_json(TWSE_HOLIDAY, tries=2) or []:
                d = roc_to_date(pick(r, "Date", "日期"))
                txt = " ".join(str(v) for v in r.values())
                if d and d.weekday() < 5 and "開始交易" not in txt and "最後交易" not in txt:
                    ds.append(str(d))
            if ds:
                os.makedirs(CACHE_DIR, exist_ok=True)
                with open(cf, "w", encoding="utf-8") as f:
                    json.dump(ds, f)
        except Exception as e:
            log("⚠ 休市日抓取失敗（處置剩餘天數只扣週末）：%s" % str(e)[:60])
    HOLIDAYS.clear(); HOLIDAYS.update(datetime.date.fromisoformat(x) for x in ds)
    log("休市日：%d 天（平日）" % len(HOLIDAYS))

def is_trading_day(d):
    return d.weekday() < 5 and d not in HOLIDAYS

# ---------------------------------------------------------------- 每週自動優化的機制（data/strategy.json）
# 每週六的「每週自動優化」workflow 用最近 240 個交易日回測一組參數組合，分多頭／震盪各挑勝率最高、
# 而且在最近 40 個交易日驗證也過關的一組，寫進 data/strategy.json；每日清單和盤中版讀它決定買進候選。
# 沒有這個檔（或讀不到）就用下面的預設＝2026-12-16 以前的固定規則。空頭照書上規則不買進。
DEFAULT_POLICY = dict(on=True, min_score=45, max_streak=3, need_high=False, tp=0.06)
STRAT_PATH = os.path.join(HERE, "data", "strategy.json")

def load_strategy():
    try:
        with open(STRAT_PATH, encoding="utf-8") as f:
            st = json.load(f)
        return st if isinstance(st, dict) and isinstance(st.get("policy"), dict) else {}
    except Exception:
        return {}

STRAT = load_strategy()

# ---- 條件自動糾錯（2026-12-31 使用者要求：成績明顯拖累的條件自動停用，不必等他同意；新增條件仍要他同意）
# 每個加分／扣分條件一個代號。每週優化用回測樣本逐條比較「有這個條件」和「沒有」的成績（factor_review），
# 明顯拖累就把代號寫進 strategy.json 的 factors.disabled，每日清單和盤中版計分時就不算它（加分不加、扣分不扣）。
# 排除條件（跌停、破底、年線下、跌不停、連續跌停）和「左邊有山」是安全規則兼濾網，不參加自動停用。
FACTORS = {
    "ath": ("破歷史新高", 1), "h250": ("破一年新高", 1), "h120": ("破半年波段新高", 1), "h60": ("破三個月波段新高", 1),
    "lu": ("今天收漲停", 1), "lu2": ("連續漲停", 1), "touch": ("盤中曾觸及漲停", 1), "big6": ("今天大漲 6% 以上", 1),
    "nonstop": ("漲不停", 1), "lu20": ("近 20 天漲停 3 次以上", 1), "vol2": ("成交量突然放大", 1), "lvl": ("站上整數關卡", 1),
    "ma2060": ("站上月線與季線", 1), "backma60": ("剛站回季線", 1), "disp": ("強勢處置股", 1), "disp2": ("連續處置", 1),
    "disp_out1": ("明天出關（處置最後一天）", 1), "disp_out2": ("後天出關", 1),
    "near_high": ("距前高只差一點（扣分）", -1), "under_lvl": ("接近整數關卡（扣分）", -1), "lu_open": ("連續漲停後打開（扣分）", -1),
}
FX_HIGH = (("ath", 30, "破歷史新高（上檔沒有套牢壓力，天燈理論）", "new_ath"), ("h250", 22, "破一年新高", "new_high_250"),
           ("h120", 15, "破半年波段新高", "new_high_120"), ("h60", 8, "破三個月波段新高", "new_high_60"))
FX_PTS = dict(lu=20, lu2=15, touch=5, big6=6, nonstop=12, lu20=5, vol2=8, lvl=8, ma2060=4, backma60=6, disp=15, disp2=5, disp_out1=10, disp_out2=6,
              near_high=-8, under_lvl=-6, lu_open=-10)   # 和 evaluate 的加扣分一致（tests 會核對）
FX_NA = ("touch", "big6", "lu_open")   # 只有沒收漲停的股票才會有 → 買進候選一定沒有它們，只影響觀察名單，沒有買賣成績可檢討

def fx_points(f, off):
    """觸發條件 f、停用名單 off 時，可停用條件的分數合計（用來試算停用後的分數；左邊有山不在內）"""
    pts = sum(FX_PTS[k] for k in f if k in FX_PTS and k not in off)
    ks = [h_[0] for h_ in FX_HIGH]
    top = next((i for i, k in enumerate(ks) if k in f), None)
    if top is not None:
        pts += next((FX_HIGH[i][1] for i in range(top, len(ks)) if ks[i] not in off), 0)
    return pts

FX_NO_TOUCH = ("lu",)   # 「收漲停」是買進候選的必要條件（濾網也要求），樣本全都有它，沒有對照組，不檢討

def _disabled_factors(st=None):
    st = STRAT if st is None else st
    d = ((st or {}).get("factors") or {}).get("disabled") or []
    return set(k for k in d if k in FACTORS and k not in FX_NO_TOUCH)

DISABLED_F = _disabled_factors()

PAUSE = {}   # 緊急煞車：{狀態: {since, why, policy}}，存在模擬單帳本 led["pause"]；解除日記在 led["brake_reset"]

BRAKE_N, BRAKE_MIN_WIN, BRAKE_MAX_LOSS = 6, 3, -6.0   # 最近 6 筆勝不到 3 筆、或累計虧超過 6% → 暫停
# 解除條件（2026-12-17 起不再依賴每週優化「寫入」新參數；原本 OPT_WRITE_PAUSED 期間煞車永遠不會解除）：
#   1) 暫停滿 BRAKE_COOL 個交易日（約一週，對應原本「等每週六重新檢討」的節奏）；或
#   2) 暫停之後每週優化真的換了這種盤的參數（新機制重新開始；只是重寫同一組參數不算）。
# 解除後只算解除日以後的單，要重新累積 BRAKE_N 筆才會再判斷，同一批虧損的單不會一解除就又觸發。
# 原本「每週六寫入就解除」在週五觸發時等於沒暫停（週六就解除），固定冷卻 5 個交易日比較一致。
BRAKE_COOL = 5

def _pol_key(p):
    p = dict(DEFAULT_POLICY, **(p if isinstance(p, dict) else {}))
    return (bool(p.get("on")), p.get("min_score"), p.get("max_streak"), bool(p.get("need_high")), round(float(p.get("tp") or 0), 4))

def brake_new_policy(state, pz):
    """暫停之後，每週優化換了這種盤的參數嗎（換了 → 新機制重新開始，煞車解除）。
    舊格式的暫停（沒記暫停時的參數）照舊規則：機制檔更新日期在暫停之後就算。"""
    upd = str(STRAT.get("updated") or "")
    if not pz or not upd or upd <= str(pz.get("since", "")):
        return False
    if "policy" not in pz:
        return True
    return _pol_key((STRAT.get("policy") or {}).get(state)) != _pol_key(pz.get("policy"))

def trading_days_after(d0, d1):
    """d0（不含）之後到 d1（含）有幾個交易日（平日扣掉證交所休市日；休市日沒載入時只扣週末）"""
    d0 = datetime.date.fromisoformat(str(d0)[:10]); d1 = datetime.date.fromisoformat(str(d1)[:10])
    return sum(1 for k in range(1, (d1 - d0).days + 1) if is_trading_day(d0 + datetime.timedelta(days=k)))

def pause_active(state):
    """緊急煞車中嗎：帳本有暫停紀錄、而且每週優化之後沒換這種盤的參數。
    暫停滿 BRAKE_COOL 個交易日的解除由每天收盤後的 update_brake 執行（寫進帳本），盤中版讀帳本就會跟著恢復。"""
    pz = PAUSE.get(state)
    return bool(pz) and not brake_new_policy(state, pz)

def policy_tp(state):
    """這個大盤狀態本週的停利比例；空頭（或不明）時用多頭的（模擬單、盤中版、回測共用同一個來源）"""
    return policy(state if state in ("多頭", "震盪") else "多頭")["tp"]

def intra_tp(intra, close_state=None):
    """尾盤 A／AR 模擬單的停利：用 13:00 盤中版當時的大盤狀態／停利（intraday.json 的 tp、state），
    和 13:02 通知、回測（state13）同一個時點。舊格式的 intraday.json 沒記，才退回用收盤後的大盤狀態。"""
    tp = (intra or {}).get("tp")
    if isinstance(tp, (int, float)) and 0 < tp < 0.2:
        return tp
    st = (intra or {}).get("state")
    return policy_tp(st if st else close_state)

def policy(state):
    """這個大盤狀態本週用的參數；空頭一律不買進；緊急煞車中也不買進"""
    if state == "空頭":
        return dict(DEFAULT_POLICY, on=False)
    p = (STRAT.get("policy") or {}).get(state or "多頭")
    p = dict(DEFAULT_POLICY, **p) if isinstance(p, dict) else dict(DEFAULT_POLICY)
    if pause_active(state):
        p["on"] = False
    return p

def load_pause(outdir=None):
    """從模擬單帳本讀緊急煞車狀態（盤中版先看剛保留下來的檔，再看網站、repo 備份）"""
    led = None
    for src in ([os.path.join(outdir, "paper.json")] if outdir else []) + [PAGES_URL + "paper.json", os.path.join(HERE, "data", "paper.json")]:
        try:
            if src.startswith("http"):
                led = http_json(src, tries=2)
            else:
                with open(src, encoding="utf-8") as f:
                    led = json.load(f)
            if isinstance(led, dict):
                break
        except Exception:
            led = None
    PAUSE.clear(); PAUSE.update((led or {}).get("pause") or {})
    for st in list(PAUSE):
        if pause_active(st):
            log("⚠ 緊急煞車中：大盤%s暫停出手（%s 起，%s）" % (st, PAUSE[st].get("since"), PAUSE[st].get("why")))

def brake_since(bp, st, led):
    """煞車累積的起點：這種盤的參數「真的換了」的那天（機制檔更新日），不是機制檔每次的更新日。
    恢復每週寫入後，同一組參數重寫一次不會把累積歸零（判斷方式和 brake_new_policy 一樣用 _pol_key）。
    bp = led["brake_pol"]：{狀態: {key: 參數, since: 起點}}；第一次沒有紀錄時用目前的機制檔更新日（和舊規則一樣）。"""
    key = list(_pol_key((STRAT.get("policy") or {}).get(st)))
    upd = str(STRAT.get("updated") or led.get("start") or "")
    cur = bp.get(st)
    if not isinstance(cur, dict) or "key" not in cur:
        bp[st] = dict(key=key, since=upd)
    elif list(cur["key"]) != key:
        log("緊急煞車：大盤%s的參數換了（%s → %s），模擬單從 %s 之後重新累積" % (st, cur["key"], key, upd))
        bp[st] = dict(key=key, since=upd)
    return str(bp[st].get("since") or "")

def update_brake(led, today):
    """每天收盤後檢查：目前機制下，多頭（尾盤 A）／震盪（減量 AR）最近 BRAKE_N 筆已結算的單成績太差 → 暫停那種盤。
    解除：暫停滿 BRAKE_COOL 個交易日，或每週優化換了這種盤的參數（見 BRAKE_COOL 的說明）；解除日記在 led["brake_reset"]，之後重新累積。"""
    pz = led.setdefault("pause", {})
    rs = led.setdefault("brake_reset", {})
    bp = led.setdefault("brake_pol", {})
    for st, md in (("多頭", "A"), ("震盪", "AR")):
        since = brake_since(bp, st, led)
        if st in pz:
            why = None
            if brake_new_policy(st, pz[st]):
                # 換參數那一刻（機制檔更新日）盤中版就已恢復出手 → 新機制的單從更新日之後算，不從今天才算
                why, rday = "每週優化換了這種盤的參數", str(STRAT.get("updated"))
            else:
                nd = trading_days_after(pz[st].get("since") or today, today)
                if nd >= BRAKE_COOL:
                    why, rday = "已暫停滿 %d 個交易日（%s 起），不必等每週優化寫入新參數" % (nd, pz[st].get("since")), str(today)
            if why:
                log("緊急煞車解除：大盤%s（%s）；之後的單重新累積 %d 筆才會再判斷" % (st, why, BRAKE_N))
                pz.pop(st); rs[st] = rday
        reset = str(rs.get(st) or "")
        cl = sorted([o for o in led["orders"] if o.get("mode") == md and o["st"] == "closed" and o.get("real") is not False
                     and o["d0"] >= since and o["d0"] > reset], key=lambda o: o["d0"])[-BRAKE_N:]
        if len(cl) < BRAKE_N or st in pz:
            continue
        w = sum(1 for o in cl if o["ret"] > 0); tot = sum(o["ret"] for o in cl)
        if w < BRAKE_MIN_WIN or tot < BRAKE_MAX_LOSS:
            pz[st] = dict(since=str(today), why="最近 %d 筆勝 %d 筆、累計 %+.1f%%" % (len(cl), w, tot),
                          policy=dict(DEFAULT_POLICY, **((STRAT.get("policy") or {}).get(st) or {})))
            log("ALERT date=%s 緊急煞車：大盤%s的模擬單最近 %d 筆勝 %d 筆、累計 %+.1f%%，明天起這種盤暫停出手，暫停滿 %d 個交易日（或每週優化換了這種盤的參數）自動恢復" % (
                today, st, len(cl), w, tot, BRAKE_COOL))

# ---------------------------------------------------------------- 規則判斷（核心）
def evaluate(code, name, I, disp, M, today):
    """回傳 dict(score, verdict, reasons, warns, buy, stop, take)"""
    R = []   # (加分, 說明)
    W = []   # 警示/扣分
    X = []   # 排除（避開）
    sc = 0
    F = []   # 觸發的條件代號（停用的也記，給每週檢討用）
    def add(p, txt, key):
        nonlocal sc
        F.append(key)
        if key in DISABLED_F:
            W.append("（已自動停用，不加分）%s" % txt); return
        sc += p; R.append((p, txt))
    def pen(p, txt, key):
        nonlocal sc
        F.append(key)
        if key in DISABLED_F:
            W.append("（已自動停用，不扣分）%s" % txt); return
        W.append("−%d %s" % (p, txt)); sc -= p

    c = I["c"]
    # ---- 加分：三大主軸 漲停 / 破新高 / 漲不停
    # 破新高分四級，只算最高的一級。某一級被自動停用時往下退到下一個沒停用的級別（破歷史新高一定也破一年新高），
    # 否則停用「歷史新高」會讓它反而輸給只破一年新高的。代號仍記原本那一級，給每週檢討用
    top = next((i for i, (k_, _, _, flag) in enumerate(FX_HIGH) if I[flag]), None)
    if top is not None:
        use = next((i for i in range(top, len(FX_HIGH)) if FX_HIGH[i][0] not in DISABLED_F), None)
        F.append(FX_HIGH[top][0])
        if use != top:
            W.append("（已自動停用，%s）%s" % ("改用下一級計分" if use is not None else "不加分", FX_HIGH[top][2]))
        if use is not None:
            sc += FX_HIGH[use][1]; R.append((FX_HIGH[use][1], FX_HIGH[use][2]))
    if I["limit_up"]:
        add(20, "今天收漲停", "lu")
        if I["lu_streak"] >= 2:
            add(15, "連續 %d 根漲停（連 2 根漲停 + 破新高最強）" % I["lu_streak"], "lu2")
    elif I["touched_lu"]:
        add(5, "盤中曾觸及漲停", "touch")
    elif I["pct"] >= 6:
        add(6, "今天大漲 %.1f%%（接近漲停）" % I["pct"], "big6")
    if I["nonstop"]:
        add(12, "漲不停（近10日 %+.0f%%，近5日 %+.0f%%）" % (I["ret10"], I["ret5"]), "nonstop")
    if I["lu_20"] >= 3 and not (I["limit_up"] and I["lu_streak"] >= I["lu_20"]):
        add(5, "近 20 天漲停 %d 次（股性活潑）" % I["lu_20"], "lu20")
    if I["vol_ratio"] >= 2:
        add(8, "成交量突然放大（約 20 日均量 %.1f 倍）" % I["vol_ratio"], "vol2")
    if I["lvl_cross"]:
        add(8, "站上整數關卡 %s" % fmt(I["lvl_cross_level"]), "lvl")
    if I["above_ma20"] and I["above_ma60"]:
        add(4, "站上月線與季線", "ma2060")
    if I["back_ma60"]:
        add(6, "剛站回季線（書：站回季線可買）", "backma60")
    # ---- 處置股
    d = disp.get(code)
    dinfo = None
    if d and d.get("end"):
        end = d["end"]
        if end >= today:
            near_high = I["gap_to_high"] <= 10 or I["new_high_120"]
            # 處置還剩幾個交易日（扣掉週末和證交所休市日，春節等長假前後才不會算錯出關日）
            days_left = sum(1 for k in range(1, (end - today).days + 1) if is_trading_day(today + datetime.timedelta(days=k)))
            dinfo = dict(end=end, days_left=days_left, times=d.get("times", 1))
            weak = I["falling"] or I["gap_to_high"] > 30
            if (near_high or I["lu_20"] >= 2) and not weak:
                pos = "創新高" if I["gap_to_high"] <= 0 else "再漲 %.0f%% 才回到一年高點" % I["gap_to_high"]
                add(15, "強勢處置股（處置到 %s，%s，近20天漲停 %d 次）" % (end.strftime("%m/%d"), pos, I["lu_20"]), "disp")
                if d.get("times", 1) >= 2:
                    add(5, "連續處置（飆股中的飆股）", "disp2")
            elif weak:
                W.append("處置中但已轉弱（%s），不算強勢處置股" % ("跌不停、近5日 %+.0f%%" % I["ret5"] if I["falling"] else "再漲 %.0f%% 才回到一年高點" % I["gap_to_high"]))
            else:
                W.append("處置中但不在高檔（再漲 %.0f%% 才回到一年高點），強度不足" % I["gap_to_high"])
            if days_left == 0:
                add(10, "今天是處置最後一天：明天出關（易漲難跌）", "disp_out1")
            elif days_left == 1:
                add(6, "明天是處置最後一天，後天出關", "disp_out2")
    # ---- 排除條件（避開）
    if I["limit_down"]:
        X.append("今天跌停（跌停一定賣、不買跌停）")
    if I["new_low"]:
        X.append("破一年新低（破底不買、不抄底）")
    if I["below_ma240"] and not I["new_high_60"]:
        X.append("在年線之下（跌破年線不買）")
    if I["falling"]:
        X.append("跌不停（近5日 %+.0f%%）" % I["ret5"])
    if I["ld_streak"] >= 2:
        X.append("連續跌停")
    # ---- 警示（不買但可觀察）
    if I["left_mountain"]:
        W.append("−15 左邊有山：一年內前高 %s 在上方，上檔有套牢壓力（硬要買只掛接近跌停或前波低點）" % fmt(I["left_peak"]))
        sc -= 15
    elif not I["new_high_250"] and 0 < I["gap_to_high"] <= 3:
        pen(8, "距前高 %s 只差 %.1f%%：差一點不買，確認突破前高才進" % (fmt(I["high_250"]), I["gap_to_high"]), "near_high")
    if I["just_under_lvl"] and not I["lvl_cross"]:
        pen(6, "接近整數關卡 %s（壓力），不追、宜低掛；要站上 %s 以上才算突破" % (fmt(I["lvl_above"]), fmt(I["lvl_above"] + tick(I["lvl_above"]))), "under_lvl")
    if I["lu_opened"]:
        pen(10, "連續漲停後今天打開：持有者要拔檔", "lu_open")
    if I["limit_up"] and not I["new_high_250"]:
        W.append("漲停但沒破新高，上檔有壓力，宜低掛不追")
    if I["pct"] >= 9 and I["drop_from_high60"] > 0 and I["h"] > I["c"] * 1.03:
        W.append("盤中拉高後回落，留上影線")
    if M.get("state") == "空頭":
        W.append("大盤偏空：只賣不買，持股降到 1/10")
        if OLD_RULES: sc -= 10
    elif M.get("state") == "震盪":
        if OLD_RULES: sc -= 3
    # 大盤不再扣分（2026-12-11 起），只靠下面的濾網擋掉買進候選，避免罰兩次

    # ---- 結論
    if X:
        verdict = "避開"
    elif sc >= min(45, policy(M.get("state")).get("min_score", 45)) and not I["left_mountain"]:
        verdict = "買進候選"
    elif sc >= 20:
        verdict = "觀察"
    else:
        verdict = "不符合"
    if M.get("state") == "空頭" and verdict == "買進候選":
        verdict = "觀察"
    # 濾網：收漲停、分數門檻、連續漲停上限、要不要破一年新高——參數依大盤狀態取自每週自動優化的機制
    if verdict == "買進候選":
        P = policy(M.get("state"))
        why = []
        if not I["limit_up"]:
            why.append("今天沒有收在漲停（回測：沒收漲停的隔天勝率只有約五成）")
        if sc < P["min_score"]:
            why.append("分數 %d 未達本週門檻 %d 分" % (sc, P["min_score"]))
        if I["lu_streak"] > P["max_streak"]:
            why.append("已連續 %d 根漲停，超過本週上限 %d 根（隔天跌停風險變高）" % (I["lu_streak"], P["max_streak"]))
        if P["need_high"] and not I["new_high_250"]:
            why.append("本週機制要求破一年新高")
        if M.get("state") not in (None, "多頭"):
            if P["on"]:
                why.append("大盤不是多頭（回測：震盪盤隔天跌停機率加倍）")
            else:
                why.append("大盤%s：本週機制在這種盤不出手（回測或最近驗證勝率不夠）" % M.get("state"))
        elif not P["on"]:
            # 2026-12-20 起：多頭暫停（緊急煞車）或每週優化把多頭設成不出手時，候選、模擬單 A／B 也跟著停，和網站「暫停出手」一致
            why.append("大盤多頭：%s" % ("緊急煞車暫停出手（最近模擬單成績太差）" if pause_active("多頭") else "本週機制在這種盤不出手（回測或最近驗證勝率不夠）"))
        if why:
            verdict = "觀察"
            W.extend("濾網：" + w for w in why)

    # ---- 買點（明天用：今天收盤 = 明天平盤）
    flat = c
    low8 = round_up_tick(flat * 0.92)
    lu_next = limit_up(flat)
    buy = []
    if verdict in ("買進候選", "觀察"):
        if I["new_ath"] or (I["new_high_250"] and I["limit_up"]):
            buy.append("強勢破新高：先用 1/3 資金市價買（或漲停價排隊），其餘低掛平盤 %s 附近" % fmt(flat))
        if I["limit_up"] and not I["new_high_250"]:
            buy.append("漲停但未破新高：低掛為主，掛平盤下 3%%~8%%（%s ~ %s）" % (fmt(round_up_tick(flat * 0.97)), fmt(low8)))
        if dinfo and dinfo["days_left"] == 0:
            buy.append("處置出關前一天：13:25 後最後一盤以漲停價 %s 掛買（小量試做）" % fmt(lu_next))
        if dinfo and dinfo["days_left"] >= 1:
            buy.append("處置期間：低掛平盤下 8%% 附近（%s），等出關前一天最後一盤再加" % fmt(low8))
        if I["just_under_lvl"] and not I["lvl_cross"]:
            buy.append("等站上整數關卡 %s 以上再買" % fmt(I["lvl_above"] + tick(I["lvl_above"])))
        if not I["new_high_250"] and 0 < I["gap_to_high"] <= 3:
            buy.append("等收盤突破前高 %s 再買" % fmt(I["high_250"]))
        if not buy:
            buy.append("低掛平盤下最多 8%%（%s ~ %s），愈低愈好；13:20 後下單" % (fmt(flat), fmt(low8)))
        buy.append("資金：先 3 成；買進就跌要快停損，不攤平")
    elif verdict == "避開":
        buy.append("不買。若已持有：%s" % ("跌停一定賣，隔天再低買" if I["limit_down"] else "弱勢股反彈就賣，先殺 1/3 再 1/3"))

    # ---- 停損 / 停利（假設以今天收盤價買進）
    cost = c
    stop10 = round_down_tick(cost * 0.90)
    stop = ["停損：跌破 %s（成本 -10%%）就賣；漲回成本以上可再補回" % fmt(stop10)]
    if I["new_ath"] or I["new_high_250"]:
        sup = I["ath"] if I["new_ath"] else I["high_250"]
        stop.append("突破後舊高 %s 變支撐，收盤跌回其下方而且收不回 → 先賣一半" % fmt(sup))
    stop.append("跌停一定賣；連續漲停後打開要賣")
    take = []
    if verdict in ("買進候選", "觀察") and I["limit_up"]:
        _tp = policy(M.get("state") if M.get("state") in ("多頭", "震盪") else "多頭")["tp"]
        take.append("短線隔日沖（13:25 尾盤買進的話）：明天掛 +%d%% 賣（%s），開盤就超過就開盤賣；沒碰到收盤前賣；跌停一定賣"
                    % (round(_tp * 100), fmt(round_down_tick(c * (1 + _tp)))))
    take += ["若改成長抱：+20%% (%s) 起開始停利；+25%% (%s) 拔 1/3、+30%% (%s) 再拔 1/3，剩 1/3 長抱"
            % (fmt(round_down_tick(cost * 1.2)), fmt(round_down_tick(cost * 1.25)), fmt(round_down_tick(cost * 1.3)))]
    if I["lvl_above"]:
        L = I["lvl_above"]
        take.append("整數關卡 %s 前先賣（約 %s~%s 先拔檔）" % (fmt(L), fmt(round_down_tick(L * 0.95)), fmt(round_down_tick(L * 0.98))))
    take.append("漲上去後從最高點回落 11% 賣 8 成（破新高股）")
    take.append("活潑股未漲停時可掛漲 9%% (%s) 先賣，再低 15%% 買回" % fmt(round_down_tick(flat * 1.09)))

    gn = group_note(code, M)
    if gn:
        W.append(gn) if verdict in ("買進候選", "觀察") else None
    return dict(code=code, name=name, score=sc, verdict=verdict, reasons=R, warns=W, excl=X,
                buy=buy, stop=stop, take=take, I=I, disp=dinfo, fk=F)

# ---------------------------------------------------------------- 報告
CSS = """
body{font-family:"Microsoft JhengHei","PingFang TC",sans-serif;margin:0;background:#f6f7f9;color:#1d2330}
.wrap{max-width:1100px;margin:0 auto;padding:20px}
h1{font-size:24px;margin:4px 0}h2{font-size:19px;margin:26px 0 10px;border-left:5px solid #c0392b;padding-left:8px}
.sub{color:#667;font-size:13px}
.card{background:#fff;border-radius:10px;padding:14px 16px;margin:10px 0;box-shadow:0 1px 3px rgba(0,0,0,.08)}
.mk{display:flex;gap:18px;flex-wrap:wrap}.mk div{min-width:150px}
.big{font-size:22px;font-weight:700}
.up{color:#d0021b}.dn{color:#0a8f3c}
table{width:100%;display:block;overflow-x:auto;border-collapse:collapse;background:#fff;font-size:14px}
th,td{padding:7px 8px;border-bottom:1px solid #eceef2;text-align:left;vertical-align:top}
th{background:#fafbfc;font-weight:600;position:sticky;top:0}
.tag{display:inline-block;padding:1px 7px;border-radius:9px;font-size:12px;margin:1px 2px;background:#eef1f5}
.t-buy{background:#fde2e2;color:#a8071a;font-weight:700}.t-watch{background:#fff3cd;color:#8a6100}
.t-avoid{background:#e2f3e8;color:#0a6b2f}.t-no{background:#eef1f5;color:#556}
.state-多頭{color:#d0021b}.state-空頭{color:#0a8f3c}.state-震盪{color:#b8860b}
details{margin:4px 0}summary{cursor:pointer;color:#2457c5}
ul{margin:4px 0 4px 18px;padding:0}li{margin:2px 0}
.warn{color:#9a5b00}.ex{color:#0a6b2f}
input{font-size:16px;padding:6px 8px;width:140px}button{font-size:15px;padding:6px 12px}
.small{font-size:12px;color:#778}
.nav{position:sticky;top:0;z-index:5;display:flex;gap:6px;overflow-x:auto;padding:8px 0;margin:6px 0 0;background:#f6f7f9;-webkit-overflow-scrolling:touch;scrollbar-width:none}
.nav::-webkit-scrollbar{display:none}
.nav a{flex:none;padding:7px 13px;border-radius:18px;background:#fff;box-shadow:0 1px 2px rgba(0,0,0,.12);color:#1d2330;text-decoration:none;font-size:14px}
h2[id]{scroll-margin-top:56px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(330px,1fr));gap:10px;margin:10px 0}
.sc{background:#fff;border-radius:10px;padding:10px 12px;box-shadow:0 1px 3px rgba(0,0,0,.08)}
.sc .hd{display:flex;justify-content:space-between;align-items:baseline;gap:8px}
.sc .px{margin:3px 0 4px}
.sc .buy{margin-top:6px;padding-top:6px;border-top:1px dashed #e3e6ea;font-size:14px}
.sc .score{font-weight:700;white-space:nowrap}
.lst>div{display:flex;justify-content:space-between;gap:8px;padding:7px 0;border-bottom:1px solid #eceef2}
.lst>div>span:last-child{text-align:right;white-space:nowrap}
@media (max-width:600px){
 body{font-size:16px}.wrap{padding:12px}h1{font-size:20px}h2{font-size:18px;margin:20px 0 8px}
 .card{padding:12px}.mk{gap:10px}.mk div{min-width:calc(50% - 10px)}.big{font-size:20px}
 .small{font-size:13px}button{min-height:40px}table{font-size:13px}th,td{padding:5px 6px}
 .grid{grid-template-columns:1fr}
}
"""

REGIME = {
    "多頭": ("適合：短線（尾盤隔日沖）", "波段策略（動能輪動、箱型突破等）在 12/9 的一次性研究裡都不如短線。"),
    "震盪": ("適合：短線但減量（只做最強的漲停股，用零股或 3 成以下資金）", "震盪時模型不列買進候選，只放觀察。波段在震盪期的一次性研究是虧損，不建議。"),
    "空頭": ("適合：觀望（只賣不買，持股降到 1/10，可用 0050 避險）", "短線和波段在空頭都不建議，等大盤轉多（轉多當天會通知你）。"),
}

def load_bt():
    """回測程式產生的摘要（backtest_summary.json，由 --backtest 的 BTJSON 輸出存成）"""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "backtest_summary.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

BT_CAVEAT = "回測股票池含期間下市的股票（多數只有日K，另外統計）；主要勝率假設收盤鎖漲停也買得到，實際會比較差"

def s_bt_text(bt):
    """S 做空試跑的回測成績（backtest_summary.json 的 short_s，和模擬單同一套規則與成本），沒有資料就不寫數字"""
    bt = bt or {}
    ss = bt.get("short_s") or {}
    by = ss.get("by") or {}
    per = bt.get("period") or ["?", "?"]
    parts = []
    for st in ("空頭", "震盪", "多頭"):
        g = by.get(st)
        if g and g.get("n"):
            parts.append("%s %d 筆（%d 天）勝率 %.0f%%（保守估計 %.0f%%）、平均每筆 %+.2f%%" % (st, g["n"], g.get("days", 0), g["w"], g.get("lb", 0), g["r"]))
        else:
            parts.append("%s 沒有樣本" % st)
    if not by:
        return "回測數字還沒更新（等下次每週回測）；"
    return "回測 %s～%s（同一套規則、已扣成本、含下市股；S 只在空頭下單，震盪、多頭只是對照）：%s。空頭日很少、樣本集中在少數幾天，數字只供參考；" % (per[0], per[1], "；".join(parts))

def bt_regime_note(st):
    bt = load_bt(); g = (bt.get("regime") or {}).get(st)
    if not g:
        if st == "空頭":
            return "空頭時模型直接不給買進候選，所以沒有回測樣本。" + REGIME[st][1]
        return "（尚無回測數字）" + REGIME[st][1]
    return ("回測 %s~%s：大盤%s時，最強漲停股（不看大盤濾網）尾盤買、隔天 %s 或收盤賣，勝率 %.0f%%、平均每筆 %+.2f%%（已扣成本）、隔天跌停 %.0f%%，樣本 n=%d 筆%s。"
            "%s含處置股加分。⚠ %s。%s") % (bt["period"][0], bt["period"][1], st,
                                         ("+%d%%" % round(bt["tp"].get(st, bt["tp"].get("多頭", 0.06)) * 100)) if bt.get("tp") else "+6%", g["w"], g["r"], g["ld"], g["n"], sure_text(g.get("ns"), g.get("ws"), g.get("rs")),
                                         bt_method(bt), BT_CAVEAT, REGIME[st][1])

def sure_text(n, w, r):
    """保守對照：只算收盤沒鎖漲停、確定買得到的"""
    if n is None:
        return ""
    return "（假設收盤鎖漲停也買得到；只算確定買得到的：%s）" % (("%d 筆、勝率 %.0f%%、平均 %+.2f%%" % (n, w or 0, r or 0)) if n else "0 筆")

def bt_method(bt):
    """回測摘要是用哪種算法產生的（給網頁說明）"""
    if bt.get("select"):
        return "用 %s 的盤中資料選股（不偷看收盤）；13:25 漲停價掛買，收盤鎖漲停時排隊多半買不到，所以另列「確定買得到」的成績。" % bt["select"]
    return "⚠ 舊算法：用收盤資料選股、收盤鎖漲停也當作買得到，數字偏高。已排除一字漲停買不到的、"

def sell_rule_text(state):
    """隔天賣法（跟著本週機制的停利），盤中版說明和通知共用"""
    P = policy(state if state in ("多頭", "震盪") else "多頭")
    tp = round(P["tp"] * 100)
    return "隔天賣法：掛買價 +%d%% 賣（本週機制），開盤就超過就開盤賣；沒碰到就收盤前賣；跌停一定賣。" % tp

def bt_cand_note():
    bt = load_bt(); c = bt.get("cand") or {}
    if not c.get("na"):
        return "（尚無回測數字）"
    if bt.get("select"):
        return ("回測 %s~%s：%s 盤中選出的買進候選、13:25 漲停價掛買，勝率 %.0f%%、平均每筆 %+.2f%%（已扣成本）、隔天跌停 %.0f%%，n=%d 筆%s。"
                "實際成交率要靠真實下單紀錄（模擬單區）。⚠ %s。" % (bt["period"][0], bt["period"][1], bt["select"], c["wa"], c["ra"], c["lda"], c["na"],
                sure_text(c.get("ns"), c.get("ws"), c.get("rs")), BT_CAVEAT))
    return ("回測 %s~%s：買進候選尾盤買 勝率 %.0f%%、平均每筆 %+.2f%%（已扣成本）、隔天跌停 %.0f%%，樣本 n=%d 筆（一字漲停買不到的 %d 筆不算）。⚠ 舊算法用收盤資料選股，數字偏高；%s。"
            % (bt["period"][0], bt["period"][1], c["wa"], c["ra"], c["lda"], c["na"], (bt.get("locked") or {}).get("A_buy", 0), BT_CAVEAT))


def vtag(v):
    cls = {"買進候選": "t-buy", "觀察": "t-watch", "避開": "t-avoid"}.get(v, "t-no")
    return '<span class="tag %s">%s</span>' % (cls, v)

def pct_html(p):
    if p is None: return "-"
    cls = "up" if p > 0 else ("dn" if p < 0 else "")
    return '<span class="%s">%+.2f%%</span>' % (cls, p)

def detail_html(e):
    I = e["I"]; h = html.escape
    out = []
    out.append("<b>加分理由</b><ul>" + "".join("<li>+%d %s</li>" % (p, h(t)) for p, t in e["reasons"]) + "</ul>" if e["reasons"] else "")
    if e["excl"]:
        out.append('<b class="ex">排除（避開）</b><ul>' + "".join('<li class="ex">%s</li>' % h(t) for t in e["excl"]) + "</ul>")
    if e["warns"]:
        out.append('<b class="warn">注意</b><ul>' + "".join('<li class="warn">%s</li>' % h(t) for t in e["warns"]) + "</ul>")
    out.append("<b>買點（明天）</b><ul>" + "".join("<li>%s</li>" % h(t) for t in e["buy"]) + "</ul>")
    if e["verdict"] in ("買進候選", "觀察"):
        out.append("<b>停損</b><ul>" + "".join("<li>%s</li>" % h(t) for t in e["stop"]) + "</ul>")
        out.append("<b>停利／賣出</b><ul>" + "".join("<li>%s</li>" % h(t) for t in e["take"]) + "</ul>")
    out.append('<div class="small">收 %s｜月線 %s｜季線 %s｜年線 %s｜一年高 %s｜歷史高 %s｜量比 %.1f 倍｜資料日 %s</div>' % (
        fmt(I["c"]), fmt(I["ma20"]), fmt(I["ma60"]), fmt(I["ma240"]), fmt(I["high_250"]), fmt(I["ath"]), I["vol_ratio"], I["date"]))
    return "".join(out)

def render(title, M, evals, extra_note="", mode="daily"):
    h = html.escape
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    P = ['<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8"><title>%s</title><style>%s</style></head><body><div class="wrap">' % (h(title), CSS)]
    P.append("<h1>%s</h1><div class='sub'>產生時間 %s｜小誠誠短線選股模型 %s｜僅供參考，不是投資建議</div><!--NAV-->" % (h(title), now, VERSION))
    if M:
        st = M.get("state", "-")
        P.append("<h2>大盤判斷</h2><div class='card'><div class='mk'>")
        P.append("<div>行情<br><span class='big state-%s'>%s</span></div>" % (st, st))
        if M.get("taiex"):
            P.append("<div>加權指數<br><span class='big'>%s</span> %s<br><span class='small'>月線 %s／季線 %s<br>指數資料日 %s%s</span></div>" % (
                fmt(M["taiex"]), pct_html(M["taiex_pct"]), fmt(M["taiex_ma20"]), fmt(M["taiex_ma60"]), M.get("taiex_date"),
                " <b style='color:#d0021b'>⚠ 不是今天</b>" if M.get("snap_date") and M.get("taiex_date") != M.get("snap_date") else ""))
        if M.get("w_avg") is not None:
            P.append("<div>4 大權值股平均<br><span class='big'>%s</span><br><span class='small'>%s</span></div>" % (
                pct_html(M["w_avg"]), "、".join("%s %s" % (n, pct_html(p)) for _, n, _, p in M["weights"])))
        P.append("<div>漲停／跌停家數<br><span class='big'><span class='up'>%d</span> / <span class='dn'>%d</span></span></div>" % (M["n_lu"], M["n_ld"]))
        P.append("</div><p><b>建議：</b>%s</p>" % h(M["advice"]))
        if st == "多頭" and M.get("taiex") and M.get("taiex_ma60") and M["taiex"] < M["taiex_ma60"]:
            P.append("<p class='small'><b>⚠ 指數還在季線下</b>（%s，季線 %s）。大盤判斷是計分制：指數在月線、季線之上各 +1、之下各 −1，"
                     "4 大權值股平均漲超過 1%% +1、漲停家數遠多於跌停 +1，滿 2 分算多頭。今天是靠權值股和漲停家數撐到多頭，"
                     "不是站回季線；這種多頭比較容易隔天又變回震盪。下面的「轉多預警」是另一個比較慢的指標，兩者不一定同時成立。</p>" % (
                         fmt(M["taiex"]), fmt(M["taiex_ma60"])))
        if st in REGIME:
            P.append("<p style='font-size:17px'><b>🧭 現在%s</b></p><p class='small'>%s</p>" % (h(REGIME[st][0]), h(bt_regime_note(st))))
        for n in M["notes"]:
            P.append("<p class='warn'>⚠ %s</p>" % h(n))
        P.append("</div>")
    if extra_note:
        P.append("<div class='card'>%s</div>" % extra_note)
    rd = sorted([e for e in evals if e.get("reduce")], key=lambda e: (bool(e.get("lu_lock")), -e["score"]))   # 和通知同順序：沒鎖死的先
    if rd:
        P.append("<h2>震盪減量名單（%d 檔）</h2><div class='card'><p>今天大盤震盪，模型不列買進候選；下面這些是<b>只被大盤濾網擋下</b>的最強漲停股（其他條件都符合買進候選）。"
                 "%s隔天跌停機率比多頭高，所以只用一半金額：每檔約 %s 元、最多 %d 檔。"
                 "模擬單會另外記成「A 震盪減量」組。點股票名稱可看評分明細（卡片在觀察名單裡）。</p><p>%s</p></div>" % (
            len(rd), h(notify_basis("震盪")), format(SAT_POS["震盪"], ","), SAT_MAXN, "、".join("<a href='#c%s'><b>%s %s</b></a>（%d 分%s）" % (h(e["code"]), h(e["code"]), h(e["name"]), e["score"], "，漲停鎖死可能買不到" if e.get("lu_lock") else "") for e in rd[:10])))
    groups = [("買進候選", "買進候選（符合書中強勢條件）"), ("觀察", "觀察名單（有條件但還差一點）"), ("避開", "避開（符合書中不買條件）"), ("不符合", "不符合")]
    for key, label in groups:
        g = [e for e in evals if e["verdict"] == key]
        if not g or (mode == "daily" and key == "不符合"):
            continue
        g.sort(key=lambda e: -e["score"])
        P.append("<h2 id='g%d'>%s（%d 檔）</h2>" % ([k for k, _ in groups].index(key), label, len(g)))
        nout = sum(1 for e in g if e.get("pre_out"))
        if nout:
            P.append("<p class='small'>每日清單原本只列「初選」內的股票（今天漲 5%% 以上、或成交值前 60、或處置股，而且成交量 300 張以上）。"
                     "全市場評分達「%s」共 %d 檔，其中 %d 檔在初選內、%d 檔不在初選內；不在初選的已標「不在初選」並寫出原因，差異是初選條件造成的。</p>" % (key, len(g), len(g) - nout, nout))
        fold = key in ("避開", "不符合") and mode == "daily"
        if fold:
            P.append("<details><summary>展開 %d 檔</summary>" % len(g))
        P.append("<div class='grid'>")
        for e in g:
            I = e["I"]
            tags = [t for _, t in e["reasons"]][:4]
            key_txt = "".join("<span class='tag'>%s</span>" % h(t.split("（")[0]) for t in tags)
            if e["excl"]: key_txt += "".join("<span class='tag t-avoid'>%s</span>" % h(t.split("（")[0]) for t in e["excl"])
            if e["warns"]: key_txt += "".join("<span class='tag t-watch'>%s</span>" % h(t.split("：")[0].split("（")[0]) for t in e["warns"][:2])
            if e.get("pre_out"): key_txt = "<span class='tag t-watch'>不在初選：%s</span>" % h(e["pre_out"]) + key_txt
            first_buy = h(e["buy"][0]) if e["buy"] else ""
            P.append("<div class='sc' id='c%s'><div class='hd'><span><b style='font-size:17px'>%s %s</b></span><span class='score'>%d 分</span></div>"
                     "<div class='px'>收盤 <b>%s</b>　%s</div><div>%s</div>"
                     "<div class='buy'>%s%s</div>%s<details><summary>完整判斷</summary>%s</details></div>" % (
                h(e["code"]), h(e["code"]), h(e["name"]), e["score"], fmt(I["c"]), pct_html(I["pct"]), key_txt,
                ("<b>明天買點：</b>" + first_buy) if first_buy else "",
                ("<br><span class='small'>%s</span>" % h(e["stop"][0])) if e["verdict"] != "避開" and e["stop"] else "", ey_html(e.get("eys")), detail_html(e)))
        P.append("</div>")
        if fold:
            P.append("</details>")
    P.append(RULES_HTML)
    P.append("<h2>執行紀錄</h2><div class='card small'><details><summary>展開（給檢查用）</summary>%s</details></div>" % "<br>".join(h(x) for x in LOG[-40:]))
    P.append("</div></body></html>")
    return "".join(P)

RULES_HTML = """
<h2>模型怎麼選股（書中規則對照）</h2><div class='card'><details><summary>展開看完整規則和研究結果</summary>
<b>第一步 看大盤</b>：用 4 大權值股（台積電、聯發科、鴻海、廣達）平均漲跌當大盤基準，加上加權指數是否在月線、季線之上、漲停跌停家數，分成多頭／震盪／空頭。空頭只賣不買、持股降到 1/10；震盪買一檔賣一檔。<br>
<b>第二步 找資金流向</b>：當天漲幅大（≥5%）、成交值前段、處置中的股票先進入初選。<br>
<b>第三步 評分</b>（三大主軸：漲停、破新高、漲不停）：破歷史新高 +30、破一年新高 +22、破半年高 +15；收漲停 +20、連續漲停再 +15；漲不停 +12；強勢處置股 +15（接近高點或近 20 天漲停 2 次以上，且沒有跌不停、再漲 30% 以內就回到一年高點；連續處置 +5）、處置股明天出關 +10、後天出關 +6；爆量 +8；站上整數關卡 +8；站回季線 +6；站上月線季線 +4。<br>
<b>第四步 排除</b>：跌停、破一年新低、在年線下、跌不停、連續跌停 → 避開。左邊有山 −15、距前高差一點 −8、壓在整數關卡下 −6、連續漲停打開 −10（網頁上每條扣分前面都寫了分數）。大盤狀態不扣分，只決定能不能列買進候選（2026-12-11 起）。<br>
<b>結論</b>：沒有排除條件、今天收漲停，而且符合「本週機制」的分數門檻、連續漲停上限（預設 45 分、3 根，每週六依回測自動調整，見上方「本週機制」）→ 買進候選；大盤多頭正常做、震盪減量、空頭不買；20 分以上沒過濾網 → 觀察；有排除條件 → 避開。<br>
<b>買點</b>：低掛平盤下最多 8%、愈低愈好、13:20 後下單；強勢破新高先 1/3 資金市價、其餘低掛平盤；處置股出關前一天 13:25 後漲停價買。<br>
<b>賣點</b>：成本 −10% 停損；+20% 起分批停利（25% 拔 1/3、30% 再拔 1/3）；整數關卡前先賣；高點回落 11% 賣 8 成；跌停必賣；連續漲停打開要賣。<br><br>
<b>⚠ 以下幾段是 2026-12-09 的一次性研究數字，不會隨回測自動更新，而且回測只含現存股票、勝率可能高估。</b><br><b>短線還是波段（已驗證）</b>：我回測了 4 種波段策略（趨勢跟隨站上季線、箱型突破口字法、動能輪動、強勢股抱牢用書中出場），在 240 天裡都不如短線尾盤隔日沖：波段勝率只有 25%~44%，平均每天報酬 0.04%~0.23%，短線多頭時每筆 +3%。所以模型以短線為主，依大盤狀態顯示「現在適合」的做法。<br><b>美股（已驗證）</b>：前一晚費城半導體指數跌超過 3% 時，盤中尾盤版會提醒減量（回測勝率降到約 65%、隔天跌停機率約 8%）。「持有那晚美股大跌就開盤先賣」「大漲就多抱一天」回測都沒有比較好，所以沒採用。<br><b>族群比價（已驗證）</b>：每檔候選會顯示所屬族群今天的平均漲幅、同族群漲停股。240 天回測：族群同步走強（平均漲 2% 以上）的候選，尾盤買勝率約 76%；族群下跌時約 68%，所以族群只當參考、不當門檻。書中「同族群一檔漲停、隔天買沒漲的落後股」我也用 240 天、14 萬筆資料測過：扣掉手續費和稅後平均是虧損（相關性最高的配對也只是打平），所以<b>沒有</b>放進買進訊號。<br><b>以下書中規則目前無法自動判斷，要自己看</b>：外資買超與目標價、融券最後回補日（軋空）、生活時事聯想概念股、現金增資／減資／除權息日程、新股申購、周轉率（需要股本資料，暫用成交量倍數代替）、你自己的庫存損益與帳戶淨值（加碼或減碼要看你的帳戶）。<br>
<b>我自己推定的數字</b>（書沒寫明確門檻）：「漲不停」= 近10日漲 ≥20% 且在 5 日線上，或近 5 日至少 4 天收紅且累漲 ≥10%；「左邊有山」= 半年到一年內有高於現價 2% 以上的前高；「差一點」= 距前高 3% 內；爆量 = 20 日均量 2 倍；分數門檻 45/20。
</details></div>
"""

# ---------------------------------------------------------------- 主流程
def is_stock(code):
    return bool(re.match(r"^[1-9]\d{3}$", code))

def analyze(code, snap, disp, M, today):
    s = snap.get(code)
    bars, ath, mk = fetch_history(code, s["mkt"] if s else None, today)
    bars = merge_today(bars, s)
    BARS[code] = bars
    I = indicators(bars, ath)
    name = (s or {}).get("name") or (disp.get(code) or {}).get("name") or code
    return evaluate(code, name, I, disp, M, I["date"])

def save_and_open(name, content):
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    try:
        webbrowser.open("file:///" + path.replace("\\", "/"))
    except Exception:
        pass
    log("報告已存：%s" % path)
    return path

def run_daily(max_n=220):
    log("== 小誠誠短線選股模型 %s：產生今日清單 ==" % VERSION)
    load_holidays()
    snap, sdate = fetch_today()
    if not snap:
        log("❌ 抓不到當日行情，請確認網路後再試。")
        save_and_open("錯誤.html", render("執行失敗", None, []))
        return
    disp = fetch_disposal()
    M = market_state(snap)
    M["indm"] = fetch_industry(); M["ist"] = group_stats(snap, M["indm"])
    log("大盤：%s（4大權值股平均 %s%%）" % (M["state"], "%.2f" % M["w_avg"] if M["w_avg"] is not None else "-"))
    # 初選
    pool = []
    for code, s in snap.items():
        if not is_stock(code) or (s["c"] or 0) < 5:
            continue
        if (s["v"] or 0) < 300000:  # 少於 300 張
            continue
        if s.get("pct") is None:
            continue
        pool.append(s)
    pool_set = set()
    for s in pool:
        if s["pct"] >= 5:
            pool_set.add(s["code"])
    for s in sorted(pool, key=lambda s: -s["val"])[:60]:
        pool_set.add(s["code"])
    for code in disp:
        if code in snap and is_stock(code):
            pool_set.add(code)
    codes = sorted(pool_set, key=lambda c: -(snap[c]["pct"] or 0))[:max_n]
    log("初選 %d 檔，開始逐檔抓歷史 K 線（約 %d 秒）..." % (len(codes), int(len(codes) * 0.8)))
    evals = []
    for i, code in enumerate(codes, 1):
        try:
            evals.append(analyze(code, snap, disp, M, sdate))
        except Exception as e:
            log("  略過 %s：%s" % (code, str(e)[:80]))
        if i % 20 == 0:
            log("  進度 %d/%d" % (i, len(codes)))
        time.sleep(0.25)
    d = (sdate or datetime.date.today()).isoformat()
    nb = sum(1 for e in evals if e["verdict"] == "買進候選")
    nw = sum(1 for e in evals if e["verdict"] == "觀察")
    log("完成：買進候選 %d 檔、觀察 %d 檔" % (nb, nw))
    content = render("小誠誠短線選股模型 每日清單 %s" % d, M, evals)
    save_and_open("每日清單_%s.html" % d, content)
    # 也存一份 JSON 方便之後比對
    try:
        js = [dict(code=e["code"], name=e["name"], verdict=e["verdict"], score=e["score"], close=e["I"]["c"],
                   pct=round(e["I"]["pct"], 2), reasons=[t for _, t in e["reasons"]], warns=e["warns"], excl=e["excl"],
                   buy=e["buy"], stop=e["stop"], take=e["take"]) for e in evals]
        with open(os.path.join(OUT_DIR, "每日清單_%s.json" % d), "w", encoding="utf-8") as f:
            json.dump(dict(date=d, market={k: v for k, v in M.items() if k in ("state", "advice", "w_avg", "n_lu", "n_ld", "notes")},
                           stocks=js), f, ensure_ascii=False, indent=1, default=str)
    except Exception:
        pass

def run_query(codes):
    log("== 小誠誠短線選股模型 %s：查詢 %s ==" % (VERSION, " ".join(codes)))
    load_holidays()
    snap, sdate = fetch_today()
    disp = fetch_disposal()
    M = market_state(snap) if snap else {"state": "-", "advice": "大盤資料抓取失敗", "notes": [], "weights": [], "w_avg": None, "n_lu": 0, "n_ld": 0}
    if snap:
        M["indm"] = fetch_industry(); M["ist"] = group_stats(snap, M["indm"])
    evals = []
    for code in codes:
        code = code.strip().upper().replace(".TW", "").replace(".TWO", "")
        if not code:
            continue
        try:
            e = analyze(code, snap, disp, M, sdate)
            evals.append(e)
            log("")
            log("【%s %s】收 %s（%+.2f%%） → %s（%d 分）" % (e["code"], e["name"], fmt(e["I"]["c"]), e["I"]["pct"], e["verdict"], e["score"]))
            for p, t in e["reasons"]: log("  +%d %s" % (p, t))
            for t in e["excl"]: log("  ✗ %s" % t)
            for t in e["warns"]: log("  ! %s" % t)
            for t in e["buy"]: log("  買：%s" % t)
            if e["verdict"] != "避開":
                for t in e["stop"][:1]: log("  %s" % t)
        except Exception as ex:
            log("查不到 %s：%s" % (code, ex))
    if evals:
        save_and_open("查詢_%s_%s.html" % ("_".join(e["code"] for e in evals[:5]), datetime.datetime.now().strftime("%m%d_%H%M")),
                      render("個股查詢：%s" % "、".join("%s %s" % (e["code"], e["name"]) for e in evals), M, evals, mode="query"))


# ---------------------------------------------------------------- 模擬單（每天自動記錄、隔天對帳）
PAGES_URL = "https://a0983488865-sys.github.io/sus-stock-picker/"
PAPER_BUY_DISC = 0.0      # 掛價 = 平盤 × (1 - 折扣)；回測後調整
PAPER_TP = 0.06           # 第二天漲到 +6% 先賣（賣8買8 的精神，回測後調整）
COST = 0.00585            # 來回手續費+證交稅（不含最低手續費和滑價；波段研究、C 組用）
FEE_RATE, FEE_MIN, TAX = 0.001425, 20, 0.003   # 手續費率、每筆最低手續費（元，整股）、證交稅（賣出）
SLIP = 0.001              # 每邊滑價緩衝：買賣都在收盤／開盤競價或掛價成交，正常滑價很小，留一點給小型股的價差和衝擊

def trade_cost(amount=None):
    """現股來回成本（比例）：手續費兩邊（每筆最低 FEE_MIN 元）＋證交稅＋兩邊滑價緩衝。
    amount＝每筆部位金額；部位小時最低手續費會讓成本變高（12,000 元約 0.83%、6,000 元約 1.17%）"""
    if not amount:
        return COST + 2 * SLIP
    fee = max(FEE_MIN, amount * FEE_RATE)
    return 2 * fee / amount + TAX + 2 * SLIP

SHORT_BORROW = 0.0008     # 融券借券費（賣出金額的 0.08%）

def swing_cost():
    """C 波段組來回成本：手續費＋證交稅（COST）＋兩邊滑價（和 A 組同一個 SLIP）"""
    return COST + 2 * SLIP

def short_cost():
    """S 做空組來回成本：COST_SHORT（手續費兩邊＋證交稅＋借券費 0.08%）＋兩邊滑價（和 A 組同一個 SLIP）"""
    return COST_SHORT + 2 * SLIP

def etf_tr(x):
    """0050 含息價：有還原收盤 ac 就用（含配息），沒有退回收盤 c（未含配息）"""
    return x.get("ac") or x["c"]

def pos_amount(state_or_mode):
    """每筆部位金額：震盪（AR）一半，其他用多頭的金額"""
    return SAT_POS["震盪"] if state_or_mode in ("震盪", "AR") else SAT_POS["多頭"]

def sell_next(b, entry, tp):
    """隔天賣：掛 +tp 停利（價格取到檔位）。開盤或盤中最高價都要超過停利價一檔才算成交
    （剛好碰到停利價時前面可能還有人排隊）：開盤就超過→開盤價；盤中超過→停利價；沒成交→收盤賣。回傳 (價格, 說明)"""
    tpx = round_down_tick(entry * (1 + tp))
    if b["o"] >= tpx + tick(tpx) - 1e-9:
        return b["o"], "開盤達標"
    if b["h"] >= tpx + tick(tpx) - 1e-9:
        return tpx, "盤中 +%d%% 賣" % round(tp * 100)
    return b["c"], "收盤賣"

def exright_basis(entry, b, prev_close=None, direct=True):
    """尾盤買、隔天賣的單遇到隔天除權息或減資：b["base"]＝交易所即時行情給的當天開盤基準價。基準價和買進價（＝前一天收盤）不同時，
    差額是配息、配股或減資換股，不是真的漲跌 → 報酬改用基準價當成本算（領到的息等於已經加回）。沒有除權息就原樣回傳。
    隔天才補結算時沒有即時基準價 → 看日K：Yahoo 會把減資、配股回溯調整到買進那天的收盤，和買進價差超過 1% 就用調整後的收盤
    （單純現金股利日K 不會調整，這種補結算會少算配息，偏保守）"""
    if not direct:
        return entry
    ref = b.get("base")
    if ref:
        return ref if abs(ref / entry - 1) > 0.001 else entry
    return prev_close if prev_close and abs(prev_close / entry - 1) > 0.01 else entry

def paper_limit(close):
    return round_up_tick(close * (1 - PAPER_BUY_DISC)) if PAPER_BUY_DISC > 0 else None  # None=開盤市價

def next_bar(bars, d):
    for b in bars:
        if b["d"] > d:
            return b
    return None

PAPER_S_MAX = 5   # 做空試跑每天最多幾檔

QUEUE_MODES = ("A", "AR", "T")   # 13:25 用漲停價掛買、以收盤價成交的組

REAL_FILLS_PATH = os.path.join(HERE, "data", "real_fills.json")
REAL_YES = ("1", "true", "y", "yes", "成交", "有成交", "有", "買到", "买到", "成交了")
REAL_NO = ("0", "false", "n", "no", "沒成交", "没成交", "無", "沒有", "没有", "買不到", "买不到", "沒買到", "没买到")

def load_real_fills(path=None):
    """使用者自己記的真實下單結果（data/real_fills.json）：
    {"2026-12-17": {"6690": "成交", "4198": "沒成交"}} → {("2026-12-17", "6690"): True, ...}。底線開頭的鍵是說明，略過。"""
    try:
        with open(path or REAL_FILLS_PATH, encoding="utf-8") as f:
            j = json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        log("⚠ 真實成交紀錄 data/real_fills.json 讀不到（格式錯？）：%s" % str(e)[:60])
        return {}
    out = {}
    for d, day in (j or {}).items():
        if str(d).startswith("_") or not isinstance(day, dict):
            continue
        for code, v in day.items():
            sv = str(v).strip().lower()
            if sv in REAL_YES:
                out[(str(d).strip(), str(code).strip())] = True
            elif sv in REAL_NO:
                out[(str(d).strip(), str(code).strip())] = False
            else:
                log("⚠ 真實成交紀錄 %s %s 的「%s」看不懂，請填「成交」或「沒成交」" % (d, code, v))
    return out

def apply_real_fills(led, rf=None):
    """把真實下單結果對到尾盤單（o["real"]），算出真實成交率（分收盤鎖漲停／沒鎖）和真的買到的那些單的成績。
    rf=None 只重算統計；給 rf 就和紀錄檔同步（紀錄檔裡刪掉的也清掉）"""
    if rf is not None:
        for o in led["orders"]:
            if o.get("mode") not in QUEUE_MODES:
                continue
            k = (o["d0"], o["code"])
            if k in rf:
                o["real"] = rf[k]
            else:
                o.pop("real", None)
    known = [o for o in led["orders"] if o.get("mode") in QUEUE_MODES and "real" in o]
    kq = [o for o in known if o.get("qlu")]
    got = [o for o in known if o["real"] and o["st"] == "closed"]
    led["summaryReal"] = dict(n=len(known), filled=sum(1 for o in known if o["real"]),
                              nq=len(kq), filled_q=sum(1 for o in kq if o["real"]),
                              closed=len(got), win=sum(1 for o in got if o["ret"] > 0),
                              avg=(sum(o["ret"] for o in got) / len(got)) if got else 0.0)

def mark_queue(led):
    """尾盤買（A/AR/T）的單：當天收盤鎖在漲停 → 13:25 才掛的買單排在最後面，多半買不到。
    標 qlu=True。主要成績和回測一樣假設買得到，另列「確定買得到」（沒鎖漲停的）當保守對照；
    使用者在 data/real_fills.json 記了真實結果的，以真實結果為準。舊單沒有這個欄位的也一併補上。"""
    for o in led["orders"]:
        if o.get("mode") not in QUEUE_MODES or o["st"] not in ("filled", "closed") or "qlu" in o:
            continue
        bars = BARS.get(o["code"])
        if not bars:
            try:
                bars, _, _ = fetch_history(o["code"])
                BARS[o["code"]] = bars
            except Exception:
                continue
        k = next((k for k, b in enumerate(bars) if str(b["d"]) == o["d0"]), None)
        if k is None or k < 1:
            continue
        o["qlu"] = bool(is_limit_up(ref_price(bars, k), bars[k]))

def update_paper(evals, sdate, state=None, turn_on=False):
    try:
        led = http_json(PAGES_URL + "paper.json", tries=2)
        if not isinstance(led, dict) or "orders" not in led:
            raise ValueError
        log("模擬單帳本：從網站讀取（%d 筆）" % len(led["orders"]))
    except Exception:
        led = None
        bp = os.path.join(HERE, "data", "paper.json")
        try:
            with open(bp, encoding="utf-8") as f:
                led = json.load(f)
            if not isinstance(led, dict) or "orders" not in led:
                raise ValueError("格式不對")
            log("⚠ 模擬單帳本：網站讀不到，已從 repo 備份 data/paper.json 恢復（%d 筆）" % len(led["orders"]))
        except Exception as ex:
            led = {"orders": [], "start": str(sdate)}
            log("⚠ 模擬單帳本：網站和 repo 備份都讀不到（%s），建立新帳本" % str(ex)[:60])
    today = sdate
    rc_ = led.setdefault("rule_changes", [])
    if BACK_ONCE and not any(r.get("id") == "back_ma60_once" for r in rc_):
        rc_.append(dict(id="back_ma60_once", date="2026-12-10", text="「剛站回季線」+6 分改成只在突破當天加（原本 3 天內都會加）"))
    if not any(r.get("id") == "disp_weak" for r in rc_):
        rc_.append(dict(id="disp_weak", date=str(sdate), text="處置股跌不停或距一年高點超過 30% 時，不再算「強勢處置股」+15（只是處置中）"))
    if not OLD_RULES and not any(r.get("id") == "market_v2" for r in rc_):
        rc_.append(dict(id="market_v2", date=str(sdate), text="大盤狀態不再扣分（空頭 −10、震盪 −3 拿掉），只用濾網擋買進候選，避免罰兩次"))
    if not any(r.get("id") == "ar_order" for r in rc_):
        rc_.append(dict(id="ar_order", date=str(sdate), text="A 震盪減量改成和手機通知同一個順序：沒鎖死的先、再看分數，一股就超過每檔金額的跳過；隔天除權息或減資的單，報酬改用當天基準價當成本"))
    # 同一天重跑：移除今天建立的委託（尾盤 A/AR 只有在今天的盤中版還在、能重新記錄時才移除，
    # 否則隔天中午延遲重跑前一天清單時會把昨天記的尾盤單弄丟——12/15 發生過）
    try:
        _intra0 = http_json(PAGES_URL + "intraday.json", tries=2)
        _redo_a = isinstance(_intra0, dict) and _intra0.get("date") == str(today)
    except Exception:
        _redo_a = False
    led["orders"] = [o for o in led["orders"] if o["d0"] != str(today) or (o.get("mode") in ("A", "AR") and not _redo_a)]
    # 一次性補回 12/15 中午延遲重跑弄丟的 12/14 震盪減量單（seed_id 防重複）
    if "ar_1214" not in led.setdefault("seeds", []):
        if not any(o.get("d0") == "2026-12-14" and o.get("mode") == "AR" for o in led["orders"]):
            for c_, n_, p_, sc_ in (("6690", "安碁資訊", 327.5, 79), ("4198", "欣大健康", 65.5, 58), ("6221", "晉泰", 45.55, 56)):
                led["orders"].append(dict(d0="2026-12-14", d1="2026-12-14", code=c_, name=n_, ref=p_, lim=None, sc=sc_, mode="AR", lock=True, st="filled", buy=p_))
            log("模擬單：補回 12/14 震盪減量 3 檔（12/15 中午延遲重跑時遺失）")
        led["seeds"].append("ar_1214")
    if led.get("mom_last") == str(today):
        led["mom_last"] = led.get("mom_prev")
    else:
        led["mom_prev"] = led.get("mom_last")
    # 尾盤版（A）：今天盤中選出的，以今天收盤價買進
    try:
        intra = http_json(PAGES_URL + "intraday.json", tries=2)
        if intra.get("date") == str(today):
            # 停利用 13:00 盤中版當時的（和 13:02 通知、回測的 state13 一致）；舊格式沒有記就退回用收盤的大盤狀態
            tp13 = intra_tp(intra, state)
            for x in intra.get("picks", []):
                bars = BARS.get(x["code"])
                if bars and bars[-1]["d"] == today:
                    tb = bars[-1]
                    locked = len(bars) >= 2 and is_limit_up(ref_price(bars, len(bars) - 1), tb) and tb["l"] >= tb["c"] - 1e-6
                    if locked:  # 一字鎖死（整天沒打開）：尾盤排隊幾乎買不到
                        led["orders"].append(dict(d0=str(today), d1=str(today), code=x["code"], name=x["name"], ref=x["c"], lim=None,
                                                  sc=x["s"], st="unfilled", mode="A", note="一字鎖死買不到", tp=tp13, f=x.get("f")))
                        continue
                    led["orders"].append(dict(d0=str(today), d1=str(today), code=x["code"], name=x["name"], ref=x["c"], lim=None,
                                              sc=x["s"], st="filled", buy=tb["c"], mode="A", lock=bool(x.get("lock")), tp=tp13, f=x.get("f")))
            log("模擬單：記錄尾盤版 %d 檔" % len(intra.get("picks", [])))
            for x in intra.get("picks_r", []):
                bars = BARS.get(x["code"])
                if bars and bars[-1]["d"] == today:
                    tb = bars[-1]
                    locked = len(bars) >= 2 and is_limit_up(ref_price(bars, len(bars) - 1), tb) and tb["l"] >= tb["c"] - 1e-6
                    o_ = dict(d0=str(today), d1=str(today), code=x["code"], name=x["name"], ref=x["c"], lim=None, sc=x["s"], mode="AR", lock=bool(x.get("lock")), tp=tp13, f=x.get("f"))
                    o_.update(st="unfilled", note="一字鎖死買不到") if locked else o_.update(st="filled", buy=tb["c"])
                    led["orders"].append(o_)
            if intra.get("picks_r"):
                log("模擬單：記錄震盪減量 %d 檔" % len(intra["picks_r"]))
        else:
            log("模擬單：尾盤版資料日期 %s 與今天 %s 不同，略過" % (intra.get("date"), today))
    except Exception as ex:
        log("模擬單：今天沒有尾盤版資料（%s）" % str(ex)[:60])
    for o in led["orders"]:
        # C／S 已結算的單用現行成本重算（2026-12-20 起補扣滑價；買賣價不變，只改扣的成本，重算多次結果一樣）
        if o["st"] == "closed" and o.get("buy") and o.get("sell"):
            if o.get("mode") == "C":
                o["ret"] = round((o["sell"] / o["buy"] - 1 - swing_cost()) * 100, 2)
            elif o.get("mode") == "S":
                o["ret"] = round((1 - o["buy"] / o["sell"] - short_cost()) * 100, 2)
    for o in led["orders"]:
        if o["st"] in ("closed", "unfilled"):
            continue
        bars = BARS.get(o["code"])
        if not bars:
            try:
                bars, _, _ = fetch_history(o["code"])
            except Exception:
                continue
        d0 = datetime.date.fromisoformat(o["d0"])
        b1 = next_bar(bars, d0) if o.get("mode") not in ("A", "AR", "S", "T") else next((b for b in bars if b["d"] == d0), None)
        if not b1 or b1["d"] > today:
            continue
        if o["st"] == "pending":
            lim = o.get("lim")
            if lim is None:
                o["buy"] = b1["o"]
            elif b1["l"] <= lim:
                o["buy"] = min(b1["o"], lim)
            else:
                o["st"] = "unfilled"; o["d1"] = str(b1["d"]); continue
            o["st"] = "filled"; o["d1"] = str(b1["d"])
        if o["st"] == "filled" and o.get("mode") == "S":
            # 做空：選出當天收盤空，隔天跌到 -6% 回補、沒跌到收盤回補；隔天一字漲停買不回來 → 順延到能買那天開盤回補
            k = next((k for k, b in enumerate(bars) if b["d"] == b1["d"]), None)
            if k is None:
                continue
            k += 1; stuck = False
            while k < len(bars) and bars[k]["d"] <= today and is_limit_up(bars[k - 1]["c"], bars[k]) and bars[k]["h"] <= bars[k]["l"]:
                k += 1; stuck = True
            if k >= len(bars) or bars[k]["d"] > today:
                continue
            bk, entry = bars[k], o["sell"]
            tp = round_up_tick(entry * (1 - PAPER_TP))
            if stuck:
                cover, how = bk["o"], "隔天一字漲停軋空，順延開盤回補"
            elif bk["o"] <= tp:
                cover, how = bk["o"], "開盤達標回補"
            elif bk["l"] <= tp:
                cover, how = tp, "盤中 -%d%% 回補" % round(PAPER_TP * 100)
            else:
                cover, how = bk["c"], "收盤回補"
            o.update(buy=cover, how=how, d2=str(bk["d"]), st="closed", ret=round((1 - cover / entry - short_cost()) * 100, 2))
            continue
        if o["st"] == "filled" and o.get("mode") == "C":
            k1 = next((k for k, b in enumerate(bars) if b["d"] == b1["d"]), None)
            if k1 is None or k1 + 20 >= len(bars) or bars[k1 + 20]["d"] > today:
                continue
            b2 = bars[k1 + 20]
            o["sell"] = b2["o"]; o["how"] = "持有 20 天換股"; o["d2"] = str(b2["d"]); o["st"] = "closed"
            o["ret"] = round((o["sell"] / o["buy"] - 1 - swing_cost()) * 100, 2)
            continue
        if o["st"] == "filled":
            b2 = next_bar(bars, b1["d"]); stuck = False
            # 一字跌停（整天鎖跌停）賣不掉 → 順延到能賣的那天開盤賣（和回測一樣）
            while b2 and b2["d"] <= today and b2["h"] <= b2["l"] and is_limit_down(ref_price(bars, bars.index(b2)), b2):
                b2 = next_bar(bars, b2["d"]); stuck = True
            if not b2 or b2["d"] > today:
                continue
            tpr = o.get("tp", PAPER_TP)
            o["sell"], o["how"] = (b2["o"], "一字跌停賣不掉，順延開盤賣") if stuck else sell_next(b2, o["buy"], tpr)
            o["d2"] = str(b2["d"]); o["st"] = "closed"
            basis = exright_basis(o["buy"], b2, b1["c"], o.get("mode") in QUEUE_MODES and not stuck)   # B 是開盤買，買進價不等於前一天收盤，不適用
            if basis != o["buy"]:
                o["basis"] = basis; o["how"] += "；除權息，成本改用基準價 %s 算" % fmt(basis)
                log("模擬單：%s %s 除權息或減資，買價 %s 改用當天基準價 %s 算報酬" % (o["code"], o["name"], fmt(o["buy"]), fmt(basis)))
            o["ret"] = round((o["sell"] / basis - 1 - trade_cost(pos_amount(o.get("mode")))) * 100, 2)
    # C 組：動能輪動（每 20 個交易日換一次：60 日漲幅最大、在季線上、量 ≥500 張的 10 檔，隔天開盤買、持有 20 天）
    try:
        ref = BARS.get("2330") or []
        lastr = led.get("mom_last")
        n_since = sum(1 for b in ref if lastr and str(b["d"]) > lastr and b["d"] <= today)
        if (not lastr or n_since >= 20) and ref and ref[-1]["d"] == today:
            sc = []
            for code, bars in BARS.items():
                if len(bars) < 61 or bars[-1]["d"] != today or bars[-1]["v"] < 500000: continue
                cl = [b["c"] for b in bars[-60:]]
                if bars[-1]["c"] < sum(cl) / 60: continue
                sc.append((bars[-1]["c"] / bars[-61]["c"] - 1, code))
            sc.sort(reverse=True)
            names = {e["code"]: e["name"] for e in evals}
            for r_, code in sc[:10]:
                led["orders"].append(dict(d0=str(today), code=code, name=names.get(code, code), ref=BARS[code][-1]["c"], lim=None,
                                          sc=round(r_ * 100), st="pending", mode="C"))
            led["mom_last"] = str(today)
            log("模擬單C：今天換股，選出 %s" % "、".join(c for _, c in sc[:10]))
    except Exception as ex:
        log("⚠ 模擬單C 失敗：%s" % ex)
    for e in evals:
        if e["verdict"] != "買進候選":
            continue
        c = e["I"]["c"]
        led["orders"].append(dict(d0=str(today), code=e["code"], name=e["name"], ref=c, lim=paper_limit(c), sc=e["score"], st="pending", mode="B", f=e.get("fk")))
    # S 做空試跑（2026-12-16 起）：空頭時「收跌停但當天不是一字鎖死」的股票，收盤空、隔天回補。
    # 回測成績見 backtest_summary.json 的 short_s（和這裡同一套規則與成本，網站說明自動帶入）。
    # 2026-12-16 寫的「空頭 1956 筆、勝率 72%、平均 +2.91%」是舊窗口（2025-12-18~2026-12-15，含現在的封存期）、
    # 沒扣滑價、沒排除處置股、不限每天 5 檔、股票池不含下市股的研究數字，已不適用。收在跌停時委賣排隊，實際很可能空不到。
    if state == "空頭":
        sh = [e for e in evals if e["I"].get("limit_down") and e["I"]["h"] > e["I"]["l"] and not e.get("disp") and e["I"]["date"] == today]
        sh.sort(key=lambda e: -e["I"]["c"] * e["I"]["v"])   # 成交值大的優先（券源較多）
        for e in sh[:PAPER_S_MAX]:
            led["orders"].append(dict(d0=str(today), d1=str(today), code=e["code"], name=e["name"], ref=e["I"]["c"], lim=None, sc=e["score"],
                                      st="filled", sell=e["I"]["c"], mode="S"))
        if sh:
            log("模擬單S：今天做空試跑 %s" % "、".join("%s %s" % (e["code"], e["name"]) for e in sh[:PAPER_S_MAX]))
    # T 轉多預警試跑（2026-12-16 起）：預警成立、但模型還不是多頭時，照「多頭」的濾網挑收漲停股，收盤買、隔天照多頭停利賣
    if turn_on and state != "多頭":
        PB = dict(DEFAULT_POLICY, **((STRAT.get("policy") or {}).get("多頭") or {}))
        tk = [e for e in evals if e["I"].get("limit_up") and e["I"]["date"] == today and not e.get("disp")
              and e["score"] >= PB["min_score"] and e["I"].get("lu_streak", 0) <= PB["max_streak"]
              and (e["I"].get("new_high_250") or not PB["need_high"]) and not e["I"].get("left_mountain")]
        tk.sort(key=lambda e: -e["score"])
        for e in tk[:SAT_MAXN]:
            I = e["I"]
            o_ = dict(d0=str(today), d1=str(today), code=e["code"], name=e["name"], ref=I["c"], lim=None, sc=e["score"], mode="T", tp=PB["tp"])
            o_.update(st="unfilled", note="一字鎖死買不到") if I["h"] <= I["l"] else o_.update(st="filled", buy=I["c"])
            led["orders"].append(o_)
        log("模擬單T（轉多預警試跑）：%s" % ("、".join("%s %s %d分" % (e["code"], e["name"], e["score"]) for e in tk[:SAT_MAXN]) or "今天沒有符合多頭濾網的收漲停股"))
    mark_queue(led)
    apply_real_fills(led, load_real_fills())
    # 新記的單記下本週機制的停利 %（之後換機制也不影響已經記的單）；A/AR 在上面已用 13:00 盤中版的停利，這裡只補 B 和舊格式
    _tp = policy_tp(state)
    for o in led["orders"]:
        if o["d0"] == str(today) and o.get("mode") in ("A", "AR", "B") and "tp" not in o:
            o["tp"] = _tp
    for o in led["orders"]:
        if o["d0"] == str(today) and o.get("mode") in ("A", "AR") and o["st"] == "filled":
            tpr = o.get("tp", PAPER_TP)
            log("SELLPLAN %s %s %s 買價%s → 明天掛 %s（+%d%%）賣，開盤超過就開盤賣，沒碰到收盤前賣，跌停一定賣" % (
                today, o["code"], o["name"], fmt(o["buy"]), fmt(round_down_tick(o["buy"] * (1 + tpr))), round(tpr * 100)))
    led["updated"] = str(today)
    try:
        update_brake(led, today)
    except Exception as ex:
        log("⚠ 緊急煞車檢查失敗：%s" % ex)
    def summ(mode, sure=False):
        """主要成績：和回測一樣，收盤鎖漲停的尾盤單假設買得到（真實紀錄說沒成交的除外）。
        sure=True：保守對照，只算確定買得到的（收盤沒鎖漲停，或真實紀錄說有成交）"""
        ok = (lambda o: o.get("real") is True or (o.get("real") is None and not o.get("qlu"))) if sure else (lambda o: o.get("real") is not False)
        closed = [o for o in led["orders"] if o["st"] == "closed" and o.get("mode", "B") == mode and ok(o)]
        tried = [o for o in led["orders"] if o["st"] in ("closed", "unfilled", "filled") and o.get("mode", "B") == mode]
        return dict(n=len(closed), win=sum(1 for o in closed if o["ret"] > 0),
                    avg=(sum(o["ret"] for o in closed) / len(closed)) if closed else 0.0,
                    tot=sum(o["ret"] for o in closed), cum=sb_stats(closed)["cum"], fill=(len([o for o in tried if o["st"] != "unfilled" and ok(o)]) / len(tried) * 100) if tried else 0)
    led["summary"] = summ("B"); led["summaryA"] = summ("A"); led["summaryC"] = summ("C"); led["summaryAR"] = summ("AR"); led["summaryS"] = summ("S"); led["summaryT"] = summ("T")
    led.pop("summaryQ", None)
    led["summarySure"] = {md: summ(md, sure=True) for md in QUEUE_MODES}   # 尾盤單保守對照：只算確定買得到的
    apply_real_fills(led)   # 重算（真實成交的單結算後才有報酬）
    R_ = led["summaryReal"]
    if R_["n"]:
        log("真實下單紀錄：%d 筆、成交 %d 筆（%.0f%%）；其中收盤鎖漲停 %d 筆、成交 %d 筆；真的買到且已結算 %d 筆，勝率 %s，平均 %+.2f%%" % (
            R_["n"], R_["filled"], R_["filled"] * 100 / R_["n"], R_["nq"], R_["filled_q"], R_["closed"],
            ("%.0f%%" % (R_["win"] * 100 / R_["closed"])) if R_["closed"] else "-", R_["avg"]))
    # A 組分開統計：中午清單當下「漲停鎖死（委賣 0）」vs 沒鎖死（2026-12-11 起才有這個欄位）
    for key, md, flag in (("summaryA_lock", "A", True), ("summaryA_open", "A", False), ("summaryAR_lock", "AR", True), ("summaryAR_open", "AR", False)):
        cl_ = [o for o in led["orders"] if o.get("mode") == md and o["st"] == "closed" and "lock" in o and bool(o["lock"]) == flag]
        led[key] = dict(n=len(cl_), win=sum(1 for o in cl_ if o["ret"] > 0), avg=(sum(o["ret"] for o in cl_) / len(cl_)) if cl_ else 0.0)
    # 0050 同期對照（從帳本開始日收盤到今天收盤）
    try:
        eb = daily_upto("0050.TW", "tse_0050.tw", today, "0050", adj=True)  # 盤中延遲重跑前一天清單時，不要用到今天的盤中價
        st0 = datetime.date.fromisoformat(str(led.get("start")))
        b0 = next((b for b in eb if b["d"] >= st0), None)
        if b0:
            div = bool(b0.get("ac") and eb[-1].get("ac"))
            led["etf"] = dict(start=str(b0["d"]), p0=b0["c"], p1=eb[-1]["c"], d1=str(eb[-1]["d"]), div=div,
                              ret=round(((eb[-1]["ac"] / b0["ac"]) if div else (eb[-1]["c"] / b0["c"])) * 100 - 100, 2))
            log("0050 同期：%s → %s %+.2f%%（%s）" % (b0["d"], eb[-1]["d"], led["etf"]["ret"], "含配息" if div else "⚠ 抓不到還原價，未含配息"))
    except Exception as ex:
        log("⚠ 0050 對照失敗：%s" % str(ex)[:60])
    for k, S in (("尾盤版A", led["summaryA"]), ("震盪減量AR", led["summaryAR"]), ("收盤後B", led["summary"]), ("波段C", led["summaryC"]), ("做空S", led["summaryS"]), ("轉多預警T", led["summaryT"])):
        log("模擬單%s：已結算 %d 筆，勝率 %s，平均 %+.2f%%" % (k, S["n"], ("%.0f%%" % (S["win"] * 100 / S["n"])) if S["n"] else "-", S["avg"]))
    for md, S in led["summarySure"].items():
        if (led.get({"A": "summaryA", "AR": "summaryAR", "T": "summaryT"}[md]) or {}).get("n"):
            log("模擬單%s 保守對照（只算確定買得到的）：%d 筆，勝率 %s，平均 %+.2f%%" % (md, S["n"], ("%.0f%%" % (S["win"] * 100 / S["n"])) if S["n"] else "-", S["avg"]))
    for k in ("summaryA_lock", "summaryAR_lock"):
        S = led.get(k) or {}
        log("模擬單%s：漲停鎖死 %d 筆，勝率 %s，平均 %+.2f%%（實際可能買不到）" % ("尾盤版A" if k == "summaryA_lock" else "震盪減量AR", S.get("n", 0), ("%.0f%%" % (S["win"] * 100 / S["n"])) if S.get("n") else "-", S.get("avg", 0)))
    return led

def cum_txt(G):
    """模擬單的累積報酬文字，和計分板同口徑（sb_stats：同日平分、逐日複利）；舊帳本沒有這欄時顯示 —"""
    return "—" if G.get("cum") is None else "%+.2f%%" % G["cum"]

def cum_html(G):
    return "—" if G.get("cum") is None else pct_html(G["cum"])

def paper_html(led):
    h = html.escape
    S = led.get("summary", {})
    rule = ("隔天開盤市價買" if PAPER_BUY_DISC == 0 else "隔天掛平盤下 %.0f%% 買（沒跌到就不成交）" % (PAPER_BUY_DISC * 100))
    P = ["<h2 id='paper'>模擬單（自動記錄，不是真的下單）</h2><div class='card'>"]
    SA, SR, SC, SS = led.get("summaryA", {}) or {}, led.get("summaryAR") or {}, led.get("summaryC", {}) or {}, led.get("summaryS") or {}
    tps = "、".join("%s +%d%%" % (st, round(policy(st)["tp"] * 100)) for st in ("多頭", "震盪") if policy(st)["on"]) or "目前不出手"
    P.append("<p class='small'>每組都是同金額、已扣手續費和稅。隔天停利照「本週機制」（現在 %s；12/16 以前是 +6%%）。從 %s 開始累積。「累積」和計分板同一種算法：同一天賣出的幾筆平分資金、逐日複利，不是把每筆報酬加起來。</p>" % (h(tps), h(str(led.get("start", "")))))
    Q = led.get("summarySure") or {}
    lab_ = {"A": "A 尾盤版", "AR": "A 震盪減量", "T": "T"}
    P.append("<p class='small'>尾盤買（A、A 震盪減量、T）是 13:25 用漲停價掛買。<b>收盤鎖在漲停的，排隊多半買不到</b>；下面的成績和回測一樣假設買得到，"
             "只算確定買得到的（收盤沒鎖漲停，或你記了真的有成交）：%s。</p>" % (
        "、".join("%s %s" % (lab_[md], ("%d 筆、勝率 %.0f%%、平均 %+.2f%%" % (Q[md]["n"], Q[md]["win"] * 100 / Q[md]["n"], Q[md]["avg"])) if (Q.get(md) or {}).get("n") else "0 筆")
                  for md in QUEUE_MODES) if Q else "還沒有資料"))
    R_ = led.get("summaryReal") or {}
    if R_.get("n"):
        P.append("<p><b>真實下單紀錄</b>：%d 筆、成交 %d 筆（成交率 %.0f%%）；收盤鎖漲停的 %d 筆裡成交 %d 筆%s。%s</p>" % (
            R_["n"], R_["filled"], R_["filled"] * 100 / R_["n"], R_["nq"], R_["filled_q"],
            ("（%.0f%%）" % (R_["filled_q"] * 100 / R_["nq"])) if R_["nq"] else "",
            ("真的買到且已結算 %d 筆、勝率 %.0f%%、平均 %+.2f%%。" % (R_["closed"], R_["win"] * 100 / R_["closed"], R_["avg"])) if R_.get("closed") else ""))
    P.append("<p class='small'>真的有下 13:25 的單，請把結果記在 repo 的 <code>data/real_fills.json</code>（例如 <code>\"2026-12-17\": {\"6690\": \"成交\", \"4198\": \"沒成交\"}</code>），"
             "累積 20~30 筆就知道收盤鎖漲停時到底買不買得到。</p>")
    P.append("<div class='lst'>")
    for lab, G in (("A 尾盤版", SA), ("A 震盪減量", SR), ("B 收盤後版", S), ("C 波段試跑", SC), ("S 做空試跑", SS), ("T 轉多預警試跑", led.get("summaryT") or {})):
        if G.get("n"):
            P.append("<div><span><b>%s</b><br><span class='small'>%d 筆、勝率 %.0f%%%s</span></span><span>平均 <b>%s</b>%s</span></div>" % (
                lab, G["n"], G["win"] * 100 / G["n"], "（假設買得到）" if lab[0] in "AT" else "", pct_html(G["avg"]), ("<br><span class='small'>累積 %+.1f%%</span>" % G["cum"]) if G.get("cum") is not None else ""))
        else:
            P.append("<div><span><b>%s</b></span><span class='small'>還沒有結算</span></div>" % lab)
    P.append("</div>")
    E = led.get("etf")
    if E:
        P.append("<p><b>對照 0050</b>：同期間（%s 到 %s）買進持有 0050 是 %s（%s）。各組起始日不同，贏不贏 0050 請看計分板的「同期 0050」；長期跑輸就不如直接買 0050。</p>" % (
            h(E["start"]), h(E["d1"]), pct_html(E["ret"]), "含配息" if E.get("div") else "未含配息"))
    P.append("<details><summary>各組怎麼算、鎖死單分開統計</summary>")
    P.append("<p><b>B 收盤後版</b>規則：每天的「買進候選」%s，第二天漲到停利價就賣（最高價要超過停利價一檔才算賣到），沒漲到就收盤賣（隔日沖）。"
             "報酬已扣手續費（每筆最低 %d 元）、證交稅和每邊 %.1f%% 滑價：每筆 %s 元約 %.2f%%、%s 元約 %.2f%%（12/17 以前結算的單只扣 0.585%%）。</p>" % (
                 rule, FEE_MIN, SLIP * 100, format(SAT_POS["多頭"], ","), trade_cost(SAT_POS["多頭"]) * 100, format(SAT_POS["震盪"], ","), trade_cost(SAT_POS["震盪"]) * 100))
    SA = led.get("summaryA", {})
    P.append("<p><b>A 尾盤版</b>：中午清單選出的股票，以當天收盤價買（模擬 13:25 最後一盤買進），隔天漲到停利價賣，沒漲到收盤賣。</p>")
    if SA.get("n"):
        P.append("<div class='mk'><div>A 已結算<br><span class='big'>%d 筆</span></div><div>A 勝率<br><span class='big'>%.0f%%</span></div><div>A 平均每筆<br><span class='big'>%s</span></div><div>A 累積<br><span class='big'>%s</span></div></div>" % (
            SA["n"], SA["win"] * 100 / SA["n"], pct_html(SA["avg"]), cum_html(SA)))
    else:
        P.append("<p class='small'>A 還沒有結算的模擬單。</p>")
    L1, L0 = led.get("summaryA_lock") or {}, led.get("summaryA_open") or {}
    P.append("<p class='small'>A 依中午清單當下是否「漲停鎖死（委賣 0）」分開看（12/11 起記錄）：鎖死 %s；沒鎖死 %s。鎖死的實際排隊可能買不到，成績要打折看。</p>" % (
        ("%d 筆、勝率 %.0f%%、平均 %+.2f%%" % (L1["n"], L1["win"] * 100 / L1["n"], L1["avg"])) if L1.get("n") else "還沒有資料",
        ("%d 筆、勝率 %.0f%%、平均 %+.2f%%" % (L0["n"], L0["win"] * 100 / L0["n"], L0["avg"])) if L0.get("n") else "還沒有資料"))
    SR = led.get("summaryAR") or {}
    P.append("<p><b>A 震盪減量</b>（12/11 起）：大盤震盪時，只被大盤濾網擋下的最強漲停股，一樣當天收盤買、隔天賣，實際操作用一半金額。%s</p>" % (
        ("已結算 %d 筆、勝率 %.0f%%、平均每筆 %+.2f%%、累積 %s" % (SR["n"], SR["win"] * 100 / SR["n"], SR["avg"], cum_txt(SR))) if SR.get("n") else "還沒有結算的單。"))
    R1, R0 = led.get("summaryAR_lock") or {}, led.get("summaryAR_open") or {}
    P.append("<p class='small'>震盪減量也依中午清單當下是否「漲停鎖死（委賣 0）」分開看：鎖死 %s；沒鎖死 %s。鎖死的實際排隊可能買不到，成績要打折看。</p>" % (
        ("%d 筆、勝率 %.0f%%、平均 %+.2f%%" % (R1["n"], R1["win"] * 100 / R1["n"], R1["avg"])) if R1.get("n") else "還沒有資料",
        ("%d 筆、勝率 %.0f%%、平均 %+.2f%%" % (R0["n"], R0["win"] * 100 / R0["n"], R0["avg"])) if R0.get("n") else "還沒有資料"))
    P.append("<p><b>B 收盤後版</b>：</p>")
    if S.get("n"):
        P.append("<div class='mk'><div>已結算<br><span class='big'>%d 筆</span></div><div>勝率<br><span class='big'>%.0f%%</span></div><div>平均每筆<br><span class='big'>%s</span></div><div>累積（同一天平分資金）<br><span class='big'>%s</span></div><div>成交率<br><span class='big'>%.0f%%</span></div></div>" % (
            S["n"], S["win"] * 100 / S["n"], pct_html(S["avg"]), cum_html(S), S["fill"]))
    else:
        P.append("<p>還沒有結算的模擬單，明天起開始累積。</p>")
    SC = led.get("summaryC", {})
    P.append("<p><b>C 波段試跑（動能輪動）</b>：每 20 個交易日換股一次，挑 60 日漲幅最大、站在季線上的 10 檔，隔天開盤買、抱 20 天。回測多頭時每期約 +7.6%%、震盪時約 -6.4%%，樣本少，試跑觀察用。模擬單報酬扣手續費、證交稅和每邊 %.1f%% 滑價（來回約 %.2f%%）。</p>" % (SLIP * 100, swing_cost() * 100))
    if SC.get("n"):
        P.append("<div class='mk'><div>C 已結算<br><span class='big'>%d 筆</span></div><div>C 勝率<br><span class='big'>%.0f%%</span></div><div>C 平均每筆<br><span class='big'>%s</span></div></div>" % (
            SC["n"], SC["win"] * 100 / SC["n"], pct_html(SC["avg"])))
    else:
        P.append("<p class='small'>C 還沒有結算（每輪要 20 個交易日）。</p>")
    SS = led.get("summaryS") or {}
    P.append("<p><b>S 做空試跑</b>（12/16 起）：大盤空頭時，當天收在跌停、但盤中曾經打開（不是一字鎖死）的股票，以收盤價放空，隔天跌到 −%d%% 回補、沒跌到收盤回補；隔天一字漲停買不回來就順延。報酬已扣融券成本（手續費、證交稅、借券費 %.2f%%）和每邊 %.1f%% 滑價，合計約 %.2f%%。"
             "%s但收在跌停時賣單在排隊，<b>實際很可能空不到</b>，所以只是試跑觀察，還不建議真的做。%s</p>"
             "<p><b>回測扣成本後空頭為負（勝率下界約 33%%），成交假設偏樂觀，S 只做純觀察，不會用真錢。</b></p>" % (
        round(PAPER_TP * 100), SHORT_BORROW * 100, SLIP * 100, short_cost() * 100, s_bt_text(load_bt()), ("已結算 %d 筆、勝率 %.0f%%、平均每筆 %+.2f%%、累積 %s。" % (SS["n"], SS["win"] * 100 / SS["n"], SS["avg"], cum_txt(SS))) if SS.get("n") else "還沒有結算的單。"))
    ST = led.get("summaryT") or {}
    P.append("<p><b>T 轉多預警試跑</b>（12/16 起）：「轉多預警」成立（加權指數在月線下連續 %d 個交易日以上、之後站回月線）但模型還不是多頭時，照多頭的分數門檻和濾網挑收漲停股，收盤買、隔天照多頭停利賣，每天最多 %d 檔。用來驗證提早轉多對選股有沒有幫助。%s</p>" % (
        TURN_BELOW_DAYS, SAT_MAXN, ("已結算 %d 筆、勝率 %.0f%%、平均每筆 %+.2f%%、累積 %s。" % (ST["n"], ST["win"] * 100 / ST["n"], ST["avg"], cum_txt(ST))) if ST.get("n") else "還沒有結算的單（要等預警成立）。"))
    P.append("</details>")
    pend = [o for o in led["orders"] if o["st"] in ("pending", "filled")]
    if pend:
        P.append("<details%s><summary><b>進行中（%d 筆）</b></summary><div class='lst'>" % (" open" if len(pend) <= 8 else "", len(pend)))
        for o in pend[-40:]:
            md = o.get("mode", "B")
            st = md + " " + ("等明天買進" if o["st"] == "pending" else ("已買進，抱滿 20 天賣" if md == "C" else ("已放空，明天回補" if md == "S" else "已買進，明天賣")))
            px = fmt(o.get("sell") if md == "S" else o.get("buy")) if o["st"] == "filled" else ("開盤市價" if o.get("lim") is None else fmt(o["lim"]))
            P.append("<div><span><b>%s %s</b><br><span class='small'>%s 選出｜%s</span></span><span>%s</span></div>" % (h(o["code"]), h(o["name"]), h(o["d0"][5:]), st, px))
        P.append("</div></details>")
    done = [o for o in led["orders"] if o["st"] in ("closed", "unfilled")][::-1]
    def row(o):
        if o["st"] == "unfilled":
            return "<div><span><b>%s %s</b><br><span class='small'>%s %s 選出｜%s</span></span><span class='small'>未成交</span></div>" % (
                h(o["code"]), h(o["name"]), h(o.get("mode", "B")), h(o["d0"][5:]), h(o.get("note") or "沒跌到掛價"))
        return "<div><span><b>%s %s</b><br><span class='small'>%s %s 選出｜%s → %s（%s）</span></span><span><b>%s</b></span></div>" % (
            h(o["code"]), h(o["name"]), h(o.get("mode", "B")), h(o["d0"][5:]), fmt(o["buy"]), fmt(o["sell"]),
            h(o.get("how", "") + ("；你記了：%s" % ("有成交" if o["real"] else "沒成交，不算") if o.get("real") is not None else ("；收盤鎖漲停，排隊可能買不到" if o.get("qlu") else ""))), pct_html(o["ret"]))
    if done:
        P.append("<p style='margin:12px 0 2px'><b>最近結果</b></p><div class='lst'>" + "".join(row(o) for o in done[:10]) + "</div>")
        if len(done) > 10:
            P.append("<details><summary>更早的 %d 筆</summary><div class='lst'>%s</div></details>" % (min(len(done), 40) - 10, "".join(row(o) for o in done[10:40])))
    P.append("</div>")
    return "".join(P)

# ---------------------------------------------------------------- 計分板（2026-12-16 起）
# 只讀模擬單帳本、data/strategy.json、backtest_summary.json 和 0050 收盤價做統計，不改任何選股、評分、門檻或模擬單買賣規則。
# 只用已經結算的單（賣出那天收盤後才知道的報酬）和清單日期以前的 0050 收盤，沒有用到之後的資料。
SB_MIN_N = 20                                   # 筆數不足這個數 → 標「樣本不足」，也不判斷是否失準
# 真錢門檻（使用者 2027-01-01 決定從 20 筆加嚴）：A 組（確定買得到）至少 60 筆、分散在至少 20 個不同買進日，
# 勝率 ≥60%、平均扣成本 >+1%（先算每個買進日的平均，再對日子平均；同一天好幾檔一起漲跌，不能當成好幾次獨立證據）
SB_GATE = dict(n=60, days=20, win=60.0, avg=1.0)
SB_GROUPS = (("A", "A 尾盤版"), ("AR", "A 震盪減量"), ("B", "B 收盤後版"), ("C", "C 波段試跑"), ("T", "T 轉多預警試跑"), ("S", "S 做空試跑"))
SB_QUEUE = ("A", "AR", "T")                     # 13:25 漲停價掛買的組：主數字只算確定買得到的

def wilson_ci(k, n, z=1.96):
    """勝率的 Wilson 95% 信賴區間（雙邊，百分比）。n=0 → (0, 100)"""
    if not n:
        return 0.0, 100.0
    p = k / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    r = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return round(max(0.0, (c - r) / d) * 100, 1), round(min(1.0, (c + r) / d) * 100, 1)

def sb_sure(o):
    """確定買得到：當天收盤沒鎖漲停（qlu 明確是 False），而且你沒記「沒成交」。
    收盤鎖漲停但你記了有成交的，不放主數字（只記買到、沒買到不記時會偏高），另外列筆數；
    qlu 還沒判斷（抓不到日K）的也不算確定，另外列「未確認」筆數"""
    return o.get("qlu") is False and o.get("real") is not False

def sb_assume(o):
    """參考：假設收盤鎖漲停也買得到（和回測主數字一樣），只排除你記了沒成交的"""
    return o.get("real") is not False

def _sb_d(s):
    return s if isinstance(s, datetime.date) else datetime.date.fromisoformat(str(s)[:10])

def sb_stats(rows):
    """一組已結算單的成績。累積與最大回落：依賣出日排序，同一天結算的幾筆平分資金（取平均），逐日複利；沒有結算的日子當現金。"""
    rows = sorted([o for o in rows if o.get("ret") is not None], key=lambda o: (str(o.get("d2") or o.get("d1") or o["d0"]), o["d0"]))
    n = len(rows)
    w = sum(1 for o in rows if o["ret"] > 0)
    lo, hi = wilson_ci(w, n)
    avg = sum(o["ret"] for o in rows) / n if n else 0.0
    sd = math.sqrt(sum((o["ret"] - avg) ** 2 for o in rows) / (n - 1)) if n > 1 else None
    eq, peak, mdd, by = 1.0, 1.0, 0.0, {}
    for o in rows:
        by.setdefault(str(o.get("d2") or o.get("d1") or o["d0"]), []).append(o["ret"])
    for d in sorted(by):
        eq *= 1 + sum(by[d]) / len(by[d]) / 100
        peak = max(peak, eq)
        mdd = max(mdd, (1 - eq / peak) * 100)
    return dict(n=n, win=w, winp=round(w * 100 / n, 1) if n else None, lo=lo, hi=hi, avg=round(avg, 2) if n else None,
                sd=round(sd, 2) if sd is not None else None, cum=round((eq - 1) * 100, 2) if n else None, mdd=round(mdd, 2) if n else None,
                small=n < SB_MIN_N, first=min(o["d0"] for o in rows) if n else None, last=max(str(o.get("d2") or o["d0"]) for o in rows) if n else None)

def sb_daily(rows):
    """依買進日（d0）先算每天的勝率和平均報酬，再對日子平均 → (買進日數, 勝率%, 平均%)；沒有單 → (0, None, None)"""
    by = {}
    for o in rows:
        if o.get("ret") is not None:
            by.setdefault(str(o["d0"])[:10], []).append(o["ret"])
    if not by:
        return 0, None, None
    k = len(by)
    return k, sum(sum(1 for x in v if x > 0) / len(v) for v in by.values()) / k * 100, sum(sum(v) / len(v) for v in by.values()) / k

def sb_etf(bars, d_from, d_to):
    """同期 0050：d_from 收盤（沒有那天就用之前最近一天）買進持有到 d_to 收盤；最大回落用每天收盤算。只用 d_to 以前的收盤。
    含配息：每根有 ac（還原收盤）就用 ac 算，配息在除息日當天才加回（兩天 ac 的比值不受之後的配息影響）；整段都有 ac 才算含息，否則全部用收盤（div=False）"""
    if not bars or not d_from or not d_to:
        return None
    a, b = _sb_d(d_from), _sb_d(d_to)
    win = [x for x in bars if x["d"] <= b]
    base = [x for x in win if x["d"] <= a]
    if not base:
        return None
    seq = [base[-1]] + [x for x in win if x["d"] > a]
    div = all(x.get("ac") for x in seq)
    px = [x["ac"] if div else x["c"] for x in seq]
    peak, mdd = px[0], 0.0
    for p_ in px:
        peak = max(peak, p_); mdd = max(mdd, (1 - p_ / peak) * 100)
    return dict(start=str(seq[0]["d"]), end=str(seq[-1]["d"]), ret=round((px[-1] / px[0] - 1) * 100, 2), mdd=round(mdd, 2), div=div)

def sb_compare(act, exp):
    """實際 vs 回測預期。樣本不足不判斷；n≥20 時，預期勝率落在實際勝率的 Wilson 95% 區間外、
    或預期平均報酬落在實際平均 ±1.96 個標準誤之外 → 失準"""
    if not exp or not exp.get("n"):
        return dict(status="沒有回測對照", flag="none")
    out = dict(exp_win=exp.get("win"), exp_avg=exp.get("avg"), exp_n=exp.get("n"), src=exp.get("src"))
    if act["n"]:
        out["gap_win"] = round(act["winp"] - exp["win"], 1) if exp.get("win") is not None else None
        out["gap_avg"] = round(act["avg"] - exp["avg"], 2) if exp.get("avg") is not None else None
    if act["n"] < SB_MIN_N:
        out.update(status="樣本不足（%d 筆，要 %d 筆才判斷）" % (act["n"], SB_MIN_N), flag="small")
        return out
    bad = []
    if exp.get("win") is not None:
        if exp["win"] > act["hi"]:
            bad.append("勝率比回測差")
        elif exp["win"] < act["lo"]:
            bad.append("勝率比回測好")
    if exp.get("avg") is not None and act.get("sd") is not None:
        se = act["sd"] / math.sqrt(act["n"])
        if exp["avg"] > act["avg"] + 1.96 * se:
            bad.append("平均報酬比回測差")
        elif exp["avg"] < act["avg"] - 1.96 * se:
            bad.append("平均報酬比回測好")
    out.update(status=("失準：" + "、".join(bad)) if bad else "在誤差範圍內", flag="off" if bad else "ok")
    return out

def sb_expected(strat, bt):
    """各組的回測預期（主數字、參考）。A／T 用本週機制多頭、AR 用震盪：主數字對「只算確定買得到」，參考對「最近驗證（假設鎖漲停也買得到）」"""
    S = (strat or {}).get("stats") or {}
    def st_(st, k, lab):
        x = (S.get(st) or {}).get(k) or {}
        return dict(n=x.get("n"), win=x.get("win"), avg=x.get("avg"), src="data/strategy.json %s・%s" % (st, lab)) if x.get("n") else None
    c = (bt or {}).get("cand") or {}
    bp = (strat or {}).get("bear_pick") or {}
    bl = next((x for x in ((strat or {}).get("bear_lab") or []) if x.get("name") == bp.get("name")), None) or {}
    bv = bl.get("valid") or {}
    return {
        "A": (st_("多頭", "sure", "全期只算確定買得到"), st_("多頭", "valid", "最近驗證（假設鎖漲停也買得到）")),
        "AR": (st_("震盪", "sure", "全期只算確定買得到"), st_("震盪", "valid", "最近驗證（假設鎖漲停也買得到）")),
        "T": (st_("多頭", "sure", "全期只算確定買得到（T 沒有自己的回測，借多頭機制當近似）"), st_("多頭", "valid", "最近驗證（假設鎖漲停也買得到；借多頭機制當近似）")),
        "B": (dict(n=c.get("nb"), win=c.get("wb"), avg=c.get("rb"), src="backtest_summary.json 收盤後清單隔天開盤買") if c.get("nb") else None, None),
        "S": (dict(n=bv.get("n"), win=bp.get("expected"), avg=bv.get("avg"), src="data/strategy.json 做空驗證期") if bp.get("expected") is not None and bv.get("n") else None, None),
        "C": (None, None),
    }

def build_scoreboard(led, strat, bt, etf_bars, now=None):
    """計分板資料（寫成 scoreboard.json；週六的模擬單檢查可直接讀）。led＝模擬單帳本、strat＝data/strategy.json、
    bt＝backtest_summary.json、etf_bars＝0050 日K（只到清單日期）"""
    orders = (led or {}).get("orders") or []
    asof = (led or {}).get("updated") or max([o["d0"] for o in orders] or [""])
    EXP = sb_expected(strat, bt)
    groups = []
    for md, lab in SB_GROUPS:
        allg = [o for o in orders if o.get("mode", "B") == md]
        closed = [o for o in allg if o.get("st") == "closed"]
        q = md in SB_QUEUE
        main = sb_stats([o for o in closed if sb_sure(o)] if q else closed)
        g = dict(mode=md, label=lab, main=main, open=sum(1 for o in allg if o.get("st") in ("pending", "filled")),
                 unfilled=sum(1 for o in allg if o.get("st") == "unfilled"))
        g["etf"] = sb_etf(etf_bars, main["first"], asof) if main["n"] else None
        if g["etf"] and main["n"]:
            g["vs_etf"] = round(main["cum"] - g["etf"]["ret"], 2)
        e_main, e_ref = EXP.get(md, (None, None))
        g["cmp"] = sb_compare(main, e_main)
        if q:
            ref = sb_stats([o for o in closed if sb_assume(o)])
            g["ref"] = ref
            g["ref_etf"] = sb_etf(etf_bars, ref["first"], asof) if ref["n"] else None
            g["ref_cmp"] = sb_compare(ref, e_ref)
            g["locked"] = sum(1 for o in closed if o.get("qlu") is True and o.get("real") is None)
            g["unknown"] = sum(1 for o in closed if o.get("qlu") is None and o.get("real") is None)
            g["real_no"] = sum(1 for o in closed if o.get("real") is False)
            g["real_yes_locked"] = sum(1 for o in closed if o.get("real") is True and o.get("qlu") is not False)
        groups.append(g)
    A = next(g for g in groups if g["mode"] == "A")["main"]
    G = SB_GATE
    days, dwin, davg = sb_daily([o for o in orders if o.get("mode", "B") == "A" and o.get("st") == "closed" and sb_sure(o)])
    def gap_(ok, txt):
        return "還沒有資料" if not days else "達標" if ok else txt
    ok_w, ok_a = bool(days) and dwin >= G["win"] - 1e-9, bool(days) and davg > G["avg"] + 1e-9
    items = [
        dict(k="筆數", need="至少 %d 筆" % G["n"], now="%d 筆" % A["n"], ok=A["n"] >= G["n"],
             gap=("還差 %d 筆" % (G["n"] - A["n"])) if A["n"] < G["n"] else "達標"),
        dict(k="買進日", need="至少 %d 個不同日子" % G["days"], now="%d 天" % days, ok=days >= G["days"],
             gap=("還差 %d 天" % (G["days"] - days)) if days < G["days"] else "達標"),
        dict(k="勝率（每日平均）", need="≥ %.0f%%" % G["win"], now=("%.1f%%" % dwin) if days else "—", ok=ok_w,
             gap=gap_(ok_w, "還差 %.1f 個百分點" % (G["win"] - (dwin or 0)))),
        dict(k="平均（扣成本，每日平均）", need="> %+.1f%%" % G["avg"], now=("%+.2f%%" % davg) if days else "—", ok=ok_a,
             gap=gap_(ok_a, "還差 %.2f 個百分點" % (G["avg"] - (davg or 0)))),
    ]
    gate = dict(rule="A 尾盤版（只算確定買得到的）至少 %d 筆、分散在至少 %d 個買進日，勝率 ≥%.0f%%、平均扣成本 >%+.1f%%（先算每天平均再看整體），四項都過才考慮真錢" % (G["n"], G["days"], G["win"], G["avg"]),
                items=items, passed=all(x["ok"] for x in items))
    c = (bt or {}).get("cand") or {}
    weak = None
    if c.get("n"):
        weak = dict(made=(bt or {}).get("made"), period=(bt or {}).get("period"), cand=c.get("n"), locked=c.get("nq"), sure=c.get("ns"), win=c.get("ws"), avg=c.get("rs"),
                    lo=wilson_ci(round((c.get("ws") or 0) * (c.get("ns") or 0) / 100), c.get("ns") or 0)[0] if c.get("ns") else None,
                    assume_n=c.get("na"), assume_win=c.get("wa"), assume_avg=c.get("ra"))
    fw = []
    for f in ((strat or {}).get("forward") or [])[-8:]:
        x = dict(date=f.get("date"), state=f.get("state"), since=f.get("since"), expected=f.get("expected"), n=f.get("n", 0), win=f.get("win"), avg=f.get("avg"))
        if x["n"] and x["win"] is None:
            x["n"] = 0
        if x["n"]:
            x["lo"], x["hi"] = wilson_ci(round((x["win"] or 0) * x["n"] / 100), x["n"])
        x["status"] = sb_compare(dict(n=x["n"], winp=x.get("win"), lo=x.get("lo"), hi=x.get("hi"), avg=x.get("avg"), sd=None),
                                 dict(n=1, win=x["expected"], avg=None))["status"] if x["expected"] is not None else "沒有預期值"
        fw.append(x)
    return dict(asof=asof, generated=str(now or tw_now().strftime("%Y-%m-%d %H:%M")), start=(led or {}).get("start"),
                etf_all=sb_etf(etf_bars, (led or {}).get("start"), asof), groups=groups, gate=gate, weak=weak, forward=fw,
                strat_updated=(strat or {}).get("updated"), strat_period=(strat or {}).get("period"),
                note="勝率附 Wilson 95%% 區間；不足 %d 筆標「樣本不足」、不判斷失準。累積與最大回落：依賣出日排序、同一天結算的平分資金、逐日複利，"
                     "進行中的單不算（例如一字跌停順延中的虧損要等結算才會出現）；模型回落只在有結算的日子取點，0050 用每天收盤，模型的回落會相對偏小。同期 0050 從該組第一筆選出日收盤買進持有到 %s 收盤（含配息：用還原收盤，除息日當天才把配息加回；抓不到還原價時退回收盤價並標「未含配息」）。C 波段組扣手續費、證交稅和每邊 %.1f%% 滑價；S 做空組另扣借券費 %.2f%%。尾盤 A／AR／T 主數字只算確定買得到的"
                     "（收盤沒鎖漲停、你也沒記沒成交；收盤鎖漲停但你記了有成交的另外列，真實下單請買到沒買到都記）；假設鎖漲停也買得到的只當參考。" % (SB_MIN_N, asof, SLIP * 100, SHORT_BORROW * 100))

def _sb_pct(x, sign=True):
    return "—" if x is None else (pct_html(x) if sign else "%.1f%%" % x)

def _sb_dd(x):
    return "0.00%" if not x else "-%.2f%%" % x

def scoreboard_html(SB, standalone=False):
    """計分板網頁區塊（首頁一張卡片，也輸出成 scoreboard.html）"""
    h = html.escape
    P = ["<h2 id='score'>計分板：模擬單真實成績 vs 0050</h2><div class='card'>"]
    P.append("<p class='small'>統計到 %s（%s 產生）｜原始數字：<a href='scoreboard.json'>scoreboard.json</a>%s</p>" % (
        h(str(SB.get("asof"))), h(str(SB.get("generated"))), "" if standalone else "｜<a href='scoreboard.html'>單獨開啟</a>"))
    G = SB["gate"]
    P.append("<div style='margin:6px 0 10px;padding:10px;border-radius:8px;background:%s'><b>%s 真錢門檻</b>：%s<table><tr><th>項目</th><th>門檻</th><th>現在</th><th>還差</th></tr>%s</table></div>" % (
        "#e7f7ec" if G["passed"] else "#fdecec", "✅ 已過" if G["passed"] else "⛔ 還沒過", h(G["rule"]),
        "".join("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s%s</td></tr>" % (h(x["k"]), h(x["need"]), h(x["now"]), "✅ " if x["ok"] else "", h(x["gap"])) for x in G["items"])))
    W = SB.get("weak")
    if W:
        P.append("<p class='warn'><b>⚠ 模型最大的弱點：買不買得到。</b>回測 %s~%s 的 %d 個尾盤候選裡，<b>%d 檔收盤鎖漲停</b>（13:25 才掛的單排在最後面，多半買不到）；"
                 "確定買得到的只有 <b>%d 筆，勝率 %.1f%%（Wilson 下界 %.1f%%）、平均 %+.2f%%</b>。假設鎖漲停也買得到時是 %d 筆、勝率 %.1f%%、平均 %+.2f%%，這個數字不能當真。</p>" % (
            h(str((W.get("period") or ["?", "?"])[0])), h(str((W.get("period") or ["?", "?"])[1])), W["cand"], W.get("locked") or 0,
            W.get("sure") or 0, W.get("win") or 0, W.get("lo") or 0, W.get("avg") or 0, W.get("assume_n") or 0, W.get("assume_win") or 0, W.get("assume_avg") or 0))
        if not W.get("made"):   # 12/20 修正假成交以前產生的摘要沒有 made
            P.append("<p class='small'>⚠ 這段是 12/20 修正假成交<b>以前</b>算的，偏樂觀，等每週六優化重算；修正後的多頭數字見上面「本週機制」。</p>")
    def stat_line(S, E):
        if not S["n"]:
            return "<div class='small'>0 筆，還沒有結算的單</div>"
        vs = (S["cum"] - E["ret"]) if E else None
        return ("<div class='mk' style='gap:10px'><div>已結算<br><b>%d 筆</b>%s</div><div>勝率（Wilson 95%% 下界）<br><b>%.0f%%</b>（%.0f%%）</div>"
                "<div>平均（扣成本）<br><b>%s</b></div><div>累積／最大回落<br><b>%s</b> / %s</div></div>"
                "<div class='small'>同期 0050（%s 起）：累積 %s、最大回落 %s → %s</div>") % (
            S["n"], " <b class='warn'>樣本不足</b>" if S["small"] else "", S["winp"], S["lo"], pct_html(S["avg"]), pct_html(S["cum"]), _sb_dd(S["mdd"]),
            h(E["start"]) if E else "—", pct_html(E["ret"]) if E else "—", _sb_dd(E["mdd"]) if E else "—",
            "—" if vs is None else ("<b class='up'>贏 0050 %+.2f 點</b>" % vs if vs > 0 else "<b class='dn'>輸 0050 %+.2f 點</b>" % vs))
    def cmp_line(C):
        if C.get("flag") == "none":
            return "<div class='small'>回測預期：沒有回測對照</div>"
        col = {"off": "#d0021b", "ok": "#0a8f3c"}.get(C["flag"], "#9a5b00")
        return "<div class='small'>回測預期：勝率 %s、平均 %s（%s，%s 筆）%s → <b style='color:%s'>%s</b></div>" % (
            _sb_pct(C.get("exp_win"), False), _sb_pct(C.get("exp_avg")), h(C.get("src") or ""), C.get("exp_n") or 0,
            ("；差距 勝率 %+.1f 點%s" % (C["gap_win"], ("、平均 %+.2f 點" % C["gap_avg"]) if C.get("gap_avg") is not None else "")) if C.get("gap_win") is not None else "", col, h(C["status"]))
    P.append("<div class='grid'>")
    for g in SB["groups"]:
        q = g["mode"] in SB_QUEUE
        P.append("<div class='sc'><b style='font-size:17px'>%s</b>%s%s%s" % (
            h(g["label"]), "　<span class='tag t-buy'>主數字＝確定買得到</span>" if q else "", stat_line(g["main"], g.get("etf")), cmp_line(g["cmp"])))
        if q and g.get("ref"):
            R = g["ref"]
            P.append("<div style='margin-top:6px;padding-top:6px;border-top:1px dashed #e3e6ea;color:#889' class='small'>參考（假設收盤鎖漲停也買得到，不能當真）：%s；收盤鎖漲停 %d 筆（其中你記了有成交 %d 筆）、未確認 %d 筆、你記了沒成交 %d 筆。%s</div>" % (
                ("%d 筆、勝率 %.0f%%（下界 %.0f%%）、平均 %+.2f%%、累積 %+.2f%%" % (R["n"], R["winp"], R["lo"], R["avg"], R["cum"])) if R["n"] else "0 筆",
                g.get("locked", 0) + g.get("real_yes_locked", 0), g.get("real_yes_locked", 0), g.get("unknown", 0), g.get("real_no", 0), re.sub("<[^>]+>", "", cmp_line(g["ref_cmp"]))))
        if g.get("open") or g.get("unfilled"):
            P.append("<div class='small'>進行中 %d 筆（不算）、一字鎖死買不到 %d 筆</div>" % (g.get("open", 0), g.get("unfilled", 0)))
        P.append("</div>")
    P.append("</div>")
    EA = SB.get("etf_all")
    if EA:
        P.append("<p class='small'>整個帳本期間（%s 到 %s）0050 買進持有 %s、最大回落 %s。</p>" % (h(EA["start"]), h(EA["end"]), pct_html(EA["ret"]), _sb_dd(EA["mdd"])))
    fw = [f for f in SB.get("forward") or [] if f.get("n")]
    P.append("<p class='small'>每週機制的「預期 vs 之後真實」（data/strategy.json forward，週六優化時用更新後的新資料重算，假設鎖漲停也買得到）：%s</p>" % (
        h("；".join("%s %s 預期 %s%% → %d 筆 %.0f%%（下界 %.0f%%）%s" % (str(f.get("date") or "")[5:], f.get("state") or "", f["expected"], f["n"], f["win"] or 0, f.get("lo") or 0, f["status"]) for f in fw))
        if fw else "還沒有累積到樣本外的真實結果"))
    P.append("<p class='small'>%s 回測期間（%s）和模擬單期間有重疊，重疊部分不是「沒看過的資料」；判斷模型要看模擬單和 forward。</p>" % (
        h(SB["note"]), h("~".join(SB.get("strat_period") or []))))
    P.append("</div>")
    return "".join(P)

def scoreboard_page(SB):
    h = html.escape
    t = "計分板 %s" % SB.get("asof")
    return ('<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8">%s<meta name="viewport" content="width=device-width,initial-scale=1"><title>%s</title><style>%s</style></head>'
            '<body><div class="wrap"><h1>%s</h1><div class="sub">小誠誠短線選股模型｜<a href="./">回每日清單</a>｜僅供參考，不是投資建議</div>%s</div></body></html>') % (
        NOCACHE_META, h(t), CSS, h(t), scoreboard_html(SB, standalone=True))

def scoreboard_log(SB):
    """寫進執行紀錄（SCOREBOARD 開頭，給檢查讀）"""
    for g in SB["groups"]:
        S, E = g["main"], g.get("etf") or {}
        log("SCOREBOARD %s %s：%d 筆 勝率 %s（下界 %s%%）平均 %s 累積 %s 回落 %s｜同期0050 %s 回落 %s｜%s%s" % (
            g["mode"], "確定買得到" if g["mode"] in SB_QUEUE else "", S["n"], ("%.0f%%" % S["winp"]) if S["n"] else "-", S["lo"],
            ("%+.2f%%" % S["avg"]) if S["n"] else "-", ("%+.2f%%" % S["cum"]) if S["n"] else "-", ("%.2f%%" % S["mdd"]) if S["n"] else "-",
            ("%+.2f%%" % E["ret"]) if E else "-", ("%.2f%%" % E["mdd"]) if E else "-", g["cmp"]["status"],
            ("｜參考（假設鎖漲停買得到）%d 筆 平均 %s" % (g["ref"]["n"], ("%+.2f%%" % g["ref"]["avg"]) if g["ref"]["n"] else "-")) if g.get("ref") else ""))
    log("SCOREBOARD 真錢門檻：%s｜%s" % ("過" if SB["gate"]["passed"] else "沒過", "；".join("%s %s（%s）" % (x["k"], x["now"], x["gap"]) for x in SB["gate"]["items"])))

# ---------------------------------------------------------------- 網站版（GitHub Actions 每天跑，手機看）
def mark_reduce(evals, M):
    """震盪時，只被「大盤不是多頭」濾網擋下的最強漲停股 → 可減量買（每檔 SAT_POS['震盪']）"""
    for e in evals:
        mf = [w_ for w_ in e["warns"] if w_.startswith("濾網：")]
        e["reduce"] = bool(M.get("state") == "震盪" and e["verdict"] == "觀察" and mf and all("大盤不是多頭" in w_ for w_ in mf))
    return [e for e in evals if e.get("reduce")]

def eval_to_dict(e):
    I = e["I"]
    ex_ = dict(ey=e["eys"]) if "eys" in e else {}     # 盈餘殖利率利差（只顯示）
    return dict(ex_, code=e["code"], name=e["name"], v=e["verdict"], s=e["score"], c=I["c"], p=round(I["pct"], 2), f=e.get("fk", []),
                r=["+%d %s" % (p, t) for p, t in e["reasons"]], w=e["warns"], x=e["excl"],
                b=e["buy"], st=e["stop"], tk=e["take"],
                h20=max([b["h"] for b in BARS.get(e["code"], [])[-20:]] or [I["h"]]), ld=bool(I["limit_down"]), luo=bool(I["lu_opened"]),
                lvl=I["lvl_above"], ma20=round(I["ma20"], 2) if I["ma20"] else None,
                m="收 %s｜月線 %s｜季線 %s｜年線 %s｜一年高 %s｜歷史高 %s｜量比 %.1f 倍｜資料日 %s" % (
                    fmt(I["c"]), fmt(I["ma20"]), fmt(I["ma60"]), fmt(I["ma240"]), fmt(I["high_250"]), fmt(I["ath"]), I["vol_ratio"], I["date"]))

SEARCH_HTML = """
<h2 id='search'>查詢個股（全市場）</h2><div class='card'>
<input id='q' type='search' autocomplete='off' placeholder='代號或名稱，例如 2330、台積電、00632R' autocapitalize='characters' autocorrect='off' spellcheck='false' style='width:min(320px,70vw)'> <button id='go'>查詢</button>
<div id='res' style='margin-top:10px'>載入全市場資料中…</div></div>
<script>
{
let DATA=null;
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const ul=(t,a,cls)=>a&&a.length?'<b class="'+(cls||'')+'">'+t+'</b><ul>'+a.map(x=>'<li class="'+(cls||'')+'">'+esc(x)+'</li>').join('')+'</ul>':'';
const vc={'買進候選':'t-buy','觀察':'t-watch','避開':'t-avoid'};
function show(){
  const q=document.getElementById('q').value.trim(); const box=document.getElementById('res');
  if(!DATA){box.textContent='資料還在載入，請稍等';return}
  if(!q){box.textContent='';return}
  const Q=q.toUpperCase();
  const hits=DATA.stocks.filter(d=>d.code===Q||d.code.startsWith(Q)&&/^[0-9]+$/.test(Q)&&Q.length>=3||d.name.includes(q)).slice(0,5);
  const eh=Object.entries(DATA.etf||{}).filter(([c,a])=>c===Q||(c.startsWith(Q)&&Q.length>=4)||String(a[0]).includes(q)).slice(0,5);
  if(!hits.length&&!eh.length){box.textContent='找不到 '+q+'（可能今天成交太少或代號錯誤）';return}
  const eHtml=eh.map(([c,a])=>{const p=a[2];return '<div class="card"><b style="font-size:18px">'+esc(c)+' '+esc(a[0])+'</b> 收 '+esc(a[1])+
   (p==null?'':' <span class="'+(p>0?'up':p<0?'dn':'')+'">'+(p>0?'+':'')+esc(p)+'%</span>')+' <span class="tag t-no">ETF</span>'+
   '<div class="small">ETF 不套用選股評分（書中規則是挑個股）。'+(/^00\\d+R$/.test(c)?'這是反向 ETF：大盤跌它漲，適合 0050 跌破 200 日線時短期避險，長抱會耗損。':'')+'可以加進「我的投資組合」追蹤。</div></div>';}).join('');
  box.innerHTML=hits.map(d=>'<div class="card"><b style="font-size:18px">'+esc(d.code)+' '+esc(d.name)+'</b> 收 '+esc(d.c)+
   ' <span class="'+(d.p>0?'up':d.p<0?'dn':'')+'">'+(d.p>0?'+':'')+esc(d.p)+'%</span> <span class="tag '+(vc[d.v]||'t-no')+'">'+esc(d.v)+'</span> '+esc(d.s)+' 分'+
   ul('加分理由',d.r)+ul('排除（避開）',d.x,'ex')+ul('注意',d.w,'warn')+ul('買點（明天）',d.b)+
   (d.v==='避開'?'':ul('停損',d.st)+ul('停利／賣出',d.tk))+'<div class="small">'+esc(d.m)+'</div></div>').join('')+eHtml;
}
document.getElementById('go').addEventListener('click',show);
const qi=document.getElementById('q'); let comp=false;
qi.addEventListener('compositionstart',()=>comp=true);
qi.addEventListener('compositionend',()=>{comp=false;show()});
qi.addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.isComposing&&!comp)show()});
qi.addEventListener('input',()=>{if(!comp&&qi.value.trim().length>=2)show()});
fetch('data.json').then(r=>r.json()).then(j=>{DATA=j;document.getElementById('res').textContent='已載入 '+j.stocks.length+' 檔（資料日 '+j.date+'）';}).catch(()=>{document.getElementById('res').textContent='全市場資料載入失敗'});
}
</script>
"""

HOLD_HTML = """
<h2 id='portfolio'>我的投資組合（只存在這台手機／電腦，不會上傳）</h2><div class='card'>
<div style='display:flex;gap:6px;flex-wrap:wrap;align-items:end'>
<label>代號<br><input id='hc' inputmode='text' autocapitalize='characters' autocomplete='off' autocorrect='off' spellcheck='false' placeholder='例 2330、00632R' style='width:130px'></label>
<label>買進價<br><input id='hp' inputmode='decimal' style='width:90px'></label>
<label>數量<br><input id='hq' type='number' inputmode='decimal' min='0' step='any' placeholder='例 400' style='width:100px'> <select id='hu' style='font-size:16px;padding:5px'><option value='1'>股（零股）</option><option value='1000'>張</option></select></label>
<label>類型<br><select id='hk' style='font-size:16px;padding:5px'><option value='short'>短線（書中規則）</option><option value='long'>長期（本益比規則）</option><option value='core'>0050 核心</option><option value='hedge'>避險（反向 ETF）</option></select></label>
<label>預估 EPS<br><input id='he' inputmode='decimal' style='width:90px' placeholder='長期才填'></label>
<button id='hadd'>加入</button></div>
<div id='hlist' style='margin-top:10px'></div>
<details><summary>換手機／備份：匯出或匯入持股</summary>
<textarea id='hio' rows='3' style='width:100%;font-size:14px'></textarea>
<button id='hexp'>匯出到上面框框</button> <button id='himp'>從框框匯入</button></details>
<p class='small'><b>短線</b>依書中規則提示：成本 -10% 停損、跌停必賣、連續漲停打開要拔檔、從近期高點回落 11% 賣 8 成、+20% 起分批停利（25% 拔 1/3、30% 再拔 1/3）、接近整數關卡先賣；帳戶整體賺錢才加碼，賠錢時買一檔就要先賣一檔（賣最弱的）。<br>
<b>長期</b>依你訂的本益比規則（用你填的預估 EPS 算）：18 倍以下照計畫買、18～22 倍只買半批、22 倍以上不加碼、25 倍以上可先賣一部分；從買進後最高價回落兩成賣一部分。短線的停損、跌停必賣不套用在長期持股上。<br>
<b>0050 核心</b>：定期定額、長抱，不因跌破 200 日線轉現金（200 日線只當參考；研究顯示歷史上跌破時轉現金並沒有比較好）；每季再平衡回 7 成核心、3 成短線。<br>
<b>避險（反向 ETF，例如 00632R 反 1）</b>：代號 00 開頭、R 結尾的會自動歸這類。0050 在 200 日線下可續抱，站回就賣；反向 ETF 長抱會耗損，只做短期避險。</p>
</div>
<script>
{
const KEY='sus_holdings_v1';
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let H=[]; try{H=JSON.parse(localStorage.getItem(KEY)||'[]')||[]}catch(e){H=[]}
const save=()=>{try{localStorage.setItem(KEY,JSON.stringify(H))}catch(e){}};
let D=null, MAP={};
function adviseLong(h,d){
  const out=[]; const p=d.c, eps=+h.eps||0;
  if(eps>0){const pe=p/eps, t='預估本益比 '+pe.toFixed(1)+' 倍';
    if(pe>=25) out.push(['take',t+'：25 倍以上，可先賣一部分']);
    else if(pe>22) out.push(['hold',t+'：22 倍以上不加碼，等拉回或 EPS 上修']);
    else if(pe>18) out.push(['hold',t+'：18～22 倍，加碼只買半批']);
    else out.push(['hold',t+'：18 倍以下，可照計畫加碼']);
  } else out.push(['hold','沒填預估 EPS，算不出本益比（可刪掉重加並填 EPS）']);
  const hi=Math.max(+h.hi||0, +h.p||0);
  if(hi && p<=hi*0.8) out.push(['sell','從買進後最高價 '+hi+' 回落超過兩成：賣一部分']);
  if(d.v==='避開') out.push(['info','短線模型判定「避開」（長期持股只當參考，出場看基本面條件）']);
  if(h.note) out.push(['info','出場條件：'+h.note]);
  return out;
}
function adviseCore(h,d){
  if(!(D.core&&D.core.m200)) return [['hold','核心續抱、照常定期定額（200 日線參考資料暫缺）']];
  return d.c>=D.core.m200 ? [['hold','核心續抱、照常定期定額（參考：0050 在 200 日線 '+D.core.m200.toFixed(2)+' 之上）']]
                          : [['hold','核心續抱、照常定期定額，不轉現金（參考：0050 在 200 日線 '+D.core.m200.toFixed(2)+' 之下，歷史上這時候轉現金並沒有比較好）']];
}
function kind(h){return (h.k==='hedge'||/^00\\d+R$/.test(h.code||''))?'hedge':(h.k||'short')}
function adviseHedge(h,d){
  const out=[];
  if(D.core&&D.core.m200&&D.core.p){
    out.push(D.core.p<D.core.m200 ? ['hold','0050 在 200 日線（'+D.core.m200.toFixed(2)+'）之下：避險可以續抱']
                                  : ['sell','0050 已站回 200 日線（'+D.core.m200.toFixed(2)+'）：避險任務結束，可以賣掉']);
  }
  const cv=H.filter(x=>kind(x)==='core').reduce((a,x)=>a+(MAP[x.code]?MAP[x.code].c*(+x.q||0):0),0), hv=d.c*(+h.q||0);
  if(cv>0) out.push(['info','避險部位約是 0050 的 '+(hv/cv*100).toFixed(0)+'%（只是部分避險；要完全抵銷大約要 1 比 1）']);
  out.push(['info','反向 ETF 每天重設報酬，盤整或抱太久會慢慢耗損，只適合短期避險，不適合長抱']);
  return out;
}
function advise(h,d){
  if(kind(h)==='hedge') return adviseHedge(h,d);
  if(h.k==='long') return adviseLong(h,d);
  if(h.k==='core') return adviseCore(h,d);
  const out=[]; const p=d.c, r=(p/h.p-1)*100;
  if(d.ld) out.push(['sell','今天跌停：跌停一定賣，隔天再低買']);
  if(r<=-10) out.push(['sell','跌破成本 -10%：停損賣出（漲回成本以上可再補回）']);
  if(d.luo) out.push(['sell','連續漲停後打開：要拔檔']);
  if(r>0 && d.h20 && p<=d.h20*0.89) out.push(['sell','從近期高點 '+d.h20+' 回落超過 11%：賣 8 成']);
  if(r>=30) out.push(['take','+30% 以上：再拔 1/3，剩 1/3 長抱']);
  else if(r>=25) out.push(['take','+25%：先拔 1/3']);
  else if(r>=20) out.push(['take','+20%：開始分批停利']);
  if(d.lvl && p>=d.lvl*0.95 && p<d.lvl) out.push(['take','接近整數關卡 '+d.lvl+'：關卡前先賣一部分']);
  if(d.v==='避開') out.push(['sell','模型判定「避開」：'+(d.x||[]).join('、')+'；弱勢股反彈就賣，先殺 1/3 再 1/3']);
  if(!out.length) out.push(['hold', r>=0?'續抱：沒有出場訊號':'續抱觀察：還沒到停損點（成本 -10% = '+(h.p*0.9).toFixed(2)+'）']);
  return out;
}
function render(){
  const box=document.getElementById('hlist');
  if(!H.length){box.innerHTML='<p class="small">還沒有持股。輸入代號、買進價、股數後按「加入」。</p>';return}
  if(!D){box.textContent='載入價格中…';return}
  let tc=0,tv=0,hiUp=false; const rows=[], KV={short:0,long:0,core:0,hedge:0}, KN={short:'短線',long:'長期',core:'0050 核心',hedge:'避險'};
  H.forEach((h,i)=>{const d=MAP[h.code]; const q=+h.q||0;
    if(!d){rows.push({i,h,html:'<div class="sc" style="margin:8px 0"><div class="hd"><b>'+esc(h.code)+'</b><button data-del="'+i+'">刪除</button></div><div class="small">今天沒有這檔的資料（成交太少或代號錯誤）</div></div>',r:0});return}
    const r=(d.c/h.p-1)*100; tc+=h.p*q; tv+=d.c*q; KV[kind(h)]=(KV[kind(h)]||0)+d.c*q;
    if(h.k==='long' && d.c>(+h.hi||0)){h.hi=d.c; hiUp=true;}   // 記住買進後最高價（只用收盤／盤中價，近似）
    const adv=advise(h,d).map(a=>'<div class="'+(a[0]==='sell'?'ex':a[0]==='take'?'warn':a[0]==='info'?'small':'')+'">'+esc(a[1])+'</div>').join('');
    const pl=(d.c-h.p)*q;
    rows.push({i,h,r,html:'<div class="sc" style="margin:8px 0"><div class="hd"><span><b style="font-size:17px">'+esc(h.code)+' '+esc(d.name)+'</b> <span class="small">'+esc(KN[kind(h)]||'短線')+'</span></span><b class="'+(r>=0?'up':'dn')+'">'+(r>=0?'+':'')+r.toFixed(1)+'%</b></div>'
      +'<div class="small">買 '+esc(h.p)+' × '+esc(q)+' 股 → 現價 '+esc(d.c)+'（'+(pl>=0?'+':'')+Math.round(pl).toLocaleString()+' 元）</div>'
      +'<div style="margin-top:6px">'+adv+'</div><div style="text-align:right;margin-top:4px"><button data-del="'+i+'">刪除</button></div></div>'});
  });
  const pnl=tv-tc, pr=tc?pnl/tc*100:0;
  if(hiUp) save();
  const valid=rows.filter(x=>MAP[x.h.code]&&kind(x.h)==='short'); const weakest=valid.slice().sort((a,b)=>a.r-b.r)[0];
  let sum='<p><b>整體損益：</b><span class="'+(pnl>=0?'up':'dn')+'">'+(pnl>=0?'+':'')+Math.round(pnl).toLocaleString()+' 元（'+(pr>=0?'+':'')+pr.toFixed(1)+'%）</span>　';
  sum+= pnl>=0 ? '帳戶有獲利：可以加碼新的強勢股。' : '帳戶虧損：先不要增加持股，要買新股就先賣一檔'+(weakest?'（最弱的是 '+esc(weakest.h.code)+'）':'')+'。';
  if(D.market&&D.market.state==='空頭'&&KV.short>0) sum+='<br><span class="ex">大盤偏空：短線持股只賣不買，降到 1/10（長期和 0050 核心照各自規則）。</span>';
  sum+='</p>';
  if(tv>0){const parts=Object.keys(KV).filter(k=>KV[k]>0).map(k=>KN[k]+' '+Math.round(KV[k]).toLocaleString()+' 元（'+(KV[k]/tv*100).toFixed(0)+'%）');
    sum+='<p><b>配置：</b>'+esc(parts.join('、'))+'<span class="small">　計畫是 0050 核心 7 成、短線 3 成'+(KV.core>0?'':'；目前還沒有 0050 核心部位')+'</span></p>';}
  sum+='<p class="small">價格時間：'+esc(PT)+'（盤中每天約 12:30、13:10 更新，收盤後約 16:40 更新）</p>';
  box.innerHTML=sum+'<div class="grid">'+rows.map(x=>x.html).join('')+'</div>';
}
document.getElementById('hadd').addEventListener('click',()=>{
  const c=document.getElementById('hc').value.trim().toUpperCase().replace(/\\s+/g,''), p=parseFloat(document.getElementById('hp').value), q=Math.round(parseFloat(document.getElementById('hq').value||'0')*(+document.getElementById('hu').value||1));
  const k=document.getElementById('hk').value, eps=parseFloat(document.getElementById('he').value);
  if(!c||!(p>0)||!(q>0)){alertBox('請輸入代號、買進價和數量（右邊選「股」或「張」）');return}
  const o={code:c,p:p,q:q,k:(c==='0050'?'core':(/^00\\d+R$/.test(c)?'hedge':k)),t:new Date().toLocaleDateString()}; if(eps>0) o.eps=eps;
  H.push(o); save(); render();
  ['hc','hp','hq','he'].forEach(x=>document.getElementById(x).value='');
});
function alertBox(t){document.getElementById('hlist').insertAdjacentHTML('afterbegin','<p class="warn">'+esc(t)+'</p>')}
document.getElementById('hlist').addEventListener('click',e=>{const b=e.target.closest('[data-del]'); if(b){H.splice(+b.dataset.del,1); save(); render();}});
document.getElementById('hexp').addEventListener('click',()=>{document.getElementById('hio').value=JSON.stringify(H)});
document.getElementById('himp').addEventListener('click',()=>{try{const x=JSON.parse(document.getElementById('hio').value); if(Array.isArray(x)){H=x;save();render();}}catch(e){alertBox('匯入格式不對')}});
let PT='';
function loadH(){Promise.all([fetch('data.json?t='+Date.now(),{cache:'no-store'}).then(r=>r.json()),fetch('live.json?t='+Date.now(),{cache:'no-store'}).then(r=>r.ok?r.json():null).catch(()=>null)]).then(([j,L])=>{
  D=j; MAP={}; j.stocks.forEach(s=>MAP[s.code]=Object.assign({},s)); PT='收盤 '+j.date;
  if(j.core&&j.core.p) MAP['0050']={code:'0050',name:'元大台灣50',c:j.core.p};
  Object.entries(j.etf||{}).forEach(([c,a])=>{if(!MAP[c]) MAP[c]={code:c,name:a[0],c:a[1]};});
  if(L&&L.stocks&&L.date>j.date){Object.entries(L.stocks).forEach(([c,a])=>{const m=MAP[c]||(MAP[c]={code:c,name:c}); m.c=a[0]; m.ld=!!a[2]; m.luo=false;}); PT='盤中 '+L.date+' '+L.time;}
  render();}).catch(()=>{document.getElementById('hlist').textContent='價格資料載入失敗'});}
loadH();setInterval(function(){if(!document.hidden)loadH();},180000);document.addEventListener('visibilitychange',function(){if(!document.hidden)loadH();});
render();
}
</script>
"""

GEN = str(int(time.time()))
def fresh_js(jsonname):
    """防快取：打開或切回網頁時，向網站問最新版本號，不一樣就自動重新載入"""
    return ("<script>(function(){var G='%s';function chk(){fetch('%s?t='+Date.now(),{cache:'no-store'}).then(function(r){return r.json()})"
            ".then(function(j){if(j.gen&&j.gen!==G){var u=location.pathname+'?v='+j.gen;if(location.search!=='?v='+j.gen)location.replace(u);}}).catch(function(){});}"
            "chk();setInterval(function(){if(!document.hidden)chk();},180000);document.addEventListener('visibilitychange',function(){if(!document.hidden)chk();});window.addEventListener('pageshow',function(e){if(e.persisted)chk();});})();</script>") % (GEN, jsonname)
NOCACHE_META = '<meta http-equiv="Cache-Control" content="no-cache, no-store, must-revalidate"><meta http-equiv="Pragma" content="no-cache"><meta http-equiv="Expires" content="0">'

RERUN_URL = "https://github.com/a0983488865-sys/sus-stock-picker/issues/new?title=%E9%87%8D%E8%B7%91%E6%B8%85%E5%96%AE&body=%E7%9B%B4%E6%8E%A5%E6%8C%89%E4%B8%8B%E6%96%B9%E7%B6%A0%E8%89%B2%E6%8C%89%E9%88%95%E9%80%81%E5%87%BA%E5%8D%B3%E5%8F%AF%E3%80%82"
WORKER_URL = "https://sus-rerun.a0983488865.workers.dev"  # Cloudflare Worker 網址（一鍵重跑）；空白時改用 GitHub issue 方式
_BTN = "display:inline-block;padding:6px 14px;background:#2563eb;color:#fff;border-radius:8px;text-decoration:none;border:0;font-size:inherit"
if WORKER_URL:
    RERUN_HTML = ("<div class='card'>🔄 清單沒更新？按 <button id='rerunBtn' style='" + _BTN + "'>重跑清單</button> <span id='rerunMsg'></span>"
                  "<div style='font-size:12px;color:#666;margin-top:4px'>9:00~13:25 重跑盤中尾盤版，13:35 以後重跑每日清單；10 分鐘內重複按不會再跑。按了之後約 6 分鐘網頁會自己更新。"
                  "按鈕沒反應時可改用 <a href='" + RERUN_URL + "' target='_blank'>備用方式</a>（需登入 GitHub）。</div></div>"
                  "<script>document.getElementById('rerunBtn').onclick=function(){var b=this,m=document.getElementById('rerunMsg');b.disabled=true;m.textContent='送出中…';"
                  "fetch('" + WORKER_URL + "',{method:'POST'}).then(function(r){return r.json()}).then(function(j){m.textContent=(j.ok?'✅ ':'⚠ ')+j.msg;})"
                  ".catch(function(){m.textContent='⚠ 連不上，請稍後再試或用備用方式';}).finally(function(){setTimeout(function(){b.disabled=false},5000);});};</script>")
else:
    RERUN_HTML = ("<div class='card'>🔄 清單沒更新？按 <a href='" + RERUN_URL + "' target='_blank' style='" + _BTN + "'>重跑清單</a>"
                  "　（需登入 GitHub 帳號，開啟後按綠色「Create」送出；約 6 分鐘後網頁會自己更新。"
                  "9:00~13:25 重跑盤中尾盤版，13:35 以後重跑每日清單；10 分鐘內重複按不會再跑。）</div>")

STALE_HTML = """
<div id='stale' class='card' style='display:none;border:2px solid #d0021b'></div>
<script>
{
const DD='__DATE__';
const now=new Date(); const t=new Date(now.getTime()+(now.getTimezoneOffset()+480)*60000); // 台灣時間
let last=new Date(t); if(t.getHours()<17) last.setDate(last.getDate()-1);
while(last.getDay()===0||last.getDay()===6) last.setDate(last.getDate()-1);
const ld=last.getFullYear()+'-'+String(last.getMonth()+1).padStart(2,'0')+'-'+String(last.getDate()).padStart(2,'0');
if(DD<ld){const el=document.getElementById('stale'); el.style.display='block';
el.innerHTML='⚠ 這份清單是 '+DD+' 的資料，可能沒有自動更新（遇到國定假日休市則屬正常）。手動更新：按下方藍色「重跑清單」。';}
}
</script>
"""

CORE_STATE = {}

def long_0050_stats(start=datetime.date(2014, 1, 1)):
    """0050 長期數字：一直長抱 vs 200 日線（參考）。算法跟研究 tools/core_0050_rule.py 共用 core0050.py：
    Yahoo 原始開收盤＋配息事件自己重建含息報酬（不用 Yahoo adjclose／close）、2014 以前補 1 拆 4、剔除拆分停牌假K棒、
    收盤訊號隔天開盤成交（不偷看收盤）、手續費＋證交稅＋每邊 0.1% 滑價、現金 0 利息。"""
    res, last = None, None
    for hh in (1, 2):
        try:
            r_ = http_json(core0050.url(hh), tries=2)["chart"]["result"][0]
            J = core0050.parse_chart(r_)
            log("0050 長期資料 query%d：%d 筆、配息 %d 筆、分割 %s" % (hh, len(J["rows"]), len(J["divs"]), J["splits"]))
            if len(J["rows"]) > 2500 and J["divs"]:
                res = J; break
        except Exception as ex:
            last = ex; log("0050 長期資料 query%d 失敗：%s" % (hh, str(ex)[:60]))
    if res is None:
        raise RuntimeError("讀不到 0050 長期日K（含配息事件）%s" % ("" if last is None else str(last)[:60]))
    L = core0050.long_stats(res, start=start)
    if L["bad"]:
        log("⚠ 0050 重建含息報酬與 Yahoo 還原價日報酬不一致的日子（已知 2014-10-24 是 Yahoo 錯）：%s" % ", ".join(str(d) for d in L["bad"][:8]))
    return L

def bear_html(f):
    """本週機制卡片空頭那一列：空頭實驗室排行（研究用）"""
    lab = STRAT.get("bear_lab") or []
    if not lab:
        return "空頭實驗室：每週六開始比較「空頭時做多 vs 各種做空」哪種會贏。"
    h = html.escape
    pk = STRAT.get("bear_pick")
    P = ["<b>空頭實驗室</b>（空頭時做多 vs 做空，哪種會贏；研究用，不實際出手）：%s" % (
        ("目前第一名「%s」" % h(pk["name"])) if pk else "目前<b>沒有任何方法</b>在回測和最近驗證都過關")]
    for i, m_ in enumerate(lab[:3], 1):
        P.append("%d. %s%s<br>　回測 %s｜驗證 %s" % (i, "✅ " if m_.get("pass") else "", h(m_["name"]), f(m_["train"]), f(m_["valid"])))
    fw = [x for x in (STRAT.get("bear_forward") or []) if x.get("n")][-3:]
    if fw:
        P.append("事後檢討：" + "；".join("%s「%s」預期 %s%% → 真實 %d 筆 %.0f%%" % (x["date"][5:], h(x["name"][:18]), x.get("expected"), x["n"], x["win"]) for x in fw))
    return "<br>".join(P)

def strategy_html(M):
    """網頁卡片：本週自動優化選出的機制、驗證成績、每月成績、換機制紀錄"""
    h = html.escape
    st_now = M.get("state")
    P = ["<h2 id='strategy'>本週機制（每週六自動優化）</h2><div class='card'>"]
    if OPT_WRITE_PAUSED:
        P.append("<p class='ex'><b>⏸ %s</b>。週六的優化照跑但不更新下面的參數；緊急煞車暫停滿 %d 個交易日會自動恢復（不必等寫入新參數）。</p>" % (html.escape(OPT_WRITE_PAUSED), BRAKE_COOL))
        P.append("<p class='small'><b>⚠ 下面各盤的勝率是參數最後更新那天（%s）的回測口徑，不能和之後的數字直接比。</b>"
                 "12/20 修正了日K事後回溯調整造成的假成交，多頭「確定買得到」重算後是 51 筆、勝率 57%%、平均每筆 +0.01%%，"
                 "比同期持有 0050 每筆少約 0.28 個百分點，短線沒有贏 0050。%s。</p>" % (h(str((STRAT or {}).get("updated", "12/16"))), h(BT_CAVEAT)))
    if not STRAT:
        P.append("<p>還沒有自動優化的結果，先用固定規則：分數 45 分以上、今天收漲停、連續漲停不超過 3 根、隔天 +6%% 停利；多頭正常做、震盪減量、空頭不買。</p></div>")
        return "".join(P)
    P.append("<p class='small'>每週六用最近 %s ~ %s 的資料回測多組參數，多頭、震盪各挑勝率最高、而且在最近一段時間（%s 起）驗證也過關的一組；"
             "新參數要明顯比現行好才換，避免只是碰巧。空頭照書上規則不買進。最近一次更新：%s。</p>" % (
                 h(STRAT["period"][0]), h(STRAT["period"][1]), h(STRAT.get("valid_from", "")), h(STRAT.get("updated", ""))))
    for st in ("多頭", "震盪"):
        if pause_active(st):
            P.append("<p class='ex'><b>⚠ 緊急煞車：大盤%s暫停出手</b>（%s 起，%s），暫停滿 %d 個交易日（或每週優化換了這種盤的參數）自動恢復。</p>" % (st, h(str(PAUSE[st].get("since"))), h(PAUSE[st].get("why", "")), BRAKE_COOL))
    meta = STRAT.get("meta") or {}
    if meta.get("note"):
        P.append("<p class='small'>自我檢討：%s（目前驗證勝率門檻 %s%%）。</p>" % (h(meta["note"]), h(str(meta.get("min_vwin")))))
    fw = [f for f in forward_dedupe(STRAT.get("forward")) if f.get("n")][-6:]
    if fw:
        P.append("<p class='small'>上幾次機制的「預期 vs 之後真實」：%s</p>" % h("；".join("%s %s 預期 %s%% → 真實 %d 筆 %.0f%%" % (f["date"][5:], f["state"], f.get("expected"), f["n"], f["win"]) for f in fw)))
    for st in ("多頭", "震盪", "空頭"):
        pol = policy(st); S_ = (STRAT.get("stats") or {}).get(st) or {}
        tr, va = S_.get("train") or {}, S_.get("valid") or {}
        how = ("分數 ≥%d、連續漲停 ≤%d 根、%s、隔天 +%d%% 停利%s" % (pol["min_score"], pol["max_streak"], "要破一年新高" if pol["need_high"] else "不必破新高",
               round(pol["tp"] * 100), "（減量）" if st == "震盪" else "")) if pol["on"] else "不出手"
        f = lambda x: ("%d 筆、勝率 <b>%.0f%%</b>、平均 %+.2f%%" % (x["n"], x["win"], x["avg"])) if x.get("n") else "—"
        su = S_.get("sure")
        stats = ("回測 %s（假設收盤鎖漲停也買得到）<br>最近驗證 %s<br>全期只算確定買得到的 %s" % (f(tr), f(va), f(su) if su and su.get("n") else ("0 筆" if su else "—"))) if st != "空頭" else bear_html(f)
        P.append("<div style='margin:8px 0;padding:8px 10px;border-radius:8px;background:%s'><b class='state-%s'>%s</b>%s　%s<div class='small'>%s</div><div class='small'>%s</div></div>" % (
            "#fff8e1" if st == st_now else "#f6f7f9", st, st, "（今天）" if st == st_now else "", h(how), stats,
            h(S_.get("why") or ("書上規則：空頭只賣不買" if st == "空頭" else "")) + (
                ("<br>做空試跑（S 組，每週六檢討；這是 %s 檢討時的數字，最新看計分板）：%s" % (h(str(STRAT.get("updated") or "上次")), h(("%d 筆、勝率 %s%%、平均 %+.2f%%，" % (STRAT["short"]["n"], STRAT["short"]["win"], STRAT["short"]["avg"])
                                                       if STRAT["short"].get("n") else "") + STRAT["short"]["why"]))) if st == "空頭" and STRAT.get("short") else "")))
    mon = STRAT.get("monthly") or {}
    months = sorted(set(m for st in mon for m in mon[st]))[-12:]
    if months:
        P.append("<details><summary>每月成績（用本週參數回看，勝率開始變差就代表機制在失效）</summary><p class='warn'>⚠ 假設收盤鎖漲停也買得到，實際多半買不到，不能當成真的賺得到的成績；只用來看有沒有變差。</p><table><tr><th>月份</th><th>多頭</th><th>震盪</th></tr>")
        for m in months[::-1]:
            cell = lambda st: (lambda x: ("%d 筆 %.0f%% %+.2f%%" % (x["n"], x["win"], x["avg"])) if x and x.get("n") else "—")((mon.get(st) or {}).get(m))
            P.append("<tr><td>%s</td><td>%s</td><td>%s</td></tr>" % (h(m), cell("多頭"), cell("震盪")))
        P.append("</table></details>")
    fx = STRAT.get("factors") or {}
    if fx:
        off = [FACTORS[k][0] for k in (fx.get("disabled") or []) if k in FACTORS]
        P.append("<p class='small'><b>條件自動糾錯</b>（每週六逐條比較回測和模擬單實戰成績，明顯拖累的條件自動停用；依實戰停用的，實戰恢復正常就自動恢復，依回測停用的要等回測資料更新才會變；新增條件要使用者同意；停用＝不再加分，不是禁止買。成績假設收盤鎖漲停也買得到）：%s。最近檢查 %s。</p>" % (
            h("目前停用：" + "、".join(off)) if off else "目前沒有停用任何條件", h(str(fx.get("updated") or ""))))
        if off:
            P.append("<p class='small'>⚠ 停用名單是看過成績才決定的，所以停用後回測數字變好不算證據，要看之後的實戰。</p>")
        fh = (fx.get("hist") or [])[-6:]
        if fh:
            P.append("<details><summary>條件停用／恢復紀錄</summary><ul>%s</ul></details>" % "".join(
                "<li>%s %s「%s」（依%s）：有它的平均比沒有的 %+.2f 個百分點（%s 筆）</li>" % (h(c.get("date", "")), h(c.get("act", "")), h(c.get("name", "")), h(c.get("src", "回測")), c.get("diff", 0), h(str(c.get("n", "")))) for c in fh[::-1]))
    hist = STRAT.get("history") or []
    if hist:
        P.append("<details><summary>換機制紀錄</summary><ul>")
        for x in hist[::-1][:12]:
            pol = x.get("policy") or {}
            P.append("<li>%s %s：%s（%s）</li>" % (h(x.get("date", "")), h(x.get("state", "")),
                     h(("分數≥%s、連漲停≤%s根、%s、+%s%%停利" % (pol.get("min_score"), pol.get("max_streak"), "要新高" if pol.get("need_high") else "不必新高", round((pol.get("tp") or 0) * 100))) if pol.get("on") else "不出手"), h(x.get("why", ""))))
        P.append("</ul></details>")
    P.append("</div>")
    return "".join(P)

def core_html(M, led):
    """0050 核心 + 短線衛星 配置建議"""
    h = html.escape
    try:
        eb = daily_upto("0050.TW", "tse_0050.tw", M.get("snap_date"), "0050", "2y")
        cl = [b["c"] for b in eb]
        p, m200 = cl[-1], (sum(cl[-200:]) / 200 if len(cl) >= 200 else None)
    except Exception as ex:
        log("⚠ 0050 核心資料失敗：%s" % str(ex)[:60]); CORE_STATE.clear(); return ""
    above = m200 is not None and p >= m200
    # 真錢門檻直接用計分板算好的結果（sb_sure＋SB_GATE），兩處不會各算各的
    SB_ = build_scoreboard(led or {}, None, None, None)
    n = next(g for g in SB_["groups"] if g["mode"] == "A")["main"]["n"]
    ok = SB_["gate"]["passed"]
    st = M.get("state")
    CORE_STATE.update(core="above" if above else "below", p=p, m200=m200)
    CORE_STATE["sat"] = "cash" if (not ok or st not in ("多頭", "震盪")) else ("go" if st == "多頭" else "reduce")
    plan = ("依大盤調整（衛星約 %s 元）：多頭每檔 %s 元、最多 %d 檔（買進候選）；震盪每檔 %s 元、最多 %d 檔（只做「震盪減量名單」）；空頭不買、放現金。"
            % (format(SAT_CAP, ","), format(SAT_POS["多頭"], ","), SAT_MAXN, format(SAT_POS["震盪"], ","), SAT_MAXN))
    today_amt = SAT_POS.get(st, 0)
    if not ok:
        sat = "先放現金。模擬單還沒達標（尾盤版 A 需累積 %d 筆、分散在 %d 個買進日，勝率 %.0f%% 以上、平均高於 +%.0f%%，只算確定買得到的，目前 %d 筆），最多用零股試單。達標後：%s" % (
            SB_GATE["n"], SB_GATE["days"], SB_GATE["win"], SB_GATE["avg"], n, plan)
    elif st == "多頭":
        sat = "今天大盤多頭：可以出手，每檔約 %s 元、最多 %d 檔，買「買進候選」做尾盤隔日沖。%s" % (format(today_amt, ","), SAT_MAXN, plan)
    elif st == "震盪":
        sat = "今天大盤震盪：減量，每檔約 %s 元、最多 %d 檔，只做「震盪減量名單」。%s" % (format(today_amt, ","), SAT_MAXN, plan)
    else:
        sat = "今天大盤空頭：衛星不出手，放現金。%s" % plan
    CORE_RESEARCH = ("研究（12/21，挑選期 2014–2020、驗證期 2021–2026/06）：驗證期 200 日線擇時和一直長抱的年化差距不顯著"
                     "（200 日線少 1.5 個百分點，90% 區間 −11～+7）；挑選期擇時每年少 3～6 個百分點；少跌只靠少數幾次大跌"
                     "（2018 年反而跌更深、2026 下半年反而虧更多）。樣本期是台積電帶動的強多頭，不保證未來。")
    try:
        L = long_0050_stats()
        log("0050 長期計算：%s~%s n=%d 長抱年化 %.1f%% 最大跌幅 %.1f%%｜200日線(參考) 年化 %.1f%% 最大跌幅 %.1f%% 換手 %d 次" % (
            L["d0"], L["d1"], L["n"], L["hold_cagr"], L["hold_mdd"], L["sw_cagr"], L["sw_mdd"], L["switches"]))
        nums = ("<table><tr><th>%s ~ %s</th><th>年化</th><th>最大跌幅</th></tr>"
                "<tr><td><b>一直長抱（建議）</b></td><td>%.1f%%</td><td>%.0f%%</td></tr>"
                "<tr><td>200 日線（參考）：跌破轉現金、站回買回</td><td>%.1f%%</td><td>%.0f%%</td></tr></table>") % (
            h(L["d0"][:7]), h(L["d1"][:7]), L["hold_cagr"], L["hold_mdd"], L["sw_cagr"], L["sw_mdd"])
        foot = ("0050 長期數字由程式每天實際計算（和研究程式 tools/core_0050_rule.py 共用同一套算法）：Yahoo 0050.TW 日K 原始開收盤＋配息，"
                "自己重建含息報酬（配息在除息日再投入；Yahoo 還原價 2014-10 那次配息多算約 7%%，所以不用），2014 年以前補上 2025-06 的 1 拆 4，"
                "剔除拆分停牌那幾天；期間 %s ~ %s，共 %d 個交易日（約 %.1f 年），一次投入。200 日線版＝收盤跌破含息 200 日線、隔天開盤賣，"
                "站回、隔天開盤買（%d 次換手），扣手續費 0.1425%%、證交稅 0.1%%、每邊滑價 0.1%%，現金不計利息；不計配息的稅與健保補充保費。"
                "上方的收盤與 200 日均線用原始收盤價（和看盤軟體一致），偶爾會和含息 200 日線判斷不同。過去績效不代表未來。") % (L["d0"], L["d1"], L["n"], L["yrs"], L["switches"])
    except Exception as ex:
        log("⚠ 0050 長期計算失敗：%s %s" % (type(ex).__name__, str(ex)[:80]))
        nums = ""; foot = "0050 長期數字暫時算不出來（資料讀取失敗），先不顯示。"
    ref = ("目前 0050 在 200 日線之上（參考資訊）。" if above else
           "目前 0050 在 200 日線之下（參考資訊）：歷史上這時候轉現金並沒有比較好，照常定期定額、長抱。")
    return ("<h2>資金配置（0050 核心 + 短線衛星）</h2><div class='card'><div class='mk'>"
            "<div>0050 收盤<br><span class='big'>%s</span></div><div>200 日均線<br><span class='big'>%s</span></div>"
            "<div>200 日線（參考）<br><span class='big %s'>%s</span></div></div>"
            "<p><b>核心 70%%：0050 定期定額、長抱，不因跌破 200 日線轉現金。</b>%s</p>%s"
            "<p class='small'>%s</p>"
            "<p><b>衛星 30%%：短線。</b>%s</p>"
            "<p class='small'>%s建議配置是 70%% 0050 + 30%% 短線衛星，每季再平衡一次回到 7:3。</p></div>") % (
        fmt(p), fmt(m200), "up" if above else "dn", "在線上" if above else "在線下", h(ref), nums, h(CORE_RESEARCH), h(sat), h(foot))

# ---------------------------------------------------------------- 長線觀察名單（基本面）
# 資料：證交所／櫃買 OpenAPI 的月營收（t187ap05）、綜合損益表一般業（t187ap06_ci，今年累計到最新一季）、本益比（BWIBBU）。
# 法人預估 EPS 抓不到，所以本益比用「過去四季」（官方）；上櫃讀不到官方本益比時用「今年累計 EPS 年化」代替並標註。
FUND_URLS = dict(
    rev=["https://openapi.twse.com.tw/v1/opendata/t187ap05_L", "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O"],
    inc=["https://openapi.twse.com.tw/v1/opendata/t187ap06_L_ci", "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap06_O_ci"],
    pe=["https://openapi.twse.com.tw/v1/exchangeReport/BWIBBU_ALL", "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_peratio_analysis"])
FUND_NAMES = dict(rev=["上市月營收", "上櫃月營收"], inc=["上市財報", "上櫃財報"], pe=["上市本益比", "上櫃本益比"])
LONG_RULES = dict(cum_yoy=10.0, gm=20.0, om=8.0, pe_max=22.0, pe_full=18.0, ma60_over=15.0, ret20_max=20.0, min_val=2e7, top=30)
ELEC_WORDS = ("半導體", "電腦", "光電", "通信", "電子", "資訊")
# 記憶體（DRAM／NAND／模組／控制晶片）：景氣循環股，景氣高峰時營收暴增、本益比看起來很低，是「便宜的陷阱」→ 不放主名單
MEMORY = {"2337", "2344", "2408", "2451", "3006", "3260", "4967", "5289", "5351", "6531", "8088", "8271", "8299", "4973", "6770"}
REV_HIST_PATH = os.path.join(HERE, "data", "revenue_hist.json")

def _code_of(r):
    return str(pick(r, "公司代號", "SecuritiesCompanyCode", "Code") or "").strip()

def fetch_fundamentals():
    F = dict(rev={}, inc={}, pe={}, miss=[])
    jobs = [(kind, u, False) for kind, urls in FUND_URLS.items() for u in urls]
    while jobs:
        kind, u, again = jobs.pop(0)
        try:
            rows = http_json(u, tries=1 if again else 2, timeout=45) or []
            if not rows:
                raise RuntimeError("空資料")
        except Exception as e:
            log("⚠ 基本面資料讀取失敗%s %s：%s" % ("（重試後）" if again else "，稍後重試", u.split("/")[-1], str(e)[-60:]))
            if again:
                F["miss"].append(FUND_NAMES[kind][FUND_URLS[kind].index(u)])
            else:
                jobs.append((kind, u, True))   # 櫃買常短暫斷線：其他來源讀完再補讀一次
            continue
        n = 0
        for r in rows:
            c = _code_of(r)
            if not c:
                continue
            if kind == "rev":
                rev, yoy, cum = num(r.get("營業收入-當月營收")), num(r.get("營業收入-去年同月增減(%)")), num(r.get("累計營業收入-前期比較增減(%)"))
                if rev is None:
                    continue
                F["rev"][c] = dict(ym=str(r.get("資料年月", "")), rev=rev, yoy=yoy, cum=cum, ind=str(r.get("產業別", "")).strip(), name=str(r.get("公司名稱", "")).strip())
            elif kind == "inc":
                rv, gp, op, eps = (num(r.get("營業收入")), num(r.get("營業毛利（毛損）淨額")) or num(r.get("營業毛利（毛損）")),
                                   num(r.get("營業利益（損失）")), num(r.get("基本每股盈餘（元）")))
                q = int(num(pick(r, "季別", "Season")) or 0)
                if not rv or rv <= 0 or not q:
                    continue
                F["inc"][c] = dict(y=str(pick(r, "年度", "Year")), q=q, gm=gp / rv * 100 if gp is not None else None,
                                   om=op / rv * 100 if op is not None else None, op=op, eps=eps)
            else:
                pe = num(pick(r, "PEratio", "PriceEarningRatio")); dy = num(pick(r, "DividendYield", "YieldRatio")); pb = num(pick(r, "PBratio", "PriceBookRatio"))
                F["pe"][c] = dict(pe=pe if pe and pe > 0 else None, dy=dy, pb=pb)
            n += 1
        log("基本面 %s：%d 檔" % (u.split("/")[-1], n))
    return F

# ---------------------------------------------------------------- 盈餘殖利率利差（只顯示，不影響評分或濾網）
US10Y_URL = "https://query1.finance.yahoo.com/v8/finance/chart/%5ETNX"

def fetch_us10y():
    """美國 10 年期公債殖利率（%）；抓不到回傳 None，不讓選股流程失敗"""
    try:
        j = http_json(US10Y_URL, tries=2, timeout=20)
        v = num(j["chart"]["result"][0]["meta"].get("regularMarketPrice"))
        return v if v and 0 < v < 30 else None
    except Exception as e:
        log("⚠ 美債 10 年殖利率讀取失敗：%s" % str(e)[:60]); return None

def ey_info(pe_row, y10, pe=None):
    """盈餘殖利率 = 100 ÷ 本益比；利差 = 盈餘殖利率 − 美債 10 年；sp1 = 利率 +1% 後。
    本益比空白或 0（近四季虧損）→ loss=True，算作負的。沒有本益比資料 → None"""
    if pe is None:
        if pe_row is None:
            return None
        pe = pe_row.get("pe")
    if not pe or pe <= 0:
        return dict(pe=None, ey=None, sp=None, sp1=None, loss=True)
    ey = 100.0 / pe
    sp = round(ey - y10, 2) if y10 is not None else None
    return dict(pe=round(pe, 2), ey=round(ey, 2), sp=sp, sp1=round(sp - 1, 2) if sp is not None else None, loss=False)

def ey_neg(x, k="sp"):
    """負的（虧損也算負的）；資料不足回傳 None"""
    if not x:
        return None
    if x.get("loss"):
        return True
    return None if x.get(k) is None else x[k] < 0

def ey_html(x):
    if not x:
        return ""
    red = "color:#d0021b"
    if x.get("loss"):
        return "<div class='small'>盈餘殖利率利差：<b style='%s'>虧損</b></div>" % red
    if x.get("sp") is None:
        return "<div class='small'>盈餘殖利率 %.2f%%｜利差：美債資料缺（留空）</div>" % x["ey"]
    f = lambda v: "<b style='%s'>%+.2f%%</b>" % (red if v < 0 else "", v)
    return "<div class='small'>盈餘殖利率利差 %s（盈餘殖利率 %.2f%%）｜利率+1%% 後 %s</div>" % (f(x["sp"]), x["ey"], f(x["sp1"]))

def ey_summary_html(y10, evals):
    g = [e for e in evals if e["verdict"] == "觀察"]
    xs = [e.get("eys") for e in g]
    n0 = sum(1 for x in xs if ey_neg(x) is True); n1 = sum(1 for x in xs if ey_neg(x, "sp1") is True)
    nd = sum(1 for x in xs if ey_neg(x) is None)
    if y10 is None:
        head = "今天抓不到美債 10 年殖利率（利差欄位留空，只標出虧損股）"
    else:
        head = "今天美債 10 年 %.2f%%" % y10
    tail = "（%d 檔沒有本益比資料）" % nd if nd else ""
    return ("<div class='card' id='eys'>%s，觀察名單中負的 %d/%d、利率+1%% 後 %d/%d%s"
            "<div class='small'>盈餘殖利率利差 = 100 ÷ 本益比（過去四季）− 美債 10 年殖利率；虧損算負的。只供參考，不影響評分和濾網。</div></div>" % (
                head, n0, len(g), n1, len(g), tail))

def load_rev_hist():
    try:
        with open(REV_HIST_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def update_rev_hist(hist, rev):
    """每檔記下各月的營收年增率（最多 15 個月），用來算「月營收連續年增幾個月」"""
    for c, x in rev.items():
        if x.get("yoy") is None or not x.get("ym"):
            continue
        d = hist.setdefault(c, {}); d[x["ym"]] = round(x["yoy"], 1)
        for k in sorted(d)[:-15]:
            del d[k]
    return hist

def _prev_ym(ym):
    y, m = int(ym[:-2]), int(ym[-2:])
    return "%d%02d" % ((y, m - 1) if m > 1 else (y - 1, 12))

def yoy_streak(hist_c, ym):
    """從最新月往回數，年增率 > 0 連續幾個月（中間缺資料就停）"""
    n = 0
    while ym in (hist_c or {}) and hist_c[ym] > 0:
        n += 1; ym = _prev_ym(ym)
    return n

def long_screen(evals, F, hist, rules=LONG_RULES):
    R_ = rules; out = []; nchk = 0
    for e in evals:
        c, I = e["code"], e["I"]
        rv, ic, pe_ = F["rev"].get(c), F["inc"].get(c), F["pe"].get(c) or {}
        if not rv or not ic:
            continue
        nchk += 1
        price = I["c"]
        pe = pe_.get("pe"); pe_est = False
        if pe is None and ic.get("eps") and ic["eps"] > 0 and c not in F["pe"]:
            pe = price / (ic["eps"] * 4 / ic["q"]); pe_est = True     # 上櫃讀不到官方本益比：今年累計 EPS 年化
        val20 = (I.get("vol20") or 0) * price
        over60 = (price / I["ma60"] - 1) * 100 if I.get("ma60") else None
        ok = (ic.get("op") or 0) > 0 and (ic.get("eps") or 0) > 0 \
            and ic.get("gm") is not None and ic["gm"] >= R_["gm"] and ic.get("om") is not None and ic["om"] >= R_["om"] \
            and rv.get("cum") is not None and rv["cum"] >= R_["cum_yoy"] and (rv.get("yoy") or 0) > 0 \
            and pe is not None and 0 < pe <= R_["pe_max"] \
            and over60 is not None and over60 <= R_["ma60_over"] and (I.get("ret20") is None or I["ret20"] <= R_["ret20_max"]) \
            and val20 >= R_["min_val"] and not e.get("disp")
        if not ok:
            continue
        stk = yoy_streak(hist.get(c), rv["ym"])
        score = (min(rv["cum"], 50) / 50 * 30 + (10 if stk >= 3 else 5)
                 + min(ic["gm"], 60) / 60 * 15 + min(ic["om"], 30) / 30 * 15
                 + max(0.0, min(30.0, 30 * (R_["pe_max"] - pe) / 10)))
        out.append(dict(code=c, name=e["name"], ind=rv.get("ind", ""), cyc=c in MEMORY, elec=any(w in rv.get("ind", "") for w in ELEC_WORDS),
                        c=price, pe=round(pe, 1), pe_est=pe_est, dy=pe_.get("dy"), yoy=round(rv["yoy"], 1), cum=round(rv["cum"], 1), ym=rv["ym"], stk=stk,
                        gm=round(ic["gm"], 1), om=round(ic["om"], 1), eps=ic["eps"], q="%sQ%d" % (ic["y"], ic["q"]),
                        over60=round(over60, 1), up240=bool(I.get("ma240") and price >= I["ma240"]),
                        p18=round(price / pe * R_["pe_full"], 1), p22=round(price / pe * R_["pe_max"], 1), score=round(score)))
    out.sort(key=lambda x: -x["score"])
    return [x for x in out if not x["cyc"]][:R_["top"]] + [x for x in out if x["cyc"]][:10], nchk

def long_html(longs, nchk, F):
    R_ = LONG_RULES; h = html.escape
    ym = max([x["ym"] for x in F["rev"].values()] or [""])
    P = ["<h2 id='long'>長線觀察名單（基本面篩選，每天更新）</h2><div class='card'>"]
    P.append("<p class='small'>從 %d 檔有月營收和財報的股票中，篩出：<b>本業賺錢</b>（今年累計營業利益、EPS 都是正的）、<b>毛利率 ≥%d%%、營益率 ≥%d%%</b>、"
             "<b>營收成長</b>（今年累計年增 ≥%d%%，最新一個月也年增）、<b>本益比 ≤%d 倍</b>、<b>不追高</b>（離季線不到 +%d%%、近 20 天漲幅不到 %d%%）、"
             "每天成交至少 %d 千萬、不是處置股。依成長、獲利、便宜程度給分排序。最新月營收：%s 年 %s 月。</p>" % (
                 nchk, R_["gm"], R_["om"], R_["cum_yoy"], R_["pe_max"], R_["ma60_over"], R_["ret20_max"], R_["min_val"] / 1e7,
                 ym[:-2] or "-", ym[-2:] or "-"))
    if F.get("miss"):
        P.append("<p class='warn'>⚠ 今天讀不到：%s。缺營收或財報的股票不會出現在這份名單，不代表不符合條件；短線選股、評分和模擬單不受影響。</p>" % h("、".join(F["miss"])))
    cyc = [x for x in longs if x.get("cyc")]; longs = [x for x in longs if not x.get("cyc")]
    if not longs and not cyc:
        P.append("<p>今天沒有符合全部條件的股票。</p></div>"); return "".join(P)
    P.append("<button id='lelec' type='button'>顯示全部產業</button> <span class='small'>（預設只顯示電子類：%d 檔；全部 %d 檔）</span>" % (sum(1 for x in longs if x["elec"]), len(longs)))
    def card(x):
        band = "可分批買" if x["pe"] <= R_["pe_full"] else "只買半批"
        return ("<div class='lrow' data-e='%d' style='margin:8px 0;padding:8px 10px;border-radius:8px;background:#f6f7f9'>"
                 "<div><b>%s %s</b> <span class='small'>%s</span><span style='float:right'><b>%d</b> 分</span></div>"
                 "<div>收盤 %s（離季線 %+.0f%%%s）｜本益比 <b>%.1f</b>%s → %s</div>"
                 "<div>營收年增：當月 %+.0f%%、今年累計 <b>%+.0f%%</b>%s</div>"
                 "<div class='small'>毛利率 %.0f%%、營益率 %.0f%%（%s 累計）｜18 倍價 %s、22 倍價 %s</div>%s</div>" % (
                     1 if x["elec"] else 0, h(x["code"]), h(x["name"]), h(x["ind"]), x["score"],
                     fmt(x["c"]), x["over60"], "" if x["up240"] else "，在年線下", x["pe"], "*" if x["pe_est"] else "", band,
                     x["yoy"], x["cum"], ("（連 %d 個月年增）" % x["stk"]) if x["stk"] >= 2 else "",
                     x["gm"], x["om"], h(x["q"]), fmt(x["p18"]), fmt(x["p22"]), ey_html(x.get("eys"))))
    P.append("<div class='grid'>" + "".join(card(x) for x in longs) + "</div>")
    if cyc:
        P.append("<details><summary>另列：記憶體股 %d 檔（景氣循環，不放主名單）</summary><p class='small'>記憶體景氣好的時候營收暴增、本益比看起來很低，"
                 "但這常常是景氣高峰，之後營收和 EPS 會一起掉，低本益比是陷阱（你的剔除規則）。只供參考。</p><div class='grid'>%s</div></details>" % (len(cyc), "".join(card(x) for x in cyc)))
    P.append("<p class='small'>本益比是用<b>過去四季</b>的 EPS 算的（標 * 的是上櫃讀不到官方本益比，用今年累計 EPS 年化估的）。你的規則看的是<b>預估</b>本益比："
             "18 倍以下正常買、18～22 倍買半批、22 倍以上不買；預估 EPS 要看法人報告，每月 12 日的選股檢討會再查。"
             "「18 倍價／22 倍價」是用過去四季 EPS 換算的價位，只供參考。「連 N 月年增」從 2026 年 12 月開始累積紀錄，之後才會越來越完整。"
             "這是篩選清單，不是買進建議。</p></div>")
    P.append("<script>(function(){var b=document.getElementById('lelec'),on=true;if(!b)return;function ap(){"
             "b.textContent=on?'顯示全部產業':'只看電子類';document.querySelectorAll('.lrow').forEach(function(r){r.style.display=(on&&r.dataset.e==='0')?'none':'';});}"
             "ap();b.addEventListener('click',function(){on=!on;ap();});})();</script>")
    return "".join(P)

def site_nav(page):
    """頂端快速跳轉（手機上滑來滑去找區塊很累）：只列頁面上真的有的區塊"""
    items = [("g0", "買進候選"), ("g1", "觀察"), ("turn", "轉多預警"), ("strategy", "本週機制"), ("search", "查股"), ("portfolio", "我的持股"),
             ("long", "長線名單"), ("score", "計分板"), ("paper", "模擬單"), ("intraday.html", "盤中版")]
    out = []
    for k, t in items:
        if k.endswith(".html"):
            out.append("<a href='%s'>%s</a>" % (k, t))
        elif "id='%s'" % k in page:
            out.append("<a href='#%s'>%s</a>" % (k, t))
    return "<nav class='nav'>%s</nav>" % "".join(out)


# ---------------------------------------------------------------- 轉多預警（2026-12-16 研究）
# 2013~2026 回測：融資比一年高點少 15% 以上、而且加權指數站回月線 → 之後 20 天上漲 87%，比模型的多頭早約 11 天。
# 12/16 獨立檢查：提早進場兩段年化都比模型好，但挑選期輸給「單純站回月線」；不看融資只看「久跌後第一次站回月線」上漲 93%，
# 融資條件的效果未證實，而且兩段都輸給一直持有大盤。
# 提早轉空的訊號（融資急增、高檔量縮、外資賣超、跌破月線）兩段都沒有比較好，所以不做。
# 只當預警＋模擬單 T 組試跑，不改買進規則。
MARKET_HIST_PATH = os.path.join(HERE, "data", "market_hist.json")
TURN_MARGIN_DD = -15.0       # 融資比一年高點少幾 % 算「融資洗清」
TURN_VOL_SHRINK = 0.7        # 20 日均成交值 ÷ 一年內最高（只當參考）

def load_market_hist():
    try:
        with open(MARKET_HIST_PATH, encoding="utf-8") as f:
            H = json.load(f)
        if isinstance(H, dict):
            H.setdefault("margin", {}); H.setdefault("turnover", {})
            return H
    except Exception:
        pass
    return dict(margin={}, turnover={})

def fetch_market_hist(sdate, H=None):
    """今天的融資餘額（證交所 MI_MARGN，億）和本月每日成交金額（FMTQIK，億），併進歷史；只留 420 天"""
    H = H or load_market_hist()
    d = str(sdate)
    try:
        j = http_json("https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?date=%s&selectType=MS&response=json" % d.replace("-", ""), tries=2)
        jd = str(j.get("date") or "")
        md = "%s-%s-%s" % (jd[:4], jd[4:6], jd[6:8]) if re.match(r"^\d{8}$", jd) else d   # 用證交所回傳的資料日期，不一律當今天
        for t in (j.get("tables") or [j]):
            for row in (t.get("data") or []):
                if row and "融資金額" in str(row[0]) and num(row[5]):
                    H["margin"][md] = round(num(row[5]) / 1e5, 1)
    except Exception as ex:
        log("⚠ 融資餘額抓取失敗：%s" % str(ex)[:80])
    try:
        j = http_json("https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK?date=%s01&response=json" % d.replace("-", "")[:6], tries=2)
        for row in (j.get("data") or []):
            y, m, dd = str(row[0]).strip().split("/")
            k = datetime.date(int(y) + 1911, int(m), int(dd)).isoformat()
            if num(row[2]):
                H["turnover"][k] = round(num(row[2]) / 1e8, 1)
    except Exception as ex:
        log("⚠ 成交金額抓取失敗：%s" % str(ex)[:80])
    cut = (datetime.date.fromisoformat(d) - datetime.timedelta(days=420)).isoformat()
    for k in ("margin", "turnover"):
        H[k] = {x: v for x, v in H[k].items() if x >= cut}
    return H

TURN_BELOW_DAYS = 20     # 月線下至少幾個交易日，之後第一次站回才算（研究：20 天 93%，但 5~15 天只有 66~68%，樣本少）

def below_above_runs(cl):
    """回傳 (今天起往回連續收在月線上的天數, 再往前連續收在月線下的天數)；今天在月線下時第一個是 0、第二個是到今天為止的月線下天數"""
    def ma20(k):
        return sum(cl[k - 19:k + 1]) / 20 if k >= 19 else None
    k, up = len(cl) - 1, 0
    while k >= 19 and cl[k] >= ma20(k):
        up += 1; k -= 1
    dn = 0
    while k >= 19 and cl[k] < ma20(k):
        dn += 1; k -= 1
    return up, dn

def turn_alert(M, H, sdate):
    """轉多預警（12/16 第二版）：月線下連續 TURN_BELOW_DAYS 天以上之後站回月線，而且還站在月線上 → 成立。
    融資比一年高點少 15% 只當參考（研究顯示加不加差不多）。"""
    d = str(sdate)
    yr = (datetime.date.fromisoformat(d) - datetime.timedelta(days=365)).isoformat()
    mg = sorted((k, v) for k, v in H.get("margin", {}).items() if yr <= k <= d)
    T = dict(date=d, margin=None, m_hi=None, m_dd=None, t20=None, t20_hi=None, tr=None,
             taiex=M.get("taiex"), ma20=M.get("taiex_ma20"), above20=None, washed=False, on=False, up_run=None, below_run=None)
    if mg:
        T["margin"] = mg[-1][1]; T["m_date"] = mg[-1][0]; T["m_hi"] = max(v for _, v in mg)
        T["m_dd"] = round((T["margin"] / T["m_hi"] - 1) * 100, 1) if T["m_hi"] else None
    tv = [v for k, v in sorted(H.get("turnover", {}).items()) if k <= d]
    if len(tv) >= 20:
        t20s = [sum(tv[i - 19:i + 1]) / 20 for i in range(19, len(tv))][-250:]
        T["t20"], T["t20_hi"] = round(t20s[-1]), round(max(t20s))
        T["tr"] = round(t20s[-1] / max(t20s), 2)
    if T["taiex"] and T["ma20"]:
        T["above20"] = T["taiex"] >= T["ma20"]
    cl = M.get("taiex_closes") or []
    if len(cl) >= 40:
        T["up_run"], T["below_run"] = below_above_runs(cl)
    T["washed"] = T["m_dd"] is not None and T["m_dd"] <= TURN_MARGIN_DD
    T["on"] = bool(T["above20"] and T["up_run"] and T["below_run"] is not None and T["below_run"] >= TURN_BELOW_DAYS)
    return T

def turn_html(T, state):
    h = html.escape
    def ck(ok):
        return "✅" if ok else ("❌" if ok is not None else "—")
    br, ur = T.get("below_run"), T.get("up_run")
    if T.get("on") and state != "多頭":
        head = "<b style='color:#c0392b'>🔔 轉多預警成立</b>：指數在月線下待了 %d 個交易日後站回月線（已站上 %d 天）。13 年回測這時之後 20 天大多上漲，比模型確認多頭平均早約兩週，但樣本少。" % (br, ur)
    elif T.get("on"):
        head = "<b>轉多預警成立中</b>（模型已經是多頭）。"
    elif T.get("above20") is False and br is not None and br >= TURN_BELOW_DAYS:
        head = "<b>轉多預警：準備中</b>：指數已在月線下 %d 個交易日，<b>只差站回月線</b>。" % br
    elif T.get("above20") is False and br is not None:
        head = "<b>轉多預警：未成立</b>：指數在月線下第 %d 個交易日（要滿 %d 天後站回才算）。" % (br, TURN_BELOW_DAYS)
    else:
        head = "<b>轉多預警：未成立</b>。"
    rows = [
        (ck(br is not None and br >= TURN_BELOW_DAYS) if br is not None else "—", "指數先在月線下至少 %d 個交易日" % TURN_BELOW_DAYS,
         ("%s %d 個交易日" % ("站回前在月線下" if ur else "目前已連續在月線下", br)) if br is not None else "資料不足"),
        (ck(T.get("above20")), "加權指數站回月線",
         ("指數 %s，月線 %s（%s）" % (format(round(T["taiex"]), ","), format(round(T["ma20"]), ","), "%+.1f%%" % ((T["taiex"] / T["ma20"] - 1) * 100))) if T.get("taiex") and T.get("ma20") else "資料不足"),
        ("參考" if T.get("m_dd") is not None else "—", "參考：融資比一年高點少多少",
         ("%s 融資 %s 億，一年高點 %s 億（%s%%）；融資少 15%% 以上%s。證交所晚上才公布當天融資，傍晚看到的多半是前一個交易日" % (T.get("m_date", "")[5:].replace("-", "/"), format(round(T["margin"]), ","), format(round(T["m_hi"]), ","), "%+.1f" % T["m_dd"], "（已洗清）" if T.get("washed") else "（還沒）")) if T.get("m_dd") is not None else "資料不足"),
        ("參考" if T.get("tr") is not None else "—", "參考：成交量是一年高峰的幾成",
         ("20 日均 %s 億，一年內最高 %s 億（%.0f%%）" % (format(T["t20"], ","), format(T["t20_hi"], ","), T["tr"] * 100)) if T.get("tr") is not None else "資料不足"),
    ]
    P = ["<h2 id='turn'>轉多預警</h2><div class='card'><p>%s</p><div class='lst'>" % head]
    for a, b, c in rows:
        P.append("<div><span><b>%s %s</b><br><span class='small'>%s</span></span></div>" % (a, h(b), h(c)))
    P.append("</div><details><summary>依據（2013～2026 回測，12/16 第二版，經獨立檢查）</summary><p class='small'>這份研究把「模型的多頭」簡化成指數站上月線和季線（實際模型是計分制，權值股大漲、漲停家數多時，季線下也可能算多頭）；照這個定義，13 年來底部之後平均 17～20 天才確認，指數已漲 12～15%。"
             "「月線下 20 個交易日以上、之後第一次站回月線」13 年出現 15 次，已滿 20 天的 14 次中 13 次上漲（2013-20：9 次全漲；2021-26：5 次漲 4 次），平均比模型早約 13 天，12 個轉折點抓到 7 個。"
             "<b>要注意</b>：樣本少，20 天這個門檻是看過全部資料才挑的；月線下 15～19 天就站回的只有約 41% 上漲、5～15 天約 66～68%、30 天 83%，很不穩定。"
             "考慮樣本少打折後（Wilson 下界）約 69%，任意一天 20 天後上漲的機率本來就有 62%，優勢沒有看起來那麼大。"
             "用大盤實測（訊號隔天才進出場、換倉扣 0.2%、持有時補股息）：提早進場年化 2013-20 是 6.8%（模型 5.1%）、2021-26 是 16.7%（模型 16.2%）；單純「一站回月線就進場」是 6.5%／17.5%，不比較差；兩段都輸給一直持有大盤（12.3%／20.3%）。"
             "融資洗清、量縮加不加結果差不多，所以只列出來參考。提早轉空的訊號都沒有比較好，所以沒做。<br>"
             "<b>目前只是預警</b>：不改買進規則；預警成立時，模擬單 T 組照多頭規則試跑。T 組是收盤後選股、以收盤價記錄，而且挑的都是收漲停股，多半排隊買不到，<b>成績會偏樂觀</b>。</p></details></div>")
    return "".join(P)

def run_site(outdir, workers=4):
    from concurrent.futures import ThreadPoolExecutor
    log("== 網站版：計算全市場 ==")
    side = ThreadPoolExecutor(max_workers=2)
    f_disp, f_ind = side.submit(fetch_disposal), side.submit(fetch_industry)  # 和當日行情同時抓
    f_hol = side.submit(load_holidays)
    f_fund = side.submit(fetch_fundamentals)
    load_pause()
    snap, sdate = fetch_today()
    if not snap:
        raise SystemExit("抓不到當日行情")
    disp = f_disp.result()
    try:
        pub = str(http_json(PAGES_URL + "data.json", tries=2).get("date") or "")
    except Exception:
        pub = ""
    if sdate and pub > str(sdate):
        raise SystemExit("⚠ 這次抓到的行情是 %s，網站上已經是 %s：不用舊資料蓋掉新的，保留網站上的版本" % (sdate, pub))
    cov = coverage(snap, snap, sdate)
    if cov["fatal"]:
        raise SystemExit("⚠ %s，這次不更新（網站保留上一版）" % cov["fatal"])
    M = market_state(snap)
    require_index(M)
    if DAY_COV.get("warn"):
        M["notes"].insert(0, "⚠ " + DAY_COV["warn"] + "。")
    log("大盤判斷依據：加權 %s（資料日 %s）月線 %s 季線 %s｜4 大權值股平均 %s｜漲停 %d 跌停 %d → %s" % (
        fmt(M.get("taiex")), M.get("taiex_date"), fmt(M.get("taiex_ma20")), fmt(M.get("taiex_ma60")),
        ("%+.2f%%" % M["w_avg"]) if M.get("w_avg") is not None else "-", M.get("n_lu", 0), M.get("n_ld", 0), M.get("state")))
    M["indm"] = f_ind.result(); M["ist"] = group_stats(snap, M["indm"]); f_hol.result(); side.shutdown(wait=False)
    codes = [c for c, s in snap.items() if is_stock(c) and (s["v"] or 0) >= 50000 and (s["c"] or 0) > 0 and fresh_row(s, sdate)]
    log("全市場 %d 檔" % len(codes))
    def job(code):
        try:
            return analyze(code, snap, disp, M, sdate)
        except Exception as e:
            return None
    evals = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for i, e in enumerate(ex.map(job, codes), 1):
            if e: evals.append(e)
            if i % 200 == 0: log("  進度 %d/%d" % (i, len(codes)))
    d = (sdate or datetime.date.today()).isoformat()
    log("完成 %d 檔：買進候選 %d、觀察 %d" % (len(evals), sum(e["verdict"] == "買進候選" for e in evals), sum(e["verdict"] == "觀察" for e in evals)))
    for e in sorted(evals, key=lambda e: -e["score"]):
        if e["verdict"] in ("買進候選", "觀察"):
            log("  %s %s %s %d分 收%s %+.1f%% | %s | %s" % (e["code"], e["name"], e["verdict"], e["score"], fmt(e["I"]["c"]), e["I"]["pct"],
                "、".join(t.split("（")[0] for _, t in e["reasons"]), "、".join(w.split("：")[0][:16] for w in e["warns"])))
    os.makedirs(outdir, exist_ok=True)
    # 每日清單只放初選條件內的股票（漲5%以上、成交值前60、處置股），和電腦版一致
    top_val = set(c for c in sorted(codes, key=lambda c: -snap[c]["val"])[:60])
    daily = [e for e in evals if (e["I"]["pct"] >= 5 or e["code"] in top_val or e["code"] in disp) and snap[e["code"]]["v"] >= 300000]
    # 全市場評分達買進候選／觀察、但不在每日初選內的，也列進主表並註明沒過初選的原因（讓主表、執行紀錄、data.json 數字一致）
    inday = set(e["code"] for e in daily)
    for e in evals:
        if e["verdict"] in ("買進候選", "觀察") and e["code"] not in inday:
            why = []
            if not (e["I"]["pct"] >= 5 or e["code"] in top_val or e["code"] in disp):
                why += ["今天漲幅 %+.1f%% 不到 5%%" % e["I"]["pct"], "不是成交值前 60", "不是處置股"]
            if snap[e["code"]]["v"] < 300000:
                why.append("成交量 %d 張不到 300 張" % (int(snap[e["code"]]["v"] or 0) // 1000))
            e["pre_out"] = "、".join(why)
            daily.append(e)
    # 與網站上同一天的上一版比較（驗證用：規則或程式改動後，哪些股票分數變了）
    try:
        oldj = http_json(PAGES_URL + "data.json", tries=2)
        if isinstance(oldj, dict) and oldj.get("date") == str(sdate):
            om = {x["code"]: x for x in oldj.get("stocks", [])}
            chg = [(e, om[e["code"]]) for e in evals if e["code"] in om and (om[e["code"]]["s"] != e["score"] or om[e["code"]]["v"] != e["verdict"])]
            log("與上一版比較：%d 檔分數或結論改變" % len(chg))
            for e, o in chg[:60]:
                log("  變動：%s %s %d→%d分 %s→%s%s" % (e["code"], e["name"], o["s"], e["score"], o["v"], e["verdict"], "（剛站回季線）" if any("站回季線" in r for r in o.get("r", [])) else ""))
    except Exception as ex:
        log("（與上一版比較失敗：%s）" % str(ex)[:60])
    # 分數核對：加分合計 − 網頁上寫出的扣分合計 = 總分
    def _pen(w_):
        m_ = re.match(r"^−(\d+) ", w_); return int(m_.group(1)) if m_ else 0
    badsc = [e for e in evals if sum(p_ for p_, _ in e["reasons"]) - sum(_pen(w_) for w_ in e["warns"]) != e["score"]]
    log("分數核對：%d 檔中，加分−扣分≠總分 的有 %d 檔" % (len(evals), len(badsc)))
    for e in badsc[:5]:
        log("  不一致：%s %s 總分 %d 加分 %d 扣分 %d" % (e["code"], e["name"], e["score"], sum(p_ for p_, _ in e["reasons"]), sum(_pen(w_) for w_ in e["warns"])))
    aths = [round(e["I"].get("ath") or 0, 2) for e in evals]
    log("歷史最高檢核：%d 檔、總和 %.2f、有值 %d 檔（月K 新抓 %d、快取 %d）" % (len(aths), sum(aths), sum(1 for a in aths if a), ATH_STAT["fetch"], ATH_STAT["cache"]))
    for k_ in ("買進候選", "觀察"):
        g_ = [e for e in daily if e["verdict"] == k_]
        log("主表%s %d 檔（初選內 %d、初選外 %d）" % (k_, len(g_), sum(1 for e in g_ if not e.get("pre_out")), sum(1 for e in g_ if e.get("pre_out"))))
    for e in daily:
        if e.get("pre_out"): log("  初選外：%s %s %s %d分｜%s" % (e["code"], e["name"], e["verdict"], e["score"], e["pre_out"]))
    mark_reduce(daily, M)
    # 盈餘殖利率利差（只顯示，不影響評分或濾網）：本益比來自 fetch_fundamentals 的 BWIBBU／櫃買本益比
    y10 = fetch_us10y()
    try:
        Fpe = f_fund.result()["pe"]
    except Exception:
        Fpe = {}
    for e in evals:
        e["eys"] = ey_info(Fpe.get(e["code"]), y10) if Fpe else None
    log("盈餘殖利率利差：美債 10 年 %s、本益比資料 %d 檔" % (("%.2f%%" % y10) if y10 is not None else "抓不到", len(Fpe)))
    page = render("小誠誠短線選股模型 每日清單 %s" % d, M, daily)
    page = page.replace("<!--NAV-->", "<!--NAV-->" + ey_summary_html(y10, daily), 1)
    page = page.replace('<meta charset="utf-8">', '<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="apple-mobile-web-app-title" content="小誠誠短線選股模型"><meta name="application-name" content="小誠誠短線選股模型">')
    keep_pages_files(outdir, ["intraday.html", "intraday.json", "live.json"])
    # 處置股公告每日存檔（累積歷史，供日後回測）
    try:
        try:
            dh = http_json(PAGES_URL + "disposal_history.json", tries=2)
            if not isinstance(dh, dict): dh = {}
        except Exception:
            dh = {}
        for code, x in disp.items():
            if x.get("end"):
                dh["%s_%s" % (code, x["end"])] = dict(code=code, name=x.get("name"), start=str(x.get("start")), end=str(x["end"]), times=x.get("times", 1), seen=str(sdate))
        with open(os.path.join(outdir, "disposal_history.json"), "w", encoding="utf-8") as f:
            json.dump(dh, f, ensure_ascii=False)
        log("處置股存檔：累積 %d 筆" % len(dh))
    except Exception as ex:
        log("⚠ 處置股存檔失敗：%s" % ex)
    # 大盤轉多偵測（與上一個交易日比較）
    try:
        try:
            pm = http_json(PAGES_URL + "market.json", tries=2)
            if not isinstance(pm, dict): pm = {}
        except Exception:
            pm = {}
        prev_state = pm.get("prev") if pm.get("date") == str(sdate) else pm.get("state")
        mk = dict(date=str(sdate), state=M["state"], prev=prev_state)
        for k in ("core", "sat"):
            mk["prev_" + k] = pm.get("prev_" + k) if pm.get("date") == str(sdate) else pm.get(k)
        mk["prev_date"] = pm.get("prev_date") if pm.get("date") == str(sdate) else pm.get("date")
        turned = prev_state is not None and prev_state != "多頭" and M["state"] == "多頭"
        log("MARKET_TURN date=%s prev=%s now=%s turned_bull=%s" % (sdate, prev_state, M["state"], "YES" if turned else "NO"))
    except Exception as ex:
        log("⚠ 大盤轉多偵測失敗：%s" % ex)
    TA = {}
    try:
        MH = fetch_market_hist(sdate)
        with open(os.path.join(outdir, "market_hist.json"), "w", encoding="utf-8") as f:
            json.dump(MH, f, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        TA = turn_alert(M, MH, sdate)
        log("TURN_STATE date=%s on=%s 月線上%s天/之前月線下%s天 融資%s億（比一年高點 %s%%） 指數%s 月線%s 量%s" % (
            sdate, "YES" if TA["on"] else "NO", TA.get("up_run"), TA.get("below_run"), TA.get("margin"), TA.get("m_dd"), fmt(TA.get("taiex")), fmt(TA.get("ma20")), TA.get("tr")))
    except Exception as ex:
        log("⚠ 轉多預警失敗：%s" % ex)
    led = {}
    try:
        led = update_paper(evals, sdate, M.get("state"), turn_on=bool(TA.get("on")))
        PAUSE.clear(); PAUSE.update(led.get("pause") or {})   # 網頁卡片顯示今天收盤後剛觸發或剛解除的緊急煞車（只影響顯示）
        with open(os.path.join(outdir, "paper.json"), "w", encoding="utf-8") as f:
            json.dump(led, f, ensure_ascii=False, separators=(",", ":"))
        ptxt = paper_html(led)
    except Exception as ex:
        log("⚠ 模擬單失敗：%s" % ex)
        ptxt = ""
    sbhtml = ""
    if led.get("orders") is not None:
        try:
            try:
                eb_sb = daily_upto("0050.TW", "tse_0050.tw", sdate, "0050", "2y", adj=True)   # 只到清單日期；附還原收盤（含配息）
            except Exception as ex:
                log("⚠ 計分板：0050 日K抓不到（%s），0050 欄位留空" % str(ex)[:60]); eb_sb = []
            SB = build_scoreboard(led, STRAT, load_bt(), eb_sb)
            with open(os.path.join(outdir, "scoreboard.json"), "w", encoding="utf-8") as f:
                json.dump(SB, f, ensure_ascii=False, separators=(",", ":"))
            with open(os.path.join(outdir, "scoreboard.html"), "w", encoding="utf-8") as f:
                f.write(scoreboard_page(SB))
            sbhtml = scoreboard_html(SB)
            scoreboard_log(SB)
        except Exception as ex:
            log("⚠ 計分板失敗：%s %s" % (type(ex).__name__, str(ex)[:80]))
    try:
        chtml = core_html(M, led)
    except Exception as ex:
        log("⚠ 資金配置區失敗：%s" % ex); chtml = ""
    try:
        shtml = strategy_html(M)
    except Exception as ex:
        log("⚠ 本週機制區失敗：%s" % ex); shtml = ""
    try:
        thtml = turn_html(TA, M.get("state")) if TA else ""
    except Exception as ex:
        log("⚠ 轉多預警區失敗：%s" % ex); thtml = ""
    page = page.replace("<h2>大盤判斷</h2>", chtml + thtml + shtml + "<h2>大盤判斷</h2>", 1)
    # 配置狀態變化通知（交給晚上的通知排程讀 log）
    try:
        mk = locals().get("mk") or dict(date=str(sdate), state=M["state"])
        mk["core"] = CORE_STATE.get("core"); mk["sat"] = CORE_STATE.get("sat"); mk["gen"] = GEN
        mk["turn"] = bool(TA.get("on")) if TA else None
        if TA:
            pm_ = locals().get("pm") or {}
            prev_turn = pm_.get("prev_turn") if pm_.get("date") == str(sdate) else pm_.get("turn")
            mk["prev_turn"] = prev_turn
            if TA["on"] and not prev_turn and M.get("state") != "多頭":
                log("ALERT date=%s 轉多預警成立：加權指數在月線下 %d 個交易日後站回月線（指數 %s、月線 %s）。13 年回測這時之後 20 天大多上漲、比模型確認多頭平均早約兩週，但樣本少（15 次）；融資比一年高點 %s%%（參考）。目前只是預警，模擬單 T 組開始照多頭規則試跑，實際仍以模型名單和模擬單成績為準、先小資金" % (
                    sdate, TA["below_run"], fmt(TA["taiex"]), fmt(TA["ma20"]), TA.get("m_dd")))
            elif prev_turn and not TA["on"] and TA.get("above20") is False and M.get("state") != "多頭":   # 真的跌回月線下才算解除（資料抓不到不算）
                log("ALERT date=%s 轉多預警解除：加權指數 %s 又跌回月線 %s 之下" % (sdate, fmt(TA.get("taiex")), fmt(TA.get("ma20"))))
        with open(os.path.join(outdir, "market.json"), "w", encoding="utf-8") as f:
            json.dump(mk, f, ensure_ascii=False)
        SATN = {"cash": "放現金", "go": "可以出手（尾盤隔日沖）", "reduce": "減量（每檔約 6,000 元，只做震盪減量名單）"}
        if mk.get("prev_core") and mk["core"] and mk["core"] != mk["prev_core"]:
            if mk["core"] == "below":
                log("ALERT date=%s 0050 跌破 200 日線（收 %s、均線 %s）：僅供參考，核心照常定期定額、長抱，不轉現金（研究：歷史上跌破時轉現金並沒有比較好）" % (sdate, fmt(CORE_STATE["p"]), fmt(CORE_STATE["m200"])))
            else:
                log("ALERT date=%s 0050 站回 200 日線（收 %s、均線 %s）：僅供參考，核心照常定期定額、長抱" % (sdate, fmt(CORE_STATE["p"]), fmt(CORE_STATE["m200"])))
        if mk.get("prev_sat") and mk["sat"] and mk["sat"] != mk["prev_sat"]:
            log("ALERT date=%s 衛星建議改變：%s → %s" % (sdate, SATN.get(mk["prev_sat"]), SATN.get(mk["sat"])))
        pdt = mk.get("prev_date")
        if pdt and sdate and sdate.month in (1, 4, 7, 10) and str(pdt)[5:7] != "%02d" % sdate.month:
            log("ALERT date=%s 新的一季開始：請把資金調回 0050 七成、短線衛星三成（再平衡）" % sdate)
        log("CORE_STATE date=%s core=%s sat=%s" % (sdate, mk.get("core"), mk.get("sat")))
    except Exception as ex:
        log("⚠ 配置通知失敗：%s" % ex)
    page = page.replace("<h2>大盤判斷</h2>", STALE_HTML.replace("__DATE__", d) + "<h2>大盤判斷</h2>", 1)
    page = page.replace("<h2>大盤判斷</h2>", "<div class='card'>⏰ 每個交易日 12:30 和 13:10 左右會更新<a href='intraday.html'>盤中尾盤版清單</a>，給 13:25 最後一盤買進用。<div id='intra_now' class='small'></div></div><script>(function(){function up(){fetch('intraday.json?t='+Date.now(),{cache:'no-store'}).then(r=>r.json()).then(j=>{const el=document.getElementById('intra_now');if(!el)return;const esc=s=>String(s).replace(/[&<>\"']/g,c=>'&#'+c.charCodeAt(0)+';');const a=(j.picks||[]).map(x=>esc(x.code+' '+x.name)+(x.lock?'(鎖死)':'')).join('、'),b=(j.picks_r||[]).map(x=>esc(x.code+' '+x.name)).join('、');const tw=new Date(Date.now()+8*3600e3).toISOString().slice(0,10),today=j.date===tw;el.innerHTML='<div style=\"margin-top:6px;padding:8px;border-radius:8px;background:'+(today?'#e7f7ec':'#f3f4f6')+';font-size:16px\"><b>'+(today?'✅ 今天盤中版已更新：':'最新盤中版：')+esc(j.date)+' '+esc(j.time)+'</b>'+(j.late?'（太晚產生，不列入模擬單）':'')+'<br>尾盤候選：'+(a||'0 檔'+(document.body.innerHTML.indexOf('空頭')>=0?'（大盤空頭，模型本來就不買）':''))+(b?'<br>震盪減量：'+b:'')+'<br><a href=\"intraday.html\">看盤中版完整清單 →</a>'+'<div style=\"font-size:12px;color:#666\">下面的「每日清單」是收盤後才算（約 16:40 更新），盤中看到的是前一個交易日的，這是正常的。</div></div>';}).catch(()=>{});}up();setInterval(function(){if(!document.hidden)up();},120000);document.addEventListener('visibilitychange',function(){if(!document.hidden)up();});})();</script>" + RERUN_HTML + "<h2>大盤判斷</h2>", 1)
    longs, lhtml = [], ""
    try:
        F = f_fund.result()
        hist = update_rev_hist(load_rev_hist(), F["rev"])
        with open(os.path.join(outdir, "revenue_hist.json"), "w", encoding="utf-8") as f:
            json.dump(hist, f, ensure_ascii=False, separators=(",", ":"))
        longs, nchk = long_screen(evals, F, hist)
        for x in longs:
            x["eys"] = ey_info(F["pe"].get(x["code"]), y10, pe=x.get("pe"))
        lhtml = long_html(longs, nchk, F)
        log("長線觀察名單：檢查 %d 檔、入選 %d 檔：%s" % (nchk, len(longs), "、".join("%s %s" % (x["code"], x["name"]) for x in longs[:10])))
    except Exception as ex:
        log("⚠ 長線觀察名單失敗：%s %s" % (type(ex).__name__, str(ex)[:80]))
    page = page.replace("<h2>模型怎麼選股", SEARCH_HTML + HOLD_HTML + lhtml + sbhtml + ptxt + "<h2>模型怎麼選股", 1)
    page = page.replace('<meta charset="utf-8">', '<meta charset="utf-8">' + NOCACHE_META, 1)
    page = page.replace("<!--NAV-->", site_nav(page), 1)
    page = page.replace("</body>", fresh_js("market.json") + "</body>", 1)
    with open(os.path.join(outdir, "index.html"), "w", encoding="utf-8") as f:
        f.write(page)
    with open(os.path.join(outdir, "data.json"), "w", encoding="utf-8") as f:
        json.dump(dict(date=d, us10y=y10, market=dict(state=M.get("state"), advice=M.get("advice")),
                       core=dict(p=CORE_STATE.get("p"), m200=CORE_STATE.get("m200")),   # 0050 收盤與 200 日線（給「我的投資組合」的核心部位用）
                       etf={c: [x.get("name") or c, x["c"], round(x["pct"], 2) if x.get("pct") is not None else None] for c, x in snap.items() if c.startswith("00") and x.get("c")},
                       long=longs, stocks=[eval_to_dict(e) for e in evals]), f, ensure_ascii=False, separators=(",", ":"))
    log("網站已輸出到 %s" % outdir)

# ---------------------------------------------------------------- 產業分類（族群）
IND_NAMES = {"01": "水泥", "02": "食品", "03": "塑膠", "04": "紡織", "05": "電機機械", "06": "電器電纜", "08": "玻璃陶瓷", "09": "造紙",
             "10": "鋼鐵", "11": "橡膠", "12": "汽車", "14": "建材營造", "15": "航運", "16": "觀光餐旅", "17": "金融保險", "18": "貿易百貨",
             "19": "綜合", "20": "其他", "21": "化學", "22": "生技醫療", "23": "油電燃氣", "24": "半導體", "25": "電腦週邊", "26": "光電",
             "27": "通信網路", "28": "電子零組件", "29": "電子通路", "30": "資訊服務", "31": "其他電子", "32": "文化創意", "33": "農業科技",
             "34": "電子商務", "35": "綠能環保", "36": "數位雲端", "37": "運動休閒", "38": "居家生活"}
IND_URLS = ["https://openapi.twse.com.tw/v1/opendata/t187ap03_L", "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O"]

def fetch_industry():
    """產業分類幾乎不會變 → 以月為單位快取（和歷史最高價放同一個 actions/cache 資料夾）"""
    cf = os.path.join(CACHE_DIR, "industry_%s.json" % tw_now().strftime("%Y-%m"))
    try:
        with open(cf, encoding="utf-8") as f:
            out = json.load(f)
        if len(out) >= 1500:
            log("產業分類：用本月快取（%d 檔）" % len(out))
            return out
    except Exception:
        pass
    out = _fetch_industry()
    if len(out) >= 1500:
        try:
            os.makedirs(CACHE_DIR, exist_ok=True)
            with open(cf, "w", encoding="utf-8") as f:
                json.dump(out, f, ensure_ascii=False)
        except Exception as e:
            log("（產業分類快取寫入失敗：%s）" % str(e)[:50])
    return out

def _fetch_industry():
    out = {}
    for url in IND_URLS:
        try:
            rows = http_json(url, tries=2)
            if rows:
                ks = list(rows[0].keys())
                kc = next((k for k in ks if "代號" in k or k.lower() in ("securitiescompanycode", "code")), None)
                ki = next((k for k in ks if "產業" in k or "industry" in k.lower()), None)
                if not kc or not ki:
                    log("⚠ 產業欄位找不到：%s" % ks[:12]); continue
                n = 0
                for r in rows:
                    c = str(r.get(kc, "")).strip(); v = str(r.get(ki, "")).strip()
                    if c and v:
                        v = v.zfill(2) if v.isdigit() else v
                        out[c] = v; n += 1
                log("產業分類 %s：%d 檔" % (url.split("/")[-1], n))
        except Exception as e:
            log("⚠ 產業分類抓取失敗：%s" % str(e)[:80])
    return out

def group_stats(snap, indm):
    ist = {}
    for c, s_ in snap.items():
        g = indm.get(c)
        if not g or not is_stock(c) or s_.get("pct") is None: continue
        t_ = ist.setdefault(g, dict(n=0, up5=0, sum=0.0, lu=[]))
        t_["n"] += 1; t_["up5"] += s_["pct"] >= 5; t_["sum"] += s_["pct"]
        if s_.get("prev") and is_limit_up(s_["prev"], dict(c=s_["c"])):
            t_["lu"].append("%s %s" % (c, s_["name"]))
    for t_ in ist.values():
        t_["avg"] = t_["sum"] / t_["n"] if t_["n"] else 0
    return ist

def group_note(code, M):
    indm = M.get("indm") or {}; ist = M.get("ist") or {}
    g = indm.get(code)
    if not g or g not in ist: return None
    t_ = ist[g]
    peers = [x for x in t_["lu"] if not x.startswith(code + " ")]
    txt = "族群：%s（今天平均 %+.1f%%，漲 5%% 以上 %d 檔）" % (ind_name(g), t_["avg"], t_["up5"])
    if peers:
        txt += "；同族群漲停：" + "、".join(peers[:5]) + ("…" if len(peers) > 5 else "")
    if t_["avg"] >= 2:
        txt += "。族群同步走強（12/9 一次性研究：這類候選尾盤買勝率約 76%，族群平均下跌時約 68%；僅含現存股票，可能高估）"
    elif t_["avg"] < 0:
        txt += "。族群平均下跌，屬於孤軍上漲，力道可能較弱"
    return txt

def ind_name(v):
    return IND_NAMES.get(v, v)

# ---------------------------------------------------------------- 盤中尾盤版
LIVE_WORKERS = 3   # 即時行情同時抓幾批
MIS = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch={q}&json=1&delay=0&_={t}"

LIVE_BUDGET = 360   # 即時行情最多抓 6 分鐘：證交所擋人時每批要等 80 秒才失敗，不設上限會拖到工作逾時

def fetch_live(base):
    """base: 前一天的全市場清單 {code: {...mkt}}；回傳盤中 snapshot（格式同 fetch_snapshot）"""
    codes = [(c, s["mkt"]) for c, s in base.items() if is_stock(c) or re.match(r"^00\d{2,4}[A-Z]?$", c)]   # ETF（0050、反向 ETF 等）給投資組合用
    live = {}
    date = None
    chunks = [codes[k:k + 80] for k in range(0, len(codes), 80)]
    failed = []
    rounds = 0
    from concurrent.futures import ThreadPoolExecutor
    def get(chunk):
        q = "|".join(("tse_%s.tw" if mk == "TW" else "otc_%s.tw") % c for c, mk in chunk)
        if time.time() > deadline:
            return RuntimeError("超過 %d 秒上限，這批不抓了" % LIVE_BUDGET)
        try:
            return http_json(MIS.format(q=q, t=int(time.time() * 1000)), tries=3 if rounds == 1 else 2)
        except Exception as e:
            return e
        finally:
            time.sleep(0.4)
    t0 = time.time(); deadline = t0 + LIVE_BUDGET; n_all = len(chunks)
    while chunks and rounds < 3 and time.time() < deadline:
        rounds += 1
        if rounds > 1 and len(chunks) > n_all // 2:
            log("⚠ 即時行情：%d 批裡有 %d 批失敗，證交所可能在擋，不再補抓" % (n_all, len(chunks)))
            break
        if rounds > 1:
            log("即時行情：第 %d 次補抓失敗的 %d 批" % (rounds, len(chunks)))
            time.sleep(3)
        # 一批要等證交所好幾秒（盤中約 10 秒），同時抓幾批；補抓那幾輪改成一次一批，避免被擋
        with ThreadPoolExecutor(max_workers=LIVE_WORKERS if rounds == 1 else 1) as ex:
            for chunk, j in zip(chunks, ex.map(get, chunks)):
                if isinstance(j, Exception):
                    if time.time() <= deadline or "上限" not in str(j):
                        log("⚠ 即時行情批次失敗：%s" % str(j)[:80])
                    failed.append(chunk); continue
                _mis_rows(j, base, live)
        chunks, failed = failed, []
    log("即時行情：%d 批抓取耗時 %.0f 秒" % (len(codes) // 80 + 1, time.time() - t0))
    if chunks:
        log("⚠ 即時行情：仍有 %d 批（約 %d 檔）抓不到" % (len(chunks), sum(len(c) for c in chunks)))
    date = max([x["date"] for x in live.values() if x.get("date")] or [None])
    return _live_done(live, date)

def _mis_rows(j, base, live):
    if True:
        for r in j.get("msgArray", []):
            code = r.get("c"); y = num(r.get("y")); z = num(r.get("z"))
            asks = [num(x) for x in str(r.get("a") or "").split("_") if num(x)]
            bids = [num(x) for x in str(r.get("b") or "").split("_") if num(x)]
            if z is None:  # 這一刻沒有成交價：用最佳買價；跌停鎖死時沒有人掛買（b 是空的）→ 賣價就是跌停價時用它，不然跌停股會整檔消失
                w0 = num(r.get("w"))
                z = bids[0] if bids else (asks[0] if asks and w0 and asks[0] <= w0 + 1e-6 else None)
            if not code or not y or not z:
                continue
            d = roc_to_date(r.get("d"))
            live[code] = dict(code=code, name=r.get("n", code), mkt=base[code]["mkt"], o=num(r.get("o")) or z, h=num(r.get("h")) or z,
                              l=num(r.get("l")) or z, c=z, chg=z - y, v=(num(r.get("v")) or 0) * 1000, val=z * (num(r.get("v")) or 0) * 1000,
                              date=d, prev=y, live=True, pct=(z / y - 1) * 100)
            # 交易所公布的漲跌停價、最佳五檔（a=委賣價 f=委賣量 b=委買價 g=委買量，用 _ 分隔）
            u_, w_ = num(r.get("u")), num(r.get("w"))
            live[code].update(u=u_, w=w_, ask1=asks[0] if asks else None, bid1=bids[0] if bids else None,
                              lu_lock=bool(u_ and bids and abs(bids[0] - u_) < 1e-6 and not asks))

MIN_MKT = 500       # 上市、上櫃普通股各至少要有幾檔（平常約 1080／880）；少於這個數代表有一邊整個沒抓到
MIN_COVER = 0.6     # 即時行情至少要抓到幾成普通股才拿來判斷

def coverage(base, live, date):
    """這次行情完不完整 → dict(tw, two, n, base, miss, fatal, warn)。fatal＝不能拿來選股（整個市場缺、或缺太多），
    warn＝缺一部分，清單可能漏股票（通知和 log 要講）。12/28 16:33 上櫃整個沒抓到，曾只用 820 檔算完一版。"""
    cnt = lambda sn, mk: sum(1 for c, x in sn.items() if is_stock(c) and x.get("mkt") == mk)
    tw, two = cnt(base, "TW"), cnt(base, "TWO")
    nb = tw + two; n = sum(1 for c, x in live.items() if is_stock(c) and (not date or not x.get("date") or x["date"] == date))
    C = dict(tw=tw, two=two, n=n, base=nb, miss=max(0, nb - n), fatal=None, warn=None)
    if tw < MIN_MKT or two < MIN_MKT:
        C["fatal"] = "全市場清單不完整（上市 %d、上櫃 %d 檔）" % (tw, two)
    elif n < nb * MIN_COVER:
        C["fatal"] = "行情只抓到 %d／%d 檔" % (n, nb)
    elif n < nb * 0.95:
        C["warn"] = "今天有 %d 檔（約 %.0f%%）行情沒抓到，名單可能漏股票、大盤漲跌停家數也會少算" % (C["miss"], C["miss"] * 100.0 / nb)
    return C

def require_index(M):
    """沒有加權指數（或月線、季線）就不能判斷多空：直接停止這次更新，讓 workflow 失敗重跑，不要只靠漲停家數誤判成多頭"""
    if not (M.get("taiex") and M.get("taiex_ma20") and M.get("taiex_ma60")):
        raise SystemExit("⚠ 抓不到加權指數或月線、季線，沒辦法判斷大盤，這次不更新（網站保留上一版）")

def _live_done(live, date):
    log("即時行情：%d 檔（%s %s）" % (len(live), date, time.strftime("%H:%M")))
    # 漲跌停價核對：程式算的 vs 交易所公布的
    chk = [(c_, x) for c_, x in live.items() if x.get("u") and x.get("w") and x.get("prev") and is_stock(c_)]
    badl = [(c_, x) for c_, x in chk if abs(limit_up(x["prev"]) - x["u"]) > 1e-6 or abs(limit_down(x["prev"]) - x["w"]) > 1e-6]
    log("漲跌停價核對：交易所公布 %d 檔，和程式算的不同 %d 檔" % (len(chk), len(badl)))
    for c_, x in badl[:10]:
        log("  不同：%s 昨收 %s 交易所 %s/%s 程式 %s/%s" % (c_, x["prev"], x["u"], x["w"], limit_up(x["prev"]), limit_down(x["prev"])))
    for c_, x in chk[:: max(1, len(chk) // 6)][:6]:
        log("  LIMSAMPLE %s,%s,%s,%s" % (c_, x["prev"], x["u"], x["w"]))
    return live, date

def keep_pages_files(outdir, names):
    for n in names:
        try:
            req = urllib.request.Request(PAGES_URL + n, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=25) as r:
                data = r.read()
            if n.endswith(".html"):  # 舊版頁面拿掉作者姓名（12/16 使用者要求）
                data = re.sub("（依[^）]{0,12}選股術規則）".encode("utf-8"), b"", data)
            with open(os.path.join(outdir, n), "wb") as f:
                f.write(data)
        except Exception as e:
            log("（保留 %s 失敗：%s）" % (n, str(e)[:50]))

DAY_COV = {}   # 收盤版這次行情缺多少（給網頁提醒）

def fetch_today():
    """收盤後：證交所開放資料常要到晚上才更新，優先用即時行情 API 的今日收盤資料"""
    base, bdate = fetch_snapshot()
    if not base:
        return base, bdate
    try:
        live, ldate = fetch_live(base)
    except Exception as e:
        log("⚠ 即時行情失敗，改用開放資料：%s" % e)
        return base, bdate
    tw = tw_now()
    if live and ldate and str(ldate) == str(tw.date()) and tw.weekday() < 5 and tw.strftime("%H%M") < "1335":
        log("⚠ 現在台灣 %s 還沒收盤，不用今天盤中價當收盤，改用前一交易日資料" % tw.strftime("%H:%M"))
        return base, bdate
    cov = coverage(base, live or {}, ldate)
    DAY_COV.clear()
    if cov["warn"] or cov["fatal"]:
        log("⚠ 收盤行情：%s" % (cov["fatal"] or cov["warn"]))
    if cov["fatal"] and ldate and (not bdate or ldate > bdate):
        raise SystemExit("⚠ %s 的收盤行情不完整（%s），開放資料也還沒更新：這次不更新，網站保留上一版" % (ldate, cov["fatal"]))
    if live and ldate and not cov["fatal"] and (not bdate or ldate >= bdate):
        log("使用 %s 的即時行情收盤資料（開放資料日期 %s）" % (ldate, bdate))
        for c, s in live.items():
            b = base.get(c)
            if b and ldate == bdate:
                s["val"] = b["val"] or s["val"]
        for c, b in base.items():   # 開放資料已是同一天的（上市、上櫃更新時間不同，逐檔看）：即時行情漏抓的用它補齊
            if c not in live and b.get("date") == ldate and is_stock(c):
                live[c] = b
        DAY_COV["warn"] = coverage(base, live, ldate)["warn"]
        return live, ldate
    return base, bdate

def write_live(outdir, snap, ldate):
    """盤中全市場即時價（給「我的持股」和首頁用，讓網頁在盤中也跟著更新）"""
    try:
        tw = tw_now()
        st = {}
        for c, x in snap.items():
            if not x.get("c"):
                continue
            st[c] = [x["c"], round(x.get("pct") or 0, 2), 1 if x.get("limit_down") or (x.get("w") and x["c"] <= x["w"]) else 0]
        with open(os.path.join(outdir, "live.json"), "w", encoding="utf-8") as f:
            json.dump(dict(date=str(ldate), time=tw.strftime("%H:%M"), gen=GEN, stocks=st), f, ensure_ascii=False, separators=(",", ":"))
        log("即時價 live.json：%d 檔（%s %s）" % (len(st), ldate, tw.strftime("%H:%M")))
    except Exception as ex:
        log("⚠ live.json 輸出失敗：%s" % str(ex)[:80])

def gate_now(outdir=None):
    """真錢門檻現在過了沒（讀網站的計分板 scoreboard.json，和資金配置區同一份）→ (過了嗎, 說明文字)。讀不到當作沒過"""
    try:
        with open(os.path.join(outdir or ".", "scoreboard.json"), encoding="utf-8") as f:
            g = json.load(f)["gate"]
        return bool(g["passed"]), "；".join("%s %s（%s）" % (x["k"], x["now"], x["gap"]) for x in g["items"])
    except Exception:
        return False, "計分板讀不到"

def lu_price(e):
    """今天的漲停價（13:25 掛買的價格）"""
    return limit_up(e["I"]["prev"]) if e["I"].get("prev") else e["I"]["c"]

def buy_order(es, amt):
    """實際下單順序：一股就超過每檔金額的拿掉；沒鎖死（比較買得到）的排前面，再依分數高低。
    通知和模擬單 AR 組共用，通知叫你買的那幾檔才會記進模擬單、隔天也才有賣出提醒"""
    return sorted([e for e in es if lu_price(e) <= amt], key=lambda e: (bool(e.get("lu_lock")), -e["score"]))

def notify_lines(M, picks, picks_r, ldate, now, late, gate=(False, "")):
    """盤中版的手機通知文字：今天 13:25 要買什麼、買多少、隔天怎麼賣。沒有標的就只印 NOTIFY_NONE（排程不發訊息）。
    gate＝(真錢門檻過了嗎, 說明)：沒過時照樣給名單，但第一行就講清楚是試單，和網站資金配置區「先放現金」一致"""
    st = M.get("state")
    if late:
        log("NOTIFY_NONE 這次是 13:25 後才產生的，不列入"); return
    P = policy(st)
    use = [e for e in picks if not e.get("reduce")] if st == "多頭" else (picks_r if st == "震盪" else [])
    amt = SAT_POS.get(st, 0); tp = P["tp"]
    use = buy_order(use, amt)[:SAT_MAXN]
    if not use or not P["on"]:
        log("NOTIFY_NONE 大盤%s，%s" % (st, "本週機制在這種盤不出手" if not P["on"] else "沒有符合條件的股票")); return
    head = "（%s %s 名單，大盤%s%s）" % (str(ldate)[5:].replace("-", "/"), now, st, "，減量" if st == "震盪" else "")
    if gate[0]:
        out = ["今天 13:25 最後一盤可以買" + head]
    else:
        out = ["今天 13:25 的試單名單" + head,
               "⚠ 模擬單還沒達到真錢門檻（%s），衛星資金先放現金；要試最多用零股，買不買由你決定。" % (gate[1] or "還沒有資料")]
    if M.get("cov_warn"):
        out.append("⚠ " + M["cov_warn"] + "。")
    for e in use:
        c = e["I"]["c"]; luv = lu_price(e)
        sh = int(amt // luv) if luv else 0
        out.append("・%s %s %d分 現價%s 漲停%s，約 %d 股（%s 元）%s" % (e["code"], e["name"], e["score"], fmt(c), fmt(luv), sh, format(int(sh * luv), ","),
                                                         "｜漲停鎖死，排隊可能買不到" if e.get("lu_lock") else ""))
    out.append("買法：13:20 後確認還在漲停、大盤沒有急殺，13:25 用漲停價掛買（用零股下單；零股和整張分開撮合，整張買得到不代表零股買得到）。")
    out.append("賣法：明天掛 +%d%% 賣（買價×%.2f），開盤就超過就開盤賣；沒碰到就收盤前賣；跌停一定賣。" % (round(tp * 100), 1 + tp))
    out.append("依據：%s鎖漲停時排隊多半買不到；有沒有成交請記到 data/real_fills.json。" % notify_basis(st))
    for l in out:
        log("NOTIFY " + l)

def notify_basis(st):
    """通知裡的回測依據：用最新的 backtest_summary.json（每週六更新；只含封存線以前的日子，所以寫明期間），不用 strategy.json 裡 12/16 修正前的舊數字。先講買得到的"""
    bt = load_bt(); g = (bt.get("regime") or {}).get(st) or {}
    if not g.get("n"):
        return "回測數字暫時讀不到。"
    a = ("確定買得到的 %d 筆、勝率 %.0f%%、平均每筆 %+.2f%%（已扣成本）" % (g["ns"], g["ws"], g["rs"])) if g.get("ns") else "確定買得到的 0 筆"
    return "回測（%s 期間，大盤%s）%s；假設鎖漲停也買得到才有勝率 %.0f%%、平均 %+.2f%%。" % ("~".join(str(x)[:7].replace("-", "/") for x in bt.get("period") or ["?"]), st, a, g["w"], g["r"])

def run_intraday(outdir):
    log("== 盤中尾盤版 ==")
    os.makedirs(outdir, exist_ok=True)
    keep_pages_files(outdir, ["index.html", "data.json", "paper.json", "market.json", "disposal_history.json", "scoreboard.json", "scoreboard.html"])
    load_pause(outdir)
    from concurrent.futures import ThreadPoolExecutor
    side = ThreadPoolExecutor(max_workers=2)
    f_disp, f_ind = side.submit(fetch_disposal), side.submit(fetch_industry)  # 和即時行情同時抓
    f_hol = side.submit(load_holidays)
    base, _ = fetch_snapshot()
    snap, ldate = fetch_live(base)
    if not snap:
        raise SystemExit("抓不到即時行情")
    disp = f_disp.result()
    write_live(outdir, snap, ldate)
    cov = coverage(base, snap, ldate)
    if cov["fatal"]:
        raise SystemExit("⚠ %s，這次不更新（網站保留上一版）" % cov["fatal"])
    M = market_state(snap)
    require_index(M)
    if cov["warn"]:
        log("⚠ " + cov["warn"]); M["notes"].insert(0, "⚠ " + cov["warn"] + "。")
    warns_ = [cov["warn"]] if cov["warn"] else []
    if M.get("taiex_date") != ldate:
        warns_.append("加權指數資料只到 %s，大盤判斷可能是舊的" % M.get("taiex_date"))
    M["cov_warn"] = "；".join(warns_)
    log("大盤判斷依據：加權 %s（資料日 %s）月線 %s 季線 %s｜4 大權值股平均 %s｜漲停 %d 跌停 %d → %s" % (
        fmt(M.get("taiex")), M.get("taiex_date"), fmt(M.get("taiex_ma20")), fmt(M.get("taiex_ma60")),
        ("%+.2f%%" % M["w_avg"]) if M.get("w_avg") is not None else "-", M.get("n_lu", 0), M.get("n_ld", 0), M.get("state")))
    M["indm"] = f_ind.result(); M["ist"] = group_stats(snap, M["indm"]); f_hol.result(); side.shutdown(wait=False)
    # 前一晚美股費半（回測：跌超過 3% 時，尾盤買勝率 65%、隔天跌停機率 8%，約平常 3 倍 → 減量）
    try:
        sb, _ = _yahoo("%5ESOX", "1mo", "1d")
        prevs = [b for b in sb if b["d"] < ldate]
        if len(prevs) >= 2:
            sox = (prevs[-1]["c"] / prevs[-2]["c"] - 1) * 100
            log("前一晚費半 %s %+.2f%%" % (prevs[-1]["d"], sox))
            if sox <= -3:
                M["notes"].insert(0, "前一晚美股費城半導體指數大跌 %.1f%%：今天尾盤減量（最多平常的一半）。12/9 一次性研究：這種日子勝率約 65%%、隔天跌停機率約 8%%，約平常的 3 倍（僅含現存股票，可能高估）。" % sox)
            else:
                M["notes"].append("前一晚美股費城半導體指數 %+.1f%%（跌超過 3%% 才需要減量）。" % sox)
    except Exception as ex:
        log("⚠ 費半資料失敗：%s" % str(ex)[:60])
    pool = [s for c, s in snap.items() if (s["v"] or 0) >= 300000 and s["c"] >= 5 and fresh_row(s, ldate)]
    pick = set(s["code"] for s in pool if s["pct"] >= 5)
    pick |= set(c for c in disp if c in snap and fresh_row(snap[c], ldate))
    codes = sorted(pick, key=lambda c: -snap[c]["pct"])[:200]
    log("初選 %d 檔" % len(codes))
    evals = []
    for code in codes:
        try:
            evals.append(analyze(code, snap, disp, M, ldate))
        except Exception as e:
            log("  略過 %s：%s" % (code, str(e)[:60]))
    picks = [e for e in evals if e["verdict"] == "買進候選"]
    for e in evals:
        e["lu_lock"] = bool((snap.get(e["code"]) or {}).get("lu_lock"))
        if e["lu_lock"] and e["verdict"] in ("買進候選", "觀察"):
            e["warns"].insert(0, "漲停鎖死（委賣 0）：尾盤排隊可能買不到")
    log("尾盤候選 %d 檔（其中漲停鎖死 %d 檔）、觀察 %d 檔" % (len(picks), sum(e["lu_lock"] for e in picks), sum(e["verdict"] == "觀察" for e in evals)))
    picks_r = buy_order(mark_reduce(evals, M), SAT_POS["震盪"])
    if picks_r:
        log("震盪減量名單 %d 檔：%s" % (len(picks_r), "、".join("%s %s %d分" % (e["code"], e["name"], e["score"]) for e in picks_r[:10])))
    for e in sorted(picks, key=lambda e: -e["score"]):
        log("  %s %s %d分 現價%s %+.1f%%" % (e["code"], e["name"], e["score"], fmt(e["I"]["c"]), e["I"]["pct"]))
    now = datetime.datetime.now().strftime("%H:%M")
    tw_today = (tw_now()).date()
    # 只有「當天交易時段 9:00~13:25」產生的才算數；收盤後、半夜或週末延遲跑出來的都當成太晚（不列入模擬單）
    late = now > "13:25" or now < "09:00" or str(ldate) != str(tw_today)
    if late:
        log("（現在 %s 已過 13:25：本次結果不列入模擬單）" % now)
        # 今天已經有 13:25 前產生的盤中版 → 保留它（裡面有要記入模擬單的尾盤候選），不要被收盤後的結果蓋掉
        try:
            prev = http_json(PAGES_URL + "intraday.json", tries=2)
            if isinstance(prev, dict) and prev.get("date") == str(ldate) and not prev.get("late"):
                keep_pages_files(outdir, ["intraday.html", "intraday.json"])
                if os.path.exists(os.path.join(outdir, "intraday.json")) and os.path.exists(os.path.join(outdir, "intraday.html")):
                    log("今天 %s 已有盤中版，保留原本的清單，不覆蓋" % prev.get("time"))
                    return
        except Exception as ex:
            log("（讀取今天的盤中版失敗：%s）" % str(ex)[:60])
    # 給手機通知用的現成文字（排程只在有標的時轉發）：寫進 log 的 NOTIFY 行
    try:
        notify_lines(M, picks, picks_r, ldate, now, late, gate_now(outdir))
    except Exception as ex:
        log("⚠ 通知文字產生失敗：%s" % ex)
    note = ("<b>盤中尾盤版（資料時間 %s %s）</b><br>這是盤中價格算出的清單，<b>不是收盤價</b>。用法（書中尾盤隔日沖）："
            "13:20 後再確認一次股票是否仍鎖漲停、大盤沒有急殺，再於 13:25 最後一盤用漲停價掛買；" + sell_rule_text(M.get("state")).replace("%", "%%")
            + bt_cand_note().replace("%", "%%") + "請先用 3 成資金或零股。"
            "<br><a href='index.html'>← 回昨天收盤後的完整清單與查詢</a>") % (ldate, now) + "</div>" + RERUN_HTML + "<div>"
    page = render("小誠誠短線選股模型 盤中尾盤版 %s" % ldate, M, evals, extra_note=note)
    page = page.replace("<!--NAV-->", "<nav class='nav'><a href='./'>← 每日清單</a>" + "".join(
        "<a href='#%s'>%s</a>" % (k, t) for k, t in (("g0", "買進候選"), ("g1", "觀察")) if "id='%s'" % k in page) + "</nav>", 1)
    page = page.replace('<meta charset="utf-8">', '<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="apple-mobile-web-app-title" content="小誠誠短線選股模型"><meta name="application-name" content="小誠誠短線選股模型">')
    page = page.replace('<meta charset="utf-8">', '<meta charset="utf-8">' + NOCACHE_META, 1)
    page = page.replace("</body>", fresh_js("intraday.json") + "</body>", 1)
    with open(os.path.join(outdir, "intraday.html"), "w", encoding="utf-8") as f:
        f.write(page)
    with open(os.path.join(outdir, "intraday.json"), "w", encoding="utf-8") as f:
        json.dump(dict(date=str(ldate), time=now, late=late, gen=GEN, state=M.get("state"), tp=policy_tp(M.get("state")), picks=[] if late else [dict(code=e["code"], name=e["name"], c=e["I"]["c"], s=e["score"], lock=e.get("lu_lock", False), f=e.get("fk", [])) for e in picks],
                       picks_r=[] if late else [dict(code=e["code"], name=e["name"], c=e["I"]["c"], s=e["score"], lock=e.get("lu_lock", False), f=e.get("fk", [])) for e in picks_r[:SAT_MAXN]]),
                  f, ensure_ascii=False)
    log("尾盤版已輸出")

# ---------------------------------------------------------------- 回測
def classify_market(w_avg, tx, tx20, tx60, lu, ld):
    score = 0
    if tx and tx60:
        score += 1 if tx >= tx60 else -1
        score += 1 if tx >= tx20 else -1
    if WEIGHT_SCORE and w_avg is not None:
        if w_avg <= -3: score -= 2
        elif w_avg < -1: score -= 1
        elif w_avg > 1: score += 1
    if ld > lu and ld >= 10: score -= 1
    if lu > ld * 3 and lu >= 20: score += 1
    return "多頭" if score >= 2 else ("空頭" if score <= -2 else "震盪")

def group_dump(d, day, INDM, state):
    """配對/落後股研究：當天漲停股 L，同族群、近60日報酬相關係數高、股價相近、今天沒怎麼漲的 P → 記錄 P 隔天表現"""
    try:
        import numpy as np
    except Exception:
        return
    byg = {}
    for x in day:
        g = INDM.get(x[0])
        if g: byg.setdefault(g, []).append(x)
    for g, xs in byg.items():
        if len(xs) < 3: continue
        rets = []
        for x in xs:
            bars, i = x[2], x[4]
            cl = np.array([b["c"] for b in bars[max(0, i - 60):i + 1]], float)
            r = np.diff(cl) / cl[:-1] if len(cl) > 10 else np.zeros(60)
            r = np.pad(r, (60 - len(r), 0)) if len(r) < 60 else r[-60:]
            rets.append(r)
        R = np.array(rets)
        sd = R.std(axis=1); sd[sd == 0] = 1
        Z = (R - R.mean(axis=1, keepdims=True)) / sd[:, None]
        C = Z @ Z.T / 60.0
        lus = [k for k, x in enumerate(xs) if is_limit_up(x[2][x[4] - 1]["c"], x[2][x[4]])]
        nlu = len(lus)
        for k, x in enumerate(xs):
            if x[7] < 300000: continue
            bars, i = x[2], x[4]
            if i + 2 >= len(bars): continue
            b0, n1, n2 = bars[i], bars[i + 1], bars[i + 2]
            best = -1.0; leader_px = 0
            for L in lus:
                if L == k: continue
                if C[k, L] > best:
                    best = C[k, L]; leader_px = xs[L][2][xs[L][4]]["c"]
            pr = (b0["c"] / leader_px) if leader_px else 0
            print("GRP,%s,%s,%s,%d,%.2f,%.3f,%.2f,%d,%s,%.4f,%.4f,%.4f,%.4f,%.4f,%.4f,%.4f,%d" % (
                d, x[0], g, nlu, x[5], best, pr, is_limit_up(bars[i - 1]["c"], b0), state,
                n1["o"] / b0["c"], n1["h"] / b0["c"], n1["l"] / b0["c"], n1["c"] / b0["c"], n2["o"] / b0["c"], n2["h"] / b0["c"], n2["c"] / b0["c"], len(xs)), flush=True)

# ---------------------------------------------------------------- 研究用：處置股歷史、外資買賣超
def _walk_rows(j):
    """在任意 JSON 裡找出所有「列」（list）"""
    out = []
    def w(x):
        if isinstance(x, list):
            if x and all(isinstance(y, (str, int, float)) for y in x):
                out.append(x)
            else:
                for y in x: w(y)
        elif isinstance(x, dict):
            for v in x.values(): w(v)
    w(j)
    return out

DISP_HIST_BAD = []   # 處置股歷史這次有哪個市場抓不到（抓不到時處置股條件不檢討，資料是缺的）

def disposal_history(d0, d1):
    recs = []
    urls = [("TW", "https://www.twse.com.tw/rwd/zh/announcement/punish?startDate=%s&endDate=%s&response=json" % (d0.strftime("%Y%m%d"), d1.strftime("%Y%m%d"))),
            ("TWO", "https://www.tpex.org.tw/www/zh-tw/bulletin/disposal?startDate=%s&endDate=%s&response=json" % (d0.strftime("%Y/%m/%d"), d1.strftime("%Y/%m/%d")))]
    for mk, url in urls:
        try:
            j = http_json(url, tries=2)
            n = 0
            for r in _walk_rows(j):
                cells = [str(x) for x in r]
                code = next((c.strip() for c in cells if re.match(r"^\s*[1-9]\d{3}\s*$", c)), None)
                per = next((c for c in cells if len(all_dates_in(c)) >= 2), None)
                if not code or not per: continue
                ds = all_dates_in(per)
                recs.append((code, ds[0], ds[-1])); n += 1
            if n == 0: DISP_HIST_BAD.append(mk)   # 空表或格式改變也算缺
            log("處置股歷史 %s：%d 筆" % (mk, n))
        except Exception as e:
            DISP_HIST_BAD.append(mk)
            log("⚠ 處置股歷史 %s 失敗：%s" % (mk, str(e)[:100]))
    return recs

def foreign_history(dates):
    """證交所 T86：外陸資買賣超股數（上市）"""
    out = {}
    for d in dates:
        url = "https://www.twse.com.tw/rwd/zh/fund/T86?date=%s&selectType=ALLBUT0999&response=json" % d.strftime("%Y%m%d")
        try:
            j = http_json(url, tries=2, wait=3)
            fields = j.get("fields") or []
            ki = next((i for i, f in enumerate(fields) if "外陸資買賣超" in f and "不含" in f), None)
            if ki is None:
                ki = next((i for i, f in enumerate(fields) if "外" in f and "買賣超" in f), None)
            day = {}
            for r in j.get("data") or []:
                v = num(r[ki]) if ki is not None else None
                if v is not None: day[str(r[0]).strip()] = v
            if day: out[d] = day
        except Exception as e:
            log("  T86 %s 失敗：%s" % (d, str(e)[:60]))
        time.sleep(2.5)
    log("外資買賣超歷史：%d 天" % len(out))
    return out

def research_extra(data, alld, test_days):
    idx = {c: {b["d"]: i for i, b in enumerate(v[1])} for c, v in data.items()}
    # 處置股：處置最後一天收盤買、出關日 +6% 或收盤賣
    recs = disposal_history(test_days[0], test_days[-1])
    seen = set()
    for code, st, en in recs:
        if (code, en) in seen or code not in data: continue
        seen.add((code, en))
        bars = data[code][1]; i = idx[code].get(en)
        if i is None or i < 61 or i + 1 >= len(bars): continue
        I = indicators(bars[:i + 1], 0)
        b0, n1 = bars[i], bars[i + 1]
        print("DISP,%s,%s,%s,%.2f,%.1f,%d,%d,%d,%.4f,%.4f,%.4f,%.4f" % (en, code, st, I["pct"], I["gap_to_high"], I["lu_20"], I["new_high_120"], b0["c"] >= bars[i - 1]["c"],
              n1["o"] / b0["c"], n1["h"] / b0["c"], n1["l"] / b0["c"], n1["c"] / b0["c"]), flush=True)
    # 外資：當天買超股數 vs 過去 20 天平均絕對值
    fx = foreign_history(test_days)
    fdays = sorted(fx)
    for k, d in enumerate(fdays):
        if k < 20: continue
        for code, v in fx[d].items():
            if code not in data or v <= 0: continue
            hist = [abs(fx[x].get(code, 0)) for x in fdays[k - 20:k]]
            avg = sum(hist) / 20.0
            bars = data[code][1]; i = idx[code].get(d)
            if i is None or i + 1 >= len(bars) or not avg: continue
            ratio = v / avg
            if ratio < 3: continue
            b0, pb, n1 = bars[i], bars[i - 1], bars[i + 1]
            print("FX,%s,%s,%.1f,%.4f,%.2f,%d,%.4f,%.4f,%.4f,%.4f" % (d, code, ratio, v / max(b0["v"], 1), (b0["c"] / pb["c"] - 1) * 100, is_limit_up(pb["c"], b0),
                  n1["o"] / b0["c"], n1["h"] / b0["c"], n1["l"] / b0["c"], n1["c"] / b0["c"]), flush=True)

def research_swing(data, alld, test_days, states, cands):
    """波段策略研究。進場=訊號隔天開盤，出場=出場訊號隔天開盤（或到期），扣成本 COST。輸出 SW 列。"""
    import numpy as np
    tset = set(test_days)
    def trade(name, code, bars, i, exit_fn, maxhold):
        # i=訊號日；i+1 開盤買
        if i + 2 >= len(bars): return
        e = i + 1; px = bars[e]["o"]; peak = bars[e]["c"]
        j = e
        while j < len(bars) - 1 and j - e < maxhold:
            peak = max(peak, bars[j]["c"])
            if exit_fn(j, px, peak): break
            j += 1
        xo = bars[j + 1]["o"] if j + 1 < len(bars) else bars[j]["c"]
        done = 1 if j + 1 < len(bars) else 0
        r = (xo / px - 1 - COST) * 100
        print("SW,%s,%s,%s,%s,%.2f,%d,%d" % (name, bars[i]["d"], code, states.get(bars[i]["d"], "?"), r, j + 1 - e, done), flush=True)
    for code, (name, bars, mb) in data.items():
        n = len(bars)
        if n < 130: continue
        c = np.array([b["c"] for b in bars]); h = np.array([b["h"] for b in bars]); v = np.array([b["v"] for b in bars], float)
        def ma(a, k):
            out = np.full(len(a), np.nan); cs = np.cumsum(np.insert(a, 0, 0)); out[k - 1:] = (cs[k:] - cs[:-k]) / k; return out
        m20, m60 = ma(c, 20), ma(c, 60); va = ma(v, 20)
        last_exit = {"T": -1, "B": -1, "K": -1}
        for i in range(61, n - 2):
            d = bars[i]["d"]
            if d not in tset: continue
            if v[i] < 300000: continue
            vr = v[i] / va[i - 1] if va[i - 1] else 0
            # S1 趨勢跟隨：站上季線（昨天在季線下）、月線在季線上且上彎、量增
            if i > last_exit["T"] and c[i] > m60[i] and c[i - 1] <= m60[i - 1] and m20[i] > m60[i] and m20[i] > m20[i - 5] and vr >= 1.5:
                trade("趨勢跟隨", code, bars, i, lambda j, px, pk: c[j] < m20[j], 60); last_exit["T"] = i + 5
            # S2 箱型突破：前 60 天箱體高低差 ≤25%，收盤突破箱頂、量增
            bh = h[i - 60:i].max(); bl = np.array([b["l"] for b in bars[i - 60:i]]).min()
            if i > last_exit["B"] and bh / bl - 1 <= 0.25 and c[i] > bh and c[i - 1] <= bh and vr >= 1.5:
                trade("箱型突破", code, bars, i, lambda j, px, pk, bh=bh: c[j] < bh * 0.95 or c[j] < pk * 0.89, 60); last_exit["B"] = i + 5
        # S4 強勢股抱牢：短線買進候選隔天開盤買，用書中出場，最多 40 天；持有中不重複進場
        #   成本 −10% 停損；碰到 +20% 後停損移到成本（開始停利）；+25% 賣 1/3、+30% 再賣 1/3；收盤從高點回落 11% 剩下全賣
        #   盤中碰到 +25%/+30% 以該價成交（開盤就超過用開盤價）；停損與回落用收盤判斷、隔天開盤賣
        for (cd, i) in cands.get(code, []):
            if i <= last_exit["K"] or i + 2 >= n: continue
            e = i + 1; px = bars[e]["o"]; peak = bars[e]["c"]; left = 1.0; got = 0.0; armed = False; tp_done = set()
            j = e
            while True:
                bj = bars[j]
                for lvl in (1.25, 1.30):
                    if lvl not in tp_done and bj["h"] >= px * lvl:
                        fill = max(bj["o"], px * lvl) if j > e else px * lvl
                        got += fill * (1 / 3.0); left -= 1 / 3.0; tp_done.add(lvl)
                if bj["h"] >= px * 1.20: armed = True
                peak = max(peak, bj["c"])
                stop = px if armed else px * 0.9
                if c[j] < stop or c[j] < peak * 0.89 or j - e >= 40 or j >= n - 1: break
                j += 1
            xo = bars[j + 1]["o"] if j + 1 < n else bars[j]["c"]
            got += xo * left
            r = (got / px - 1 - COST) * 100
            print("SW,強勢股抱牢,%s,%s,%s,%.2f,%d,%d" % (bars[i]["d"], code, states.get(bars[i]["d"], "?"), r, j + 1 - e, 1 if j + 1 < n else 0), flush=True)
            last_exit["K"] = j + 1
    # S3 動能輪動：每 20 個交易日，挑 60 日漲幅最大且在季線上的 10 檔，持有 20 天
    idx = {cd: {b["d"]: k for k, b in enumerate(v[1])} for cd, v in data.items()}
    for t in range(0, len(test_days) - 21, 20):
        d0 = test_days[t]; d1 = test_days[t + 20] if t + 20 < len(test_days) else test_days[-1]
        sc = []
        for cd, (name, bars, mb) in data.items():
            i = idx[cd].get(d0)
            if i is None or i < 61 or bars[i]["v"] < 500000: continue
            cl = [b["c"] for b in bars[i - 59:i + 1]]
            if bars[i]["c"] < sum(cl) / 60: continue
            sc.append((bars[i]["c"] / bars[i - 60]["c"] - 1, cd, i))
        sc.sort(reverse=True)
        for _, cd, i in sc[:10]:
            bars = data[cd][1]; j1 = idx[cd].get(d1)
            if j1 is None or i + 1 >= len(bars): continue
            px = bars[i + 1]["o"]; xo = bars[j1 + 1]["o"] if j1 + 1 < len(bars) else bars[j1]["c"]
            print("SW,動能輪動,%s,%s,%s,%.2f,%d,1" % (d0, cd, states.get(d0, "?"), (xo / px - 1 - COST) * 100, j1 - i), flush=True)

OPT_TPS = (0.04, 0.06, 0.08)
OPT_GRID = dict(min_score=(35, 45, 55, 65), max_streak=(1, 2, 3), need_high=(False, True), tp=OPT_TPS)
# 每週優化暫停寫入（2026-12-17 執行長決定）：現行挑法用勝率排序，會偏向停利最低、分數門檻最低的格子角落，
# 而且「確定買得到」的優勢扣成本後還不顯著。等新的挑參數標準定案前，data/strategy.json 維持 2026-12-16 的參數（多頭 55／震盪 35／+4%），
# 每週優化照跑、只印出「如果寫入會挑什麼」。要恢復寫入：把這行改成 None（並經過 CLAUDE.md 的三步檢查）。
OPT_WRITE_PAUSED = "每週優化暫停寫入，等待新的挑參數標準（2026-12-17 起；參數維持 2026-12-16 的版本）"
OPT_VALID_DAYS = 40      # 最近幾個交易日當驗證期（挑參數時不看）
OPT_MIN_N = 30           # 挑選期至少幾筆
OPT_MIN_VN = 8           # 驗證期至少幾筆
OPT_MIN_AVG = 0.8        # 平均每筆至少賺幾 %（已扣成本）
OPT_MIN_VWIN = 55        # 驗證期勝率至少幾 %
OPT_SWITCH = 2.0         # 新參數的挑選期勝率要比現行參數高幾個百分點才換（避免每週跳來跳去）
# 自我檢討：上面兩個門檻是「預設值」，實際用的值存在 strategy.json 的 meta，每週依「預期勝率 vs 之後真實勝率」自動調整
META_VWIN_RANGE = (OPT_MIN_VWIN, 70)
META_SWITCH_RANGE = (OPT_SWITCH, 6.0)

def meta_adjust(old_meta, forward):
    """遞迴自我修正：最近（最多 8 筆）有足夠樣本的「上週預期 vs 之後實際」勝率差距
    平均高估 >10 個百分點 → 驗證門檻 +5、換參數門檻 +1（挑得更保守）；平均差距 <3 → 各往預設值放寬一步。"""
    m_ = dict(min_vwin=OPT_MIN_VWIN, switch=OPT_SWITCH)
    m_.update({k: v for k, v in (old_meta or {}).items() if k in m_})
    rec = [f for f in forward if f.get("n", 0) >= 5 and f.get("expected") is not None][-8:]
    if len(rec) < 2:
        m_["gap"] = None; m_["note"] = "真實結果還不夠（至少 2 週、每週 5 筆），先用預設門檻"
        return m_
    gap = sum(f["expected"] - f["win"] for f in rec) / len(rec)
    m_["gap"] = round(gap, 1)
    if gap > 10:
        m_["min_vwin"] = min(META_VWIN_RANGE[1], m_["min_vwin"] + 5); m_["switch"] = min(META_SWITCH_RANGE[1], m_["switch"] + 1)
        m_["note"] = "最近預期勝率平均高估 %.0f 個百分點 → 挑參數變保守" % gap
    elif gap < 3:
        m_["min_vwin"] = max(META_VWIN_RANGE[0], m_["min_vwin"] - 5); m_["switch"] = max(META_SWITCH_RANGE[0], m_["switch"] - 1)
        m_["note"] = "最近預期和實際差距 %.0f 個百分點，算準 → 門檻往預設放寬" % gap
    else:
        m_["note"] = "最近預期和實際差距 %.0f 個百分點，門檻維持" % gap
    return m_

def wilson_lb(win_pct, n, z=1.64):
    """勝率的保守估計（Wilson 下界，約 95% 單邊）：樣本越少扣越多，避免小樣本碰巧勝率高被選中"""
    if not n:
        return 0.0
    p = win_pct / 100.0
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    r = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return round((c - r) / d * 100, 1)

def _opt_stats(rows, P):
    sel = [x for x in rows if x["sc"] >= P["min_score"] and x["streak"] <= P["max_streak"] and (x["nh"] or not P["need_high"]) and P["tp"] in x["r"]]
    n = len(sel)
    if not n:
        return dict(n=0, win=0.0, avg=0.0, ld=0.0)
    rs = [x["r"][P["tp"]] for x in sel]
    return dict(n=n, win=round(sum(1 for r in rs if r > 0) * 100 / n, 1), avg=round(sum(rs) / n, 2), ld=round(sum(x["ld1"] for x in sel) * 100 / n, 1))

SHORT_EXPECT_WIN = 72.0   # 240 天回測：空頭日、收跌停但沒鎖死的股票收盤空、隔天回補（假設空得到）

def short_review(led):
    """S 組模擬單成績 vs 回測預期 → 建議（ready／stop／watch）。只是建議：收跌停時賣單在排隊，實際多半空不到。"""
    cl = [o for o in led.get("orders", []) if o.get("mode") == "S" and o.get("st") == "closed"]
    n = len(cl)
    win = round(sum(1 for o in cl if o["ret"] > 0) * 100 / n, 1) if n else None
    avg = round(sum(o["ret"] for o in cl) / n, 2) if n else None
    if n < 10:
        v, why = "watch", "樣本不足（%d 筆，至少要 10 筆才檢討、20 筆才判斷），繼續試跑" % n
    elif n >= 20 and win >= 60 and avg > 1:
        v, why = "ready", "紙上成績達標（回測預期勝率 %.0f%%）；但收在跌停時賣單排隊，實際多半空不到，要先用券商確認真的能成交，模型仍不會自動出手" % SHORT_EXPECT_WIN
    elif win < 50 or avg < 0:
        v, why = "stop", "真實成績比回測差很多（預期勝率 %.0f%%），空頭維持只賣不買" % SHORT_EXPECT_WIN
    else:
        v, why = "watch", "成績普通，繼續試跑到 20 筆再判斷（回測預期勝率 %.0f%%）" % SHORT_EXPECT_WIN
    return dict(n=n, win=win, avg=avg, expected=SHORT_EXPECT_WIN, verdict=v, why=why)

def _rstats(rs):
    n = len(rs)
    return dict(n=n, win=round(sum(1 for r in rs if r > 0) * 100 / n, 1) if n else 0.0, avg=round(sum(rs) / n, 2) if n else 0.0)

def _long_name(P):
    return "做多：漲停股尾盤買、隔天賣（分數 ≥%d、連續漲停 ≤%d 根%s、停利 +%d%%）" % (
        P["min_score"], P["max_streak"], "、要破一年新高" if P["need_high"] else "", round(P["tp"] * 100))

def bear_lab(samples, short_rows, cut, combos, vwin, old, now):
    """空頭實驗室：空頭時做多（各組參數裡最好的一組）和各種做空方法，用同一套挑選期／驗證期標準比較。
    只是研究和建議，模型在空頭仍照書上規則不買進、不自動放空。回傳 (排行, 上次第一名的事後檢討或 None)。"""
    rows = [x for x in samples if x["state"] == "空頭"]
    tr = [x for x in rows if x["d"] < cut]; va = [x for x in rows if x["d"] >= cut]
    M = []
    best = None
    for P in combos:
        a = _opt_stats(tr, P)
        if a["n"] >= OPT_MIN_N:
            k_ = (wilson_lb(a["win"], a["n"]), a["avg"])
            if best is None or k_ > best[0]:
                best = (k_, P, a, _opt_stats(va, P))
    if best:
        M.append(dict(name=_long_name(best[1]), side="做多", P=best[1], train=best[2], valid=best[3]))
    keys = sorted(set(r["key"] for r in (short_rows or [])))
    for k in keys:
        rs = [r for r in short_rows if r["key"] == k]
        M.append(dict(name="做空：" + k, side="做空", key=k, train=_rstats([r["r"] for r in rs if r["d"] < cut]),
                      valid=_rstats([r["r"] for r in rs if r["d"] >= cut])))
    for m_ in M:
        a, b = m_["train"], m_["valid"]
        m_["lb"] = wilson_lb(a["win"], a["n"])
        m_["pass"] = bool(a["n"] >= OPT_MIN_N and a["avg"] >= OPT_MIN_AVG and b["n"] >= OPT_MIN_VN and b["win"] >= vwin and b["avg"] > 0)
    M.sort(key=lambda m_: (m_["pass"], m_["lb"], m_["train"]["avg"]), reverse=True)
    # 上次的第一名，在上次更新之後的空頭日表現（真正的樣本外）
    fw = None
    pk = old.get("bear_pick")
    if pk and old.get("updated") and not is_sealed(old["updated"]):
        if pk.get("side") == "做多":
            r_ = _opt_stats([x for x in rows if str(x["d"]) > old["updated"]], dict(DEFAULT_POLICY, **pk["P"]))
        else:
            r_ = _rstats([r["r"] for r in (short_rows or []) if r["key"] == pk.get("key") and str(r["d"]) > old["updated"]])
        fw = dict(date=now, name=pk["name"], expected=pk.get("expected"), n=r_["n"], win=r_["win"], avg=r_["avg"])
    return M, fw

def opt_select(tr, va, combos, cur, vwin, switch):
    """每週優化挑參數的核心（每週優化和滾動驗證共用，確保兩邊挑法一模一樣）。
    tr＝挑選期樣本、va＝驗證期樣本（都必須是封存期以前的）、cur＝現行參數。回傳 (chosen, 挑選期成績, 驗證期成績, 原因, 過關組合)"""
    def ok(P):
        a, b = _opt_stats(tr, P), _opt_stats(va, P)
        good = a["n"] >= OPT_MIN_N and a["avg"] >= OPT_MIN_AVG and b["n"] >= OPT_MIN_VN and b["win"] >= vwin and b["avg"] > 0
        return good, a, b
    cands = []
    for P in combos:
        good, a, b = ok(P)
        if good:
            cands.append((wilson_lb(a["win"], a["n"]), a["avg"], P, a, b))
    cands.sort(key=lambda t: (t[0], t[1]), reverse=True)
    cur_ok, ca, cb = ok(cur)
    if cands:
        best = cands[0]
        if cur.get("on") and cur_ok and best[0] < wilson_lb(ca["win"], ca["n"]) + switch:
            return dict(cur, on=True), ca, cb, "現行參數仍過關，新組合沒有明顯比較好，維持不變", cands
        return dict(best[2], on=True), best[3], best[4], "挑選期勝率最高且最近驗證過關", cands
    return dict(cur, on=False), ca, cb, "沒有任何一組參數在挑選期和最近驗證都過關 → 這種盤不出手", cands

def opt_combos():
    import itertools
    keys = list(OPT_GRID)
    return [dict(zip(keys, v)) for v in itertools.product(*(OPT_GRID[k] for k in keys))]

def forward_dedupe(fw, key=("date", "state")):
    """檢討紀錄清理：同一天、同一個 key（例如同一種盤）只留最後（最新）一筆，順序照舊（同一天重跑每週優化會重複記）"""
    seen = set(); out = []
    for f in reversed(list(fw or [])):
        k = tuple(f.get(x) for x in key)
        if k in seen:
            continue
        seen.add(k); out.append(f)
    return out[::-1]

def forward_add(fw, rec, key=("date", "state")):
    """加一筆檢討紀錄：同一天、同一個 key 的舊紀錄先拿掉（只留最新一筆）"""
    k = tuple(rec.get(x) for x in key)
    return [f for f in (fw or []) if tuple(f.get(x) for x in key) != k] + [rec]

# ---- 條件自動糾錯（每週優化時跑；門檻刻意保守，寧可少砍也不要誤砍）
FX_MIN_N = 40        # 有／沒有這個條件的樣本各至少幾筆才檢討；前後兩半各至少 FX_MIN_HALF 筆
FX_MIN_HALF = 15
FX_DIFF = 1.0        # 每筆平均報酬（扣成本後）差至少幾個百分點才算「明顯」
FX_T = 3.0           # 差異的 t 值至少多少才停用（約 21 個條件同時檢查，用接近 Bonferroni 的嚴格門檻，避免碰巧）
FX_T_BACK = 1.5      # 已停用的條件：t 值回到這個以下（或前後兩半方向不一致）就自動恢復
FX_MAX_NEW = 2       # 每週最多新停用幾條
FX_MAX_OFF = 5       # 最多同時停用幾條（超過代表規則整體有問題，要人看，不再自動砍）

# 候選新變數（只研究、只提建議，使用者同意才加進計分）。都是 13:00 選股時已經知道的資料
FX_IDEAS = {
    "px_lt20": ("股價低於 20 元", lambda x: x["c"] < 20),
    "px_gt300": ("股價高於 300 元", lambda x: x["c"] > 300),
    "hot20": ("近 20 天已漲 50% 以上（過熱）", lambda x: x["ret20"] is not None and x["ret20"] >= 50),
    "vol4": ("成交量 4 倍以上", lambda x: x["vr"] >= 4),
    "gap5": ("開盤就跳空漲 5% 以上", lambda x: x["gap"] >= 5),
    "bias25": ("離月線 25% 以上", lambda x: x["bias20"] is not None and x["bias20"] >= 25),
    "lu20x6": ("近 20 天漲停 6 次以上", lambda x: x["lu20"] >= 6),
}

def fx_feat(I):
    """候選新變數要用的原始數字（13:00 選股時已知）"""
    return dict(c=round(I["c"], 2), ret20=None if I.get("ret20") is None else round(I["ret20"], 1), vr=round(I.get("vol_ratio") or 0, 2),
                gap=round((I["o"] / I["prev"] - 1) * 100, 2) if I.get("prev") else 0.0, lu20=I.get("lu_20", 0),
                bias20=round((I["c"] / I["ma20"] - 1) * 100, 1) if I.get("ma20") else None)

def _cluster_t(rs, has):
    """有／沒有某條件的平均差的 t 值，誤差按「天」分群：同一天的股票會一起漲跌，當成各自獨立會把 t 值灌大。rs＝[(樣本, 報酬)]"""
    w = [r for x, r in rs if has(x)]; o = [r for x, r in rs if not has(x)]
    if len(w) < 2 or len(o) < 2:
        return 0.0
    mw, mo = sum(w) / len(w), sum(o) / len(o)
    day = {}
    for x, r in rs:
        day[x["d"]] = day.get(x["d"], 0.0) + ((r - mw) / len(w) if has(x) else -(r - mo) / len(o))
    G = len(day)
    if G < 5:      # 天數太少，按天估不出誤差 → 當作不顯著
        return 0.0
    se = math.sqrt(sum(v * v for v in day.values()) * G / (G - 1))
    return (mw - mo) / se if se > 0 else 0.0

def _fx_rows(samples, pol):
    """每筆樣本用它那種盤本週的停利算報酬；只看會出手的盤（多頭、震盪）"""
    out = []
    for x in samples:
        P = pol.get(x["state"])
        if not P or x["state"] not in ("多頭", "震盪") or "f" not in x:
            continue
        r = x["r"].get(P.get("tp", 0.04))
        if r is not None:
            out.append((x, r))
    return out

def _fx_cmp(rows, has):
    """有／沒有某條件的比較：全期、前後兩半（依日期切一半）、只算確定買得到的"""
    def part(rs):
        w = [r for x, r in rs if has(x)]; o = [r for x, r in rs if not has(x)]
        nd = min(len(set(x["d"] for x, _ in rs if has(x))), len(set(x["d"] for x, _ in rs if not has(x))))
        return dict(n=len(w), n0=len(o), nd=nd, win=round(sum(1 for r in w if r > 0) * 100 / len(w), 1) if w else 0.0,
                    avg=round(sum(w) / len(w), 2) if w else 0.0, avg0=round(sum(o) / len(o), 2) if o else 0.0,
                    diff=round((sum(w) / len(w) - sum(o) / len(o)), 2) if w and o else 0.0, t=round(_cluster_t(rs, has), 2))
    ds = sorted(set(x["d"] for x, _ in rows))
    mid = ds[len(ds) // 2] if ds else None
    A = part(rows)
    A["h1"] = part([t for t in rows if t[0]["d"] < mid]); A["h2"] = part([t for t in rows if t[0]["d"] >= mid])
    A["sure"] = part([t for t in rows if t[0].get("sure")])
    return A

FX_DISP = ("disp", "disp2", "disp_out1", "disp_out2")
FX_LIVE_N = 30        # 實戰：有這個條件的模擬單至少幾筆才檢討
FX_LIVE_N0 = 15       # 實戰：沒有這個條件的至少幾筆（要有對照）
FX_LIVE_DAYS = 10     # 實戰：至少分散在幾個交易日（避免一兩天的行情就決定）
FX_LIVE_WIN = 15.0    # 實戰：勝率比「沒有這個條件的」差幾個百分點以上算明顯
FX_LIVE_T = 3.5       # 實戰：t 值至少多少。模擬（180 筆、同天同漲跌）：2.0 每次檢討誤砍 24%、3.0 誤砍 2%、3.5 誤砍 0.5%，三者都抓得到勝率只有兩成的條件；每週重複檢查，一年內誤停任何一條約 4%
FX_LIVE_BACK = 1.0    # 實戰停用的：t 值回到這個以下就恢復

def live_rows(led):
    """模擬單尾盤組（A、AR）已結算、有記條件代號的單。不混 B 組：B 隔天開盤才買、本來就比較差，條件出現的比例也不同，
    混在一起會把「B 比較多」誤當成條件不好。使用者記錄實際沒買到的（real is False）不算，和緊急煞車一致。"""
    return [(dict(d=o["d0"], f=o["f"]), o["ret"]) for o in (led or {}).get("orders", [])
            if o.get("mode") in ("A", "AR") and o.get("st") == "closed" and o.get("ret") is not None and isinstance(o.get("f"), list) and o.get("real") is not False]

def live_review(rows):
    """逐條看實戰（模擬單）成績：drag＝明顯拖累、still＝已停用的還算拖累、enough＝樣本夠"""
    out = {}
    for k, (name, sign) in FACTORS.items():
        if k in FX_NO_TOUCH:
            continue
        has = lambda x, k=k: k in x["f"]
        w = [r for x, r in rows if has(x)]; o = [r for x, r in rows if not has(x)]
        win = sum(1 for r in w if r > 0) * 100.0 / len(w) if w else 0.0
        win0 = sum(1 for r in o if r > 0) * 100.0 / len(o) if o else 0.0
        avg = sum(w) / len(w) if w else 0.0; avg0 = sum(o) / len(o) if o else 0.0
        t = _cluster_t(rows, has)
        days = len(set(x["d"] for x, _ in rows if has(x)))
        days0 = len(set(x["d"] for x, _ in rows if not has(x)))   # 對照組也要分散夠多天，否則擠在一兩天時 t 值會虛高、誤砍
        enough = len(w) >= FX_LIVE_N and len(o) >= FX_LIVE_N0 and min(days, days0) >= FX_LIVE_DAYS
        bad = -t * sign
        worse = (win <= win0 - FX_LIVE_WIN or avg < 0) if sign > 0 else (win >= win0 + FX_LIVE_WIN or avg0 < 0)
        out[k] = dict(n=len(w), n0=len(o), days=days, win=round(win, 1), win0=round(win0, 1), avg=round(avg, 2), avg0=round(avg0, 2),
                      diff=round(avg - avg0, 2), t=round(t, 2), enough=enough, drag=bool(enough and worse and bad >= FX_LIVE_T), still=bool(bad >= FX_LIVE_BACK))
    return out

FX_MAX_DROP = 30.0   # 停用後（和完全不停用相比）買進候選最多可以少幾 %，超過就不自動停，改成提醒

def fx_try(samples, pol, off):
    """試算：停用名單是 off 時，達到本週門檻的樣本筆數和平均報酬（樣本的 sc 是用現在的 DISABLED_F 算的）"""
    rs = []
    for x, r in _fx_rows(samples, pol):
        P = pol[x["state"]]
        sc = x["sc"] - fx_points(x["f"], DISABLED_F) + fx_points(x["f"], off)
        if P.get("on", True) and sc >= P["min_score"] and x["streak"] <= P["max_streak"] and (x["nh"] or not P["need_high"]):
            rs.append(r)
    return dict(n=len(rs), avg=round(sum(rs) / len(rs), 2) if rs else 0.0)

def factor_review(samples, pol, old_off, now, live=None, old_src=None, skip=()):
    """逐條檢討計分條件。加分條件：有它的平均報酬明顯比沒有的差 → 停用（不加分）；
    扣分條件：有它的反而明顯比較好 → 停用（不扣分）。已停用的不再明顯就恢復。
    兩個來源各自判斷：回測（samples，必須是封存線以前的）和實戰（live＝live_rows，模擬單事後真實結果）。
    誰停用的就由誰的成績決定恢復（src），免得回測停在封存線、每週都把實戰停用的條件放回來。skip＝這次資料不完整、不檢討的條件。"""
    rows = _fx_rows(samples, pol)
    review = []
    for k, (name, sign) in FACTORS.items():
        if k in FX_NO_TOUCH:
            continue
        A = _fx_cmp(rows, lambda x, k=k: k in x["f"])
        A.update(key=k, name=name, sign=sign)
        enough = k not in skip and A["n"] >= FX_MIN_N and A["n0"] >= FX_MIN_N and A["nd"] >= FX_LIVE_DAYS and A["h1"]["n"] >= FX_MIN_HALF and A["h2"]["n"] >= FX_MIN_HALF
        # 「拖累」的方向：加分條件看 diff<0，扣分條件看 diff>0；統一成 bad＝對計分方向不利的程度
        bad = -A["diff"] * sign; bt = -A["t"] * sign
        both = (-A["h1"]["diff"] * sign) > 0 and (-A["h2"]["diff"] * sign) > 0
        A["enough"] = enough
        A["drag"] = bool(enough and bad >= FX_DIFF and bt >= FX_T and both)
        A["still"] = bool(enough and bt >= FX_T_BACK and both)   # 已停用的：還算拖累嗎
        review.append(A)
    LV = live_review(live or [])
    off = set(k for k in old_off if k in FACTORS and k not in FX_NO_TOUCH)
    src = {k: (old_src or {}).get(k, "回測") for k in off}
    changes = []
    def chg(act, k, frm, S_):
        changes.append(dict(date=now, key=k, name=FACTORS[k][0], act=act, src=frm, diff=S_["diff"], t=S_["t"], n=S_["n"], win=S_["win"]))
    new = []
    for A in review:
        k = A["key"]; L = LV[k]; A["live"] = L
        if k in off:   # 恢復：看當初停用它的那個來源；樣本不夠時維持現狀，不亂動
            S_ = L if src[k] == "實戰" else A
            if S_["enough"] and not S_["still"]:
                off.discard(k); chg("恢復", k, src.pop(k), S_)
        elif L["drag"]:
            new.append((2, abs(L["t"]), k, "實戰", L))    # 實戰拖累優先處理
        elif A["drag"]:
            new.append((1, abs(A["t"]), k, "回測", A))
    new.sort(key=lambda z: (-z[0], -z[1]))
    room = max(0, min(FX_MAX_NEW, FX_MAX_OFF - len(off)))
    held = []; base = fx_try(samples, pol, set()); cur_ = fx_try(samples, pol, off)
    for _, _, k, frm, S_ in new:
        aft = fx_try(samples, pol, off | {k})
        drop = (1 - aft["n"] / base["n"]) * 100 if base["n"] else 0.0
        if room <= 0:
            why = "每週新停用或同時停用的上限到了"
        elif drop > FX_MAX_DROP:
            why = "停用後買進候選會少 %.0f%%" % drop
        elif frm == "回測" and aft["avg"] < cur_["avg"]:
            why = "停用後候選平均報酬沒有變好（%+.2f%% → %+.2f%%）" % (cur_["avg"], aft["avg"])
        else:
            off.add(k); src[k] = frm; room -= 1; chg("停用", k, frm, S_)
            changes[-1].update(before=cur_, after=aft); cur_ = aft
            continue
        held.append(dict(key=k, name=FACTORS[k][0], src=frm, why=why))
    ideas = []
    for k, (name, fn) in FX_IDEAS.items():
        A = _fx_cmp(rows, lambda x, fn=fn: bool(x.get("x")) and fn(x["x"]))
        A.update(key=k, name=name)
        enough = A["n"] >= FX_MIN_N and A["n0"] >= FX_MIN_N and A["nd"] >= FX_LIVE_DAYS and A["h1"]["n"] >= FX_MIN_HALF and A["h2"]["n"] >= FX_MIN_HALF
        same = (A["h1"]["diff"] > 0) == (A["h2"]["diff"] > 0) and A["h1"]["diff"] != 0
        A["suggest"] = ("加分" if A["diff"] > 0 else "扣分") if (enough and abs(A["diff"]) >= FX_DIFF and abs(A["t"]) >= FX_T and same) else None
        ideas.append(A)
    return dict(disabled=sorted(off), src=src, review=review, ideas=ideas, changes=changes, held=held, n=len(rows), live_n=len(live or []))

def factor_log(F):
    log("==== 條件自動糾錯（逐條比較有／沒有這個條件，%d 筆樣本，封存期以前）====" % F["n"])
    log("  規則：有／沒有各 ≥%d 筆、平均差 ≥%.1f 個百分點、t ≥%.1f、前後兩半方向一致 → 停用；t 回到 %.1f 以下或方向不一致 → 恢復；每週最多新停 %d 條、同時最多 %d 條" % (
        FX_MIN_N, FX_DIFF, FX_T, FX_T_BACK, FX_MAX_NEW, FX_MAX_OFF))
    for A in sorted(F["review"], key=lambda A: A["t"] * A["sign"]):
        tag = "停用中" if A["key"] in F["disabled"] else "只影響觀察名單，無法檢討" if A["key"] in FX_NA else ("樣本不足" if not A["enough"] else "正常")
        log("  FACTOR %s %s｜有 %d 筆 勝率 %.0f%% 平均 %+.2f%%｜沒有 %d 筆 平均 %+.2f%%｜差 %+.2f t=%+.1f｜前半 %+.2f 後半 %+.2f｜確定買得到 差 %+.2f（%d 筆）｜%s" % (
            A["key"], A["name"], A["n"], A["win"], A["avg"], A["n0"], A["avg0"], A["diff"], A["t"], A["h1"]["diff"], A["h2"]["diff"], A["sure"]["diff"], A["sure"]["n"], tag))
    log("  實戰（模擬單有記條件的已結算單 %d 筆，2026-12-31 起才開始記）：有 ≥%d 筆、分散 ≥%d 天，勝率差 ≥%.0f 個百分點或平均虧錢，而且 t ≥%.1f → 停用" % (
        F["live_n"], FX_LIVE_N, FX_LIVE_DAYS, FX_LIVE_WIN, FX_LIVE_T))
    for A in F["review"]:
        L = A["live"]
        if L["n"]:
            log("  LIVE %s %s｜有 %d 筆（%d 天）勝率 %.0f%% 平均 %+.2f%%｜沒有 %d 筆 勝率 %.0f%% 平均 %+.2f%%｜t=%+.1f｜%s" % (
                A["key"], A["name"], L["n"], L["days"], L["win"], L["avg"], L["n0"], L["win0"], L["avg0"], L["t"], "拖累" if L["drag"] else ("正常" if L["enough"] else "樣本不足")))
    for c in F["changes"]:
        log("  FACTOR_CHANGE %s %s（%s，依%s）：有它的和沒有的平均差 %+.2f 個百分點、t=%+.1f、%d 筆" % (c["act"], c["name"], c["key"], c["src"], c["diff"], c["t"], c["n"]))
        if c.get("after"):
            log("    試算買進候選：%d 筆 平均 %+.2f%% → %d 筆 平均 %+.2f%%" % (c["before"]["n"], c["before"]["avg"], c["after"]["n"], c["after"]["avg"]))
    for x in F["held"]:
        log("  ⚠ FACTOR_HELD %s（%s）也達到停用標準，但%s，先不動（要人看）" % (x["name"], x["src"], x["why"]))
    for A in F["ideas"]:
        log("  IDEA %s %s｜有 %d 筆 勝率 %.0f%% 平均 %+.2f%%｜沒有 平均 %+.2f%%｜差 %+.2f t=%+.1f｜前半 %+.2f 後半 %+.2f%s" % (
            A["key"], A["name"], A["n"], A["win"], A["avg"], A["avg0"], A["diff"], A["t"], A["h1"]["diff"], A["h2"]["diff"],
            "｜建議當%s條件（要使用者同意才加）" % A["suggest"] if A["suggest"] else ""))

def _fx_slim(F, old):
    keep = ("key", "name", "n", "n0", "win", "avg", "avg0", "diff", "t")
    return dict(disabled=F["disabled"], src=F["src"], live_n=F["live_n"],
                review=[dict({k: A[k] for k in keep}, sign=A["sign"], h1=A["h1"]["diff"], h2=A["h2"]["diff"], sure=A["sure"]["diff"], enough=A["enough"], live=A["live"]) for A in F["review"]],
                ideas=[dict({k: A[k] for k in keep}, h1=A["h1"]["diff"], h2=A["h2"]["diff"], suggest=A["suggest"]) for A in F["ideas"]],
                hist=((old.get("hist") or []) + F["changes"])[-40:], held=F["held"])

def optimize_strategy(samples, test_days, write=False, short_rows=None):
    """每週自動優化：多頭、震盪各挑一組參數。挑選期＝驗證期以前的日子，用勝率排序（平均報酬當同分時的依據），
    排序用挑選期勝率的保守估計（wilson_lb），樣本少的會被扣分。
    門檻：挑選期 ≥OPT_MIN_N 筆、平均 ≥OPT_MIN_AVG%；驗證期（最近 OPT_VALID_DAYS 天）≥OPT_MIN_VN 筆、勝率 ≥OPT_MIN_VWIN%、平均 >0。
    現行參數仍過關時，新參數挑選期勝率要高 OPT_SWITCH 個百分點以上才換。沒有任何一組過關 → 這種盤不出手。
    封存期（holdout.HOLDOUT_FROM 以後）的樣本一律先丟掉，挑選期、驗證期、檢討、空頭實驗室都只用封存線以前的資料。"""
    nh0 = len(samples)
    samples = before_holdout(samples); test_days = before_holdout(test_days)
    short_rows = before_holdout(short_rows) if short_rows else short_rows
    assert_no_holdout(samples, "每週優化樣本"); assert_no_holdout(test_days, "每週優化日期")
    if not test_days:
        raise RuntimeError("封存線 %s 以前沒有回測日" % HOLDOUT_FROM)
    if nh0 != len(samples):
        log("封存期（%s 以後）的 %d 筆樣本不用來挑參數" % (HOLDOUT_FROM, nh0 - len(samples)))
    cut = test_days[-OPT_VALID_DAYS] if len(test_days) > OPT_VALID_DAYS else test_days[0]
    old = load_strategy()
    # 上次的機制不是用同一條封存線挑的（例如設立封存期以前、用含封存期的資料挑的）→ 不沿用它的參數和門檻當「現行」，
    # 否則「現行參數仍過關就不換」會把用封存期資料挑出來的參數帶過來
    fresh = old.get("holdout_from") != str(HOLDOUT_FROM)
    if fresh and old.get("policy"):
        log("上次的機制不是用封存線 %s 以前的資料挑的 → 這次從書上的預設參數重新挑、門檻用預設" % HOLDOUT_FROM)
    now = str(tw_now().date())
    out = dict(updated=now, period=[str(test_days[0]), str(test_days[-1])], valid_from=str(cut), holdout_from=str(HOLDOUT_FROM), policy={}, stats={},
               monthly={}, history=forward_dedupe(old.get("history"))[-30:], forward=forward_dedupe(old.get("forward"))[-40:])
    # 1) 檢討上一次：上次選的參數，在上次更新之後的真實日子裡做得怎樣（這段資料當時還沒發生＝真正的樣本外）
    #    上次更新已經在封存期裡 → 之後的日子都在封存期，不檢討（封存期的成績只在驗收時打開）
    #    同一天重跑：上次的參數今天才選、之後還沒有日子，不另記；同一天同一種盤只留最新一筆（forward_add）
    if old.get("updated") and is_sealed(old["updated"]):
        log("檢討：上次更新 %s 已在封存期（%s 以後），之後的成績留到驗收才看" % (old["updated"], HOLDOUT_FROM))
    elif old.get("updated") and str(old["updated"]) >= now:
        log("檢討：上次更新就是今天（%s，同一天重跑），之後還沒有日子可以檢討，不另記" % old["updated"])
    elif old.get("updated"):
        for st in ("多頭", "震盪"):
            P0 = (old.get("policy") or {}).get(st)
            if not P0 or not P0.get("on"):
                continue
            fw = [x for x in samples if x["state"] == st and str(x["d"]) > old["updated"]]
            r_ = _opt_stats(fw, dict(DEFAULT_POLICY, **P0))
            exp_ = (((old.get("stats") or {}).get(st) or {}).get("valid") or {}).get("win")
            out["forward"] = forward_add(out["forward"], dict(date=now, state=st, since=old["updated"], expected=exp_, n=r_["n"], win=r_["win"], avg=r_["avg"]))
            log("檢討 %s：上次（%s）預期勝率 %s%%，之後真實 %d 筆、勝率 %.0f%%、平均 %+.2f%%" % (st, old["updated"], exp_, r_["n"], r_["win"], r_["avg"]))
    # 2) 依檢討結果調整這次挑參數的門檻（遞迴：門檻本身也從結果學習）。只用封存線以前做的檢討
    meta = meta_adjust(None if fresh else old.get("meta"), [] if fresh else [f for f in out["forward"] if not is_sealed(f.get("date") or "2000-01-01")])
    out["meta"] = meta
    vwin, switch = meta["min_vwin"], meta["switch"]
    log("挑參數門檻：驗證勝率 ≥%d%%、換參數要多 %.0f 個百分點（%s）" % (vwin, switch, meta["note"]))
    combos = opt_combos()
    log("")
    log("==== 每週自動優化（%s ~ %s，驗證期從 %s 起；%d 組參數 × 多頭/震盪；封存期 %s 以後不用）====" % (test_days[0], test_days[-1], cut, len(combos), HOLDOUT_FROM))
    for st in ("多頭", "震盪"):
        rows = [x for x in samples if x["state"] == st]
        tr = [x for x in rows if x["d"] < cut]; va = [x for x in rows if x["d"] >= cut]
        cur = dict(DEFAULT_POLICY, **({} if fresh else ((old.get("policy") or {}).get(st) or {})))
        chosen, a, b, why, cands = opt_select(tr, va, combos, cur, vwin, switch)
        out["policy"][st] = chosen
        # 保守對照：選定參數只算「確定買得到」（收盤沒鎖漲停）的樣本；舊樣本沒有 sure 欄位的不算
        sure = _opt_stats([x for x in rows if x.get("sure")], chosen) if any("sure" in x for x in rows) else None
        out["stats"][st] = dict(train=a, valid=b, why=why, samples=len(rows), passed=len(cands), sure=sure)
        log("OPT %s：%s｜%s｜挑選期 %d筆 勝率%.0f%% 平均%+.2f%%｜驗證期 %d筆 勝率%.0f%% 平均%+.2f%%｜過關組合 %d" % (
            st, "出手" if chosen["on"] else "不出手", "分數≥%d、連漲停≤%d根、%s、停利+%d%%" % (chosen["min_score"], chosen["max_streak"], "要破一年新高" if chosen["need_high"] else "不必破新高", round(chosen["tp"] * 100)),
            a["n"], a["win"], a["avg"], b["n"], b["win"], b["avg"], len(cands)))
        if sure is not None:
            log("   保守對照（只算收盤沒鎖漲停、確定買得到的）：%d 筆 勝率 %.0f%% 平均 %+.2f%%" % (sure["n"], sure["win"], sure["avg"]))
        for t in cands[:5]:
            log("   候選：%s → 挑選期 %d筆 %.0f%% %+.2f%%｜驗證期 %d筆 %.0f%% %+.2f%%" % (t[2], t[3]["n"], t[3]["win"], t[3]["avg"], t[4]["n"], t[4]["win"], t[4]["avg"]))
        # 每月成績（用這週選出的參數；看機制是不是開始失效）
        mon = {}
        for x in rows:
            mon.setdefault(str(x["d"])[:7], []).append(x)
        out["monthly"][st] = {m: _opt_stats(v, dict(chosen)) for m, v in sorted(mon.items())}
        if (old.get("policy") or {}).get(st) != chosen:
            out["history"] = forward_add(out["history"], dict(date=now, state=st, policy=chosen, why=why))
    # 空頭實驗室：空頭時做多 vs 各種做空，哪種會贏（研究用，不自動出手）
    try:
        lab, bfw = bear_lab(samples, short_rows, cut, combos, vwin, old, now)
        out["bear_lab"] = [{k: m_[k] for k in ("name", "side", "train", "valid", "lb", "pass") if k in m_} for m_ in lab[:8]]
        bf = forward_dedupe(old.get("bear_forward"), ("date", "name"))
        out["bear_forward"] = (forward_add(bf, bfw, ("date", "name")) if bfw else bf)[-30:]
        top = next((m_ for m_ in lab if m_["pass"]), None)
        out["bear_pick"] = (dict({k: top[k] for k in ("name", "side", "P", "key") if k in top}, expected=top["valid"]["win"]) if top else None)
        log("==== 空頭實驗室（空頭日 挑選期／驗證期）====")
        for m_ in lab[:8]:
            log("  %s %s｜挑選期 %d筆 %.0f%% %+.2f%%｜驗證期 %d筆 %.0f%% %+.2f%%" % ("✅" if m_["pass"] else "  ", m_["name"], m_["train"]["n"], m_["train"]["win"],
                m_["train"]["avg"], m_["valid"]["n"], m_["valid"]["win"], m_["valid"]["avg"]))
        if bfw:
            log("  上次第一名「%s」之後真實：%d 筆、勝率 %.0f%%（預期 %s%%）" % (bfw["name"], bfw["n"], bfw["win"], bfw["expected"]))
    except Exception as ex:
        log("⚠ 空頭實驗室失敗：%s" % traceback.format_exc()[-300:])
    # 空頭：做空試跑（S 組模擬單）也納入每週檢討，空頭期間學習迴圈不停擺；只給建議，不會自動出手
    try:
        with open(os.path.join(HERE, "data", "paper.json"), encoding="utf-8") as f:
            sr = short_review(json.load(f))
        out["short"] = sr
        out["short_hist"] = forward_add(forward_dedupe(old.get("short_hist"), ("date",)), dict(date=now, **{k: sr[k] for k in ("n", "win", "avg", "verdict")}), ("date",))[-30:]
        log("做空試跑檢討：%d 筆、勝率 %s%%、平均 %s%% → %s" % (sr["n"], sr["win"], sr["avg"], sr["why"]))
    except Exception as ex:
        log("⚠ 做空試跑檢討失敗：%s" % str(ex)[:60])
    # 條件自動糾錯：用現在實際在用的參數（停利）逐條檢討。挑參數暫停寫入時，這部分照樣寫（使用者 2026-12-31 要求自動糾錯）
    fx_only = False
    try:
        pol = {st: dict(DEFAULT_POLICY, **((old.get("policy") or {}).get(st) or {})) for st in ("多頭", "震盪")}
        of = old.get("factors") or {}
        try:
            with open(os.path.join(HERE, "data", "paper.json"), encoding="utf-8") as f:
                lv = live_rows(json.load(f))
        except Exception as ex:
            lv = []; log("⚠ 讀不到模擬單帳本，這次不檢討實戰成績：%s" % str(ex)[:60])
        if DISP_HIST_BAD:
            log("⚠ 處置股歷史缺 %s：這次處置股相關條件不用回測檢討" % "、".join(sorted(set(DISP_HIST_BAD))))
        F = factor_review(samples, pol, of.get("disabled") or [], now, live=lv, old_src=of.get("src"), skip=FX_DISP if DISP_HIST_BAD else ())
        factor_log(F)
        out["factors"] = _fx_slim(F, of)
        out["factors"]["updated"] = now
    except Exception:
        log("⚠ 條件自動糾錯失敗：%s" % traceback.format_exc()[-400:])
        if old.get("factors"): out["factors"] = old["factors"]
    print("STRATJSON " + json.dumps(out, ensure_ascii=False), flush=True)
    if write and OPT_WRITE_PAUSED:
        log("⚠ %s：挑參數的結果只印出、不寫入；條件自動糾錯照樣寫入 %s" % (OPT_WRITE_PAUSED, STRAT_PATH))
        write = False
        fx_only = "factors" in out
    if fx_only:
        cur = load_strategy()
        if not cur.get("policy"):   # 讀不到現行參數就不寫，免得把 policy 洗掉
            log("⚠ 讀不到現行機制檔，這次不寫入條件自動糾錯")
        elif cur.get("factors") != out["factors"]:
            cur = dict(cur, factors=out["factors"])
            os.makedirs(os.path.dirname(STRAT_PATH), exist_ok=True)
            with open(STRAT_PATH, "w", encoding="utf-8") as f:
                json.dump(cur, f, ensure_ascii=False, indent=1)
            log("已寫入 %s（只更新條件自動糾錯）" % STRAT_PATH)
    if write:
        os.makedirs(os.path.dirname(STRAT_PATH), exist_ok=True)
        with open(STRAT_PATH, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=1)
        log("已寫入 %s" % STRAT_PATH)
    return out

COST_SHORT = 0.0067   # 融券放空來回：手續費 0.1425%×2 + 證交稅 0.3% + 借券費約 0.08%
COST_DT = 0.0044      # 現股當沖先賣後買：手續費 0.1425%×2 + 當沖證交稅 0.15%

S_PAPER_KEY = "S 模擬單口徑：收跌停沒一字鎖死、排除處置股、每天成交值前 %d 檔｜扣融券成本＋滑價" % PAPER_S_MAX

def research_short(data, test_days, states, tw, disp_on=None):
    """做空研究：各種放空訊號在多頭／震盪／空頭時的勝率與平均報酬（已扣成本）。
    假設都借得到券、空得到（實際上處置股、平盤下限制、券源不足會更差）；
    隔天一字漲停買不回來 → 順延到能買的那天開盤回補（軋空風險算進去）。
    回測股票池含回測期間下市或停止交易的股票（2026-12-17 起）；放空後停牌、沒有下一根 K 線的單不計入。"""
    from collections import defaultdict
    S = defaultdict(lambda: dict(n=0, w=0, r=0.0, sq=0))
    RW = []   # 空頭日的每一筆（給每週「空頭實驗室」分挑選期／驗證期）
    def addr(key, st, r, sq, d=None):
        for k in ((key, st), (key, "全部")):
            g = S[k]; g["n"] += 1; g["w"] += r > 0; g["r"] += r; g["sq"] += sq
        if st == "空頭" and d is not None:
            RW.append(dict(key=key, d=d, r=r))
    SP = defaultdict(list)   # S 模擬單口徑：每天的 S1 候選 (成交值, 代號, 報酬)，迴圈後再照模擬單規則挑
    def cover_from(bars, k, entry, tp=0.06, tick=False):
        lim = round_up_tick(entry * (1 - tp)) if tick else entry * (1 - tp); stuck = 0
        while k < len(bars):
            bk, pk = bars[k], bars[k - 1]
            if is_limit_up(pk["c"], bk) and bk["h"] <= bk["l"]:
                stuck = 1; k += 1; continue
            if stuck:
                return bk["o"]
            return bk["o"] if bk["o"] <= lim else (lim if bk["l"] <= lim else bk["c"])
        return None
    for c, (name, bars, mb) in data.items():
        ix = {b["d"]: i for i, b in enumerate(bars)}
        for d in test_days:
            i = ix.get(d); st = states.get(d)
            if i is None or i < 61 or i + 1 >= len(bars) or not st:
                continue
            b, pb, nb = bars[i], bars[i - 1], bars[i + 1]
            if b["v"] < 300000:
                continue
            pct = (b["c"] / pb["c"] - 1) * 100
            cl = [x["c"] for x in bars[i - 59:i + 1]]
            ma20, ma60 = sum(cl[-20:]) / 20, sum(cl) / 60
            ld = is_limit_down(pb["c"], b); lu = is_limit_up(pb["c"], b)
            downs5 = sum(1 for k in range(i - 4, i + 1) if bars[k]["c"] < bars[k - 1]["c"])
            falling = downs5 >= 4 and (b["c"] / bars[i - 5]["c"] - 1) * 100 <= -10
            weak = pct <= -5 and b["c"] < ma20 and b["c"] < ma60
            sigs = []
            if ld and b["h"] > b["l"]: sigs.append("S1 收跌停（沒一字鎖死）")
            if weak: sigs.append("S2 跌5%以上且在月季線下")
            if falling: sigs.append("S3 跌不停（5天跌4天、累跌10%）")
            if lu: sigs.append("S4 收漲停（反向放空）")
            if ld and b["h"] > b["l"]:
                # 和 S 模擬單同一套：回補價照模擬單取整到升降單位；成本用 short_cost()（融券成本＋兩邊滑價）
                cpp = cover_from(bars, i + 1, b["c"], PAPER_TP, tick=True)
                if cpp is not None:
                    SP[d].append((b["c"] * b["v"], c, (1 - cpp / b["c"] - short_cost()) * 100, is_limit_up(b["c"], nb)))
            for sg in sigs:
                cp = cover_from(bars, i + 1, b["c"])
                if cp is not None:
                    addr(sg + "｜尾盤空、隔天跌6%或收盤回補", st, (1 - cp / b["c"] - COST_SHORT) * 100, is_limit_up(b["c"], nb), d)
                if i + 5 < len(bars):
                    addr(sg + "｜尾盤空、抱5天收盤回補", st, (1 - bars[i + 5]["c"] / b["c"] - COST_SHORT) * 100, 0, d)
            if (weak or falling) and not (is_limit_down(b["c"], nb) and nb["h"] <= nb["l"]):
                addr("S5 弱勢股（S2或S3）隔天開盤空、收盤回補（當沖）", st, (1 - nb["c"] / nb["o"] - COST_DT) * 100, is_limit_up(b["c"], nb), d)
    # 大盤本身：空加權指數（類似放空 0050 或買反一 00632R，成本約 0.4%）
    txi = {b["d"]: k for k, b in enumerate(tw)}
    for d in test_days:
        k = txi.get(d); st = states.get(d)
        if k is None or not st or k + 5 >= len(tw):
            continue
        addr("S6 空大盤（加權指數）隔天收盤回補", st, (1 - tw[k + 1]["c"] / tw[k]["c"] - 0.004) * 100, 0, d)
        addr("S6 空大盤（加權指數）抱5天", st, (1 - tw[k + 5]["c"] / tw[k]["c"] - 0.004) * 100, 0, d)
    log("")
    log("==== 做空研究（已扣成本；勝率＝放空有賺的比例；軋空＝隔天漲停）====")
    out = {}
    for key in sorted(set(k for k, _ in S)):
        parts = []
        for st in ("空頭", "震盪", "多頭", "全部"):
            g = S.get((key, st))
            if g and g["n"]:
                parts.append("%s %d筆 勝率%.0f%% 平均%+.2f%%%s" % (st, g["n"], g["w"] * 100 / g["n"], g["r"] / g["n"], (" 軋空%.0f%%" % (g["sq"] * 100 / g["n"])) if g["sq"] else ""))
                out.setdefault(key, {})[st] = dict(n=g["n"], w=round(g["w"] * 100 / g["n"], 1), r=round(g["r"] / g["n"], 2), sq=round(g["sq"] * 100 / g["n"], 1))
        log("SHORT %s｜%s" % (key, "｜".join(parts)))
    # S 模擬單口徑：當天（收盤後已知的）處置股排除、成交值大的優先、每天最多 PAPER_S_MAX 檔；
    # 樣本集中在少數幾天，另列天數。Wilson 下界和每週優化同一個（約 95% 單邊）
    G = {}
    for d in sorted(SP):
        st = states.get(d)
        dp = disp_on(d) if disp_on else {}
        pk = sorted((x for x in SP[d] if x[1] not in dp), key=lambda x: -x[0])[:PAPER_S_MAX]
        for k_ in (st, "全部"):
            g = G.setdefault(k_, dict(n=0, w=0, r=0.0, sq=0, days=set()))
            for _, _, r, sq in pk:
                g["n"] += 1; g["w"] += r > 0; g["r"] += r; g["sq"] += sq
            if pk: g["days"].add(d)
    sp = {}
    for st in ("空頭", "震盪", "多頭", "全部"):
        g = G.get(st)
        if g and g["n"]:
            w_ = g["w"] * 100 / g["n"]
            sp[st] = dict(n=g["n"], days=len(g["days"]), w=round(w_, 1), lb=wilson_lb(w_, g["n"]), r=round(g["r"] / g["n"], 2), sq=round(g["sq"] * 100 / g["n"], 1))
    out[S_PAPER_KEY] = sp
    log("SHORT %s｜%s" % (S_PAPER_KEY, "｜".join("%s %d筆（%d天） 勝率%.0f%%（Wilson下界%.0f%%） 平均%+.2f%% 軋空%.0f%%" % (
        st, v["n"], v["days"], v["w"], v["lb"], v["r"], v["sq"]) for st, v in sp.items()) or "沒有樣本"))
    print("SHORTJSON " + json.dumps(out, ensure_ascii=False), flush=True)
    return out, RW

BT_MIN_UNIVERSE = 1700   # 回測股票池少於這個數（行情只抓到一部分；平常約 2000 檔）就不寫入每週機制

def listed_on(d):
    """d 當天兩個交易所有掛牌的普通股 {代號: (市場, 名稱)}（倖存者偏差：找回測期間下市或停止交易的股票用）"""
    out = {}
    j = http_json("https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date=%s&type=ALLBUT0999&response=json" % d.strftime("%Y%m%d"), tries=2, timeout=60)
    for t in j.get("tables") or []:
        f = t.get("fields") or []
        if f and f[0] == "證券代號":
            for r in t.get("data") or []:
                if is_stock(str(r[0]).strip()): out[str(r[0]).strip()] = ("TW", str(r[1]).strip())
    ntw = len(out)
    j = http_json("https://www.tpex.org.tw/www/zh-tw/afterTrading/otc?date=%s&type=EW&response=json" % d.strftime("%Y/%m/%d"), tries=2, timeout=60)
    for t in j.get("tables") or []:
        for r in t.get("data") or []:
            if is_stock(str(r[0]).strip()): out.setdefault(str(r[0]).strip(), ("TWO", str(r[1]).strip()))
    if ntw < 500 or len(out) - ntw < 400:
        raise RuntimeError("掛牌清單不完整（上市 %d、上櫃 %d）" % (ntw, len(out) - ntw))
    return out

def exchange_history(code, mkt, d0, d1):
    """Yahoo 查不到的（已下市）股票：用證交所／櫃買中心的個股月成交資訊拼日 K（成交量統一成股數）"""
    bars = []
    y, m = d0.year, d0.month
    empty = 0
    while (y, m) <= (d1.year, d1.month):
        if mkt == "TWO":
            j = http_json("https://www.tpex.org.tw/www/zh-tw/afterTrading/tradingStock?code=%s&date=%d%%2F%02d%%2F01&response=json" % (code, y, m), tries=2, timeout=40)
            rows = ((j.get("tables") or [{}])[0].get("data") or []); mult = 1000   # 櫃買是張數
        else:
            j = http_json("https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY?date=%d%02d01&stockNo=%s&response=json" % (y, m, code), tries=2, timeout=40)
            rows = j.get("data") or []; mult = 1
        got = 0
        for r in rows:
            dd = roc_to_date(r[0]); o, h, l, c = num(r[3]), num(r[4]), num(r[5]), num(r[6])
            if dd and c:
                bars.append(dict(d=dd, o=o or c, h=h or c, l=l or c, c=c, v=(num(r[1]) or 0) * mult)); got = 1
        empty = 0 if got else empty + 1
        if bars and empty >= 6: break      # 連續半年沒成交：已經下市（停牌幾個月後復牌的不會被截斷）
        m += 1
        if m > 12: m = 1; y += 1
        time.sleep(1.0)
    bars.sort(key=lambda b: b["d"])
    for b in bars:
        for k in ("o", "h", "l", "c"): b[k] = round(b[k], 2)
    return bars

# ---------------------------------------------------------------- 滾動驗證（walk-forward）與封存期驗收
WF_TRAIN = 240    # 每一段挑參數用之前幾個交易日（和每週優化一樣 240 天，其中最後 OPT_VALID_DAYS 天當驗證期）
WF_MIN_TRAIN = 120  # 前面資料不到 240 天時，至少要有這麼多天才開始
WF_STEP = 5       # 每 5 個交易日重新挑一次（和每週六優化一樣），挑完用在接下來 5 天沒看過的資料
WF_EMBARGO = 1    # 挑參數的最後一天的隔天才知道報酬 → 空出 1 天，避免用到樣本外第一天的價格
WF_MAXN = SAT_MAXN  # 實盤每天最多買幾檔（另列「每天最多 3 檔」的成績當對照）

def fetch_0050_adj(rng="5y"):
    """0050 日K 還原收盤（含配息、分割），{日期: 收盤}。Yahoo 的 close 已調整分割但沒含配息，所以用 adjclose"""
    url = YAHOO.replace("includeAdjustedClose=false", "includeAdjustedClose=true").format(h=1, sym="0050.TW", rng=rng, itv="1d")
    res = http_json(url, tries=3)["chart"]["result"][0]
    ts = res.get("timestamp") or []
    adj = ((res.get("indicators") or {}).get("adjclose") or [{}])[0].get("adjclose") or []
    tz = datetime.timezone(datetime.timedelta(hours=8))
    out = {}
    for t, a in zip(ts, adj):
        if a:
            out[datetime.datetime.fromtimestamp(t, tz=tz).date()] = a
    if len(out) < 50:
        raise RuntimeError("0050 還原收盤只有 %d 筆" % len(out))
    return out

def _etf_px(etf, d):
    ks = [k for k in etf if k <= d]
    return etf[max(ks)] if ks else None

def wf_stats(trades, etf=None, alld=None):
    """成績：主數字＝平均報酬（已扣成本）和 Wilson 下界（勝率 95% 單邊保守估計），另列平均報酬的 95% 單邊下界、
    同日平分逐日複利的累積、同樣那些晚上抱 0050（買進日收盤→隔天收盤，還原含配息）的平均，以及同期間一直抱 0050。"""
    n = len(trades)
    if not n:
        return dict(n=0)
    rs = [t["r"] for t in trades]
    avg = sum(rs) / n
    sd = math.sqrt(sum((r - avg) ** 2 for r in rs) / (n - 1)) if n > 1 else 0.0
    win = sum(1 for r in rs if r > 0) * 100.0 / n
    byd = {}
    for t in trades:
        byd.setdefault(t["d"], []).append(t["r"])
    cum = 1.0
    for d in sorted(byd):
        cum *= 1 + sum(byd[d]) / len(byd[d]) / 100
    # 平均報酬的下界：同一天的單會一起漲跌，按日分群（每天的單加總當一群）算標準誤，比把每筆當獨立保守
    g = len(byd)
    if g > 1:
        tot = [sum(byd[d]) - avg * len(byd[d]) for d in byd]
        se = math.sqrt(sum(t * t for t in tot) * g / (g - 1)) / n
        avg_lb = round(avg - 1.645 * se, 2)
    else:
        avg_lb = None
    out = dict(n=n, days=g, win=round(win, 1), lb=wilson_lb(win, n), avg=round(avg, 2), avg_lb=avg_lb, avg_lb_iid=round(avg - 1.645 * sd / math.sqrt(n), 2) if n > 1 else None,
               cum=round((cum - 1) * 100, 1), first=str(min(byd)), last=str(max(byd)))
    if etf and alld:
        nx = {alld[i]: alld[i + 1] for i in range(len(alld) - 1)}
        er = []
        for t in trades:
            a, b = _etf_px(etf, t["d"]), _etf_px(etf, nx.get(t["d"], t["d"]))
            if a and b:
                er.append((b / a - 1) * 100)
        if er:
            out["etf_same_nights"] = round(sum(er) / len(er), 3)
    return out

def etf_period(etf, d_from, d_to):
    """同期間一直抱 0050：d_from 前一個收盤買、d_to 收盤賣（還原含配息）"""
    if not etf:
        return None
    ks = sorted(etf)
    pre = [k for k in ks if k < d_from]
    end = [k for k in ks if k <= d_to]
    if not pre or not end:
        return None
    return round((etf[end[-1]] / etf[pre[-1]] - 1) * 100, 1)

def walk_forward(samples, days, train=WF_TRAIN, min_train=WF_MIN_TRAIN, step=WF_STEP, embargo=WF_EMBARGO, valid=OPT_VALID_DAYS):
    """滾動驗證：每一段只用「之前」的樣本，照每週優化同一套挑法（opt_select）挑參數，
    再用在接下來 step 天沒看過的樣本上計分。days＝依序的交易日（不可含封存期）；samples＝每週優化樣本格式。
    回傳 (folds, trades)：folds 每段挑到的參數；trades 樣本外的每一筆（含 sure＝確定買得到、P＝當時參數）。"""
    assert_no_holdout(days, "滾動驗證日期"); assert_no_holdout(samples, "滾動驗證樣本")
    combos = opt_combos()
    pos = {d: i for i, d in enumerate(days)}
    byi = {}
    for x in samples:
        if x["d"] in pos:
            byi.setdefault(pos[x["d"]], []).append(x)
    cur = {st: dict(DEFAULT_POLICY) for st in ("多頭", "震盪")}
    folds, trades = [], []
    k = min_train + embargo
    while k < len(days):
        lo, hi = max(0, k - embargo - train), k - embargo        # 挑參數用 days[lo:hi]，全部在 days[k] 以前、還空出 embargo 天
        cut_i = max(lo, hi - valid)
        f = dict(start=str(days[k]), end=str(days[min(k + step, len(days)) - 1]), train=[str(days[lo]), str(days[hi - 1])], policy={})
        for st in ("多頭", "震盪"):
            tr = [x for i in range(lo, cut_i) for x in byi.get(i, []) if x["state"] == st]
            va = [x for i in range(cut_i, hi) for x in byi.get(i, []) if x["state"] == st]
            chosen, a, b, why, cands = opt_select(tr, va, combos, cur[st], OPT_MIN_VWIN, OPT_SWITCH)
            cur[st] = chosen
            f["policy"][st] = dict(chosen, train_n=a["n"], valid_n=b["n"], passed=len(cands))
        for i in range(k, min(k + step, len(days))):
            for x in byi.get(i, []):
                P = cur.get(x["state"])
                if not P or not P.get("on"):
                    continue
                if x["sc"] >= P["min_score"] and x["streak"] <= P["max_streak"] and (x["nh"] or not P["need_high"]) and P["tp"] in x["r"]:
                    trades.append(dict(d=x["d"], state=x["state"], r=x["r"][P["tp"]], sure=bool(x.get("sure")), sc=x["sc"], P=_pkey(P)))
        folds.append(f)
        k += step
    return folds, trades

def _pkey(P):
    return "分≥%d 連≤%d %s +%d%%" % (P["min_score"], P["max_streak"], "新高" if P["need_high"] else "不限", round(P["tp"] * 100))

def cap_per_day(trades, n=WF_MAXN):
    """實盤每天最多 n 檔：同一天依分數高的先買"""
    byd = {}
    for t in trades:
        byd.setdefault(t["d"], []).append(t)
    return [t for d in sorted(byd) for t in sorted(byd[d], key=lambda t: -t["sc"])[:n]]

def wf_stability(folds):
    """參數穩定度：每種盤的參數換了幾次、各組參數用了幾段、幾段不出手"""
    out = {}
    for st in ("多頭", "震盪"):
        seq = [(_pkey(f["policy"][st]) if f["policy"][st]["on"] else "不出手") for f in folds]
        ch = sum(1 for a, b in zip(seq, seq[1:]) if a != b)
        cnt = {}
        for x in seq:
            cnt[x] = cnt.get(x, 0) + 1
        out[st] = dict(folds=len(seq), changes=ch, off=cnt.get("不出手", 0), sets=sorted(cnt.items(), key=lambda t: -t[1]))
    return out

def _wf_line(tag, S, etf_ret=None):
    if not S.get("n"):
        return "%s：0 筆" % tag
    return ("%s：%d 筆（%d 天）%s ~ %s｜平均 %+.2f%%（95%% 下界 %s，按日分群）｜勝率 %.0f%%、Wilson 下界 %.0f%%｜同日平分複利累積 %+.1f%%%s%s" % (
        tag, S["n"], S["days"], S["first"], S["last"], S["avg"], ("%+.2f%%" % S["avg_lb"]) if S.get("avg_lb") is not None else "-", S["win"], S["lb"], S["cum"],
        ("｜同樣那些晚上抱 0050 平均 %+.3f%%" % S["etf_same_nights"]) if S.get("etf_same_nights") is not None else "",
        ("｜同期間一直抱 0050 %+.1f%%" % etf_ret) if etf_ret is not None else ""))

def run_walkforward_report(samples, px_samples, test_days, alld, etf, cov):
    """滾動驗證報告：主統計＝有 13:00 盤中資料的日子（A 組規則）；日K近似的日子單獨列、不混進主統計"""
    main = [x for x in samples if not is_sealed(x["d"])]
    days = before_holdout(test_days)
    # 有盤中資料的日子（加權指數 60 分 K 有、而且大部分股票有 60 分 K）：用有盤中樣本的第一天當起點
    d60 = sorted(set(x["d"] for x in main))
    log("")
    log("==== 滾動驗證（walk-forward）：挑參數 %d 天（最後 %d 天驗證）、每 %d 天重挑、空 %d 天；封存期 %s 以後不用 ====" % (WF_TRAIN, OPT_VALID_DAYS, WF_STEP, WF_EMBARGO, HOLDOUT_FROM))
    log("WF 資料：日K回測日 %s ~ %s（%d 天）；有 13:00 盤中樣本的日子 %s ~ %s；股票日缺 60 分 K %d／%d（缺的用日K近似、另列）" % (
        days[0], days[-1], len(days), d60[0] if d60 else "-", d60[-1] if d60 else "-", cov.get("miss", 0), cov.get("days", 0)))
    res = dict(holdout_from=str(HOLDOUT_FROM), params=dict(train=WF_TRAIN, valid=OPT_VALID_DAYS, step=WF_STEP, embargo=WF_EMBARGO, min_train=WF_MIN_TRAIN))
    for tag, smp, dd in (("盤中", main, [d for d in days if d60 and d >= d60[0]]), ("日K近似", px_samples, [d for d in days if not d60 or d < d60[0]])):
        if len(dd) <= WF_MIN_TRAIN + WF_EMBARGO:
            log("WF %s：日子只有 %d 天，不夠滾動驗證" % (tag, len(dd)))
            continue
        folds, trades = walk_forward(smp, dd)
        sure = [t for t in trades if t["sure"]]
        oos0, oos1 = (min(t["d"] for t in trades), max(t["d"] for t in trades)) if trades else (None, None)
        o_from = datetime.date.fromisoformat(folds[0]["start"]) if folds else None
        o_to = datetime.date.fromisoformat(folds[-1]["end"]) if folds else None
        o_next = alld[alld.index(o_to) + 1] if o_to in alld and alld.index(o_to) + 1 < len(alld) else o_to
        er = etf_period(etf, o_from, o_next) if o_from else None
        R = dict(oos=[str(o_from), str(o_to)], folds=len(folds), etf_hold=er,
                 sure=wf_stats(sure, etf, alld), sure_cap=wf_stats(cap_per_day(sure), etf, alld), all=wf_stats(trades, etf, alld),
                 by_state={st: wf_stats([t for t in sure if t["state"] == st], etf, alld) for st in ("多頭", "震盪")},
                 by_half={}, stability=wf_stability(folds), fold_policy=[dict(start=f["start"], **{st: (_pkey(f["policy"][st]) if f["policy"][st]["on"] else "不出手") for st in ("多頭", "震盪")}) for f in folds])
        for t in sure:
            R["by_half"].setdefault("%dH%d" % (t["d"].year, 1 if t["d"].month <= 6 else 2), []).append(t)
        R["by_half"] = {k: wf_stats(v, etf, alld) for k, v in sorted(R["by_half"].items())}
        log("")
        log("WF【%s】樣本外 %s ~ %s，%d 段%s" % (tag, o_from, o_to, len(folds), "（⚠ 用日K近似 13:00，會偷看收盤和收盤後的大盤狀態，只列參考；日K看不出 13:00 漲停、收盤打開的單，所以「確定買得到」必然 0 筆，這串只能看假設買得到的樂觀版）" if tag != "盤中" else "（A 組規則：13:00 盤中選股）"))
        log("WF " + _wf_line("主數字 確定買得到（收盤沒鎖漲停）", R["sure"], er))
        log("WF " + _wf_line("  每天最多 %d 檔（分數高先買）" % WF_MAXN, R["sure_cap"]))
        log("WF " + _wf_line("  參考 假設鎖漲停也買得到", R["all"]))
        for st, S in R["by_state"].items():
            log("WF " + _wf_line("  確定買得到・%s" % st, S))
        for h_, S in R["by_half"].items():
            log("WF " + _wf_line("  確定買得到・%s" % h_, S, etf_period(etf, datetime.date.fromisoformat(S["first"]), datetime.date.fromisoformat(S["last"])) if S.get("n") else None))
        for st, z in R["stability"].items():
            log("WF 參數穩定度 %s：%d 段換了 %d 次、不出手 %d 段｜%s" % (st, z["folds"], z["changes"], z["off"], "、".join("%s×%d" % kv for kv in z["sets"][:6])))
        res[tag] = R
    print("WFJSON " + json.dumps(res, ensure_ascii=False, default=str), flush=True)
    try:
        with open(os.path.join(HERE, "wf_result.json"), "w", encoding="utf-8") as f:
            json.dump(dict(res, samples=[dict(x, d=str(x["d"])) for x in main], px_samples=[dict(x, d=str(x["d"])) for x in px_samples]), f, ensure_ascii=False, default=str)
    except Exception as ex:
        log("⚠ wf_result.json 寫入失敗：%s" % ex)
    return res

def holdout_report(samples, hold_samples, test_days, hold_days, alld, etf):
    """封存期驗收（SUS_UNSEAL=1 才會跑）：只用封存線以前的樣本、照每週優化同一套挑法挑一次參數
    （現行參數用書上的預設，不沿用含封存期挑出來的 strategy.json），凍結後套在封存期，單獨列成績。"""
    pre = [x for x in samples if not is_sealed(x["d"])]
    days = before_holdout(test_days)
    cut = days[-OPT_VALID_DAYS]
    combos = opt_combos()
    log("")
    log("==== HOLDOUT 封存期驗收（%s ~ %s，%d 天；參數只用 %s ~ %s 挑）====" % (hold_days[0] if hold_days else "-", hold_days[-1] if hold_days else "-", len(hold_days), days[0], days[-1]))
    res = dict(period=[str(hold_days[0]), str(hold_days[-1])] if hold_days else None, policy={})
    trades = []
    for st in ("多頭", "震盪"):
        rows = [x for x in pre if x["state"] == st]
        chosen, a, b, why, cands = opt_select([x for x in rows if x["d"] < cut], [x for x in rows if x["d"] >= cut], combos, dict(DEFAULT_POLICY), OPT_MIN_VWIN, OPT_SWITCH)
        res["policy"][st] = chosen
        log("HOLDOUT %s 參數：%s（%s）" % (st, _pkey(chosen) if chosen["on"] else "不出手", why))
        if chosen["on"]:
            for x in hold_samples:
                if x["state"] == st and x["sc"] >= chosen["min_score"] and x["streak"] <= chosen["max_streak"] and (x["nh"] or not chosen["need_high"]) and chosen["tp"] in x["r"]:
                    trades.append(dict(d=x["d"], state=st, r=x["r"][chosen["tp"]], sure=bool(x.get("sure")), sc=x["sc"]))
    nxt = alld[alld.index(hold_days[-1]) + 1] if hold_days and hold_days[-1] in alld[:-1] else None
    er = etf_period(etf, hold_days[0], nxt or hold_days[-1]) if hold_days else None
    sure = [t for t in trades if t["sure"]]
    res.update(etf_hold=er, sure=wf_stats(sure, etf, alld), sure_cap=wf_stats(cap_per_day(sure), etf, alld), all=wf_stats(trades, etf, alld))
    log("HOLDOUT " + _wf_line("主數字 確定買得到", res["sure"], er))
    log("HOLDOUT " + _wf_line("  每天最多 %d 檔" % WF_MAXN, res["sure_cap"]))
    log("HOLDOUT " + _wf_line("  參考 假設鎖漲停也買得到", res["all"]))
    print("HOLDOUTJSON " + json.dumps(res, ensure_ascii=False, default=str), flush=True)
    return res

def adj_compare_report(cmpA, adj_days, opt_new, opt_old, test_days, alld, wf=False):
    """價格口徑修正前後對照：A 組（13:00 判定）買進候選／含只被大盤擋下，假設買得到 vs 確定買得到，和同晚 0050 比；
    以及每週優化挑出的參數（只印、不寫入）"""
    try:
        etf = fetch_0050_adj("2y")
    except Exception as ex_:
        etf = None; log("⚠ 0050 還原收盤抓不到：%s" % str(ex_)[:80])
    log("")
    log("==== 價格口徑修正前後對照（ADJCMP；修正前＝Yahoo 日K 回溯調整價和 60 分K 原始價混用）====")
    log("ADJCMP 當天價格口徑不是 1 的股票日 %d 個，其中進入 A 組初選 %d 個" % (adj_days["n"], adj_days["a13"]))
    for key, label in (("", "買進候選"), ("_pre", "含只被大盤擋下")):
        so = set((x[0], x[1]) for x in cmpA["old" + key] if x[3])
        sn = set((x[0], x[1]) for x in cmpA["new" + key] if x[3])
        for tag, tname in (("old", "修正前"), ("new", "修正後")):
            T = cmpA[tag + key]
            for sub, rows in (("假設買得到", T), ("確定買得到", [x for x in T if x[3]])):
                S = wf_stats([dict(d=x[0], r=x[2]) for x in rows], etf, alld)
                if not S.get("n"):
                    log("ADJCMP A %s %s %s：0 筆" % (label, tname, sub)); continue
                e_ = S.get("etf_same_nights")
                log("ADJCMP A %s %s %s：%d 筆（%d 天）勝率 %.0f%% 平均 %+.2f%%｜同晚 0050 %s｜差距 %s" % (
                    label, tname, sub, S["n"], S["days"], S["win"], S["avg"], "%+.2f%%" % e_ if e_ is not None else "-",
                    "%+.2f%%" % (S["avg"] - e_) if e_ is not None else "-"))
        log("ADJCMP A %s：修正前算確定買得到、修正後不算的 %d 筆：%s；修正後才算確定買得到的 %d 筆" % (
            label, len(so - sn), "、".join("%s %s" % (d_, c_) for d_, c_ in sorted(so - sn)[:40]), len(sn - so)))
    if wf or os.environ.get("SUS_OPT") == "1":
        return
    for tag, smp in (("修正前", opt_old), ("修正後", opt_new)):
        log("ADJCMP 每週優化樣本 %s：%d 筆（確定買得到 %d 筆）" % (tag, len(smp), sum(1 for x in smp if x.get("sure"))))
    for tag, smp in (("修正前", opt_old), ("修正後", opt_new)):
        log("")
        log("ADJCMP ===== 每週優化（%s樣本，只印不寫入）=====" % tag)
        try:
            optimize_strategy(smp, test_days, False)
        except Exception:
            log("⚠ ADJCMP 優化失敗：%s" % traceback.format_exc()[-300:])

def run_backtest(days=60, workers=4, outdir=None):
    from concurrent.futures import ThreadPoolExecutor
    WF = os.environ.get("SUS_WF") == "1"        # 滾動驗證模式：拉長資料、日K近似的樣本另外收集
    RNG = os.environ.get("SUS_RANGE") or "2y"     # 日K回溯範圍（60 分 K Yahoo 只給約 730 天，不受這個影響）
    UNSEAL = unsealed()
    if DISABLED_F and not (WF or UNSEAL):
        log("⚠ 目前停用條件：%s。名單是看過成績才決定的，這次回測若變好屬樣本內，不算證據" % "、".join(FACTORS[k][0] for k in sorted(DISABLED_F)))
    if (WF or UNSEAL) and DISABLED_F:   # 驗收、滾動驗證不套用停用名單：名單是看過後面的成績才決定的
        log("驗收／滾動驗證：不套用條件停用名單（%s）" % "、".join(sorted(DISABLED_F)))
        DISABLED_F.clear()
    log("== 回測封存期（%s）以前最近 %d 個交易日%s ==" % (HOLDOUT_FROM, days, "；驗收模式：封存期另外單獨列出" if UNSEAL else ""))
    snap, sdate = fetch_snapshot()
    # 股票池：現在掛牌的普通股全部納入（不再用「今天的成交量」篩，避免只留下今天還活躍的）；每天夠不夠活潑由當天成交量判斷
    codes = [c for c in snap if is_stock(c)]
    tw, _ = _yahoo("%5ETWII", RNG, "1d")
    # 倖存者偏差：回測第一天有掛牌、今天已不在清單上的（下市、停止交易）也要納入
    gone = {}; quiet = {}; surv_ok = False
    try:
        tw_pre = [b for b in tw if not is_sealed(b["d"])]
        d0_ = tw_pre[-(days + 2)]["d"] if len(tw_pre) > days + 1 else tw_pre[0]["d"]
        first = listed_on(d0_)
        # 今天行情只列出今天有成交的；用最近交易日的完整掛牌清單分開「今天沒成交」和「已下市或停止交易」
        last = {}
        for b_ in reversed(tw[-3:]):
            try:
                last = listed_on(b_["d"]); break
            except Exception as ex2_:
                log("⚠ %s 的掛牌清單抓不到：%s" % (b_["d"], str(ex2_)[:80]))
        surv_ok = bool(last)
        quiet = {c: v for c, v in last.items() if c not in snap}
        gone = {c: v for c, v in first.items() if c not in snap and c not in last}
        log("今天沒成交、仍掛牌的普通股 %d 檔（一併納入）" % len(quiet))
        log("回測首日 %s 掛牌、現在已下市或停止交易的普通股 %d 檔：%s" % (d0_, len(gone), "、".join("%s%s" % (c, v[1]) for c, v in sorted(gone.items()))))
        if not last:
            log("⚠ 抓不到最近交易日的完整掛牌清單：上面的名單也包含今天只是沒成交的股票")
    except Exception as ex_:
        d0_ = None
        log("⚠ 抓不到回測首日的掛牌清單，這次沒有納入已下市的股票（%s）" % str(ex_)[:80])
    codes += sorted(quiet) + sorted(gone)
    log("股票池 %d 檔（今天有成交的普通股 %d ＋ 今天沒成交 %d ＋ 期間下市或停止交易 %d）" % (len(codes), len(codes) - len(gone) - len(quiet), len(quiet), len(gone)))
    gone_src = {}
    def job(code):
        s = snap.get(code)
        hint = s["mkt"] if s else (gone.get(code) or quiet.get(code) or ("TW",))[0]
        for mk in (["TWO", "TW"] if hint == "TWO" else ["TW", "TWO"]):
            try:
                bars, _ = _yahoo("%s.%s" % (code, mk), RNG, "1d")
                if len(bars) < 80: continue
                try:
                    mb, _ = _yahoo("%s.%s" % (code, mk), "max", "1mo")
                except Exception:
                    mb = []
                for b in bars:
                    for k in ("o", "h", "l", "c"): b[k] = round(b[k], 2)
                try:
                    dec = yahoo_decision_bars("%s.%s" % (code, mk))
                except Exception:
                    dec = {}
                gone_src[code] = "Yahoo" if code in gone else None
                return code, (s or {}).get("name") or (gone.get(code) or quiet.get(code) or (0, code))[1], bars, mb, dec
            except Exception:
                pass
        return None
    data = {}
    decs = {}   # 代號 -> {日期: 13:00 時點的當日K}（尾盤 A 組選股用，不偷看收盤）
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for i, r in enumerate(ex.map(job, codes), 1):
            if r: data[r[0]] = r[1:4]; decs[r[0]] = r[4]
            if i % 300 == 0: log("  下載 %d/%d" % (i, len(codes)))
    log("取得 %d 檔歷史（有 60 分 K 的 %d 檔）" % (len(data), sum(1 for v in decs.values() if v)))
    log("尾盤 A 組：用 %d:00 以前的盤中資料選股；收盤鎖漲停的分兩種算：假設買得到（挑參數用）、當作買不到（保守對照）" % DEC_HOUR)
    # Yahoo 已查不到的下市股：改用交易所月資料（沒有盤中 60 分 K）。一檔一檔慢慢抓，避免被交易所擋
    gone_t0 = time.time(); gone_budget = float(os.environ.get("SUS_GONE_BUDGET") or 0)
    for code in sorted(c for c in gone if c not in data and d0_):
        if gone_budget and time.time() - gone_t0 > gone_budget:
            gone_src.setdefault(code, "失敗：超過抓取時間上限（滾動驗證模式）"); continue
        for k_ in range(3):
            try:
                bars = exchange_history(code, gone[code][0], d0_ - datetime.timedelta(days=430), datetime.date.today())
                if len(bars) >= 80:
                    gone_src[code] = "交易所"; data[code] = (gone[code][1], bars, []); decs[code] = {}
                    log("  %s%s 交易所日K %d 天（%s ~ %s）" % (code, gone[code][1], len(bars), bars[0]["d"], bars[-1]["d"]))
                else:
                    gone_src[code] = "資料只有 %d 天" % len(bars)
                break
            except Exception as ex_:
                gone_src[code] = "失敗：%s" % str(ex_)[-60:]
                time.sleep(5 * (k_ + 1))
    if gone:
        log("下市或停止交易的股票取得 %d/%d 檔歷史：%s" % (sum(1 for c in gone if c in data), len(gone),
            "、".join("%s(%s)" % (c, gone_src.get(c) or "無") for c in sorted(gone))))
    INDM = fetch_industry()
    # 價格口徑：每檔日K 的「事後回溯調整倍數」（見 asof_levels）。判斷漲停、成交一律用當天看得到的價格
    ADJ = {c: asof_levels(v[1], decs.get(c)) for c, v in data.items()}
    VC = {c: {} for c in data}
    log("價格口徑：%d 檔的日K 有事後回溯調整（配股、減資，共 %d 段），回測每天改用當天看得到的價格判斷漲停、收盤鎖漲停、買不買得到" % (
        sum(1 for R in ADJ.values() if any(r != 1.0 for r in R)), sum(len(set(R)) - 1 for R in ADJ.values())))
    txd = {b["d"]: i for i, b in enumerate(tw)}
    txc = [b["c"] for b in tw]
    try:
        tx_dec = yahoo_decision_bars("%5ETWII")
    except Exception as ex_:
        tx_dec = {}
        log("⚠ 加權指數 60 分 K 抓不到，盤中大盤判斷改用收盤（%s）" % str(ex_)[:60])
    # 交易日：以台積電日期為準
    ref = data.get("2330", (None, [b for b in tw]))[1]
    alld = [b["d"] for b in ref]
    # 封存期（holdout.py）：主統計和挑參數只用封存線以前的日子；封存線前最後一天也不用（它的隔天在封存期裡）
    pre_all = [d for d in alld if not is_sealed(d)]
    test_days = pre_all[-(days + 1):-1]
    hold_days = [d for d in alld[:-1] if is_sealed(d)] if UNSEAL else []   # 驗收模式才打開；最後一天沒有「隔天」可驗證
    loop_days = test_days + hold_days
    hold_samples = []; px_samples = []
    idx = {c: {b["d"]: i for i, b in enumerate(v[1])} for c, v in data.items()}
    stats = {}
    rows = []
    states = {}; cands = {}
    # 處置股歷史（和實盤 evaluate 用同樣的加分規則）
    if (alld[-1] - test_days[0]).days <= 900:   # 一般回測（含封存期約 1.5 年）照舊一次查完
        drecs = sorted(set(disposal_history(test_days[0] - datetime.timedelta(days=45), alld[-1])))
    else:   # 很長的期間分段抓（交易所一次查詢可能有筆數上限）
        drecs = []; a_ = test_days[0] - datetime.timedelta(days=45)
        while a_ <= alld[-1]:
            b_ = min(a_ + datetime.timedelta(days=180), alld[-1])
            drecs += disposal_history(a_, b_); a_ = b_ + datetime.timedelta(days=1); time.sleep(3)
        drecs = sorted(set(drecs))
    dby = {}
    for code, st_, en_ in drecs:
        if st_ and en_ and st_ <= en_: dby.setdefault(code, []).append((st_, en_))
    def disp_on(d):
        """當天公告中的處置股 -> {code: {start, end, times}}；times＝近 45 天內處置次數（含這次）"""
        out = {}
        for code, pers in dby.items():
            cur = [p_ for p_ in pers if p_[0] <= d <= p_[1]]
            if not cur: continue
            st_, en_ = max(cur, key=lambda p_: p_[1])
            times = sum(1 for p_ in pers if p_[0] <= d and p_[1] >= d - datetime.timedelta(days=45))
            out[code] = dict(start=st_, end=en_, times=times)
        return out
    log("處置股歷史：%d 筆（%d 檔）" % (len(drecs), len(dby)))
    dispn = 0
    opt_samples = []
    opt_samples_old = []   # 修正前口徑（日K 回溯調整和 60 分K 原始價混用）的同一份樣本，只拿來對照每週優化受多大影響
    cmpA = dict(new=[], old=[], new_pre=[], old_pre=[])   # A 組（13:00 判定）買進候選／含只被大盤擋下：修正後 vs 修正前，每筆 (日期, 報酬, 確定買得到)
    adj_days = dict(n=0, a13=0)
    locked = dict(A_buy=0, A_sell=0, A_queue=0, B_buy=0, B_sell=0)
    regime = {}
    statsA = {}          # 尾盤 A 組，依「13:00 盤中選股」的判定分類
    dec_cov = dict(days=0, miss=0, tx_miss=0, proxy=0)
    # 下市或停止交易股票在 A 組買進候選的成績（看倖存者偏差影響多大）。
    # n/na/w/r＝有盤中資料的（也算在主統計裡）；pn/pna/pw/pr＝只有日K、用日K近似 13:00 的（帶偷看，只單獨列，不進主統計和每週優化）
    # last＝下市或停止交易前最後一天符合初選、沒有隔天可結算的；unsold＝買了之後一直賣不掉到資料結束的
    goneA = dict(n=0, na=0, w=0, r=0.0, pn=0, pna=0, pw=0, pr=0.0, last=[], unsold=0)
    def sell_from(bars, k, entry, tp=0.06):
        """第 k 根賣：+tp 停利（最高價要超過停利價一檔）或收盤賣；若當天一字跌停鎖死賣不掉，順延到下一天開盤（不假設成交）"""
        stuck = 0
        while k < len(bars):
            bk, pk = bars[k], bars[k - 1]
            if is_limit_down(pk["c"], bk) and bk["h"] <= bk["l"]:
                stuck = 1; k += 1; continue
            if stuck:
                return bk["o"], stuck
            return sell_next(bk, entry, tp)[0], stuck
        return None, stuck
    def a_res(c, name, bars_, mb_, i, dp_, db_, Mx, dday_, d_, month1_):
        """A 組一檔一天的結果（和下面主迴圈同一套規則），給「價格口徑修正前後」對照用"""
        if db_["v"] < 300000 or db_["c"] < 5 or not (dp_ >= 5 or c in dday_): return None
        ath_ = max([m["h"] for m in mb_ if m["d"] < month1_] or [0])
        I_ = indicators(bars_[:i] + [db_], ath_)
        e_ = evaluate(c, name, I_, dday_, Mx, d_)
        c0_, pc_, st_ = bars_[i]["c"], bars_[i - 1]["c"], Mx["state"]
        sure_, _ = close_fill(pc_, bars_[i], "cons"); got_, _ = close_fill(pc_, bars_[i], "opt")
        rc_ = None
        if got_:
            sp_, _ = sell_from(bars_, i + 1, c0_, policy_tp(st_))
            if sp_ is not None: rc_ = (sp_ / c0_ - 1 - trade_cost(pos_amount(st_))) * 100
        is_c_ = e_["verdict"] == "買進候選"
        mf_ = [w_ for w_ in e_["warns"] if w_.startswith("濾網：")]
        pre_ = is_c_ or (e_["verdict"] == "觀察" and bool(mf_) and all("大盤不是多頭" in w_ for w_ in mf_))
        opt_ = None
        if got_ and not e_["excl"] and not I_["left_mountain"] and I_["limit_up"]:
            rets_ = {}
            for tp_k in OPT_TPS:
                sp_, _ = sell_from(bars_, i + 1, c0_, tp_k)
                if sp_ is not None: rets_[tp_k] = (sp_ / c0_ - 1 - trade_cost(pos_amount(st_))) * 100
            if rets_:
                opt_ = dict(d=d_, state=st_, sc=e_["score"], streak=I_["lu_streak"], nh=bool(I_["new_high_250"]),
                            ld1=bool(is_limit_down(c0_, bars_[i + 1])), r=rets_, sure=bool(sure_))
        return dict(is_c=is_c_, pre=pre_, rc=rc_, sure=bool(sure_), opt=opt_)
    def sell_cons(bars, k, entry, tp):
        """保守賣法對照：收盤鎖在跌停時，13:25 才賣的單排在最後面、多半賣不掉 → 順延到隔天開盤賣（和買進端「鎖漲停買不到」對稱）"""
        while k < len(bars):
            bk, pk = bars[k], bars[k - 1]
            if is_limit_down(pk["c"], bk) and bk["h"] <= bk["l"]:
                k += 1
                if k < len(bars) and not (is_limit_down(bars[k - 1]["c"], bars[k]) and bars[k]["h"] <= bars[k]["l"]): return bars[k]["o"], 1
                continue
            px, how = sell_next(bk, entry, tp)
            if how == "收盤賣" and is_limit_down(pk["c"], bk):
                k += 1
                while k < len(bars) and is_limit_down(bars[k - 1]["c"], bars[k]) and bars[k]["h"] <= bars[k]["l"]: k += 1
                return (bars[k]["o"], 1) if k < len(bars) else (None, 1)
            return px, 0
        return None, 1
    consA = []   # (日期, 代號, 大盤, 原算法報酬, 保守賣法報酬, 確定買得到, 有沒有順延)：只印對照，不進主統計
    WCODES = ("2330", "2454", "2317", "2382")
    for d in loop_days:
        hd = d in hold_days   # 封存期的日子：只收集 A 組樣本給驗收報告，不進任何主統計
        # 當天全市場：收盤後（day，給收盤後清單 / 隔天開盤買 B 組用）與 13:00 盤中（dday13，給尾盤 A 組用）
        day = []; dday13 = []; dproxy = []
        lu = ld = dlu = dld = 0
        old13 = {}; dlu_o = dld_o = 0   # 修正前口徑（只有當天價格口徑不是 1 的股票才不同）
        for c, (name, bars, mb) in data.items():
            i = idx[c].get(d)
            bars0, mb0 = bars, mb
            if i is not None and i >= 1:
                bars, mb = asof_view(bars0, mb0, ADJ[c], i, VC[c])
            if c in gone and not hd and i is not None and i >= 61 and i + 1 == len(bars):
                b_, pb_ = bars[i], bars[i - 1]
                if b_["v"] >= 300000 and b_["c"] >= 5 and b_["c"] >= pb_["c"] * 1.05:
                    goneA["last"].append("%s %s%s 漲 %.1f%%" % (d, c, name, (b_["c"] / pb_["c"] - 1) * 100))
            if i is None or i < 61 or i + 1 >= len(bars): continue
            b, pb = bars[i], bars[i - 1]
            pct = (b["c"] / pb["c"] - 1) * 100
            if is_limit_up(pb["c"], b): lu += 1
            if is_limit_down(pb["c"], b): ld += 1
            day.append((c, name, bars, mb, i, pct, b["c"] * b["v"], b["v"]))
            db = (decs.get(c) or {}).get(d)
            dec_cov["days"] += 1
            if not db and gone_src.get(c) == "交易所":
                # 下市股沒有盤中資料：用日K近似 13:00。這會用到收盤資料（偷看），所以只單獨統計，不進主統計、大盤判斷和每週優化
                dec_cov["proxy"] += 1
                dproxy.append((c, name, bars, mb, i, pct, dict(b)))
                continue
            if not db:
                dec_cov["miss"] += 1
                if WF and not hd:   # 滾動驗證：沒有盤中資料的日子用日K近似 13:00（偷看收盤），只收進另外的 px 樣本
                    dproxy.append((c, name, bars, mb, i, pct, dict(b)))
                continue
            db_raw = db
            db = dict(db, o=b["o"])   # 開盤價用日K（60 分 K 的第一根有時不是開盤成交價）
            if is_limit_up(pb["c"], db): dlu += 1
            if is_limit_down(pb["c"], db): dld += 1
            if bars is not bars0:
                adj_days["n"] += 1
                dbo = dict(db_raw, o=bars0[i]["o"])
                old13[c] = (bars0, mb0, dbo, (dbo["c"] / bars0[i - 1]["c"] - 1) * 100)
                dlu_o += is_limit_up(bars0[i - 1]["c"], dbo); dld_o += is_limit_down(bars0[i - 1]["c"], dbo)
            else:
                dlu_o += is_limit_up(pb["c"], db); dld_o += is_limit_down(pb["c"], db)
            dday13.append((c, name, bars, mb, i, (db["c"] / pb["c"] - 1) * 100, db))
        w = [x[5] for x in day if x[0] in WCODES]
        ti = txd.get(d)
        state = classify_market(sum(w) / len(w) if w else None, txc[ti] if ti is not None else None,
                                ma(txc[:ti + 1], 20) if ti is not None else None, ma(txc[:ti + 1], 60) if ti is not None else None, lu, ld)
        # 13:00 的大盤判斷（實盤尾盤版用盤中的加權指數、權值股、漲跌停家數）
        w13 = [x[5] for x in dday13 if x[0] in WCODES]
        txb = tx_dec.get(d)
        if ti is not None and txb:
            seq = txc[:ti] + [txb["c"]]
            state13 = classify_market(sum(w13) / len(w13) if w13 else None, seq[-1], ma(seq, 20), ma(seq, 60), dlu, dld)
            state13_o = classify_market(sum(w13) / len(w13) if w13 else None, seq[-1], ma(seq, 20), ma(seq, 60), dlu_o, dld_o)
        else:
            state13 = state; dec_cov["tx_miss"] += 1
            state13_o = state13
        M = {"state": state}
        if not hd:
            states[d] = state
        dday = disp_on(d)
        topv = set(x[0] for x in sorted(day, key=lambda x: -x[6])[:60])
        # 族群強度
        ist = {}
        for x in day:
            g = INDM.get(x[0])
            if not g: continue
            t_ = ist.setdefault(g, [0, 0, 0.0])
            t_[0] += 1; t_[1] += x[5] >= 5; t_[2] += x[5]
        if DUMP and not hd:
            group_dump(d, day, INDM, state)
        month1 = d.replace(day=1)
        # ---- 尾盤 A 組：13:00 盤中選股（初選同實盤尾盤版：漲 5% 以上或處置股、量 300 張以上、股價 5 元以上），13:25 漲停價掛買
        M13 = {"state": state13}
        for (c, name, bars, mb, i, dp, db) in ([] if hd else dproxy):
            if db["v"] < 300000 or db["c"] < 5 or not (dp >= 5 or c in dday): continue
            ath = max([m["h"] for m in mb if m["d"] < month1] or [0])
            Ip = indicators(bars[:i] + [db], ath)
            e = evaluate(c, name, Ip, dday, M13, d)
            if WF and not hd and not e["excl"] and not Ip["left_mountain"] and Ip["limit_up"] and close_fill(bars[i - 1]["c"], bars[i], "opt")[0]:
                rets = {}
                for tp_k in OPT_TPS:
                    sp_, _ = sell_from(bars, i + 1, bars[i]["c"], tp_k)
                    if sp_ is not None:
                        rets[tp_k] = (sp_ / bars[i]["c"] - 1 - trade_cost(pos_amount(state13))) * 100
                if rets:
                    px_samples.append(dict(d=d, state=state13, sc=e["score"], streak=Ip["lu_streak"], nh=bool(Ip["new_high_250"]), f=e["fk"], x=fx_feat(Ip),
                                           ld1=bool(is_limit_down(bars[i]["c"], bars[i + 1])), r=rets, sure=bool(close_fill(bars[i - 1]["c"], bars[i], "cons")[0]),
                                           px=True, gone=c in gone))
            if c not in gone or e["verdict"] != "買進候選": continue
            goneA["pn"] += 1
            c0 = bars[i]["c"]
            if close_fill(bars[i - 1]["c"], bars[i], "opt")[0]:
                sp, _ = sell_from(bars, i + 1, c0, policy_tp(state13))
                if sp is None:
                    goneA["unsold"] += 1
                else:
                    rc_ = (sp / c0 - 1 - trade_cost(pos_amount(state13))) * 100
                    goneA["pna"] += 1; goneA["pw"] += rc_ > 0; goneA["pr"] += rc_
        for (c, name, bars, mb, i, dp, db) in dday13:
            if not hd:   # 價格口徑修正前後對照（修正前＝日K 回溯調整價和 60 分K 原始價混用）
                rn_ = a_res(c, name, bars, mb, i, dp, db, M13, dday, d, month1)
                if c in old13 or state13_o != state13:
                    bo_, mbo_, dbo_, dpo_ = old13.get(c) or (bars, mb, db, dp)
                    ro_ = a_res(c, name, bo_, mbo_, i, dpo_, dbo_, {"state": state13_o}, dday, d, month1)
                    if c in old13 and (rn_ or ro_): adj_days["a13"] += 1
                else:
                    ro_ = rn_
                for tag_, r_ in (("new", rn_), ("old", ro_)):
                    if not r_ or r_["rc"] is None: continue
                    if r_["is_c"]: cmpA[tag_].append((d, c, r_["rc"], r_["sure"]))
                    if r_["pre"]: cmpA[tag_ + "_pre"].append((d, c, r_["rc"], r_["sure"]))
                if ro_ and ro_["opt"]: opt_samples_old.append(ro_["opt"])
            if db["v"] < 300000 or db["c"] < 5 or not (dp >= 5 or c in dday): continue
            ath = max([m["h"] for m in mb if m["d"] < month1] or [0])
            I = indicators(bars[:i] + [db], ath)
            e = evaluate(c, name, I, dday, M13, d)
            c0, pc, nb = bars[i]["c"], bars[i - 1]["c"], bars[i + 1]
            if hd:   # 封存期：只收集驗收用的樣本（和每週優化樣本同一個定義），不進主統計
                if close_fill(pc, bars[i], "opt")[0] and not e["excl"] and not I["left_mountain"] and I["limit_up"]:
                    rets = {}
                    for tp_k in OPT_TPS:
                        sp_, _ = sell_from(bars, i + 1, c0, tp_k)
                        if sp_ is not None:
                            rets[tp_k] = (sp_ / c0 - 1 - trade_cost(pos_amount(state13))) * 100
                    if rets:
                        hold_samples.append(dict(d=d, state=state13, sc=e["score"], streak=I["lu_streak"], nh=bool(I["new_high_250"]), f=e["fk"], x=fx_feat(I),
                                                 ld1=bool(is_limit_down(c0, nb)), r=rets, sure=bool(close_fill(pc, bars[i], "cons")[0])))
                continue
            # sure＝確定買得到（收盤沒鎖漲停，以收盤價成交）；got＝假設鎖漲停也買得到（只排除一字漲停）
            sure, q = close_fill(pc, bars[i], "cons")
            got, _ = close_fill(pc, bars[i], "opt")
            sa = statsA.setdefault(e["verdict"], dict(n=0, na=0, wc=0, rc=0.0, lda=0, nq=0, ns=0, ws=0, rs=0.0))
            sa["n"] += 1; sa["nq"] += q
            is_c = e["verdict"] == "買進候選"
            if is_c:
                if not got: locked["A_buy"] += 1   # 一字漲停
                if q: locked["A_queue"] += 1
            rc = None
            if got:
                # 停利和模擬單一樣：用本週機制（data/strategy.json）這個大盤狀態的停利
                sp, stk = sell_from(bars, i + 1, c0, policy_tp(state13))
                if sp is None and is_c and c in gone: goneA["unsold"] += 1
                if sp is not None:
                    rc = (sp / c0 - 1 - trade_cost(pos_amount(state13))) * 100
                    sa["na"] += 1; sa["wc"] += rc > 0; sa["rc"] += rc; sa["lda"] += is_limit_down(c0, nb)
                    if stk and is_c: locked["A_sell"] += 1
                    if sure:
                        sa["ns"] += 1; sa["ws"] += rc > 0; sa["rs"] += rc
                    if is_c and c in gone:
                        goneA["na"] += 1; goneA["w"] += rc > 0; goneA["r"] += rc
            if is_c and c in gone: goneA["n"] += 1
            # 每週自動優化用的樣本：13:00 時沒排除、沒左邊有山、在漲停，不是一字漲停（鎖漲停的假設買得到，另記 sure 給保守對照）
            if got and not e["excl"] and not I["left_mountain"] and I["limit_up"]:
                rets = {}
                for tp_k in OPT_TPS:
                    sp_, _ = sell_from(bars, i + 1, c0, tp_k)
                    if sp_ is not None:
                        rets[tp_k] = (sp_ / c0 - 1 - trade_cost(pos_amount(state13))) * 100
                if rets:
                    opt_samples.append(dict(d=d, state=state13, sc=e["score"], streak=I["lu_streak"], nh=bool(I["new_high_250"]), f=e["fk"], x=fx_feat(I),
                                            ld1=bool(is_limit_down(c0, nb)), r=rets, sure=bool(sure)))
            # 各大盤狀態下「不看大盤濾網時會是買進候選」的 A 成績（給網頁「現在適合」用）
            mf = [w_ for w_ in e["warns"] if w_.startswith("濾網：")]
            pre = is_c or (e["verdict"] == "觀察" and mf and all("大盤不是多頭" in w_ for w_ in mf))
            if pre and rc is not None:
                spc, dl = sell_cons(bars, i + 1, c0, policy_tp(state13))
                if spc is not None:
                    consA.append((d, c, state13, rc, (spc / c0 - 1 - trade_cost(pos_amount(state13))) * 100, bool(sure), dl))
                g_ = regime.setdefault(state13, dict(n=0, w=0, r=0.0, ld=0, ns=0, ws=0, rs=0.0))
                g_["n"] += 1; g_["w"] += rc > 0; g_["r"] += rc; g_["ld"] += is_limit_down(c0, nb)
                if sure:
                    g_["ns"] += 1; g_["ws"] += rc > 0; g_["rs"] += rc
        # ---- 收盤後清單（收盤後才選，用收盤資料沒有偷看）：隔天表現統計、B 組隔天開盤買、波段研究
        if hd:
            continue
        for (c, name, bars, mb, i, pct, val, vol) in day:
            if vol < 300000 or not (pct >= 5 or c in topv): continue
            ath = max([m["h"] for m in mb if m["d"] < month1] or [0])
            I = indicators(bars[:i + 1], ath)
            e = evaluate(c, name, I, dday, M, d)
            if c in dday: dispn += 1
            nb = bars[i + 1]
            r1 = (nb["c"] / bars[i]["c"] - 1) * 100
            h1 = (nb["h"] / bars[i]["c"] - 1) * 100
            r5 = (bars[min(i + 5, len(bars) - 1)]["c"] / bars[i]["c"] - 1) * 100
            lu1 = is_limit_up(bars[i]["c"], nb)
            st = stats.setdefault(e["verdict"], dict(n=0, up=0, h6=0, c6=0, lu=0, r1=0.0, r5=0.0, ld=0))
            st["n"] += 1; st["up"] += r1 > 0; st["h6"] += h1 >= 6; st["c6"] += r1 >= 6; st["lu"] += lu1
            st["ld"] += is_limit_down(bars[i]["c"], nb); st["r1"] += r1; st["r5"] += r5
            c0 = bars[i]["c"]
            st.setdefault("ro", 0.0); st.setdefault("wo", 0); st.setdefault("nbb", 0)
            # B：隔天開盤買。隔天一字漲停（開＝高＝低＝漲停）買不到
            if i + 2 < len(bars):
                b_lock = is_limit_up(c0, nb) and nb["l"] >= nb["h"]
                if b_lock:
                    if e["verdict"] == "買進候選": locked["B_buy"] += 1
                else:
                    sp, stk = sell_from(bars, i + 2, nb["o"], policy_tp(state))
                    if sp is not None:
                        ro = (sp / nb["o"] - 1 - trade_cost(pos_amount("多頭"))) * 100
                        st["ro"] += ro; st["wo"] += ro > 0; st["nbb"] += 1
                        if stk and e["verdict"] == "買進候選": locked["B_sell"] += 1
            if DUMP:
                n2 = bars[min(i + 2, len(bars) - 1)]
                body = b_ = bars[i]
                rng = max(b_["h"] - b_["l"], 1e-9)
                print("ROW,%s,%s,%s,%d,%.2f,%.2f,%.3f,%d,%d,%d,%d,%d,%.1f,%.1f,%.2f,%d,%s,%.4f,%.4f,%.4f,%.4f,%.4f,%d,%.2f,%d,%d,%d" % (
                    d, c, e["verdict"], e["score"], I["pct"], I["vol_ratio"], (b_["h"] - b_["c"]) / rng, I["lu_streak"], I["limit_up"], I["touched_lu"],
                    I["new_ath"], I["new_high_250"], I["ret5"], I["ret10"], (b_["c"] / I["ma20"] - 1) * 100 if I["ma20"] else 0, I["lu_20"], state,
                    nb["o"] / b_["c"], nb["h"] / b_["c"], nb["l"] / b_["c"], nb["c"] / b_["c"], n2["c"] / b_["c"], is_limit_down(b_["c"], nb),
                    b_["c"], I["left_mountain"], bool(I["just_under_lvl"]), I["lu_opened"]) + ",%.4f,%.4f,%.4f,%s" % (n2["o"] / b_["c"], n2["h"] / b_["c"], n2["l"] / b_["c"], "1" if i + 2 < len(bars) else "0")
                      + ",%s,%d,%d,%.2f" % (INDM.get(c, "NA"), ist.get(INDM.get(c), [0])[0], ist.get(INDM.get(c), [0, 0])[1], (ist[INDM[c]][2] / ist[INDM[c]][0]) if INDM.get(c) in ist else 0)
                      + ",%.4f,%.4f,%.4f,%d" % (b_["o"] / b_["c"], b_["l"] / b_["c"], b_["h"] / b_["c"], b_["v"]), flush=True)
            if e["verdict"] == "買進候選":
                cands.setdefault(c, []).append((c, i))
                rows.append((d, c, name, e["score"], round(r1, 1), round(h1, 1), round(r5, 1), lu1, state))
    if os.environ.get("SUS_EXTRA") == "1":
        research_extra(data, alld, test_days)
    if os.environ.get("SUS_SWING") == "1":
        research_swing(data, alld, test_days, states, cands)
    short_rows = None; short_out = {}
    if os.environ.get("SUS_SHORT", "1") == "1" or os.environ.get("SUS_OPT") == "1":
        try:
            short_out, short_rows = research_short(data, test_days, states, tw, disp_on)
        except Exception as ex:
            log("⚠ 做空研究失敗：%s" % traceback.format_exc()[-300:])
    write_ok = os.environ.get("SUS_OPT_WRITE") == "1"
    miss_ = dec_cov["miss"] / max(dec_cov["days"], 1)
    if write_ok and (miss_ > 0.2 or dec_cov["tx_miss"] > len(test_days) * 0.2):
        write_ok = False
        log("⚠ 60 分 K 缺太多（股票日缺 %.0f%%、加權指數缺 %d 天），可能被 Yahoo 擋了：這次不寫入 strategy.json 和 backtest_summary.json" % (miss_ * 100, dec_cov["tx_miss"]))
    if write_ok and len(data) < BT_MIN_UNIVERSE:
        write_ok = False
        log("⚠ 股票池只有 %d 檔（平常約 2000 檔，可能是當天行情只抓到一部分）：這次不寫入 strategy.json 和 backtest_summary.json" % len(data))
    if write_ok and (not d0_ or not surv_ok or any(str(gone_src.get(c, "失敗")).startswith("失敗") for c in gone if c not in data)):
        write_ok = False
        log("⚠ 下市或停止交易的股票沒有完整納入（掛牌清單或歷史資料抓不到）：這次不寫入 strategy.json 和 backtest_summary.json")
    if os.environ.get("SUS_OPT") == "1":
        try:
            optimize_strategy(opt_samples, test_days, write_ok, short_rows=short_rows)
        except Exception:
            log("⚠ 自動優化失敗：%s" % traceback.format_exc()[-400:])
    try:
        adj_compare_report(cmpA, adj_days, opt_samples, opt_samples_old, test_days, alld, WF)
    except Exception:
        log("⚠ 價格口徑對照失敗：%s" % traceback.format_exc()[-400:])
    etf_adj = None
    if WF or UNSEAL:
        try:
            etf_adj = fetch_0050_adj(RNG if WF else "2y")
        except Exception as ex_:
            log("⚠ 0050 還原收盤抓不到：%s" % str(ex_)[:80])
    if WF:
        try:
            run_walkforward_report(opt_samples, px_samples, test_days, alld, etf_adj, dec_cov)
        except Exception:
            log("⚠ 滾動驗證失敗：%s" % traceback.format_exc()[-600:])
    if UNSEAL:
        try:
            holdout_report(opt_samples, hold_samples, test_days, hold_days, alld, etf_adj)
        except Exception:
            log("⚠ 封存期驗收報告失敗：%s" % traceback.format_exc()[-600:])
    log("")
    log("回測期間 %s ~ %s（%d 天），隔天＝下一個交易日" % (test_days[0], test_days[-1], len(test_days)))
    log("分類 | 檔次 | 隔天收紅 | 隔天盤中曾漲6% | 隔天收漲6%以上 | 隔天漲停 | 隔天跌停 | 隔天平均 | 5天平均")
    for k in ("買進候選", "觀察", "不符合", "避開"):
        st = stats.get(k)
        if not st or not st["n"]: continue
        n = st["n"]
        log("%s | %d | %.0f%% | %.0f%% | %.0f%% | %.0f%% | %.0f%% | %+.2f%% | %+.2f%%" % (k, n, st["up"] * 100 / n, st["h6"] * 100 / n, st["c6"] * 100 / n,
            st["lu"] * 100 / n, st["ld"] * 100 / n, st["r1"] / n, st["r5"] / n))
    log("")
    pct_ = lambda a, b: a * 100.0 / b if b else 0.0
    log("模擬交易（已扣成本：手續費 %.4f%%、每筆最低 %d 元、證交稅 %.1f%%、每邊滑價 %.1f%%；部位多頭 %d 元→來回 %.2f%%、震盪 %d 元→%.2f%%）：" % (
        FEE_RATE * 100, FEE_MIN, TAX * 100, SLIP * 100, SAT_POS["多頭"], trade_cost(SAT_POS["多頭"]) * 100, SAT_POS["震盪"], trade_cost(SAT_POS["震盪"]) * 100))
    log("  隔天停利：開盤超過停利價用開盤價；盤中最高要超過停利價一檔才算成交，否則收盤賣")
    log("  停利和模擬單一樣用本週機制（data/strategy.json %s）：%s；空頭日用多頭的" % (STRAT.get("updated") or "沒有檔案、用預設",
        "、".join("%s +%d%%" % (st_, round(policy_tp(st_) * 100)) for st_ in ("多頭", "震盪"))))
    log("  A 尾盤＝%d:00 盤中資料選股、13:25 用漲停價掛買，隔天停利或收盤賣。收盤鎖漲停的假設買得到（只排除一字漲停）；"
        "「確定買得到」＝只算收盤沒鎖漲停、以收盤價成交的" % DEC_HOUR)
    log("  B 收盤後＝收盤後清單、隔天開盤買、第三天停利或收盤賣（隔天一字漲停買不到）；一字跌停賣不掉的都順延到能賣的那天開盤賣")
    log("  13:00 盤中資料涵蓋：%d 個股票日缺 60 分 K（共 %d）、%d 天加權指數缺 60 分 K；下市股用日K近似 %d 個股票日" % (
        dec_cov["miss"], dec_cov["days"], dec_cov["tx_miss"], dec_cov["proxy"]))
    log("  倖存者偏差：股票池含期間下市或停止交易 %d 檔（Yahoo %d、交易所日K %d）" % (
        sum(1 for c in gone if c in data), sum(1 for v in gone_src.values() if v == "Yahoo"), sum(1 for v in gone_src.values() if v == "交易所")))
    log("    有盤中資料的（算在上面主統計裡）：A 買進候選 %d 次、成交 %d 筆 勝率 %.0f%% 平均 %+.2f%%" % (
        goneA["n"], goneA["na"], pct_(goneA["w"], goneA["na"]), goneA["r"] / max(goneA["na"], 1)))
    log("    只有日K的（用收盤近似 13:00，帶偷看，只列參考、沒算進主統計和每週優化）：A 買進候選 %d 次、成交 %d 筆 勝率 %.0f%% 平均 %+.2f%%" % (
        goneA["pn"], goneA["pna"], pct_(goneA["pw"], goneA["pna"]), goneA["pr"] / max(goneA["pna"], 1)))
    log("    買了之後一直賣不掉到資料結束（沒算進報酬）%d 筆；下市或停止交易前最後一天漲 5%% 以上、沒有隔天可結算的 %d 次%s" % (
        goneA["unsold"], len(goneA["last"]), ("：" + "、".join(goneA["last"])) if goneA["last"] else ""))
    for k in ("買進候選", "觀察"):
        sa = statsA.get(k) or {}
        if sa.get("n"):
            log("%s（13:00 判定）A | %d 檔、收盤鎖漲停 %d 檔 | 假設買得到 %d 筆 勝率 %.0f%% 平均 %+.2f%% | 確定買得到 %d 筆 勝率 %.0f%% 平均 %+.2f%%" % (
                k, sa["n"], sa["nq"], sa["na"], pct_(sa["wc"], sa["na"]), sa["rc"] / max(sa["na"], 1), sa["ns"], pct_(sa["ws"], sa["ns"]), sa["rs"] / max(sa["ns"], 1)))
        st = stats.get(k) or {}
        if st.get("n"):
            log("%s（收盤後判定）B | 成交 %d 筆 勝率 %.0f%% 平均 %+.2f%%" % (k, st["nbb"], pct_(st["wo"], st["nbb"]), st["ro"] / max(st["nbb"], 1)))
    log("買進候選：A 收盤鎖漲停 %d（其中一字漲停、確定買不到 %d）、A 賣不掉順延 %d、B 買不到 %d、B 賣不掉順延 %d" % (
        locked["A_queue"], locked["A_buy"], locked["A_sell"], locked["B_buy"], locked["B_sell"]))
    log("回測中處於處置期的樣本 %d 筆" % dispn)
    for k_ in ("多頭", "震盪", "空頭"):
        g_ = regime.get(k_)
        if g_ and g_["n"]:
            log("大盤%s（不看大盤濾網的候選）A：%d 筆 勝率 %.0f%% 平均 %+.2f%% 隔天跌停 %.0f%%｜確定買得到 %d 筆 勝率 %.0f%% 平均 %+.2f%%" % (
                k_, g_["n"], g_["w"] * 100 / g_["n"], g_["r"] / g_["n"], g_["ld"] * 100 / g_["n"], g_["ns"], pct_(g_["ws"], g_["ns"]), g_["rs"] / max(g_["ns"], 1)))
    log("==== SELLCONS 對照：隔天收盤鎖跌停的改成賣不掉、順延隔天開盤賣（主統計假設賣得掉）====")
    for k_ in ("多頭", "震盪"):
        for lab_, rs_ in (("假設買得到", [x for x in consA if x[2] == k_]), ("確定買得到", [x for x in consA if x[2] == k_ and x[5]])):
            if rs_:
                n_ = len(rs_)
                log("SELLCONS %s %s：%d 筆，受影響 %d 筆｜原算法 勝率 %.1f%% 平均 %+.2f%%｜保守賣法 勝率 %.1f%% 平均 %+.2f%%" % (
                    k_, lab_, n_, sum(x[6] for x in rs_), sum(x[3] > 0 for x in rs_) * 100 / n_, sum(x[3] for x in rs_) / n_,
                    sum(x[4] > 0 for x in rs_) * 100 / n_, sum(x[4] for x in rs_) / n_))
    log("SURE_R " + " ".join("%s:%.2f" % (x[2], x[3]) for x in consA if x[5]))
    from collections import Counter
    sc_ = Counter(states[d] for d in test_days if d in states)
    log("大盤狀態天數（%d 天）：多頭 %d、震盪 %d、空頭 %d" % (len(test_days), sc_.get("多頭", 0), sc_.get("震盪", 0), sc_.get("空頭", 0)))
    cs = stats.get("買進候選") or {}
    ca = statsA.get("買進候選") or {}
    summ = dict(period=[str(test_days[0]), str(test_days[-1])], days=len(test_days), universe=len(data),
                # n/na/wa/ra/lda＝尾盤 A（13:00 盤中選股，收盤鎖漲停的假設買得到）；ns/ws/rs＝只算確定買得到的；nb/wb/rb＝收盤後清單隔天開盤買 B
                cand=dict(n=ca.get("n", 0), na=ca.get("na", 0), wa=round(pct_(ca.get("wc", 0), ca.get("na", 0)), 1),
                          ra=round(ca.get("rc", 0) / max(ca.get("na", 0), 1), 2), lda=round(pct_(ca.get("lda", 0), ca.get("na", 0)), 1),
                          nq=ca.get("nq", 0), ns=ca.get("ns", 0), ws=round(pct_(ca.get("ws", 0), ca.get("ns", 0)), 1),
                          rs=round(ca.get("rs", 0) / max(ca.get("ns", 0), 1), 2),
                          nb=cs.get("nbb", 0), wb=round(pct_(cs.get("wo", 0), cs.get("nbb", 0)), 1), rb=round(cs.get("ro", 0) / max(cs.get("nbb", 0), 1), 2)),
                select="%02d:00" % DEC_HOUR, dec_cover=dec_cov,
                tp={st_: policy_tp(st_) for st_ in ("多頭", "震盪")}, tp_src=STRAT.get("updated") or "default", made=tw_now().strftime("%Y-%m-%d"),
                delisted=dict(n=sum(1 for c in gone if c in data), found=len(gone), cand=goneA["n"], na=goneA["na"],
                              w=round(pct_(goneA["w"], goneA["na"]), 1), r=round(goneA["r"] / max(goneA["na"], 1), 2),
                              proxy_cand=goneA["pn"], proxy_na=goneA["pna"], unsold=goneA["unsold"], last=goneA["last"]),
                locked=locked, disp_records=len(drecs), disp_samples=dispn, state_days=dict(sc_), old_rules=OLD_RULES,
                regime={k_: dict(n=g_["n"], w=round(g_["w"] * 100 / g_["n"], 1), r=round(g_["r"] / g_["n"], 2), ld=round(g_["ld"] * 100 / g_["n"], 1),
                                 ns=g_.get("ns", 0), ws=round(pct_(g_.get("ws", 0), g_.get("ns", 0)), 1), rs=round(g_.get("rs", 0) / max(g_.get("ns", 0), 1), 2))
                        for k_, g_ in regime.items() if g_["n"]},
                # S 做空試跑的回測（和模擬單同一套規則與成本），網站說明從這裡帶入
                short_s=dict(rule=S_PAPER_KEY, cost=round(short_cost() * 100, 2), by=short_out.get(S_PAPER_KEY) or {}))
    print("BTJSON " + json.dumps(summ, ensure_ascii=False), flush=True)
    if write_ok:
        with open(os.path.join(HERE, "backtest_summary.json"), "w", encoding="utf-8") as f:
            json.dump(summ, f, ensure_ascii=False, indent=1)
        log("已更新 backtest_summary.json")
    log("")
    log("最近 15 筆買進候選（收盤後清單）：")
    for r in rows[-15:]:
        log("  %s %s %s %d分 → 隔天收 %+.1f%%、盤中最高 %+.1f%%、5天 %+.1f%%%s（大盤%s）" % (r[0], r[1], r[2], r[3], r[4], r[5], r[6], " 漲停" if r[7] else "", r[8]))
    last = [r for r in rows if r[0] == test_days[-1]]
    log("")
    log("%s 選出 → %s 驗證：" % (test_days[-1], alld[alld.index(test_days[-1]) + 1]))
    for r in last:
        log("  %s %s %d分 → 隔天收 %+.1f%%、盤中最高 %+.1f%%%s" % (r[1], r[2], r[3], r[4], r[5], " 漲停" if r[7] else ""))
    if not last:
        log("  （當天沒有買進候選）")

def main():
    global OUT_DIR
    args = [a for a in sys.argv[1:] if a.strip()]
    try:
        if args and args[0] == "--us":
            for sym in ("%5ESOX", "%5EIXIC"):
                bars, _ = _yahoo(sym, "2y", "1d")
                for b in bars:
                    print("US,%s,%s,%.4f,%.4f" % (sym.replace("%5E", ""), b["d"], b["o"], b["c"]))
            return
        if args and args[0] == "--intraday":
            run_intraday(args[1] if len(args) > 1 else "site")
            return
        if args and args[0] == "--backtest":
            global OLD_RULES
            if "old" in args[2:]:
                OLD_RULES = True
                log("（對照組：使用 2026-12-10 以前的大盤扣分）")
            if "noweight" in args[2:]:
                global WEIGHT_SCORE
                WEIGHT_SCORE = False
                log("（對照組：大盤判斷不用 4 大權值股計分）")
            run_backtest(int(args[1]) if len(args) > 1 else 60)
            return
        if args and args[0] == "--site":
            run_site(args[1] if len(args) > 1 else "site")
            return
        if args and args[0] == "--ask":
            try:
                s = input("請輸入股票代號（可多個，用空白隔開），例如 2330 3231：").strip()
            except EOFError:
                s = ""
            args = s.replace(",", " ").split()
            if not args:
                return
            run_query(args)
        elif args:
            run_query(args)
        else:
            run_daily()
    except Exception:
        log("❌ 程式錯誤：\n" + traceback.format_exc())
        os.makedirs(OUT_DIR, exist_ok=True)
        with open(os.path.join(OUT_DIR, "錯誤紀錄.txt"), "w", encoding="utf-8") as f:
            f.write("\n".join(LOG))
        if args and args[0] in ("--site", "--intraday"):
            # 網站版出錯就讓 workflow 失敗，不要把不完整的網站部署上去（Pages 會保留上一版）
            sys.exit(1)
    finally:
        try:
            os.makedirs(OUT_DIR, exist_ok=True)
            with open(os.path.join(OUT_DIR, "最近一次執行紀錄.txt"), "w", encoding="utf-8") as f:
                f.write("\n".join(LOG))
        except Exception:
            pass

if __name__ == "__main__":
    main()

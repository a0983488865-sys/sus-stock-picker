# -*- coding: utf-8 -*-
"""波段研究（claude/swing-alpha-1223）第一關：抓證交所／櫃買「每日全市場收盤行情」原始資料。

為什麼這樣抓：
- 每天一份全市場行情＝當天真的有掛牌、有報價的所有股票，包含之後下市的（沒有倖存者偏差）。
- 每列都有「漲跌價差」，收盤 − 漲跌 = 當天的參考價（開盤競價基準）。參考價 ≠ 前一天收盤，就代表那天有
  除權息、減資、分割（面額變更）；還原因子＝前收／參考價，不需要另外猜事件。
- 另外抓官方的除權息、減資、面額變更公告表，用來交叉驗證，並補「X 不比價」那幾天。

禮貌：每個網站至少間隔 PACE 秒才送下一個請求（證交所公告超過 5 秒 3 次會封鎖），失敗時退避重試。

用法（GitHub Actions 上跑）：
  python tools/swing_fetch.py --year 2015          抓 2015 年，寫 research/swing/raw/2015.jsonl.gz 和 events_2015.json
  python tools/swing_fetch.py --year 2015 --force  已有檔案也重抓
"""
import os, sys, re, json, gzip, time, datetime, argparse, urllib.request
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RAW = os.path.join(HERE, "research", "swing", "raw")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
PACE = 4.0
_last = {}
POOL = ThreadPoolExecutor(max_workers=2)


def log(*a):
    print(*a, flush=True)


def get(url, host, tries=6, timeout=20, backoff=10):   # timeout 是「多久沒收到資料」：傳到一半卡住就早點重來
    err = None
    for i in range(tries):
        w = _last.get(host, 0) + PACE - time.time()
        if w > 0:
            time.sleep(w)
        _last[host] = time.time()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json,*/*"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
            return json.loads(raw.decode("utf-8-sig", errors="replace").strip())
        except Exception as e:
            err = e
            time.sleep((2, 10, 30, 60, 120)[min(i, 4)] * backoff / 10)   # 退避：2、10、30、60、120 秒（回應被截斷多半重試一次就好）
    raise RuntimeError("讀取失敗 %s：%s" % (url, err))


def num(x):
    if x is None:
        return None
    s = re.sub(r"<[^>]+>", "", str(x)).replace(",", "").replace(" ", "").strip()
    try:
        return float(s)
    except ValueError:
        return None


def keep(code):
    return code == "0050" or bool(re.match(r"^[1-9]\d{3}$", code))


def twse_day(d):
    j = get("https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date=%s&type=ALLBUT0999&response=json" % d.strftime("%Y%m%d"), "twse")
    if j.get("stat") not in (None, "OK"):
        return None, {}
    rows, names = [], {}
    for t in j.get("tables") or []:
        f = t.get("fields") or []
        if not f or f[0] != "證券代號":
            continue
        for r in t.get("data") or []:
            code = str(r[0]).strip()
            if not keep(code):
                continue
            names[code] = str(r[1]).strip()
            o, h, l, c = num(r[5]), num(r[6]), num(r[7]), num(r[8])
            sign = re.sub(r"<[^>]+>", "", str(r[9])).strip()
            chg = num(r[10])
            ref = None
            if c is not None and chg is not None and sign in ("+", "-", ""):
                ref = round(c - chg if sign == "+" else c + chg if sign == "-" else c, 4)
            rows.append([code, o, h, l, c, int(num(r[2]) or 0), ref, "X" if sign == "X" else ""])
    if not rows:
        return None, {}
    return rows, names


def tpex_day(d):
    j = get("https://www.tpex.org.tw/www/zh-tw/afterTrading/otc?date=%s&type=EW&response=json" % d.strftime("%Y/%m/%d"), "tpex")
    rows, names = [], {}
    for t in j.get("tables") or []:
        f = [x.strip() for x in (t.get("fields") or [])]
        if not f or f[0] != "代號":
            continue
        ix = {k: f.index(k) for k in ("收盤", "漲跌", "開盤", "最高", "最低", "成交股數", "次日漲停價", "次日跌停價") if k in f}
        for r in t.get("data") or []:
            code = str(r[0]).strip()
            if not keep(code):
                continue
            names[code] = str(r[1]).strip()
            c = num(r[ix["收盤"]]); o = num(r[ix["開盤"]]); h = num(r[ix["最高"]]); l = num(r[ix["最低"]])
            raw = str(r[ix["漲跌"]]).replace(" ", "").strip()
            chg = num(raw.replace("+", "").replace("-", "")) if re.match(r"^[+\-]?\d", raw) else None
            ref = None
            if c is not None and chg is not None:
                ref = round(c - chg if raw.startswith("+") else c + chg if raw.startswith("-") else c, 4)
            flag = "" if ref is not None or c is None else "X"
            # 櫃買的「次日漲停價／跌停價」已經用隔天的參考價（含除權息）算，用來補事件表缺的日子
            nu = num(r[ix["次日漲停價"]]) if "次日漲停價" in ix else None
            nd = num(r[ix["次日跌停價"]]) if "次日跌停價" in ix else None
            rows.append([code, o, h, l, c, int(num(r[ix["成交股數"]]) or 0), ref, flag, nu, nd])
    return rows, names


def events(y):
    """官方公告：除權息、減資、面額變更（上市＋上櫃）。只用來驗證和補 X 不比價的日子。"""
    out = {}
    a, b = "%d0101" % y, "%d1231" % y
    for key, url in (("tw_div", "https://www.twse.com.tw/rwd/zh/exRight/TWT49U?startDate=%s&endDate=%s&response=json"),
                     ("tw_cut", "https://www.twse.com.tw/rwd/zh/reducation/TWTAUU?startDate=%s&endDate=%s&response=json"),
                     ("tw_par", "https://www.twse.com.tw/rwd/zh/change/TWTB8U?startDate=%s&endDate=%s&response=json")):
        try:
            j = get(url % (a, b), "twse", tries=3, backoff=5)
            out[key] = dict(fields=j.get("fields"), data=j.get("data") or [])
        except Exception as e:
            out[key] = dict(error=str(e)[:200])
    for key, path in (("two_div", "exDailyQ"), ("two_cut", "revivt")):
        rows, fields, errs = [], None, []
        for q0, q1 in (("01/01", "03/31"), ("04/01", "06/30"), ("07/01", "09/30"), ("10/01", "12/31")):
            try:
                j = get("https://www.tpex.org.tw/www/zh-tw/bulletin/%s?startDate=%d/%s&endDate=%d/%s&response=json" % (path, y, q0, y, q1), "tpex", tries=3, backoff=5)
                for t in j.get("tables") or []:
                    fields = t.get("fields") or fields
                    rows += [[re.sub(r"<table>.*", "", str(x)) for x in r] for r in (t.get("data") or [])]
            except Exception as e:
                errs.append(str(e)[:200])
        out[key] = dict(fields=fields, data=rows, errors=errs)
    return out


def fetch_year(y, force=False):
    os.makedirs(RAW, exist_ok=True)
    fn = os.path.join(RAW, "%d.jsonl.gz" % y)
    if os.path.exists(fn) and not force:
        log("%d 已有，略過（--force 重抓）" % y)
        return
    t0 = time.time()
    d, end = datetime.date(y, 1, 1), min(datetime.date(y, 12, 31), datetime.date.today() - datetime.timedelta(days=1))
    lines, names, days, miss = [], {}, 0, []
    part = os.path.join(RAW, "%d.part.json.gz" % y)
    budget = float(os.environ.get("SWING_BUDGET_MIN", "0")) * 60

    def save_part(last):
        with gzip.open(part + ".tmp", "wt", encoding="utf-8") as f:
            json.dump(dict(last=last.isoformat(), lines=lines, names=names, miss=miss, days=days), f, ensure_ascii=False)
        os.replace(part + ".tmp", part)
    if os.path.exists(part):                    # 上次沒抓完：接著抓
        with gzip.open(part, "rt", encoding="utf-8") as f:
            pj = json.load(f)
        lines, names, miss, days = pj["lines"], pj["names"], pj["miss"], pj["days"]
        d = datetime.date.fromisoformat(pj["last"]) + datetime.timedelta(days=1)
        log("%d 接著上次抓：已有 %d 天，從 %s 開始" % (y, days, d))
    while d <= end:
        if budget and time.time() - t0 > budget:
            save_part(d - datetime.timedelta(days=1))
            log("%d 超過時間預算，先存到 %s，下次接著抓" % (y, d - datetime.timedelta(days=1)))
            sys.exit(3)
        if d.day in (10, 20) or d == end:
            save_part(d - datetime.timedelta(days=1))
        if d.weekday() == 5:
            # 週六：以前有補班交易日（例如 2007-03-03），先問證交所，有資料才抓櫃買
            try:
                tw, n1 = twse_day(d)
            except Exception as e:
                tw, n1 = None, {}
                miss.append((d.isoformat(), "TW", str(e)[:120]))
            if tw:
                try:
                    two, n2 = tpex_day(d)
                except Exception as e:
                    two, n2 = None, {}
                    miss.append((d.isoformat(), "TWO", str(e)[:120]))
                names.update(n1); names.update(n2)
                lines.append(json.dumps(dict(d=d.isoformat(), TW=tw, TWO=two), ensure_ascii=False, separators=(",", ":")))
                days += 1
                log("  %s 週六有交易（補班日）" % d)
        elif d.weekday() < 5:
            # 兩個網站同時抓（各自仍然每 PACE 秒最多一次）
            f1, f2 = POOL.submit(twse_day, d), POOL.submit(tpex_day, d)
            try:
                tw, n1 = f1.result()
            except Exception as e:
                tw, n1 = None, {}
                miss.append((d.isoformat(), "TW", str(e)[:120]))
            try:
                two, n2 = f2.result()
            except Exception as e:
                two, n2 = None, {}
                if tw:
                    miss.append((d.isoformat(), "TWO", str(e)[:120]))
            if tw:
                names.update(n1); names.update(n2)
                lines.append(json.dumps(dict(d=d.isoformat(), TW=tw, TWO=two), ensure_ascii=False, separators=(",", ":")))
                days += 1
                if days % 20 == 0:
                    log("  %s：%d 天（上市 %d、上櫃 %s 檔；%.0f 秒）" % (d, days, len(tw), len(two) if two is not None else "缺", time.time() - t0))
        d += datetime.timedelta(days=1)
    log("%d 行情完成：%d 天（%.0f 秒），開始抓事件公告" % (y, days, time.time() - t0))
    ev = events(y)
    tmp = fn + ".tmp"
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        for ln in lines:
            f.write(ln + "\n")
        f.write(json.dumps(dict(names=names, missing=miss, fetched=datetime.datetime.utcnow().isoformat() + "Z"), ensure_ascii=False) + "\n")
    os.replace(tmp, fn)
    with open(os.path.join(RAW, "events_%d.json" % y), "w", encoding="utf-8") as f:
        json.dump(ev, f, ensure_ascii=False)
    if os.path.exists(part):
        os.remove(part)
    log("%d 完成：%d 個交易日、缺 %d 份（%.0f 秒）；事件表 %s" % (y, days, len(miss), time.time() - t0,
        {k: len(v.get("data") or []) for k, v in ev.items()}))
    for m in miss[:20]:
        log("  缺：", m)


def refresh_tpex(y, sat=True):
    """修補舊程式抓的年份：(1) 補週六補班交易日；(2) 櫃買列沒有次日漲跌停價欄位的日子重抓櫃買"""
    fn = os.path.join(RAW, "%d.jsonl.gz" % y)
    with gzip.open(fn, "rt", encoding="utf-8") as f:
        lines = [json.loads(x) for x in f]
    tail = lines.pop()
    have = {j["d"] for j in lines}
    d, end = datetime.date(y, 1, 1), min(datetime.date(y, 12, 31), datetime.date.today() - datetime.timedelta(days=1))
    while d <= end:
        if sat and d.weekday() == 5 and d.isoformat() not in have:
            try:
                tw, n1 = twse_day(d)
            except Exception as e:
                tw, n1 = None, {}
                tail.setdefault("missing", []).append((d.isoformat(), "TW", str(e)[:120]))
            if tw:
                tail["names"].update(n1)
                lines.append(dict(d=d.isoformat(), TW=tw, TWO=[[0]]))     # 櫃買下面重抓
                log("  %s 週六有交易（補班日）" % d)
        d += datetime.timedelta(days=1)
    changed = len(lines) != len(have)
    lines.sort(key=lambda j: j["d"])
    lines.append(tail)
    t0 = time.time()
    for k, j in enumerate(lines):
        if "d" not in j:
            continue
        if j.get("TWO") and (y >= 2011 or all(len(r) >= 10 for r in j["TWO"])):
            continue          # 2011 起櫃買除權息公告完整，不需要為了次日漲跌停價重抓；只補抓失敗的日子
        changed = True
        try:
            two, n2 = tpex_day(datetime.date.fromisoformat(j["d"]))
            j["TWO"] = two
            tail["names"].update(n2)
        except Exception as e:
            tail.setdefault("missing", []).append((j["d"], "TWO", str(e)[:120]))
        if k % 40 == 0:
            log("  %s（%.0f 秒）" % (j["d"], time.time() - t0))
    if not changed:
        log("%d 不用修補" % y)
        return
    tmp = fn + ".tmp"
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        for j in lines:
            f.write(json.dumps(j, ensure_ascii=False, separators=(",", ":")) + "\n")
    os.replace(tmp, fn)
    log("%d 修補完成（週六補班日、櫃買次日漲跌停價）" % y)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--year", type=int, required=True)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--tpex-only", action="store_true")
    ap.add_argument("--no-sat", action="store_true")
    a = ap.parse_args()
    if a.tpex_only:
        refresh_tpex(a.year, sat=not a.no_sat)
    else:
        fetch_year(a.year, a.force)

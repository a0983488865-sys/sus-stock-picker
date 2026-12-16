"""大盤轉折研究用資料：加權指數日K（Yahoo）、每日成交金額（證交所 FMTQIK）、
每週融資餘額（證交所 MI_MARGN）、每月三大法人買賣超（BFI82U）。存到 research/turn_data.json，可續抓。"""
import datetime, json, os, sys, time, urllib.request

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(HERE, "research", "turn_data.json")
UA = "Mozilla/5.0 (research)"
START = datetime.date(2013, 1, 1) if not os.environ.get("TURN_QUICK") else datetime.date.today().replace(day=1) - datetime.timedelta(days=40)
TODAY = datetime.date.today()
BUDGET = float(os.environ.get("TURN_BUDGET", "4800"))   # 秒
T0 = time.time()

def get(url, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8-sig", errors="replace"))
        except Exception as e:
            last = e; time.sleep(3 * (i + 1))
    raise RuntimeError("%s : %s" % (url, last))

def num(x):
    try:
        return float(str(x).replace(",", "").strip())
    except Exception:
        return None

def roc(s):
    y, m, d = str(s).strip().split("/")
    return datetime.date(int(y) + 1911, int(m), int(d)).isoformat()

def load():
    if os.path.exists(OUT):
        return json.load(open(OUT, encoding="utf-8"))
    return dict(twii={}, turnover={}, margin={}, inst={}, margin_miss=[])

def save(D):
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(D, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, sort_keys=True)

def months():
    d = datetime.date(START.year, START.month, 1)
    while d <= TODAY:
        yield d
        d = datetime.date(d.year + (d.month == 12), d.month % 12 + 1, 1)

def main():
    D = load()
    # 1) 加權指數
    p1 = int(datetime.datetime(START.year, START.month, START.day).timestamp()) - 86400 * 5
    j = get("https://query1.finance.yahoo.com/v8/finance/chart/%5ETWII?period1=" + str(p1) + "&period2=" + str(int(time.time())) + "&interval=1d")
    r = j["chart"]["result"][0]; q = r["indicators"]["quote"][0]
    tz = datetime.timezone(datetime.timedelta(hours=8))
    for i, t in enumerate(r["timestamp"]):
        c = q["close"][i]
        if c is None:
            continue
        d = datetime.datetime.fromtimestamp(t, tz=tz).date()
        if d >= START:
            D["twii"][d.isoformat()] = [q["open"][i], q["high"][i], q["low"][i], c]
    print("TWII", len(D["twii"]), flush=True)
    # 2) 每日成交金額（月檔）
    for m in months():
        key = m.strftime("%Y%m")
        if any(k.startswith(m.strftime("%Y-%m")) for k in D["turnover"]) and m.strftime("%Y%m") != TODAY.strftime("%Y%m"):
            continue
        try:
            j = get("https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK?date=%s01&response=json" % key)
            for row in j.get("data") or []:
                D["turnover"][roc(row[0])] = num(row[2]); D.setdefault("idx", {})[roc(row[0])] = num(row[4])
        except Exception as e:
            print("FMTQIK fail", key, e, flush=True)
        time.sleep(2.2)
    print("TURNOVER", len(D["turnover"]), flush=True); save(D)
    # 3) 三大法人：試幾種格式（月 → 週）
    if os.environ.get("TURN_QUICK"):
        for u in ("type=month&monthDate=%s01", "type=month&dayDate=%s15", "type=week&weekDate=%s15", "type=day&dayDate=%s15"):
            try:
                j = get("https://www.twse.com.tw/rwd/zh/fund/BFI82U?" + (u % TODAY.strftime("%Y%m")) + "&response=json", tries=1)
                print("INSTPROBE", u, j.get("stat"), j.get("title"), (j.get("data") or [])[-2:], flush=True)
            except Exception as e:
                print("INSTPROBE", u, "fail", e, flush=True)
            time.sleep(2.2)
    for m in months():
        key = m.strftime("%Y%m")
        if key in D["inst"] and key != TODAY.strftime("%Y%m"):
            continue
        try:
            j = get("https://www.twse.com.tw/rwd/zh/fund/BFI82U?type=month&monthDate=%s01&response=json" % key, tries=2)
            rows = j.get("data") or []
            if rows:
                D["inst"][key] = {str(r_[0]).strip(): num(r_[3]) for r_ in rows}
        except Exception as e:
            print("BFI82U fail", key, str(e)[:80], flush=True)
        time.sleep(2.2)
    print("INST", len(D["inst"]), flush=True); save(D)
    # 4) 融資餘額：每週五（休市往前找），用成交金額表的交易日
    days = sorted(D["turnover"])
    weeks = {}
    for d in days:
        dd = datetime.date.fromisoformat(d)
        weeks[dd.isocalendar()[:2]] = d      # 每週最後一個交易日
    todo = [d for d in sorted(weeks.values()) if d not in D["margin"] and d not in D["margin_miss"]]
    print("MARGIN todo", len(todo), flush=True)
    for n, d in enumerate(todo):
        if time.time() - T0 > BUDGET:
            print("budget reached", flush=True); break
        try:
            j = get("https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?date=%s&selectType=MS&response=json" % d.replace("-", ""))
            val = None
            tabs = j.get("tables") or [j]
            for t in tabs:
                for row in (t.get("data") or []):
                    if row and "融資金額" in str(row[0]):
                        val = num(row[5]); break
                if val:
                    break
            if val:
                D["margin"][d] = val
            else:
                D["margin_miss"].append(d)
        except Exception as e:
            print("MARGIN fail", d, e, flush=True)
        time.sleep(2.2)
        if n % 50 == 0:
            save(D); print("margin", n, d, D["margin"].get(d), flush=True)
    save(D)
    if os.environ.get("TURN_QUICK"):
        print("SAMPLE twii", sorted(D["twii"].items())[:2], len(D["twii"])); print("SAMPLE turnover", sorted(D["turnover"].items())[-3:]); print("SAMPLE inst", list(D["inst"].items())[-1:]); print("SAMPLE margin", sorted(D["margin"].items())[-3:], D["margin_miss"][-3:])
        os.remove(OUT)
    print("DONE twii=%d turnover=%d inst=%d margin=%d miss=%d" % (len(D["twii"]), len(D["turnover"]), len(D["inst"]), len(D["margin"]), len(D["margin_miss"])), flush=True)

if __name__ == "__main__":
    main()

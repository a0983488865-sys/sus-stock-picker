# -*- coding: utf-8 -*-
"""網站內容檢查：打開網站後，看數字有沒有互相矛盾（12/24 新增；原本只檢查打不打得開、日期對不對）。
bad＝數字錯或互相矛盾，要修；warn＝外部資料缺漏之類，要知道但不算壞掉。只讀，不改任何資料。
用法：python tools/content_check.py"""
import html, json, re, time, urllib.request

BASE = "https://a0983488865-sys.github.io/sus-stock-picker/"
TWSE = "https://openapi.twse.com.tw/v1/exchangeReport/FMTQIK"
PAPER_KEY = {"A": "summaryA", "AR": "summaryAR", "B": "summary", "C": "summaryC", "T": "summaryT", "S": "summaryS"}

def _get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8-sig", "replace")

def _text(page):
    page = re.sub(r"<(script|style).*?</\1>", " ", page, flags=re.S)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", page)))

def check_index(text, twse):
    """網站的加權指數和漲跌幅，和證交所官方的收盤、漲跌點數比（12/23 缺一天日K，漲跌幅曾寫成 -5.69%）"""
    m = re.search(r"加權指數 ([\d,.]+) ([+-][\d.]+)%.{0,60}?指數資料日 (\d{4})-(\d\d)-(\d\d)", text)
    if not m:
        return ["找不到加權指數或漲跌幅"], []
    px, pct = float(m.group(1).replace(",", "")), float(m.group(2))
    roc = "%d%s%s" % (int(m.group(3)) - 1911, m.group(4), m.group(5))
    row = next((r for r in twse or [] if r.get("Date") == roc), None)
    if row:
        c, chg = float(row["TAIEX"].replace(",", "")), float(row["Change"].replace(",", ""))
        real = chg / (c - chg) * 100
    else:   # 官方當天資料常隔天才有：用前一個交易日的官方收盤自己算
        old = [r for r in twse or [] if r.get("Date", "") < roc]
        if not old:
            return [], ["證交所指數沒有資料，漲跌幅沒核對"]
        c, real = px, (px / float(old[-1]["TAIEX"].replace(",", "")) - 1) * 100
    bad = []
    if abs(px - c) > 1:
        bad.append("加權指數 %s 和證交所 %s 不同" % (px, c))
    if abs(pct - real) > 0.03:
        bad.append("加權指數漲跌幅 %+.2f%% 和證交所 %+.2f%% 不同" % (pct, real))
    return bad, []

def check_paper(paper, score):
    """模擬單和計分板：同一組的筆數、平均、累積要一樣"""
    bad = []
    for g in score.get("groups") or []:
        a, b = paper.get(PAPER_KEY.get(g["mode"], "")) or {}, (g.get("ref") if g["mode"] in ("A", "AR", "T") else g.get("main")) or {}
        if (a.get("n") or 0) != (b.get("n") or 0):
            bad.append("%s 組筆數：模擬單 %s、計分板 %s" % (g["mode"], a.get("n"), b.get("n"))); continue
        if not a.get("n"):
            continue
        for k, t in (("avg", "平均"), ("cum", "累積")):
            if a.get(k) is None or b.get(k) is None or abs(a[k] - b[k]) > 0.02:
                bad.append("%s 組%s：模擬單 %s、計分板 %s" % (g["mode"], t, a.get(k), b.get(k)))
    return bad

def check_page(page, text):
    bad, warn = [], []
    for c in re.findall(r"href='#c(\w+)'", page):
        if "id='c%s'" % c not in page:
            bad.append("%s 在名單上卻沒有明細卡" % c)
    m = re.search(r"震盪減量名單（(\d+) 檔）", text)
    n = len(set(re.findall(r"href='#c(\w+)'", page)))
    if m and min(int(m.group(1)), 10) != n:
        bad.append("震盪減量寫 %s 檔，實際列 %d 檔" % (m.group(1), n))
    x = re.search(r"(?<![A-Za-z])(nan|NaN|None|undefined|inf)(?![A-Za-z])", text)
    if x:
        bad.append("頁面出現 %s：%s" % (x.group(1), text[max(0, x.start() - 20):x.end() + 10]))
    # 買不到的單不能寫得像真成績（12/24 巡檢發現兩處沒標）
    if re.search(r"A (尾盤版|震盪減量) \d+ 筆、勝率 \d+%(?!（假設買得到）)", text):
        bad.append("模擬單 A 組的勝率沒標「假設買得到」")
    m = re.search(r"每月成績（.{0,60}", text)
    if m and "假設收盤鎖漲停也買得到" not in m.group(0):
        bad.append("每月成績沒標「假設收盤鎖漲停也買得到」")
    m = re.search(r"今天讀不到：([^。]+)。", text)
    if m:
        warn.append("基本面讀不到：" + m.group(1))
    return bad, warn

def run(base=BASE):
    q = "?t=%d" % time.time()
    page = _get(base + q); text = _text(page)
    bad, warn = check_page(page, text)
    try:
        tw = json.loads(_get(TWSE))
    except Exception as e:
        tw = None; warn.append("證交所指數讀不到：%s" % str(e)[:40])
    b, w = check_index(text, tw)
    bad += b; warn += w
    return bad + check_paper(json.loads(_get(base + "paper.json" + q)), json.loads(_get(base + "scoreboard.json" + q))), warn

if __name__ == "__main__":
    bad, warn = run()
    for w in warn: print("WARN", w)
    print("CONTENT_OK" if not bad else "CONTENT_FAIL " + "；".join(bad))

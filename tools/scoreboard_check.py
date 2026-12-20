# 暫時的驗證腳本（claude/scoreboard-fix）：比較計分板修改前後（0050 含息、C／S 扣滑價）。只讀網站上的 paper.json 和 Yahoo 0050 日K。
import os, sys, copy, json, datetime, importlib.util
HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("m", os.path.join(HERE, "..", "sus_model.py"))
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
led = m.http_json(m.PAGES_URL + "paper.json", tries=3)
asof = datetime.date.fromisoformat(str(led.get("updated") or max(o["d0"] for o in led["orders"]))[:10])
bars = m.daily_upto("0050.TW", "tse_0050.tw", asof, "0050", "2y", adj=True)
print("CHK 0050 bars", len(bars), "with ac", sum(1 for b in bars if b.get("ac")), bars[-1])
old_bars = [{k: v for k, v in b.items() if k != "ac"} for b in bars]
new_led = copy.deepcopy(led)
for o in new_led["orders"]:
    if o["st"] == "closed" and o.get("buy") and o.get("sell"):
        if o.get("mode") == "C": o["ret"] = round((o["sell"] / o["buy"] - 1 - m.swing_cost()) * 100, 2)
        elif o.get("mode") == "S": o["ret"] = round((1 - o["buy"] / o["sell"] - m.short_cost()) * 100, 2)
OLD = m.build_scoreboard(led, {}, {}, old_bars, now="old"); NEW = m.build_scoreboard(new_led, {}, {}, bars, now="new")
def row(g):
    mm, e, r, re_ = g["main"], g.get("etf") or {}, g.get("ref") or {}, g.get("ref_etf") or {}
    return "n=%s avg=%s cum=%s | 0050=%s div=%s vs=%s | ref n=%s cum=%s ref0050=%s" % (mm["n"], mm["avg"], mm["cum"], e.get("ret"), e.get("div"), g.get("vs_etf"), r.get("n"), r.get("cum"), re_.get("ret"))
for go, gn in zip(OLD["groups"], NEW["groups"]):
    print("CHK %s OLD %s" % (go["mode"], row(go))); print("CHK %s NEW %s" % (gn["mode"], row(gn)))
print("CHK etf_all OLD", OLD["etf_all"], "NEW", NEW["etf_all"])
# 長區間驗證：跨過除息日時含息和不含息的差＝配息；和既有 fetch_0050_adj（還原收盤）比對
for d0 in ("2025-12-19", "2026-06-01", "2026-09-01"):
    a, b = m.sb_etf(old_bars, d0, asof), m.sb_etf(bars, d0, asof)
    adj = m.fetch_0050_adj("2y"); ks = sorted(k for k in adj if k <= datetime.date.fromisoformat(d0))
    ref = round((adj[max(k for k in adj if k <= asof)] / adj[ks[-1]] - 1) * 100, 2)
    print("CHK long %s→%s price-only %s  with-div %s  fetch_0050_adj %s" % (d0, asof, a["ret"], b["ret"], ref))
# 除息日：收盤跳空掉、還原價比例改變的日子
for i in range(1, len(bars)):
    r1 = bars[i]["c"] / bars[i - 1]["c"]; r2 = bars[i]["ac"] / bars[i - 1]["ac"] if bars[i].get("ac") and bars[i - 1].get("ac") else r1
    if abs(r2 - r1) > 0.002: print("CHK exdiv", bars[i]["d"], "price %+.2f%%" % ((r1 - 1) * 100), "tr %+.2f%%" % ((r2 - 1) * 100))

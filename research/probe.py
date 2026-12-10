import urllib.request, time
U = ["https://mopsov.twse.com.tw/nas/t21/sii/t21sc03_113_1_0.html",
     "https://mops.twse.com.tw/nas/t21/sii/t21sc03_113_1_0.html",
     "https://mopsov.twse.com.tw/server-java/FileDownLoad?step=9&functionName=show_file2&fileName=t21sc03_113_1.csv&filePath=/t21/sii/",
     "https://mops.twse.com.tw/server-java/FileDownLoad?step=9&functionName=show_file2&fileName=t21sc03_113_1.csv&filePath=/t21/sii/",
     "https://api.finmindtrade.com/api/v4/data?dataset=TaiwanStockMonthRevenue&data_id=2330&start_date=2012-01-01",
     "https://api.finmindtrade.com/api/v4/data?dataset=TaiwanStockMonthRevenue&start_date=2024-02-01&end_date=2024-02-28",
     "https://openapi.twse.com.tw/v1/opendata/t187ap05_L",
     "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O"]
for u in U:
    t = time.time()
    try:
        r = urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"}), timeout=15)
        b = r.read()
        print("OK", r.status, len(b), "%.1fs" % (time.time() - t), u); print("   ", b[:300].decode("utf-8", "ignore").replace("\n", " ")[:300])
    except Exception as e:
        print("FAIL", "%.1fs" % (time.time() - t), u, repr(e)[:200])

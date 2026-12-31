# -*- coding: utf-8 -*-
"""封存驗證期（holdout）：研究和每週優化都不准用的最近一段資料。

規則（2026-12-17 路線圖第 3 步）：
- HOLDOUT_FROM 當天（含）以後的交易日＝封存期。挑參數（optimize_strategy）、研究程式（tools/*.py）、
  回測的主統計都只能用 HOLDOUT_FROM 以前的資料。
- 封存期的成績只在「驗收」時打開：環境變數 SUS_UNSEAL=1，而且不能同時寫入每週機制（SUS_OPT_WRITE=1），
  打開時成績單獨列出（HOLDOUT 開頭的 log 行），不混進主統計、也不拿來挑參數。
- 要把封存線往後移（例如驗收完、決定用新資料重新挑參數），只能改這個檔的 HOLDOUT_FROM 並在
  HOLDOUT_LOG 記一筆原因；tests/test_paper.py 會檢查封存線只能往後移、而且至少留 HOLDOUT_MIN_DAYS 個交易日。

- 例外（2026-12-31 使用者要求自動糾錯）：條件自動糾錯的「實戰檢討」（sus_model.live_rows）會用 2026-12-31 以後新記的模擬單
  決定停用哪個計分條件。這是上線後才發生的結果往前糾錯，不拿來挑參數；但該日以後的封存期就不算完全獨立的驗收，
  停用後的回測改善也屬樣本內，報告時要寫明。驗收和滾動驗證一律不套用停用名單（DISABLED_F 清空）。

為什麼選 2026-07-01（到 2026-12-15 約 113 個交易日，之後每天自動變長）：
- 主數字看「確定買得到」的樣本，240 天回測裡多頭＋震盪只有約 60 筆（約每 4 個交易日 1 筆）。
  封存期要有約 25～30 筆確定買得到的單，Wilson 下界才有一點意義 → 至少約 110 個交易日。
- 13:00 盤中資料（Yahoo 60 分 K）只能回溯約 730 個日曆天（約 480 個交易日）。封存 113 天後，封存線以前
  還有約 370 個交易日的盤中資料，夠每週優化用 240 天挑參數、也夠滾動驗證跑約一年的樣本外。
- 再長（例如 180 天）會讓挑參數只剩 300 天、滾動驗證樣本外不到半年；再短（60 天）確定買得到的只有約 15 筆。
"""
import os, datetime

HOLDOUT_FROM = datetime.date(2026, 7, 1)
HOLDOUT_MIN_DAYS = 60    # 封存期至少要累積這麼多交易日，才可以考慮把封存線往後移
HOLDOUT_LOG = [
    ("2026-12-17", "2026-07-01", "首次設立：每週優化原本用含最近 40 天的 240 天資料挑參數（樣本內），改成封存 2026-07-01 以後"),
]


def unsealed():
    """這次執行是否打開封存期（只限驗收；寫入每週機制時一律不打開）"""
    return os.environ.get("SUS_UNSEAL") == "1" and os.environ.get("SUS_OPT_WRITE") != "1"


def _d(x):
    if isinstance(x, datetime.datetime):
        return x.date()
    if isinstance(x, datetime.date):
        return x
    return datetime.date.fromisoformat(str(x)[:10])


def is_sealed(d):
    """d 這天在封存期裡嗎"""
    return _d(d) >= HOLDOUT_FROM


def before_holdout(items, key=None):
    """只留封存期以前的（key 取出日期；預設 item 本身就是日期，或 dict 的 'd'）"""
    def k(x):
        if key:
            return key(x)
        return x["d"] if isinstance(x, dict) else x
    return [x for x in items if not is_sealed(k(x))]


def assert_no_holdout(items, what="資料", key=None):
    """挑參數前的防呆：有任何一筆在封存期就直接停下來"""
    bad = [x for x in items if is_sealed((key(x) if key else (x["d"] if isinstance(x, dict) else x)))]
    if bad:
        raise RuntimeError("%s 有 %d 筆在封存期（%s 以後），挑參數不准用" % (what, len(bad), HOLDOUT_FROM))

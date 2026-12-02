import unittest
from unittest.mock import patch

import pandas as pd

from routes import sector


class SectorVolumeEvidenceTests(unittest.TestCase):
    def test_preexisting_daily_fetch_compares_each_sector_to_its_own_prior_observations(self):
        codes = ["881111.TI", "882222.TI"]
        dates = ["20261118", "20261119", "20261120", "20261123", "20261124", "20261125", "20261126"]
        # 不计最老的一条，也不把最新日计入基准；故意按从早到晚给接口数据。
        vols = [[999, 20, 40, 60, 80, 100, 120], [13, 80, 80, 80, 80, 80, 40]]
        rows = [{"ts_code": code, "trade_date": day, "vol": vol, "close": 12, "pct_change": 0}
                for code, series in zip(codes, vols) for day, vol in zip(dates, series)]
        with patch.object(sector, "pro") as pro, patch.object(sector, "get_index_market_data", return_value={}):
            pro.ths_index.return_value = pd.DataFrame([{"ts_code": c, "name": c} for c in codes])
            pro.ths_daily.return_value = pd.DataFrame(rows)
            pro.moneyflow_hsgt.return_value = pro.ths_member.return_value = pd.DataFrame()
            data = sector.build_sector_prompt_data()
            prompt = sector.build_sector_ai_prompt(data)
            pro.ths_daily.assert_called_once()
        ratios = {s["ts_code"]: s["volume_ratio_1d_prev5"] for s in data["sector_perf_all"]}
        self.assertEqual(ratios, {codes[0]: 2, codes[1]: 0.5})
        for token in ("20261126", "此前5条日线均量", "2.00倍", "0.50倍"):
            self.assertIn(token, prompt)

    def test_invalid_or_short_volume_window_does_not_fabricate_a_ratio(self):
        rows = [{"vol": 5.0, "trade_date": f"202611{day:02d}"} for day in (10, 9, 6, 5, 4, 3)]
        for changes in (rows[:5], [rows[0], *rows[:-1]],
                        [{**rows[0], "vol": 0}, *rows[1:]],
                        [*rows[:-1], {**rows[-1], "vol": None}],
                        [*rows[:-1], {**rows[-1], "vol": float("nan")}, rows[-1]]):
            with self.subTest(changes=changes):
                self.assertIsNone(sector._sector_volume_ratio(changes))

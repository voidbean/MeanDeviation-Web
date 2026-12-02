"""工具应保留可观测的数据，而不是在返回值中预填交易结论。"""
from datetime import date, timedelta
import json
import unittest
from unittest.mock import patch

import pandas as pd

from services import tushare_tools as tools


class TushareToolEvidenceTests(unittest.TestCase):
    def test_large_etf_turnover_is_not_investor_identity(self):
        with patch.object(tools, "KEY_ETF_CODES", {"510300.SH": "示例ETF"}), patch.object(tools, "pro") as pro:
            pro.fund_daily.return_value = pd.DataFrame([
                {"trade_date": "20260106", "close": 4.0, "pct_chg": 1.0, "amount": 6000000},
            ])
            result = json.loads(tools.execute_tool("get_etf_flow", {}))
        self.assertEqual(result["etf_list"][0]["amount_5d_yi"], 60)
        self.assertIn("不提供交易者身份", result["gjd_signal"])
        self.assertIn("不是资金净流入", result["note"])

    def test_index_level_is_not_compared_to_amount_per_share(self):
        points = [{"time": "10:00", "vol": 100, "price": 3500, "avg": 12}]
        with patch.object(tools, "_get_intraday_points", return_value=points):
            result = tools._tool_get_index_intraday()["indexes"]["000001.SH"]
        self.assertEqual(result["latest_price"], 3500)
        self.assertEqual(result["points"][0]["vol_ratio"], 1)
        self.assertIn("不适用", result["white_vs_yellow"])

    def test_stocks_missing_or_equal_average_does_not_imply_price_below_average(self):
        for avg, label in ((None, "数据不足"), (12, "两线相等")):
            with self.subTest(avg=avg), patch.object(tools, "_get_intraday_points", return_value=[
                {"time": "10:00", "vol": 100, "price": 12, "avg": avg}
            ]):
                result = tools._tool_get_intraday_lines("600000.SH")
                self.assertEqual(result["white_vs_yellow"], label)

    def test_holder_announcements_count_the_reported_direction(self):
        with patch.object(tools, "pro") as pro:
            pro.stk_holdertrade.return_value = pd.DataFrame([
                {"ann_date": "20260106", "in_de": direction} for direction in ["IN", "DE", "DE", None]
            ])
            result = tools._tool_get_share_reduction("600000.SH")
        self.assertIn("增持1条，减持2条", result["summary"])
        self.assertEqual(result["signal"], "减持记录多于增持")

    def test_next_scheduled_disclosure_excludes_already_disclosed_and_unknown_dates(self):
        today = date.today()
        day = lambda offset: (today + timedelta(days=offset)).strftime("%Y%m%d")
        with patch.object(tools, "pro") as pro:
            pro.disclosure_date.return_value = pd.DataFrame([
                {"end_date": day(-1), "pre_date": day(15), "actual_date": None},
                {"end_date": day(-2), "pre_date": day(1), "actual_date": day(-1)},
                {"end_date": day(-3), "pre_date": day(6), "actual_date": None},
                {"end_date": day(-4), "pre_date": None, "actual_date": None},
            ])
            result = tools._tool_get_disclosure_calendar("600000.SH")
        self.assertIn(day(6), result["upcoming_warning"])

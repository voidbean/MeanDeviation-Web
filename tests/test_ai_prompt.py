"""验证实际送入分析提示词的纪律、市场证据及交易可行性约束。"""
from pathlib import Path
from tempfile import TemporaryDirectory
from contextlib import ExitStack
import sqlite3
import unittest
from unittest.mock import patch

import pandas as pd
from fastapi.testclient import TestClient

from app import app
from core.db import get_index_market_data
from core.strategy import build_ai_prompt, build_ai_system_prompt, build_review_prompt, load_skills
from routes import main, sector
from services.indicators import analyze_rousu_lines


class AiPromptTests(unittest.TestCase):
    def setUp(self):
        self.result = {
            "code": "600000", "name": "测试股票", "current_price": 114,
            "high": 115, "low": 112, "avg_price": 113,
            "upper_line": 117, "lower_line": 110,
            "cost_price": 116.5, "quantity": 100,
            "stage_high": 0, "stage_low": 0,
            "n20_high": 120, "n20_low": 100,
            "n60_high": 125, "n60_low": 95, "signal": "观察",
        }
        market = patch("services.market_context.load_market_context", return_value={})
        market.start()
        self.addCleanup(market.stop)

    def test_cost_and_quantity_reach_intraday_and_eod_prompts(self):
        for mode in ("intraday", "eod", "next_day"):
            with self.subTest(mode=mode):
                prompt = build_ai_prompt(self.result, [], mode=mode)
                self.assertIn("持仓中，成本价 116.5", prompt)
                self.assertIn("持仓股数：100 股", prompt)
                self.assertIn("当日可卖数量：未提供", prompt)
                self.assertIn("总持仓不等于可卖数量", prompt)
                self.assertIn("行情日期：未提供", prompt)

    def test_volume_evidence_reaches_sync_and_stream_without_mixing_today_into_history(self):
        self.result.update(quote_date="2026-06-05", quote_time="11:05:00", quote_amount_yuan=135000000)
        with TemporaryDirectory() as tmp, ExitStack() as stack:
            db_path = Path(tmp) / "evidence.db"
            with sqlite3.connect(db_path) as conn:
                conn.execute("CREATE TABLE daily_records (code, date, open, high, low, close, avg_price, amount, vol)")
                conn.executemany("INSERT INTO daily_records VALUES ('600000', ?, 10, 13, 9, 12, 11, ?, ?)", [
                    ("2026-06-03", 0, None), ("2026-06-04", 145000, 1000000),
                    ("2026-06-05", 999990, 999999), ("2026-06-06", 999990, 999999),
                ])
                conn.execute("INSERT INTO daily_records VALUES ('000001.SH', '2026-06-04', NULL, 13, 9, 12, 11, 1, 2)")
            stack.enter_context(patch("core.db.DB_PATH", str(db_path)))
            # 缺开盘价时不能借用收盘价造出零实体的指数K线。
            self.assertIsNone(get_index_market_data()["000001.SH"]["records"][0]["open"])
            for name, value in (
                ("calculate_8848", self.result), ("analyze_rousu_lines_intraday", []),
                ("get_index_market_data", {}), ("calculate_8848_history", []),
                ("get_index_trend_chart_data", None), ("save_temp_result", None), ("_save_ai_conversation", None),
            ):
                stack.enter_context(patch.object(main, name, return_value=value))
            sync = stack.enter_context(patch.object(main, "call_ai_model_with_tools", return_value="测试"))
            stream = stack.enter_context(patch.object(main, "call_ai_model_streaming", return_value=[("done", "测试")]))
            client = TestClient(app)  # 不启动真实抓行情的 lifespan 线程
            stack.callback(client.close)
            response = client.post("/ai_analyze", data={"stock_code": "600000"}, follow_redirects=False)
            self.assertEqual(response.status_code, 303)
            self.assertIn("event: done", client.get("/ai_stream", params={"stock_code": "600000"}).text)
        prompt = sync.call_args.args[1]
        self.assertEqual(prompt, stream.call_args.args[1][0]["content"])
        system = sync.call_args.args[0]
        self.assertEqual(system, stream.call_args.args[0])
        for expected in ("# A 股 55 战法", "只作参考", "get_ma55_reference"):
            self.assertIn(expected, system)
        self.assertIn("累计成交额：1.35亿元", prompt)
        lines = [line for line in prompt.splitlines() if line.startswith("  2026-06-")]
        self.assertEqual(len(lines), 2)
        self.assertIn("2026-06-04", lines[0])
        self.assertIn("成交额1.45亿元 成交量1000000股/份", lines[0])
        self.assertIn("成交额未提供 成交量未提供", lines[1])

    def test_ohlc_shape_does_not_assert_unobserved_path_or_intent(self):
        candle = {"window_start": "10:30", "open": 10.3, "close": 10.5, "high": 11, "low": 10}
        [pattern] = analyze_rousu_lines([candle] + [{"close": 12}] * 5, n=1, label="30分钟K")
        prompt = build_ai_prompt(self.result, [], rousu_data={"stock_intraday": [pattern]})
        self.assertIn("10:30 [30分钟K]", prompt)
        self.assertIn("实体 20.0%，上影 50.0%，下影 30.0%", prompt)
        self.assertNotIn(pattern["shadow_order"], prompt)
        self.assertNotIn(pattern["interpretation"], prompt)

    def test_missing_quantity_is_unknown_not_zero_or_inferred(self):
        del self.result["quantity"]
        for quantity in ("missing", None):
            if quantity is None:
                self.result["quantity"] = None
            with self.subTest(quantity=quantity):
                prompt = build_ai_prompt(self.result, [])
                self.assertIn("持仓股数：未知（未提供，不得推算股数）", prompt)

    def test_zero_and_odd_lot_quantities_are_preserved(self):
        for quantity in (0, 50, 150, 200):
            with self.subTest(quantity=quantity):
                self.result.update(quantity=quantity, cost_price=116.5 if quantity else 0)
                prompt = build_ai_prompt(self.result, [])
                self.assertIn(f"持仓股数：{quantity} 股", prompt)
                if quantity == 0:
                    self.assertIn("持仓状态：未持仓", prompt)

    def test_system_rules_preserve_market_and_quantity_constraints(self):
        prompt = build_ai_system_prompt()
        for rule in (
            "下一交易日", "100股或其整数倍",
            "零股余额须一次性卖出", "不得建议卖50股留50股",
            "科创板、北交所", "不得一律套用100股规则",
            "不得把总持仓当作可卖数量", "各笔卖出合计不得超过可卖数量",
        ):
            self.assertIn(rule, prompt)

    def test_quotes_and_signal_reach_model_without_forcing_old_playbook(self):
        self.result.update(signal="本次策略输出样本", quote_date="2026-06-05", quote_time="11:05:00")
        for mode in ("intraday", "eod", "next_day"):
            for holding in (True, False):
                with self.subTest(mode=mode, holding=holding):
                    self.result.update(cost_price=116.5 if holding else 0, quantity=100 if holding else 0)
                    prompt = build_ai_prompt(self.result, [], mode=mode, user_hint="本次关注量能")
                    self.assertIn("本次策略输出样本", prompt)
                    self.assertIn("本次关注量能", prompt)
                    self.assertIn("行情日期：2026-06-05", prompt)
                    self.assertIn("行情时间：11:05:00", prompt)
                    self.assertIn("8848上轨：117", prompt)
                    self.assertIn("没有依据的触发价、仓位比例或股数不要填", prompt)
                    if holding and mode != "intraday":
                        self.assertIn("不允许拆分时不要硬凑", prompt)
                    for obsolete in ("3-1/3-2/3-3", "参考 Skill 11", "高开 ≥1.5%", "减仓约50%", "确认后补仓至满仓"):
                        self.assertNotIn(obsolete, prompt)


class AnalysisSkillScopeTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        files = {
            "analysis_discipline.md": "共同纪律测试标记",
            "volume_price.md": "量价方法测试标记",
            "personal/trading_profile.md": "个人偏好测试标记",
            "00_current_state.md": "旧市场观点测试标记",
            "04_sector_rotation.md": "旧轮动顺序测试标记",
            "monitor/a-share-ma55.md": "55观察测试标记",
            "patterns/double-limit-down.md": "双跌停测试标记",
            "README.md": "作者说明测试标记",
        }
        for name, content in files.items():
            path = root / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(content, encoding="utf-8")
        directory_patch = patch("core.strategy.SKILLS_DIR", root)
        directory_patch.start()
        self.addCleanup(directory_patch.stop)

    def test_loader_ignores_stale_files_even_when_present_on_disk(self):
        shared, stock = load_skills(), build_ai_system_prompt()
        for prompt in (shared, stock):
            self.assertIn("共同纪律测试标记", prompt)
            for obsolete in ("旧市场观点测试标记", "旧轮动顺序测试标记", "双跌停测试标记", "作者说明测试标记"):
                self.assertNotIn(obsolete, prompt)
        for specific in ("个人偏好测试标记", "量价方法测试标记", "55观察测试标记"):
            self.assertNotIn(specific, shared)
            self.assertEqual(stock.count(specific), 1)

    def test_stock_followup_reuses_stock_skills_without_keyword_routing(self):
        client = TestClient(app)
        self.addCleanup(client.close)
        with patch.object(main, "_load_ai_conversation", return_value=[{"role": "user", "content": "个股首问"}]), \
                patch.object(main, "_save_ai_conversation"), \
                patch.object(main, "call_ai_model_streaming", return_value=[("done", "测试")]) as ai:
            response = client.post("/ai_chat", json={"stock_code": "600000", "session_id": "scope-test", "message": "继续"})
        self.assertIn("event: done", response.text)
        ai.assert_called_once()
        system = ai.call_args.args[0]
        self.assertEqual(system, build_ai_system_prompt())
        self.assertEqual(system.count("55观察测试标记"), 1)
        self.assertNotIn("双跌停测试标记", system)

    def test_review_keeps_personal_context_but_not_historical_doctrine(self):
        trade = {"name": "样本股", "code": "000001", "trade_time": "2026-06-05 10:30",
                 "direction": "买入", "price": 10, "volume": 1, "emotion": "冷静", "thought": "样本理由"}
        system, user = build_review_prompt(trade, [], [])
        self.assertIn("个人偏好测试标记", system)
        self.assertIn("共同纪律测试标记", system)
        self.assertIn("样本理由", user)
        self.assertNotIn("量价方法测试标记", system)
        self.assertNotIn("55观察测试标记", system)
        self.assertNotIn("双跌停测试标记", system)
        self.assertNotIn("按阿狼体系标准", system + user)

    def test_sector_request_uses_current_evidence_not_personal_or_old_market_calls(self):
        client = TestClient(app)  # 不启动 lifespan 中的盯盘后台线程
        self.addCleanup(client.close)
        data = {
            "sector_perf": [{"name": "样本行业", "ts_code": "000000.TI", "pct_change_1d": 1.37,
                             "pct_change_5d": 2.67, "pct_change_20d": None, "days_data": 5,
                             "trade_date": "20260605"}],
            "sector_stocks": {}, "hsgt_flow": [], "errors": ["资金样本不可用"],
        }
        with patch.object(sector, "get_index_market_data", return_value={}), \
                patch.object(sector, "build_sector_prompt_data", return_value=data), \
                patch.object(sector, "save_temp_result"), \
                patch.object(sector, "call_ai_model_with_tools", return_value="样本分析") as ai:
            response = client.post("/sector_analyze", data={"user_hint": "查看强弱变化"}, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        ai.assert_called_once()
        system, user = ai.call_args.args
        self.assertIn("共同纪律测试标记", system)
        self.assertIn("量价方法测试标记", system)
        for evidence in ("样本行业", "+2.67%", "20260605", "20日N/A", "资金样本不可用", "查看强弱变化"):
            self.assertIn(evidence, user)
        self.assertNotIn("20日+0.00%", user)
        for stale in ("个人偏好测试标记", "55观察测试标记", "双跌停测试标记", "旧轮动顺序测试标记",
                      "黑名单核查", "先判一级，后判子级", "不会跨风偏"):
            self.assertNotIn(stale, system + user)


class SectorPerformanceEvidenceTests(unittest.TestCase):
    def test_short_history_is_not_substituted_for_a_longer_return(self):
        sample, too_short = "881111.TI", "882222.TI"
        rows = [
            {"ts_code": code, "trade_date": f"2026060{i}", "close": 9 + i,
             "pct_change": 1.0, "turnover_rate": 2.0}
            for code, length in ((sample, 5), (too_short, 4)) for i in range(1, length + 1)
        ]
        with patch.object(sector, "pro") as provider:
            provider.ths_index.return_value = pd.DataFrame([
                {"ts_code": sample, "name": "五日样本"}, {"ts_code": too_short, "name": "四日样本"},
            ])
            provider.ths_daily.return_value = pd.DataFrame(rows)
            provider.moneyflow_hsgt.return_value = pd.DataFrame()
            provider.ths_member.return_value = pd.DataFrame()
            data = sector.build_sector_prompt_data()

        self.assertEqual([r["ts_code"] for r in data["sector_perf"]], [sample])
        row = data["sector_perf"][0]
        self.assertEqual(row["trade_date"], "20260605")
        self.assertAlmostEqual(row["pct_change_5d"], 40)
        self.assertIsNone(row["pct_change_20d"])
        self.assertIsNone(row["pct_change_60d"])


if __name__ == "__main__":
    unittest.main()

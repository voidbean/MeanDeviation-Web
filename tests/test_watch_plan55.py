"""Point-in-time 55 plans through the real form, SQLite and Jinja; no live providers/workers."""
import datetime as dt
import json
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import app
from core import db
from routes import main
from services import monitor, tushare_tools
from services.eastmoney55 import STAMP, ends
from services.etf_kline import TZ
from services.intraday55 import SOURCE_LABEL, VERSION
from services.watch_ma55 import executable_levels, read_closed_ma55, regular_rules


DAY, PREV, MON = "2026-09-18", "2026-09-17", "2026-09-21"  # Friday through Monday
CODE = "588170"


def clock(stamp):
    return dt.datetime.fromisoformat(stamp).replace(tzinfo=TZ)


def snapshot(hhmm="10:45"):
    tip = f"{DAY} {hhmm}:00"
    tails = {}
    for period in ("15min", "60min"):
        stamps = [t for d in (PREV, DAY) for t in ends(d, period) if t <= tip]
        tails[period] = [{"time": t, "open": 10, "low": 9.8, "high": 10.2, "close": 10.1,
                          "volume": 1200, "ratio": 1.2, "same_slot_mean_5d": 1000,
                          "target_ma55": 9.8 if period == "15min" else 10} for t in stamps[-3:]]
    return {"source": SOURCE_LABEL, "as_of": tip, "hour_as_of": tails["60min"][-1]["time"],
            "verified_at": (clock(tip) + dt.timedelta(seconds=125)).strftime(STAMP),
            "close": 10.1, "ma55_15min": 9.8, "ma55_60min": 10, "vwap_reference": None,
            "daily": {"as_of": PREV, "close": 10, "ma55": 9.6, "supportive": True},
            "recent_bars": tails, "states": {"60min": "已突破，等缩量回踩", "15min": "等待放量突破"},
            "last_matched_today": {}, "signals": []}


def proposal(basis="60min"):
    return {"basis": basis, "wait_for": "等小时线获缩量回踩，再等15分钟收阳守线。" if basis == "60min" else
            "等15分钟放量突破，缩量回踩后另收一根阳线。",
            "abandon_if": "小时收线失守则放弃本轮。" if basis == "60min" else "15分钟回踩破位则放弃本轮。"}


def stop_rule():
    # Genuine 8848 stop coincides numerically with the 15m MA55.
    return {"type": "breakdown", "price_source": "lower_line", "price": 9.8, "priority": "risk",
            "indicator": "8848下轨", "message": "跌破下轨检查止损", "action": "exit", "conditions": []}


class WatchPlan55Test(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = str(Path(folder.name) / "plans.db")
        patches = ExitStack()
        self.addCleanup(patches.close)
        for module in (db, main):
            patches.enter_context(patch.object(module, "DB_PATH", self.path))
        # Deterministic dates; do not query trade_cal or allow outbound HTTP.
        patches.enter_context(patch.object(main, "_next_trade_date", side_effect=main._next_weekday))
        patches.enter_context(patch("requests.sessions.Session.request", side_effect=AssertionError("unexpected fetch")))
        self.publisher = patches.enter_context(patch.object(monitor, "publish_events"))
        self.addCleanup(self.publisher.assert_not_called)
        self.client = TestClient(app)  # no lifespan: never start the real background monitor
        self.addCleanup(self.client.close)
        db.init_db()
        db.set_watch_enabled(CODE, True)
        self.batch(CODE)

    def batch(self, *codes):
        db.save_temp_result("batch_latest", {"batch_time": DAY + " 10:47:00", "batch_results": [
            {"code": c, "name": "测试", "current_price": 10.1, "avg_price": 10.05,
             "upper_line": 10.6, "lower_line": 9.8} for c in codes]})

    def sql(self, query, args=()):
        with sqlite3.connect(self.path) as conn:
            return conn.execute(query, args).fetchall()

    def seed(self, last, version=VERSION, *, code=CODE + ".SH"):
        ctx = {"version": version, "day": last["as_of"][:10], "last": last, "probe": {"digest": "provisional"}}
        self.sql("UPDATE ma55_subscriptions SET context_json=?, watermark=? WHERE code=?",
                 (json.dumps(ctx), last["as_of"], code))

    def alerts(self):
        return [self.sql("SELECT * FROM " + t) for t in
                ("ma55_subscriptions", "ma55_polls", "ma55_event_keys", "watch_events")]

    def generate(self, target, stamp, *outputs):
        with patch.object(main, "local_now", return_value=clock(stamp)), \
             patch.object(main, "call_ai_model", return_value=json.dumps(outputs, ensure_ascii=False)) as ai:
            response = self.client.post("/watch_plans/generate", data={"target": target}, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertFalse(db.load_temp_result("batch_latest", keep=True)["plan_error"])
        ai.assert_called_once()
        system, prompt = ai.call_args.args
        head, payload = prompt.split("\n", 1)
        return system, head, json.loads(payload)

    def read(self, day, time, prior=False):
        with sqlite3.connect(self.path) as conn:
            return read_closed_ma55(conn, CODE, day, time, allow_prior_close=prior)

    def stock_reference(self, code, stamp):
        with patch.object(tushare_tools, "DB_PATH", self.path), \
             patch.object(tushare_tools, "local_now", return_value=clock(stamp)):
            reply = json.loads(tushare_tools.execute_tool("get_ma55_reference", {"ts_code": code}))
        self.assertEqual(reply["ts_code"], code)
        self.assertEqual(dt.datetime.fromisoformat(reply["checked_at"]).replace(tzinfo=None),
                         clock(stamp).replace(tzinfo=None))
        return reply["ma55_closed"]

    def test_stock_reference_exposes_closed_levels_not_monitor_events_or_probes(self):
        code = "600519.SH"
        db.set_watch_enabled("600519", True)
        last = {**snapshot(), "signals": [{"levels": {"target": 777}}], "probe": "unverified"}
        self.seed(last, code=code)
        before = self.alerts()
        ref = self.stock_reference(code, DAY + " 10:48")
        for key in ("as_of", "verified_at", "hour_as_of", "ma55_60min", "ma55_15min", "states"):
            self.assertEqual(ref[key], last[key])
        self.assertEqual(ref["daily"]["as_of"], PREV)
        self.assertEqual(ref["daily"]["ma55"], last["daily"]["ma55"])
        for private in ("signals", "probe", "last_matched_today"):
            self.assertNotIn(private, ref)
        self.assertIsNone(self.stock_reference(code, DAY + " 11:03"))  # newer close now required
        self.assertIsNone(self.stock_reference("000001.SZ", DAY + " 10:48"))  # do not auto-subscribe
        self.assertEqual(self.alerts(), before)

    def test_stock_reference_keeps_prior_close_dated_until_a_new_close_is_due(self):
        self.seed(snapshot("15:00"))
        before = self.alerts()
        for stamp in (DAY + " 16:00", MON + " 09:30"):
            with self.subTest(stamp=stamp):
                self.assertEqual(self.stock_reference(CODE + ".SH", stamp)["as_of"], DAY + " 15:00:00")
        self.assertIsNone(self.stock_reference(CODE + ".SH", MON + " 09:48"))
        self.assertEqual(self.alerts(), before)

    def test_both_forms_store_separate_levels_conditions_and_server_reference(self):
        for target, basis, cutoff, slot, trade_date in (
            ("today", "15min", "10:48:00", "10:45", DAY),
            ("next", "60min", "18:00:00", "15:00", MON),
        ):
            with self.subTest(target=target):
                last = snapshot(slot)
                self.seed(last)
                before = self.alerts()
                scenario = proposal(basis)
                system, head, inputs = self.generate(target, f"{DAY} {cutoff}",
                    {"code": CODE, "ma55_plan": {**scenario, "price": 777, "reference": {"as_of": "FAKE"}}},
                    {"code": CODE, "ma55_plan": proposal()}, {"code": "not-selected"})
                self.assertEqual(system.count("# A 股 55 战法"), 1)
                self.assertIn("黄线仅作参考", system)
                self.assertIn(trade_date, head)
                self.assertEqual(inputs[0]["ma55_closed"], last)
                self.assertNotIn("probe", inputs[0])
                self.assertEqual(inputs[0]["batch_quote_as_of"], DAY + " 10:47:00")
                [plan] = db.get_watch_plans(trade_date)
                self.assertEqual((plan["status"], plan["rules"]), ("observe", []))
                note = plan["ma55_plan"]
                self.assertEqual({k: note[k] for k in scenario}, scenario)
                self.assertEqual(note["generated_at"], f"{DAY} {cutoff}")
                self.assertEqual(note["reference"]["as_of"], last["as_of"])
                self.assertEqual(note["reference"]["hour_as_of"], last["hour_as_of"])
                self.assertNotIn("price", note)
                self.assertEqual(db.activate_watch_plans(trade_date), 0)
                self.assertEqual(self.alerts(), before)

    def test_mixed_batch_missing_evidence_does_not_block_ordinary_rule(self):
        self.seed(snapshot())
        db.set_watch_enabled("000001", True)  # no confirmed candles
        self.batch(CODE, "000001", "000002")  # last one is not watched
        before = self.alerts()
        risk = stop_rule()
        bad = [
            {**risk, "price_source": "ma55_15min", "indicator": "关键位"},
            {**risk, "type": "near", "message": "等待１５分钟回踩"},
            {**risk, "type": "breakout", "indicator": "ＭＡ５５"},
            {**risk, "price_source": "upper_line"},  # wrong price for that source
            {"type": "volume_spike", "price": 2, "message": "放量做T"},
        ]
        _, _, inputs = self.generate("today", DAY + " 10:48:00",
            {"code": CODE, "ma55_plan": proposal(), "rules": bad},
            {"code": "000001", "ma55_plan": proposal(), "rules": [*bad, risk]})
        self.assertEqual([r["code"] for r in inputs], [CODE, "000001"])
        self.assertIsNone(inputs[1]["ma55_closed"])
        plans = {p["code"]: p for p in db.get_watch_plans(DAY)}
        note = plans["000001"]["ma55_plan"]
        self.assertEqual(note["basis"], "observe")
        self.assertNotIn("reference", note)
        self.assertNotEqual(note["wait_for"], proposal()["wait_for"])
        self.assertEqual(plans[CODE]["rules"], [])
        [rule] = plans["000001"]["rules"]
        self.assertEqual((rule["indicator"], rule["priority"], rule["price"]), ("8848下轨", "risk", 9.8))
        self.assertEqual(db.activate_watch_plans(DAY), 1)  # only the conventional draft
        self.assertEqual(self.alerts(), before)

    def test_prior_close_only_before_first_eligible_bar_or_on_weekend(self):
        self.seed(snapshot("15:00"))
        for day, tm in ((MON, "09:30"), (MON, "09:46:59"), ("2026-09-19", "14:00")):
            self.assertEqual(self.read(day, tm, True)["as_of"], DAY + " 15:00:00")
            self.assertIsNone(self.read(day, tm))  # calibrations still require their own session
        self.assertIsNone(self.read(MON, "09:47", True))
        self.assertIsNone(self.read("2026-09-22", "09:30", True))  # unverified intervening weekday
        self.seed(snapshot("14:45"))
        self.assertIsNone(self.read(MON, "08:45", True))  # not Friday's closing bar

    def test_next_plan_before_close_and_today_plan_before_open_use_generation_clock(self):
        for target, now, tip in (("next", DAY + " 10:48", "10:45"), ("today", MON + " 09:25", "15:00")):
            with self.subTest(target=target):
                self.seed(snapshot(tip))
                _, _, [item] = self.generate(target, now, {"code": CODE, "ma55_plan": proposal()})
                [plan] = db.get_watch_plans(MON)
                ref = plan["ma55_plan"]["reference"]
                self.assertEqual(ref["as_of"], f"{DAY} {tip}:00")
                self.assertEqual(item["ma55_closed"]["hour_as_of"], ref["hour_as_of"])
                self.assertNotEqual(plan["trade_date"], ref["as_of"][:10])

    def test_conventional_levels_require_an_independent_source_and_correct_price(self):
        item = {"lower_line": 9.8, "ma55_60min": 10, "technical_context": {"daily": {"bars": [{"close": 11}] * 20}}}
        levels = executable_levels(item)
        self.assertEqual(levels, {"lower_line": 9.8, "daily_ma20": 11})
        legacy = stop_rule()
        legacy.pop("price_source")
        for bad in ({**legacy, "price": 11}, {**legacy, "indicator": "未知"}, {**legacy, "price_source": "MA55"}):
            self.assertEqual(regular_rules([bad], levels), [])
        valid = regular_rules([legacy, {"type": "near", "price_source": "daily_ma20", "price": 11},
                               {"type": "rapid_move_5m", "price": 1.5}], levels)
        self.assertEqual([r["price"] for r in valid], [9.8, 11, 1.5])
        self.assertEqual(valid[1]["indicator"], "日MA20")

    def test_partial_future_stale_and_unsubscribed_inputs_fail_closed(self):
        last = snapshot()
        for change in ({"verified_at": DAY + " 10:49:00"}, {"verified_at": DAY + " 10:46:59"},
                       {"hour_as_of": DAY + " 11:30:00"}, {"daily": {"as_of": DAY}},
                       {"ma55_15min": None}, {"source": "unverified"},
                       {"recent_bars": {"15min": [{"time": DAY + " 11:00:00"}], "60min": []}}):
            with self.subTest(change=change):
                self.seed({**last, **change})
                self.assertIsNone(self.read(DAY, "10:48"))
        self.seed(last, version="old")
        self.assertIsNone(self.read(DAY, "10:48"))
        last.pop("recent_bars")  # valid pre-upgrade snapshot: no invented candles
        self.seed(last)
        self.assertEqual(self.read(DAY, "10:48"), last)
        self.assertIsNone(self.read(DAY, "11:02"))
        db.live55_subscription(CODE + ".SH", enabled=False)
        self.assertIsNone(self.read(DAY, "10:48"))

    def test_repeat_generation_retains_live_rules_feedback_and_delivery_state(self):
        self.seed(snapshot())
        risk = stop_rule()
        output = {"code": CODE, "ma55_plan": proposal(), "rules": [risk]}
        self.generate("today", DAY + " 10:48:00", output)
        db.activate_watch_plans(DAY)
        self.sql("UPDATE watch_rules SET last_snapshot_time='10:44', state='triggered', triggered_at='10:43'")
        self.sql("""INSERT INTO watch_events(rule_id,code,event_type,priority,price,message,triggered_at)
                    SELECT id,?,'breakdown','risk',threshold,'止损已提醒',? FROM watch_rules""", (CODE, DAY + " 10:43"))
        self.sql("""INSERT INTO watch_events(rule_id,code,event_type,priority,price,message,triggered_at)
                    VALUES(0,?,'ma55_signal','normal',10,'收线已提醒',?)""", (CODE + ".SH", DAY + " 10:47"))
        self.sql("""INSERT INTO ma55_event_keys SELECT 'already-confirmed',id,'{}' FROM watch_events
                    WHERE event_type='ma55_signal'""")
        before = self.alerts()
        replacement = {**risk, "price_source": "upper_line", "price": 10.6}
        for status in ("active", "draft"):
            with self.subTest(status=status):
                if status == "draft":
                    self.sql("UPDATE watch_plans SET status='draft'")
                    self.sql("UPDATE watch_rules SET execution_status='partial'")
                rules = self.sql("SELECT * FROM watch_rules")
                self.generate("today", DAY + " 10:49:00",
                              {**output, "rules": [replacement], "ma55_plan": proposal("15min")})
                [plan] = db.get_watch_plans(DAY)
                self.assertEqual((plan["status"], plan["ma55_plan"]["basis"]), (status, "15min"))
                self.assertEqual(self.sql("SELECT * FROM watch_rules"), rules)
                self.assertEqual(self.alerts(), before)

    def test_bad_proposal_and_rejected_price_cannot_erase_an_existing_draft(self):
        self.seed(snapshot())
        db.save_watch_plans([{"code": CODE, "rules": [stop_rule()]}], DAY)
        [original] = db.get_watch_plans(DAY)
        self.assertIsNone(original["ma55_plan"])
        self.generate("today", DAY + " 10:48:00", {"code": CODE, "ma55_plan": {"basis": "60min", "wait_for": "买入"},
                      "rules": [{"type": "volume_spike", "price_source": "volume_spike", "price": 999}]})
        db.init_db()  # restart/migration preserves both the legacy rule and the new note
        [plan] = db.get_watch_plans(DAY)
        self.assertEqual(plan["rules"], original["rules"])
        self.assertEqual((plan["status"], plan["ma55_plan"]["basis"]), ("draft", "observe"))
        self.assertIn("AI 未给出完整", plan["ma55_plan"]["wait_for"])
        self.assertEqual(db.expire_watch_plans(MON), 1)
        self.assertEqual(db.save_watch_plans([{"code": CODE, "ma55_plan": proposal("15min")}], DAY), 0)
        self.assertEqual(db.get_watch_plans(DAY)[0]["ma55_plan"], plan["ma55_plan"])

    def test_batch_page_shows_frozen_scenarios_without_batch_cache_or_activation_controls(self):
        self.seed(snapshot("15:00"))
        for target, basis in (("next", "60min"), ("today", "15min")):
            self.generate(target, DAY + " 18:05:00", {"code": CODE, "ma55_plan": proposal(basis)})
        db.save_temp_result("batch_latest", {})
        with patch.object(main, "local_now", return_value=clock(DAY + " 18:05")):
            page = self.client.get("/batch").text
        for word in ("更新今日预案", "60分钟波段", "15分钟做T", proposal()["wait_for"], proposal("15min")["abandon_if"],
                     "同刻分时均价 缺失", "此前交易日背景", "做T须另核可卖旧仓"):
            self.assertIn(word, page)
        self.assertEqual(page.count("55观察预案 · "), 2)
        self.assertNotIn('action="/watch_plans/activate"', page)
        with patch.object(main, "local_now", return_value=clock(MON + " 08:10")):
            page = self.client.get("/batch").text
        self.assertIn("已过期", page)
        self.assertIn(proposal("15min")["abandon_if"], page)

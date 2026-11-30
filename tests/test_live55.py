import datetime as dt
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd
from fastapi import FastAPI
from fastapi.testclient import TestClient
from core import db
from core.ma55_codes import monitor_code
from routes.kline import register
from services import eastmoney55 as em, intraday55 as strategy, live55 as live
from services.etf_kline import TZ, grid
from services.signals55 import analyze
from test_signals55 import hourly_fixture, daily_fixture
import fetch_history as history


class HistoricalChartTests(unittest.TestCase):
    def test_current_closed_only_explicit_mode(self):
        h=hourly_fixture();d=daily_fixture()
        stamp=dt.datetime.strptime(h['bars'][144]['time'],'%Y-%m-%d %H:%M:%S')
        now=stamp.replace(tzinfo=TZ)+dt.timedelta(minutes=3)
        h['bars']=h['bars'][:145]
        self.assertIsNone(analyze(h,d,now=now)['signal'])
        result=analyze(h,d,now=now,closed_before=stamp)
        self.assertEqual(result['signal'],'PULLBACK_ENTRY')
        self.assertIsNone(analyze(h,d,now=now,closed_before=stamp-dt.timedelta(seconds=1))['signal'])


class HistoryAdjustmentTests(unittest.TestCase):
    def test_stock_and_etf_correct_factor_direction_and_atomic_failure(self):
        for code in ('600000','510300'):
            conn=sqlite3.connect(':memory:');history.ensure_tables(conn)
            ts_code=code+'.SH'
            frame=pd.DataFrame([dict(ts_code=ts_code,trade_date=day,open=10,high=11,low=9,close=10,vol=100,amount=100) for day in ('20260915','20260916')])
            factor=pd.DataFrame([dict(ts_code=ts_code,trade_date='20260915',adj_factor=2),dict(ts_code=ts_code,trade_date='20260916',adj_factor=1)])
            class API:
                def daily(self, **kw):
                    assert 'adj' not in kw
                    return frame
                fund_daily=daily
                def adj_factor(self,**kw): return factor
                fund_adj=adj_factor
            self.assertEqual(history.fetch_one(API(),conn,code),2)
            self.assertEqual(conn.execute('SELECT close FROM daily_records ORDER BY date').fetchall(),[(20.,),(10.,)])
            before=conn.execute('SELECT * FROM daily_records').fetchall()
            factor=factor.iloc[1:]
            with self.assertRaises(ValueError): history.fetch_one(API(),conn,code)
            self.assertEqual(before,conn.execute('SELECT * FROM daily_records').fetchall())
            conn.close()

    def test_incomplete_legacy_coverage_does_not_mix(self):
        conn=sqlite3.connect(':memory:');history.ensure_tables(conn)
        history.upsert_daily_record(conn,'2020-01-01','600000','',10,11,9,10)
        class API:
            def daily(self,**kw):return pd.DataFrame([dict(trade_date='20260915')])
        with self.assertRaises(ValueError):history.fetch_one(API(),conn,'600000')
        self.assertEqual(conn.execute('SELECT close FROM daily_records').fetchone()[0],10)
        conn.close()


DAY = "2026-09-16"
CODE = "588170.SH"


def at(hhmm, offset=0):
    return dt.datetime.fromisoformat(f"{DAY} {hhmm}").replace(tzinfo=TZ) + dt.timedelta(seconds=offset)


def bar(t, close=10., op=10., vol=1000., low=None, high=None):
    return dict(time=t, open=op, close=close, high=max(op,close) if high is None else high,
                low=min(op,close) if low is None else low, volume=vol, amount=(op+close)/2*vol)


class Tape:
    """Same native-hour and quarter breakout, separate retest then a single bull quarter."""
    def __init__(self):
        self.days = [d.date().isoformat() for d in pd.bdate_range(end=DAY, periods=105)]
        self.rows = {"D": [bar(d) for d in self.days]}
        self.calls = []
        for period in ("60min","15min"):
            self.rows[period] = [bar(t) for d in self.days[-40:] for t in em.ends(d, period)]
            self.set(period, "10:30", 10.4, 10., 4000.)
        self.set("15min", "10:45", 10.025, 10.4, 650., low=9.999)
        self.set("15min", "11:00", 10.08, 10.025, 1200.)

    def set(self, period, hhmm, *args, **kwargs):
        key = at(hhmm).strftime(em.STAMP)
        i = next(i for i, row in enumerate(self.rows[period]) if row["time"] == key)
        self.rows[period][i] = bar(key, *args, **kwargs)

    def fetch(self, code, period, day):
        self.calls.append((code,period))
        return self.rows[period]

    def sessions(self, exchange, day):
        return self.days

    def analyze(self, hhmm):
        cutoff = at(hhmm).strftime(em.STAMP)
        frames = [em.closed_window(self.rows[p],p,self.days,cutoff) for p in ("D","60min","15min")]
        return strategy.analyze(CODE, *frames)


class RulesTests(unittest.TestCase):
    def setUp(self):
        self.tape = Tape()

    def test_both_bases_require_three_distinct_steps_and_no_repeat(self):
        t = self.tape
        self.assertFalse(t.analyze("10:30")["events"])
        self.assertFalse(t.analyze("10:45")["events"])
        result = t.analyze("11:00")
        self.assertEqual([e["basis"] for e in result["events"]], ["60min","15min"])
        for event in result["events"]:
            evidence = event["evidence"]
            self.assertEqual([evidence[k]["ratio"] for k in ("breakout","pullback","confirmation")],
                             [4, .65, 1.2])
            self.assertEqual(evidence["daily"]["as_of"], t.days[-2])
            self.assertTrue(evidence["hour_as_of"].endswith("10:30:00"))
            self.assertGreater(event["levels"]["defense_ma55"], 10)
        self.assertEqual(result["events"][0]["levels"]["resistance"],10.4)  # breakout-hour high
        self.assertNotEqual(result["events"][0]["id"], result["events"][1]["id"])
        self.assertFalse(t.analyze("11:15")["events"])

    def test_vwap_missing_or_overhead_never_vetoes_and_no_future(self):
        t = self.tape
        for r in t.rows["15min"]:
            if r["time"].startswith(DAY) and r["time"] < at("10:30").strftime(em.STAMP):
                r.update(high=12, amount=11*r["volume"])
        t.rows["D"][-1].update(close=100,high=200)
        t.set("60min","11:30",2,10,99999)
        t.set("15min","11:15",2,10,99999)
        result = t.analyze("11:00")
        self.assertEqual(len(result["events"]),2)
        recent = result["summary"]["recent_bars"]
        self.assertEqual([r["time"][11:16] for r in recent["15min"]], ["10:30", "10:45", "11:00"])
        self.assertEqual([r["ratio"] for r in recent["15min"]], [4, .65, 1.2])
        self.assertEqual((recent["60min"][-1]["time"], recent["60min"][-1]["close"]),
                         (at("10:30").strftime(em.STAMP), 10.4))
        self.assertEqual(recent["60min"][-1]["target_ma55"], result["summary"]["ma55_60min"])
        self.assertTrue(all(e["evidence"]["vwap_side"] == "下方" for e in result["events"]))
        q = [r for r in t.rows["15min"] if r["time"].startswith(DAY) and r["time"] <= result["as_of"]]
        self.assertAlmostEqual(result["summary"]["vwap_reference"], sum(r["amount"] for r in q)/sum(r["volume"] for r in q))
        q[0]["amount"] = None
        result = t.analyze("11:00")
        self.assertEqual(len(result["events"]),2)
        self.assertIsNone(result["summary"]["vwap_reference"])

    def test_t_alone_or_swing_alone_and_higher_weakness(self):
        # Existing hourly support, no native H cross in this setup.
        self.tape.set("60min","10:30",10.4,10,500)
        self.assertEqual([e["basis"] for e in self.tape.analyze("11:00")["events"]],["15min"])
        self.tape.set("60min","10:30",9.5,10,4000)
        self.assertFalse(self.tape.analyze("11:00")["events"])
        self.tape.set("60min","10:30",10.4,10,4000)
        self.tape.set("15min","10:30",10.4,10,500)
        self.assertEqual([e["basis"] for e in self.tape.analyze("11:00")["events"]],["60min"])

    def test_no_confirmation_without_smaller_retest_volume_or_bullish_close(self):
        self.tape.set("15min","10:45",10.025,10.4,6000,low=9.999)
        self.assertFalse(self.tape.analyze("11:00")["events"])
        self.tape.set("15min","10:45",10.025,10.4,650,low=9.999)
        self.tape.set("15min","11:00",10.025,10.1,1200)
        self.assertFalse(self.tape.analyze("11:00")["events"])

    def test_confirmation_without_reexpansion_and_no_candidate_after_failed_retest(self):
        t = self.tape
        t.set("15min","11:00",10.08,10.025,300)
        events = t.analyze("11:00")["events"]
        self.assertEqual(len(events),2)
        self.assertFalse(any(e["evidence"]["reexpanded"] for e in events))
        # A heavy 15-minute breach kills the *pending* retest; a later bounce from
        # below isn't the original pullback. This is not a 60-minute sell signal.
        t.set("15min","11:00",9.70,10.025,2400)
        t.set("15min","11:15",10.12,9.70,2400)
        self.assertFalse(t.analyze("11:15")["events"])

    def test_native_hour_used_and_morning_volume_survives_lunch(self):
        self.tape.set("60min","14:00",10.72,10)
        result = self.tape.analyze("14:00")["summary"]
        self.assertTrue(result["hour_as_of"].endswith("14:00:00"))
        self.assertAlmostEqual(result["ma55_60min"],(53*10+10.4+10.72)/55)
        q = [r for r in self.tape.rows["15min"] if r["time"].startswith(DAY) and r["time"] <= result["as_of"]]
        self.assertAlmostEqual(result["vwap_reference"],sum(r["amount"] for r in q)/sum(r["volume"] for r in q))


class DataTests(unittest.TestCase):
    def test_native_endpoint_and_units_and_wrong_security(self):
        for raw,code in [("sh588170",CODE),("600000","600000.SH"),("159915","159915.SZ"),("920799","920799.BJ")]:
            self.assertEqual(monitor_code(raw),code)
        for raw in ("588170.SZ","000001.SH","399001.SZ","nope"):
            with self.assertRaises(ValueError): monitor_code(raw)
        row = "2026-09-16 10:30,10,10.1,11,9,100,100500"
        payload = dict(code="588170",market=1,klines=[row])
        with patch.object(em.requests, "get") as get:
            get.return_value.json.return_value = {"rc":0,"data":payload}
            b = em.fetch(CODE,"15min",DAY)[0]
            params = get.call_args.kwargs["params"]
            self.assertEqual((params["secid"],params["klt"],params["fqt"]),("1.588170",15,1))
            self.assertEqual((b["volume"],b["amount"],b["close"]), (10000,100500,10.1))
        for bad in (dict(payload,code="600000"),dict(payload,market=0),dict(payload,klines=[row,row]),
                    dict(payload,klines=[row.replace("10:30","09:30")]),
                    dict(payload,klines=[row.replace(",11,9,",",8,9,")]),
                    dict(payload,klines=[row.replace("100,100500","-1,100500")])):
            with self.assertRaises(em.NotReady): em.parse(bad,CODE,"15min")

    def test_calendar_missing_open_session_partial_hour_and_short_history(self):
        t = Tape()
        cutoff = at("11:00").strftime(em.STAMP)
        for p in ("D","60min","15min"):
            rows = [r for r in t.rows[p] if not r["time"].startswith(t.days[-5])]
            with self.assertRaises(em.NotReady): em.closed_window(rows,p,t.days,cutoff)
            with self.assertRaises(em.NotReady): em.closed_window(t.rows[p][-25:],p,t.days,cutoff)
        outside = [r for r in t.rows["D"] if r["time"] != DAY]
        with self.assertRaises(em.NotReady): em.closed_window(outside,"D",t.days,cutoff)
        self.assertTrue(em.closed_window(t.rows["60min"],"60min",t.days,cutoff)[-1]["time"].endswith("10:30:00"))

    def test_exchange_calendar_shared_success_and_bounded_holiday_requests(self):
        t = Tape()
        em.session_days.cache_clear(); em._probe_sessions.cache_clear()
        self.addCleanup(em.session_days.cache_clear); self.addCleanup(em._probe_sessions.cache_clear)
        with patch.object(em,"fetch",side_effect=[t.rows["D"][:-1],t.rows["D"]]) as fetch:
            with patch.object(em.time,"monotonic",return_value=900):
                for _ in range(3):
                    with self.assertRaises(em.NotReady): em.session_days("SH",DAY)
                self.assertEqual(fetch.call_count,1)
            with patch.object(em.time,"monotonic",return_value=931):
                self.assertEqual(em.session_days("SH",DAY)[-1],DAY)
            with patch.object(em.time,"monotonic",return_value=1300):
                em.session_days("SH",DAY)
            self.assertEqual(fetch.call_count,2)

    def test_bounded_session_windows(self):
        self.assertIsNone(live.due_slot(at("09:46:29")))
        self.assertEqual(live.due_slot(at("09:46:30")),at("09:45"))
        self.assertEqual(live.due_slot(at("11:32")),at("11:30"))
        self.assertIsNone(live.due_slot(at("12:30")))
        self.assertIsNone(live.due_slot(at("13:10")))
        self.assertEqual(live.due_slot(at("15:02")),at("15:00"))
        self.assertIsNone(live.due_slot(at("15:10:01")))
        self.assertIsNone(live.due_slot(at("11:33")+dt.timedelta(days=3)))


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.path = str(Path(self.temp.name)/"watch.db")
        patcher = patch.object(db,"DB_PATH",self.path); patcher.start(); self.addCleanup(patcher.stop)
        db.init_db()
        db.set_watch_enabled("588170",True)
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE ma55_subscriptions SET enabled_at='2026-09-16 09:00:00'")
        self.tape = Tape()
        patcher = patch("services.monitor.publish_events"); self.push = patcher.start(); self.addCleanup(patcher.stop)

    def run_at(self, hhmm, extra=0, fetch=None):
        return live.run_once(at(hhmm,extra),fetch=fetch or self.tape.fetch,sessions=self.tape.sessions)

    def cycle(self, hhmm):
        self.assertTrue(self.run_at(hhmm,90))
        self.assertTrue(self.run_at(hhmm,120))

    def test_complete_pipeline_reuses_hour_and_pushes_both_exactly_once(self):
        self.cycle("10:30")
        self.assertEqual(self.tape.calls,[(CODE,p) for p in ("D","60min","15min","60min","15min")])
        self.assertFalse(db.get_recent_watch_events())
        app = FastAPI(); register(app,None)
        with TestClient(app) as client, patch.object(em,"fetch",side_effect=AssertionError):
            payload = client.get("/api/kline55/monitor?code=588170").json()
        self.assertNotIn("context_json",payload)
        last = payload["last_closed"]
        self.assertTrue(last["hour_as_of"].endswith("10:30:00"))
        self.assertAlmostEqual(last["ma55_15min"],10+.4/55)
        self.assertIsNotNone(last["vwap_reference"])
        self.assertFalse(self.run_at("10:30",160))
        self.tape.calls.clear()
        self.cycle("10:45")
        db.init_db()  # same-day restart: no subscription reset, replay or calendar re-fetch
        with patch.object(self.tape,"sessions",side_effect=AssertionError("same-day calendar was already verified")):
            self.cycle("11:00")
        self.assertEqual(self.tape.calls,[(CODE,"15min")]*4)
        items = db.get_recent_watch_events()
        self.assertEqual(len(items),2)
        self.assertEqual(self.push.call_count,1)
        self.assertTrue(all(i["execution_status"]=="observe" and i["observation_only"] and not i["action"] and "分时均价" in i["message"] for i in items))
        from core.watch_execution import submit_feedback
        with self.assertRaisesRegex(ValueError, "不关联交易计划"): submit_feedback(self.path,items[0]["id"],{"action":"disable"})
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ma55_event_keys").fetchone()[0],2)
            # Roll back scheduler cursor only (e.g. recovery). Event keys are still authoritative.
            conn.execute("DELETE FROM ma55_polls")
            conn.execute("UPDATE ma55_subscriptions SET watermark='2026-09-16 10:45:00'")
        self.run_at("11:00",160); self.run_at("11:00",190)
        self.assertEqual(len(db.get_recent_watch_events()),2)
        self.cycle("11:30")
        self.assertEqual([p for _,p in self.tape.calls[-4:]],["60min","15min"]*2)

    def test_first_observation_at_signal_and_re_enable_do_not_replay(self):
        self.cycle("11:00")
        self.assertFalse(db.get_recent_watch_events())
        db.live55_subscription(CODE,True)
        self.assertIsNotNone(db.live55_subscription(CODE)[0]["watermark"])
        db.live55_subscription(CODE,False); db.init_db()
        self.assertEqual(db.live55_subscription(CODE)[0]["enabled"],0)
        db.live55_subscription(CODE,True)
        self.assertIsNone(db.live55_subscription(CODE)[0]["watermark"])
        self.cycle("11:00")
        self.assertFalse(db.get_recent_watch_events())
        self.assertFalse(self.run_at("12:20"))

    def test_turning_off_during_request_fences_worker_and_does_not_touch_price_plans(self):
        job = db.live55_claim(at("10:30").strftime(em.STAMP),at("10:32").timestamp(),4)
        db.live55_subscription(CODE,False)
        self.assertEqual(db.get_watch_enabled_map()["588170"],True)
        db.live55_subscription(CODE,True)
        self.assertEqual(db.live55_finish(job,{},at("10:33"),"stale status",0),[])
        self.assertNotEqual(db.live55_subscription(CODE)[0]["status"],"stale status")
        db.set_watch_enabled("588170",False)
        self.assertEqual(db.live55_subscription(CODE)[0]["enabled"],0)

    def test_tushare_v1_watermark_is_not_a_v2_baseline(self):
        with sqlite3.connect(self.path) as c:
            c.execute("UPDATE ma55_subscriptions SET watermark=?,context_json=?",
                      (DAY+" 10:30:00",json.dumps({"history_date":"20260916"})))
        self.cycle("11:00")  # Two real matches in the tape, but this is a new methodology.
        self.assertFalse(db.get_recent_watch_events())
        self.assertIn("首次基线",db.live55_subscription(CODE)[0]["status"])

    def test_new_session_refreshes_qfq_windows_and_uses_yesterdays_hour_at_open(self):
        # A previous-day price series must not be stitched even if the previous hourly
        # stamp happens to be the correct latest hour at 09:45.
        yesterday = self.tape.days[-2]
        prior = dict(version=strategy.VERSION,day=yesterday,baselined=True,
                     daily=[{"bad_basis":True}],hours=[{"time":yesterday+" 15:00:00","bad_basis":True}])
        with sqlite3.connect(self.path) as c:
            c.execute("UPDATE ma55_subscriptions SET context_json=?,watermark=?",
                      (json.dumps(prior),yesterday+" 15:00:00"))
        self.cycle("09:45")
        with sqlite3.connect(self.path) as c:
            ctx = json.loads(c.execute("SELECT context_json FROM ma55_subscriptions").fetchone()[0])
        self.assertEqual(ctx["last"]["hour_as_of"],yesterday+" 15:00:00")
        self.assertEqual(ctx["daily"][-1]["time"],yesterday)
        self.assertTrue(all("bad_basis" not in b for b in ctx["hours"]+ctx["daily"]))

    def test_existing_watchlist_migration_and_manual_etf_api(self):
        with sqlite3.connect(self.path) as c:
            c.execute("INSERT INTO stock_watchlist VALUES('600000',1,0)")
            c.execute("INSERT INTO stock_watchlist VALUES('000001',0,0)")
        db.init_db()
        app = FastAPI(); register(app,None)
        with TestClient(app) as client, patch.object(em,"fetch",side_effect=AssertionError):
            self.assertEqual(client.get("/api/kline55/monitor?code=600000").json()["enabled"],1)
            self.assertEqual(client.get("/api/kline55/monitor?code=000001").json()["enabled"],0)
            self.assertEqual(client.post("/api/kline55/monitor?code=159915&enabled=true").json()["code"],"159915.SZ")
            self.assertEqual(client.post("/api/kline55/monitor?code=399001.SZ&enabled=true").status_code,400)

    def test_revisions_reset_stability_and_failed_requests_stop_after_budget(self):
        self.run_at("10:30",90)
        self.tape.set("60min","10:30",10.42,10,4020)
        self.run_at("10:30",120)
        self.assertIsNone(db.live55_subscription(CODE)[0]["watermark"])
        self.assertFalse(self.run_at("10:30",149))
        self.run_at("10:30",150)
        self.assertIsNotNone(db.live55_subscription(CODE)[0]["watermark"])
        broken = Mock(side_effect=em.NotReady("上游不可用"))
        for i in range(6): self.run_at("10:45",90+30*i,broken)
        self.assertEqual(broken.call_count, live.MAX_ATTEMPTS)
        self.assertIn("本根已停止重试",db.live55_subscription(CODE)[0]["status"])
        self.assertTrue(db.live55_subscription(CODE)[0]["watermark"].endswith("10:30:00"))
        self.push.assert_not_called()

    def test_multiple_symbols_get_the_same_slot_and_stale_result_never_pushes(self):
        db.live55_subscription("600000.SH",True)
        slot, now = at("10:30").strftime(em.STAMP), at("10:32").timestamp()
        a,b = (db.live55_claim(slot,now,4) for _ in range(2))
        self.assertEqual({a["code"],b["code"]},{"600000.SH",CODE})
        self.assertIsNone(db.live55_claim(slot,now+1,4))
        newer = db.live55_claim(slot,now+71,4)
        old = a if a["code"]==newer["code"] else b
        db.live55_finish(old,{},at("10:35"),"obsolete",0)
        self.assertNotEqual(db.live55_subscription(old["code"])[0]["status"],"obsolete")
        db.live55_subscription("600000.SH",False)
        self.cycle("10:45")
        at_signal = at("11:00").strftime(em.STAMP)
        job = db.live55_claim(at_signal,at("11:02").timestamp(),4)
        events = db.live55_finish(job,job["context"],at("11:10:01"),"expired",0,self.tape.analyze("11:00"))
        self.assertFalse(events)
        self.assertFalse(db.get_recent_watch_events())

    def test_cursor_does_not_skip_backlog(self):
        with sqlite3.connect(self.path) as c:
            for _ in range(5):
                c.execute("INSERT INTO watch_events(rule_id,code,event_type,priority,price,message,triggered_at) VALUES(0,'600000.SH','ma55_signal','normal',10,'55','2026-09-16 11:33:00')")
        self.assertEqual([r["id"] for r in db.get_recent_watch_events(limit=2,after_id=1)],[3,2])

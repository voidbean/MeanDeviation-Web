"""After-close reports never use real quotes, a live DB or a provider session in these tests."""
import datetime as dt
import multiprocessing
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pandas as pd
from fastapi import FastAPI
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient

from core import ma55_reports as store
from routes.ma55_report import register
from services import baostock55 as bao, ma55_scan as scan
from services.eastmoney55 import ends
from services.intraday55 import analyze

DAY = "2026-12-03"
DAYS = [t.date().isoformat() for t in pd.bdate_range(end=DAY, periods=90)]
A, B = "600000.SH", "000001.SZ"


def candle(t, op=10., cl=10., vol=1000., lo=None):
    return dict(time=t, open=op, close=cl, high=max(op, cl), low=min(op, cl) if lo is None else lo,
                volume=vol, amount=(op+cl)/2*vol)


def aggregate(rows):
    return dict(time=rows[-1]["time"], open=rows[0]["open"], close=rows[-1]["close"],
                high=max(r["high"] for r in rows), low=min(r["low"] for r in rows),
                volume=sum(r["volume"] for r in rows), amount=sum(r["amount"] for r in rows))


class Tape:
    def __init__(self):
        self.calls = []
        self.rows = {p: [] for p in bao.PERIODS}
        self.closed = []
        for day in DAYS:
            q = [candle(t) for t in ends(day, "15min")]
            if day == DAY:
                q[3] = candle(q[3]["time"], 10, 10.4, 4000)
                q[4] = candle(q[4]["time"], 10.4, 10.025, 650, 9.999)
                q[5] = candle(q[5]["time"], 10.025, 10.08, 1200)
                q[6:] = [candle(r["time"], 10.08, 10.08) for r in q[6:]]
            self.rows["15min"].extend(q)
            self.rows["60min"].extend(aggregate(q[i:i+4]) for i in range(0, 16, 4))
            self.rows["D"].append(dict(aggregate(q), time=day))

    def fetch(self, code, p, start, end):
        self.calls.append((code, p, start, end))
        num, ex = code.split(".")
        result = []
        for b in self.rows[p]:
            day = b["time"][:10]
            if start <= day <= end:
                r = dict(b, code=ex.lower()+"."+num, date=day, adjustflag="2")
                if p == "D":
                    r["tradestatus"] = "1"
                else:
                    r["time"] = b["time"].translate(str.maketrans("", "", "- :"))+"000"
                result.append(r)
        return result

    def close(self, graceful):
        self.closed.append(graceful)


class StrategyTests(unittest.TestCase):
    def setUp(self):
        self.feed = Tape()

    def test_morning_confirmations_both_setups_and_asof_evidence_not_just_close(self):
        c, w = bao.inspect_stock(self.feed, A, DAYS, 10.08)
        self.assertEqual(c["group"], "confirmed")
        self.assertTrue(all(any(p in r and "11:00 确认" in r and "10:30" in r and "10:45" in r for r in c["reasons"])
                            for p in ("60分钟波段", "15分钟做T")))
        self.assertEqual([len(w[p]) for p in bao.BARS_PER_DAY], [84, 176])
        daily = self.feed.rows["D"][-81:-1]
        args = (A, daily, w["60min"], w["15min"])
        self.assertEqual(analyze(*args)["events"], [])  # existing live logic must not re-alert
        session = analyze(*args, session_report=True)
        evt = session["events"][0]
        self.assertEqual(evt["source"], "baostock")
        self.assertEqual(evt["evidence"]["daily"]["as_of"], DAYS[-2])
        self.assertEqual(evt["evidence"]["hour_as_of"], DAY+" 10:30:00")
        self.assertEqual(evt["evidence"]["vwap"], sum(r["amount"] for r in w["15min"][-16:-10]) /
                         sum(r["volume"] for r in w["15min"][-16:-10]))
        self.assertEqual(c["as_of"], DAY+" 15:00:00")
        self.assertNotAlmostEqual(c["ma_day"], evt["evidence"]["daily"]["ma55"])
        evidence = c["evidence"]
        self.assertEqual(evidence["daily"]["as_of"], DAYS[-2])
        self.assertEqual(evidence["daily_at_close"]["time"], DAY)
        self.assertEqual(evidence["daily_at_close"]["volume_ratio"],
                         self.feed.rows["D"][-1]["volume"] / self.feed.rows["D"][-2]["volume"])
        self.assertEqual(evidence["signals"], session["summary"]["signals"])
        self.assertEqual(evidence["signals"][0]["evidence"]["confirmation"]["time"], DAY + " 11:00:00")
        self.assertEqual(evidence["recent_bars"]["60min"][-1]["time"], c["as_of"])
        self.assertNotIn("pending", analyze(*args)["summary"])  # report-only enrichment

    def test_incremental_equals_cold_and_rebases_prior_minutes(self):
        _, old = bao.inspect_stock(self.feed, A, DAYS[:-1], 10.)
        cold = bao.inspect_stock(self.feed, A, DAYS, 10.08)
        self.feed.calls.clear()
        self.assertEqual(bao.inspect_stock(self.feed, A, DAYS, 10.08, old), cold)
        self.assertEqual([(p, s) for _,p,s,_ in self.feed.calls], [("D", DAYS[-81]), ("60min", DAYS[-2]), ("15min", DAYS[-2])])
        # An older corporate-action/revision, not just the overlap day. Native D comparison triggers rebuild.
        for p, bars in old.items():
            b = next(b for b in bars if b["time"] == DAYS[-4]+" 15:00:00")
            b.update(open=5., high=5., low=5., close=5.)
        self.feed.calls.clear()
        self.assertEqual(bao.inspect_stock(self.feed, A, DAYS, 10.08, old), cold)
        self.assertEqual([p for _,p,_,_ in self.feed.calls], ["D", "60min", "60min", "15min", "15min"])

    def test_missing_stale_wrong_identity_cross_period_or_future_anchor_never_negative(self):
        for mutation in ("missing", "wrong date", "duplicate", "adjust", "volume", "bad anchor"):
            f = Tape()
            original = f.fetch
            def fetch(code,p,start,end):
                r = original(code,p,start,end)
                if p == "15min":
                    if mutation == "missing": r.pop()
                    if mutation == "wrong date": r[-1]["date"] = DAYS[-2]
                    if mutation == "duplicate": r[-1]["time"] = r[-2]["time"]
                    if mutation == "adjust": r[0]["adjustflag"] = "3"
                    if mutation == "volume": r[-1]["volume"] += 100
                return r
            f.fetch = fetch
            with self.subTest(mutation=mutation), self.assertRaises(bao.Missing):
                bao.inspect_stock(f, A, DAYS, 9 if mutation=="bad anchor" else 10.08)

    def test_near_is_observation_not_confirmation(self):
        c, _ = bao.inspect_stock(self.feed, A, DAYS[:-1], 10.)
        self.assertEqual(c["group"], "near")
        self.assertIn("尚未确认", c["reasons"][0])

    def test_late_hourly_breakout_is_pending_not_confirmed(self):
        q = [candle(t) for t in ends(DAY, "15min")]
        q[-1] = candle(q[-1]["time"], 10., 10.4, 4000.)
        self.feed.rows["15min"][-16:] = q
        self.feed.rows["60min"][-4:] = [aggregate(q[i:i+4]) for i in range(0,16,4)]
        self.feed.rows["D"][-1] = dict(aggregate(q), time=DAY)
        c, _ = bao.inspect_stock(self.feed, A, DAYS, 10.4)
        self.assertEqual(c["group"], "pending_setup")
        self.assertIn("60分钟波段：已突破，等缩量回踩", c["reasons"])
        pending = c["evidence"]["pending"]["60min"]
        self.assertEqual(pending["breakout"]["time"], c["as_of"])
        self.assertGreater(pending["breakout"]["ratio"], 1)
        self.assertIsNone(pending["pullback"])
        self.assertEqual(c["evidence"]["signals"], [])


class UniverseTests(unittest.TestCase):
    def setUp(self):
        boards = [(A,"主板"),(B,"主板"),("301001.SZ","创业板"),("688001.SH","科创板"),("920001.BJ","北交所"),
                  ("300999.SZ","主板"),("588000.SH","主板"),("689009.SH","CDR"),("900901.SH","主板")]
        self.meta = [dict(ts_code=c, market=m, curr_type="CNY", name="样本"+str(i), list_date="20200101",delist_date="")
                     for i,(c,m) in enumerate(boards)]
        self.meta[1]["list_date"] = DAY.replace("-", "")
    def query(self, ep, params, fields):
        if ep == "daily":
            return pd.DataFrame([dict(ts_code=r["ts_code"], close=10, vol=1, trade_date=DAY.replace("-", "")) for r in self.meta])
        return pd.DataFrame(self.meta if params["list_status"] == "L" else [])
    def test_permissions_are_independent_and_default_fail_closed(self):
        for flags, allowed in [(("main",),[B,A]),(("main","star"),[B,A,"688001.SH"]),
                               (("main","chinext"),[B,"301001.SZ",A])]:
            out, rows = scan.roster(DAY,DAYS,flags, self.query)
            self.assertEqual([r[0] for r in rows], allowed)
            self.assertEqual(out["北交所（无分钟数据）"],1)
            self.assertEqual(out["其他或板块未核实"],1)
            self.assertIn("上市", rows[0][-1])
        for v in ["main,typo", "star", "", "main,bj"]:
            with patch.dict("os.environ",MA55_SCAN_BOARDS=v), self.assertRaises(ValueError):
                scan.Settings.from_env()
        with patch.dict("os.environ",MA55_SCAN_TIME="16:00"), self.assertRaises(ValueError):
            scan.Settings.from_env()


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)/"scan.db"
        self.now = dt.datetime.fromisoformat(DAY+" 20:15").replace(tzinfo=scan.TZ)
        self.stop = threading.Event()
        self.cfg = scan.Settings()
        self.days = Mock(return_value=DAYS)
        self.roster = Mock(return_value=({"创业板":2},[(A,"沪主板",10.08,""),(B,"深主板",10.08,""),
                                                  ("600001.SH","新股",10.,"上市未满策略预热窗口")]))
        self.feed = Tape()
        self.anchors = Mock(return_value={A:10.08, B:10.08})
        self.tick = lambda: scan.run_due(self.path,self.cfg,self.stop,now=lambda:self.now,get_days=self.days,
                                          get_roster=self.roster,make_feed=lambda _:self.feed,get_anchors=self.anchors)
        self.entry = lambda: store.read(self.path, DAY)[1]

    def test_schedule_lock_freeze_resume_across_midnight_dedup(self):
        self.now -= dt.timedelta(hours=1)
        self.tick(); self.days.assert_not_called()
        self.now += dt.timedelta(hours=1)
        with store.exclusive(self.path):
            self.tick(); self.days.assert_not_called()
        real = self.feed.fetch
        def fail_on_a(code,*args):
            if code==A: raise bao.FeedPause("会话暂不可用")
            return real(code,*args)
        self.feed.fetch=fail_on_a
        self.tick()
        self.assertEqual(self.entry()["counts"],{"excluded":1,"checked":1,"todo":1})
        self.assertEqual(self.entry()["state"],"paused")
        self.assertEqual(self.feed.closed, [False])
        self.feed.fetch=real
        self.tick(); self.assertEqual(len(self.feed.closed),1)  # backoff
        self.cfg = scan.Settings(("main","star"))
        self.now += dt.timedelta(hours=5)
        self.tick(); r=self.entry()
        self.assertEqual((r["state"],r["counts"],r["boards"]),("complete",{"checked":2,"excluded":1},"main"))
        self.assertEqual([e["code"] for e in r["groups"]["confirmed"]], sorted([A,B]))
        self.roster.assert_called_once()
        self.tick()
        self.assertEqual([code for code,p,*_ in self.feed.calls if p=="D"],[B,A])
        self.assertNotIn("600001.SH",[c for c,*_ in self.feed.calls])

    def test_missing_retried_only_once_and_other_stocks_do_not_repeat(self):
        real = self.feed.fetch
        self.feed.fetch = lambda code,p,s,e: [] if (code,p)==(A,"15min") else real(code,p,s,e)
        self.tick(); self.assertEqual(self.entry()["state"],"waiting")
        self.now += dt.timedelta(minutes=16)
        self.tick(); self.assertEqual((self.entry()["state"],self.entry()["counts"]["missing"]),("partial",1))
        self.now += dt.timedelta(minutes=16); self.tick()
        self.assertEqual([c for c,p,*_ in self.feed.calls if p=="D"],[B,A,A])

    def test_late_raw_anchor_fills_only_missing_stock_not_verified_close(self):
        self.roster.return_value=({},[(A,"甲",10.08,""),(B,"乙",None,"")])
        self.anchors.return_value={A:99.,B:10.08}
        self.tick(); self.assertEqual(self.entry()["state"],"waiting")
        self.now+=dt.timedelta(minutes=16); self.tick()
        self.assertEqual(self.entry()["counts"],{"checked":2})
        self.anchors.assert_called_once_with(DAY)
        with store.writer(self.path) as con:
            self.assertEqual(dict(con.execute("SELECT code,raw_close FROM stocks")),{A:10.08,B:10.08})

    def test_no_calendar_no_quotes_holiday_and_disabled(self):
        self.cfg=scan.Settings(enabled=False); self.tick(); self.assertFalse(self.path.exists())
        self.cfg=scan.Settings()
        self.days.side_effect=ValueError("calendar_missing")
        self.tick(); self.assertIsNone(self.entry()["total"]); self.assertEqual(self.entry()["state"],"paused")
        self.now+=dt.timedelta(minutes=20)
        self.days.side_effect=None; self.days.return_value=DAYS[:-1]; self.tick()
        self.assertIsNone(self.entry()); self.assertFalse(self.roster.called or self.feed.calls)

    def test_blacklist_does_not_retry_even_on_next_day_and_persists(self):
        self.feed.fetch=Mock(side_effect=bao.Blacklisted("IP 暂停"))
        self.tick(); self.assertEqual(self.entry()["state"],"paused")
        self.assertEqual(self.entry()["counts"]["todo"],2)
        self.now+=dt.timedelta(days=1)
        self.tick()
        self.assertEqual(self.feed.fetch.call_count,1)
        self.assertEqual(store.read(self.path)[2],"IP 暂停")

    def test_quota_durable_by_wall_day(self):
        with store.writer(self.path) as c:
            self.assertTrue(store.reserve(c,DAY,2)); self.assertTrue(store.reserve(c,DAY,2))
        with store.writer(self.path) as c:
            self.assertFalse(store.reserve(c,DAY,2))
            self.assertTrue(store.reserve(c,"2026-12-04",2))
            self.assertEqual(dict(c.execute("SELECT day,count FROM usage")),{DAY:2,"2026-12-04":1})

    def test_damaged_optional_cache_falls_back_to_cold_window(self):
        with store.writer(self.path) as con, con:
            con.execute("INSERT INTO windows VALUES(?,?)", (A, b"broken blob"))
            self.assertIsNone(store.cache(con, A))
        self.tick()
        self.assertEqual(self.entry()["state"], "complete")
        with store.writer(self.path) as con:
            self.assertEqual(len(store.cache(con, A)["60min"]), 84)

    def test_real_spawned_worker_can_stop_without_touching_market(self):
        with store.writer(self.path) as con, con:
            con.execute("INSERT INTO provider_block VALUES(1,'test: offline')")
        ctx = multiprocessing.get_context("spawn")
        stop = ctx.Event()
        worker = ctx.Process(target=scan.scheduled, args=(stop,self.path,self.cfg))
        worker.start()
        try:
            until = time.monotonic()+15
            while not Path(str(self.path)+"-lock").exists() and time.monotonic()<until and worker.is_alive():
                time.sleep(.05)
            self.assertTrue(Path(str(self.path)+"-lock").exists())
        finally:
            stop.set()
            worker.join(5)
            if worker.is_alive():
                worker.terminate()
                worker.join(5)
        self.assertEqual(worker.exitcode,0)
        self.assertEqual(store.read(self.path),([],None,"test: offline"))

    def test_web_reads_snapshot_only_and_wrong_date_does_not_fallback(self):
        app=FastAPI();register(app,Jinja2Templates(directory="templates"))
        client=TestClient(app)
        with patch.object(store,"db_path",return_value=self.path):
            self.assertIn("尚无扫描记录",client.get("/ma55-report").text)
            self.assertFalse(self.path.exists())
            self.assertEqual(client.post("/ma55-report").status_code,405)
            self.tick()
            r=client.get("/ma55-report")
            self.assertEqual(r.status_code,200)
            for s in ("沪深主板","当日已确认","股票","11:00","60分钟波段",B,"/limit-down"):
                self.assertIn(s,r.text)
            self.assertIn("没有已保存的扫描",client.get("/ma55-report?day=2025-01-01").text)
            self.assertEqual(client.get("/ma55-report?day=unknown").status_code,422)
            self.assertEqual(len(self.feed.closed),1)


class AnonymousFeedTests(unittest.TestCase):
    def test_no_credentials_and_only_one_relogin_on_expired_session(self):
        ok=SimpleNamespace(error_code="0")
        fields="date,code,open,high,low,close,volume,amount,adjustflag,time".split(",")
        sdk=Mock(); sdk.login.return_value=ok
        sdk.query_history_k_data_plus.side_effect=[SimpleNamespace(error_code="10001001"),
                                                   SimpleNamespace(error_code="0",fields=fields,next=lambda:False)]
        charge=Mock()
        f=bao.BaoFeed(charge,sdk)
        with patch("services.baostock55.time.sleep"), patch.object(f,"disconnect") as close:
            self.assertEqual(f.fetch(A,"15min",DAY,DAY),[])
            self.assertEqual(sdk.login.call_count,2); sdk.login.assert_called_with()
            close.assert_called_once(); self.assertEqual(charge.call_count,4)
            a, kw=sdk.query_history_k_data_plus.call_args
            self.assertEqual((a[0],kw["frequency"],kw["adjustflag"]),("sh.600000","15","2"))
            sdk.query_history_k_data_plus.side_effect=[SimpleNamespace(error_code="10001011")]
            with self.assertRaises(bao.Blacklisted): f.fetch(A,"60min",DAY,DAY)
            f.close(False); sdk.logout.assert_not_called()

import contextlib
import datetime as dt
import io
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd
from fastapi import FastAPI
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient

from core import config, db, limit_down_reports as store
from core.watch_execution import read_event_details, submit_feedback
from routes import limit_down as web
from services import limit_down as scan
from services.limit_down_schedule import ReportScheduler, TZ


DAYS = [d.strftime("%Y%m%d") for d in pd.bdate_range("2026-11-02", "2026-12-02")]
D0, D1, D2 = DAYS[-3:]
CODE = "600001.SH"


class Feed:
    """Day slices as returned by the official API, including paging and empty suspensions."""
    def __init__(self, codes=(CODE,)):
        self.tables = {("stock_basic", "L"): [dict(ts_code=c, market="主板", curr_type="CNY",
                                                    list_date="20010101", delist_date=None) for c in codes]}
        self.calls = []
        for day in DAYS[-7:]:
            self.tables["daily", day] = [dict(ts_code=c, trade_date=day, close=10., low=9.8, vol=500) for c in codes]
            self.tables["stk_limit", day] = [dict(ts_code=c, trade_date=day, down_limit=9., up_limit=11.) for c in codes]

    def __call__(self, api, params, *, fields):
        self.calls.append((api, params.copy()))
        key = params.get("list_status") or params.get("trade_date")
        rows = self.tables.get((api, key), [])
        if isinstance(rows, Exception):
            raise rows
        start = params['offset']
        return pd.DataFrame(rows[start:start + params["limit"]], columns=fields.split(","))

    def row(self, api, day, code=CODE):
        return next(r for r in self.tables[api, day] if r['ts_code'] == code)

    def hit(self, day, code=CODE, volume=300, close=9.):
        self.row("daily", day, code).update(low=9., close=close, vol=volume)

    def report(self):
        return scan.collect_report(DAYS, self)


class ShapeTests(unittest.TestCase):
    def test_new_shrinking_nonshrinking_rebound_continued_and_volume_baseline(self):
        codes = (CODE, "300001.SZ", "920111.BJ", "002004.SZ", "000005.SZ")
        f = Feed(codes)
        for c in codes:
            f.hit(D1, c)
        f.hit(D2, CODE, 90)
        f.hit(D2, codes[1], 450)
        f.hit(D2, codes[2], 600, 9.5)
        f.hit(D0, codes[3]); f.hit(D2, codes[3])
        # 刚好碰过跌停价的前一日，没有收跌停。
        f.hit(D1, codes[4], close=9.8); f.hit(D2, codes[4])
        f.tables["bak_basic", D2] = [dict(ts_code=CODE, trade_date=D2, name="*ST示例", industry="机械")]
        f.tables["limit_list_d", D2] = [dict(ts_code=c, trade_date=D2, open_times=0) for c in (CODE, codes[1])]
        r = f.report()
        self.assertTrue(r["complete"])
        self.assertEqual((r["total"], r["checked"], r["missing"]), (5, 5, 0))
        new, flat = r["new"]
        self.assertEqual((new['code'], new['ratio'], new['shrinking'], new['median5']), (CODE, .3, True, 500))
        self.assertEqual((new['industry'], new['opens'], flat['opens'], flat['shrinking']), ('机械', None, 0, False))
        self.assertEqual([x["code"] for x in r["rebound"]], [codes[2]])
        self.assertEqual([x["code"] for x in r["continued"]], [codes[3]])

    def test_daily_price_grid_not_pct_loss_and_dated_limits(self):
        f = Feed()
        # 实际价格四舍五入后不是整 -10%，也可能是不同板块/风险警示比例。
        for d, limit in ((D1, 3.17), (D2, 2.54)):
            f.row('stk_limit', d)['down_limit'] = limit
            f.row('daily', d).update(low=limit, close=limit)
        self.assertEqual(len(f.report()['new']), 1)
        f.row('daily', D2)['close'] = 2.5401
        self.assertFalse(f.report()['complete'])
        f.row('daily', D2).update(low=2.55, close=2.55)
        self.assertEqual(f.report()['new'], [])

    def test_confirmed_full_halt_ipo_and_no_limit_skip_but_no_invented_exemptions(self):
        codes = (CODE, "300001.SZ", "920111.BJ", "002004.SZ", "000005.SZ", "600006.SH")
        f = Feed(codes)
        f.hit(D0); f.hit(D2)
        del f.tables['daily', D1][0]
        f.tables['suspend_d', D1] = [dict(ts_code=CODE, trade_date=D1, suspend_type='S', suspend_timing=None)]
        f.row('stock_basic', 'L', codes[1])['list_date'] = DAYS[-5]  # 沪深新股前五个交易日
        f.row('stock_basic', 'L', codes[2])['list_date'] = DAYS[-3]  # 北交所只排除上市首日
        f.hit(D1, codes[2]); f.hit(D2, codes[2])
        f.row('stk_limit', D2, codes[3]).update(down_limit=.01, up_limit=99999.999)
        f.row('stk_limit', D2, codes[4])['down_limit'] = None  # 缺字段不是当日无限价
        f.tables['suspend_d', D2] = [dict(ts_code=codes[5], trade_date=D2, suspend_type='S', suspend_timing='10:00-10:30')]
        f.row('daily', D2, codes[5])['vol'] = 0
        r = f.report()
        self.assertFalse(r['complete'])
        self.assertEqual((r['excluded'], r['missing'], r['checked']), (3, 2, 1))
        self.assertEqual([x['code'] for x in r['new']], [codes[2]])

    def test_universe_not_a_join_of_available_quotes_and_no_ex_post_survivorship(self):
        f = Feed()
        f.tables['stock_basic', 'D'] = [dict(ts_code='300999.SZ', market='创业板', curr_type='CNY',
                                                   list_date='20200101', delist_date='20261203')]
        f.tables['stock_basic', 'L'] += [dict(ts_code=c, market='主板', curr_type='CNY', list_date=d, delist_date=None)
             for c, d in [('510300.SH','20200101'), ('900901.SH','20200101'), ('000002.SZ','20261203')]]
        r = f.report()
        self.assertEqual((r['total'], r['checked'], r['missing'], r['complete']), (2, 1, 1, False))
        f.tables['stock_basic','L'] = []
        self.assertIsNone(f.report()['total'])

    def test_partial_history_does_not_fake_a_fresh_second_board(self):
        f = Feed(); f.hit(D1); f.hit(D2)
        f.tables['daily', D0] = []
        r = f.report()
        self.assertFalse(r['complete'])
        self.assertEqual((len(r['new']), len(r['uncertain']), r['missing']), (0, 1, 1))
        self.assertIsNone(r['uncertain'][0]['median5'])
        f.tables['suspend_d', D0] = [dict(ts_code=CODE, trade_date=D0, suspend_type='S', suspend_timing=None)]
        r = f.report()
        self.assertTrue(r['complete'])
        self.assertEqual(len(r['new']), 1)
        self.assertIsNone(r['new'][0]['median5'])

    def test_suspension_requires_explicit_full_day_evidence(self):
        self.assertEqual(scan._full_halts({
            'full': {'suspend_type': 'S', 'suspend_timing': None},
            'unknown': {'suspend_type': 'S'},
            'partial': {'suspend_type': 'S', 'suspend_timing': '10:00-11:00'},
            'resumed': {'suspend_type': 'R', 'suspend_timing': ''},
        }), {'full'})

    def test_optional_enrichment_cannot_block_publication_or_imply_zero_openings(self):
        f = Feed(); f.hit(D1); f.hit(D2)
        f.tables['limit_list_d', D2] = RuntimeError('secret-not-for-output')
        f.tables['daily', DAYS[-7]] = []
        r = f.report()
        self.assertTrue(r['complete'])
        self.assertIsNone(r['new'][0]['median5'])
        self.assertIsNone(r['new'][0]['opens'])
        self.assertNotIn('secret-not-for-output', str(r))
        self.assertTrue(r['issues'])

    def test_wrong_day_or_truncated_pages_do_not_produce_zero_hits(self):
        f = Feed((CODE, '300001.SZ'))
        with patch.object(scan, 'PAGE', 1):
            r = f.report()
            self.assertTrue(r['complete'])
            self.assertTrue(any(p['offset'] == 2 for a,p in f.calls if a == 'daily'))
        f.row('daily', D2)['trade_date'] = D1
        self.assertFalse(f.report()['complete'])
        f.row('daily', D2)['trade_date'] = D2
        f.tables['stk_limit', D2] *= 2
        self.assertFalse(f.report()['complete'])


class DailyJobTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = str(Path(temp.name) / 'demo.db')
        with patch.object(db, 'DB_PATH', self.path), contextlib.redirect_stdout(io.StringIO()):
            db.init_db()
        self.calendar = Mock(return_value=DAYS)
        self.feed = Feed()
        self.collect = Mock(side_effect=lambda days: scan.collect_report(days, self.feed))
        self.publish = Mock()
        self.set_time(15,59)
        self.job = self.scheduler()

    def set_time(self, h, m, day=dt.date(2026,12,2)):
        self.now = dt.datetime.combine(day, dt.time(h,m), TZ).astimezone(dt.timezone.utc)

    def scheduler(self):
        return ReportScheduler(self.path, self.calendar, self.collect, lambda: self.now, self.publish)

    def data(self):
        return store.read(self.path)[1]

    def test_statutory_holiday_and_working_saturday_generate_neither_report_nor_market_query(self):
        for day in (dt.date(2026,10,1), dt.date(2026,10,10), dt.date(2026,10,11)):
            self.set_time(16,0,day)
            self.calendar.return_value = ["20260930"]  # 当天经交易日历确认为休市
            self.job.tick()
            self.set_time(17,5,day); self.job.tick()
        self.assertEqual(self.calendar.call_count, 3)
        self.assertIsNone(self.data())
        self.collect.assert_not_called(); self.publish.assert_not_called()

    def test_calendar_failure_never_falls_back_to_a_weekday_and_recovers_next_slot(self):
        self.calendar.side_effect = [RuntimeError('down'), DAYS]
        self.set_time(16,0); self.job.tick(); self.job.tick()
        self.assertIsNone(self.data()); self.collect.assert_not_called()
        self.set_time(16,15); self.job.tick()
        self.assertTrue(self.data()['report']['complete'])

    def test_calendar_requires_explicit_open_and_all_dates_across_long_holiday(self):
        day = dt.date(2026,10,8)
        def query(api, params):
            self.assertEqual((api, params['exchange']), ('trade_cal', 'SSE'))
            days = pd.date_range(params['start_date'], params['end_date'])
            return pd.DataFrame([dict(cal_date=d.strftime('%Y%m%d'), exchange='SSE',
                is_open=int(d.weekday()<5 and not '20261001'<=d.strftime('%Y%m%d')<='20261007')) for d in days])
        self.assertEqual(scan.market_days(day,query)[-2:], ['20260930','20261008'])
        with self.assertRaisesRegex(ValueError, 'calendar_incomplete'):
            scan.market_days(day, lambda api,p: query(api,p).iloc[:-1])

    def test_complete_zero_only_scans_first_and_final_across_worker_restarts(self):
        self.job.tick(); self.calendar.assert_not_called()
        self.set_time(16,0); self.job.tick(); self.scheduler().tick()
        self.assertTrue(self.data()['report']['complete'])
        for m in (15,30):
            self.set_time(16,m); self.job.tick(); self.scheduler().tick()
        self.set_time(17,5); self.job.tick(); self.scheduler().tick()
        self.assertEqual(self.collect.call_count, 2); self.publish.assert_called_once()
        self.assertEqual((self.data()['last_slot'],store.read(self.path)[0]), ('17:05',['2026-12-02']))

    def test_partial_retry_same_report_and_revised_final_notice_has_no_trade_controls(self):
        self.feed.tables['daily', D2] = []
        self.set_time(16,0); self.job.tick()
        self.assertEqual(self.data()['report']['missing'],1); self.publish.assert_not_called()
        self.set_time(16,15); self.job.tick()
        self.assertEqual(self.data()['last_slot'],'16:15')
        self.feed = Feed()
        self.set_time(16,30); self.job.tick()
        self.assertTrue(self.data()['report']['complete']); self.publish.assert_called_once()
        self.feed.hit(D1); self.feed.hit(D2,CODE,100)
        self.set_time(17,5); self.job.tick()
        self.assertEqual(len(self.data()['report']['new']),1)
        self.assertEqual(self.publish.call_count,2)
        with contextlib.closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM limit_down_reports').fetchone()[0],1)
            events = read_event_details(conn)
        self.assertEqual(len(events),2)
        for item in events:
            self.assertEqual((item['report_date'],item['price'],item['observation_only'],item['action']),
                             ('2026-12-02',None,True,None))
            with self.assertRaisesRegex(ValueError,'日报'):
                submit_feedback(self.path,item['id'],{'action':'disable'})

    def test_final_failure_preserves_published_snapshot_and_surfaces_failed_reconciliation(self):
        self.set_time(16,0); self.job.tick()
        old = self.data()
        self.feed.tables['daily',D2] = []
        self.set_time(17,8); self.scheduler().tick()
        latest = self.data()
        self.assertEqual((latest['report'],latest['as_of']), (old['report'],old['as_of']))
        self.assertIn('仍展示上一次',latest['check_note'])
        self.publish.assert_called_once()

    def test_optional_details_can_fill_in_without_a_duplicate_publication(self):
        self.feed.hit(D1); self.feed.hit(D2)
        self.set_time(16,0); self.job.tick()
        self.feed.tables['bak_basic',D2] = [dict(ts_code=CODE, trade_date=D2, name='复核样本', industry='机械')]
        self.set_time(17,5); self.job.tick()
        self.assertEqual(self.data()['report']['new'][0]['industry'], '机械')
        self.publish.assert_called_once()

    def test_crash_lease_fences_stale_writer_and_can_resume_after_last_slot(self):
        day='2026-12-02'; epoch=self.now.timestamp()
        _,old=store.claim(self.path,day,'16:00',epoch)
        self.assertEqual(store.claim(self.path,day,'16:00',epoch+1)[0],'busy')
        _,new=store.claim(self.path,day,'17:05',epoch+4000)
        self.assertIsNotNone(new)
        self.assertIsNone(store.finish(self.path,day,'16:00',old,'old',self.feed.report()))
        self.assertIsNotNone(store.finish(self.path,day,'17:05',new,'new',self.feed.report()))
        self.assertEqual(self.data()['last_slot'],'17:05')

    def test_unreadable_archive_is_not_a_zero_report_or_an_empty_new_database(self):
        missing = str(Path(self.path).with_name("missing.db"))
        app = FastAPI()
        web.register(app, Jinja2Templates(directory=str(Path(__file__).resolve().parents[1]/'templates')))
        with patch.object(config, 'DB_PATH', missing):
            response = TestClient(app).get('/limit-down')
        self.assertEqual(response.status_code, 503)
        self.assertIn('日报存档暂时无法读取', response.text)
        self.assertFalse(Path(missing).exists())

    def test_route_empty_partial_complete_and_exact_date_selection_are_read_only(self):
        app = FastAPI()
        web.register(app,Jinja2Templates(directory=str(Path(__file__).resolve().parents[1]/'templates')))
        client = TestClient(app)
        with patch.object(config,'DB_PATH',self.path):
            self.assertIn('尚无盘后日报',client.get('/limit-down').text)
            self.feed.tables['daily',D2] = []
            self.set_time(16,0);self.job.tick()
            partial = client.get('/limit-down').text
            self.assertIn('尚不能给出全市场结论',partial)
            self.assertNotIn('本交易日无此形态',partial)
            self.feed=Feed(); self.set_time(16,15);self.job.tick()
            self.assertIn('本交易日无此形态',client.get('/limit-down?day=2026-12-02').text)
            self.assertIn('没有已保存的日报',client.get('/limit-down?day=2026-10-01').text)
            self.assertEqual(client.get('/limit-down?day=bad-input').status_code,422)
            self.assertEqual(self.collect.call_count,2)


if __name__ == '__main__':
    unittest.main()

import datetime as dt
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd
from fastapi.testclient import TestClient

import core.db as db
from app import app
from routes import main
from services import indicators, watchlist
from services.etf_kline import TZ
from core.strategy import calculate_strategy


def at(day="2026-12-02", time="10:00"):
    return dt.datetime.fromisoformat(day + 'T' + time).replace(tzinfo=TZ)


class WatchlistTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "watch.db")
        for module in (db, indicators):
            p = patch.object(module, 'DB_PATH', self.path)
            p.start()
            self.addCleanup(p.stop)
        db.init_db()
        self.client = TestClient(app)  # deliberately no lifespan / background workers
        self.addCleanup(self.client.close)

    def get(self, codes, now):
        with patch.object(main, 'COMMON_STOCKS', [{'code': c} for c in codes]), \
             patch.object(main, 'local_now', return_value=now), \
             patch.object(main, '_watchlist_session', side_effect=lambda day: day):
            r = self.client.get('/api/common_stocks_status')
            r.raise_for_status()
            return r.json()

    def test_one_batch_only_signal_and_no_detail_side_effects(self):
        db.save_portfolio('600000', 10, 15, 9, 11, 100)
        db.save_portfolio('000001.SZ', 100, 12, 8, 102, 0)  # 清仓后成本/最高价不能形成持仓信号
        frame = pd.DataFrame([dict(code=c, price=p, high=h, volume=v, date=d, time='09:59:56', name=c) for c,p,h,v,d in [
            ('000001', 10, 11, 200, '2026-12-02'), ('600003', 4, 5, 0, '2026-12-02'),
            ('600000', 11, 13, 100, '2026-12-02'), ('600004', 20, 22, 20, '2026-12-01'),
            ('600005', float('nan'), 11, 200, '2026-12-02')]])
        codes = ['600000', '000001.SZ', '600003', '600004', '600005', '600006']
        with patch.object(watchlist.ts, 'get_realtime_quotes', return_value=frame) as quote, \
             patch.object(main, 'calculate_8848', side_effect=AssertionError("不应调用完整个股分析")):
            data = self.get(codes, at())
        quote.assert_called_once_with(['sh600000', 'sz000001', 'sh600003', 'sh600004', 'sh600005', 'sh600006'])
        first, second, *missing = data['stocks']
        self.assertEqual([r['code'] for r in data['stocks']], codes)
        self.assertEqual(first['signal'], calculate_strategy(11, 10, 13, 15, 9, True)['signal'])
        self.assertEqual(first['stop_loss'], 9.3)
        self.assertIn('F618=', first['tooltip'])
        self.assertEqual((second['signal'], second['stop_loss']), (calculate_strategy(10, 0, 11, 12, 8, True)['signal'], 8))
        self.assertEqual(first['as_of'], '2026-12-02 09:59:56')
        self.assertTrue(all(r['error'] for r in missing))
        self.assertEqual(data['refresh_after_ms'], 30000)
        with sqlite3.connect(self.path) as conn:
            for table in ('daily_records', 'stock_name_cache'):
                self.assertEqual(conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0], 0)
        self.assertEqual(db.get_portfolio('600000')['max_price'], 11)

    def test_offhours_and_upstream_failure_use_dated_latest_rows(self):
        with sqlite3.connect(self.path) as c:
            c.executemany('INSERT INTO intraday_snapshots(code,date,time,price,high) VALUES(?,?,?,?,?)', [
                ('600000','2026-12-02','14:58',9,10), ('600001','2026-12-01','14:59',11,12),
                ('600000','2026-12-03','10:00',99,100)])
            c.executemany('INSERT INTO daily_records(code,date,close,high,name) VALUES(?,?,?,?,?)', [
                ('600000','2026-12-02',8,11,'甲'), ('600001','2026-12-02',12,13,'乙')])
        with patch.object(watchlist.ts, 'get_realtime_quotes', side_effect=OSError('offline')) as upstream:
            data = self.get(['600000','600001','600002'], at(time='18:30'))
            upstream.assert_not_called()
            self.assertEqual(data['refresh_after_ms'], 15 * 3600 * 1000)
            market = self.get(['600000','600001','600002'], at(time='14:59'))
            upstream.assert_called_once()
        self.assertEqual(data['stocks'], market['stocks'])
        a, b, missing = data['stocks']
        self.assertEqual((a['current_price'], a['source'], a['as_of']), (9, '分钟快照', '2026-12-02 14:58'))
        self.assertEqual((b['current_price'], b['source'], b['as_of']), (12, '日线记录', '2026-12-02'))
        self.assertTrue(missing['error'])

    def test_exchange_qualified_cache_fallback_never_uses_an_identically_numbered_index(self):
        with sqlite3.connect(self.path) as c:
            c.executemany("INSERT INTO daily_records(code,date,close,high) VALUES(?,'2026-12-01',?,?)",
                          [('000001',10,11), ('000001.SH',3200,3300), ('920001.BJ',24,25)])
        with patch.object(watchlist.ts, 'get_realtime_quotes', side_effect=AssertionError("歧义证券不能混批")):
            rows = self.get(['sz000001','sh000001','bj920001','invalid'], at())['stocks']
        self.assertEqual([r.get('current_price') for r in rows], [10,3200,24,None])

    def test_session_boundaries_weekend_holiday_and_resume(self):
        same_day = Mock(side_effect=lambda day: day)
        for now, due, live in [('09:29','09:30',False), ('09:30','09:30:30',True),
                               ('11:29:55','11:30',True), ('11:30','13:00',False),
                               ('13:00','13:00:30',True), ('14:59:58','15:00',True)]:
            self.assertEqual(watchlist.refresh_window(at(time=now), same_day), (live, at(time=due)))
        for day, t in [('2026-12-04','15:00'), ('2026-12-05','10:00')]:
            self.assertEqual(watchlist.refresh_window(at(day,t), None), (False, at('2026-12-07','09:30')))
        holiday = lambda day: dt.date(2026, 10, 8)
        self.assertEqual(watchlist.refresh_window(at('2026-10-01','10:00'), holiday), (False, at('2026-10-08','09:30')))

    def test_snapshot_maintains_high_watermark_and_name_without_an_open_page(self):
        db.save_portfolio('600000', 10, 15, 8, 11, 100)
        for minute, high in [('10:01',13),('10:02',12)]:
            indicators._save_intraday_snapshot('600000', '2026-12-02', minute, 10, 10, high, 9, 100, 1, '测试股份')
        self.assertEqual(db.get_portfolio('600000')['max_price'], 13)
        with patch.object(main, 'COMMON_STOCKS', [{'code':'600000'}, {'code':'600001'}]), \
             patch.object(watchlist.ts, 'get_realtime_quotes', side_effect=AssertionError("首页不得逐只联网")):
            self.assertEqual([r['name'] for r in main.build_common_stocks_with_name()], ['测试股份', ''])
        db.save_portfolio('600000', 0, 15, 8, 0, 0)
        indicators._save_intraday_snapshot('600000', '2026-12-02', '10:03', 10, 10, 14, 9, 100, 1)
        with sqlite3.connect(self.path) as c:
            self.assertEqual(c.execute("SELECT max_price FROM portfolio WHERE code='600000'").fetchone()[0], 0)

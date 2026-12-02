import datetime as dt
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import app
from core import db
from services import monitor


class WatchEventPageTest(unittest.TestCase):
    def test_one_statement_keeps_pagination_execution_and_health_contracts(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / 'events.db')
            with patch.object(db, 'DB_PATH', path), patch.object(monitor, 'DB_PATH', path):
                db.init_db()
                db.save_watch_plans([dict(code='600000',name='测试',rules=[
                    dict(type='breakout',price=10,priority='opportunity',message='建仓',action='entry')])], '2026-12-02')
                db.save_portfolio('600000',9,11,7,12,200)
                with sqlite3.connect(path) as c:
                    rule = c.execute('SELECT id FROM watch_rules').fetchone()[0]
                    c.executemany("INSERT INTO watch_events(rule_id,code,event_type,priority,price,message,triggered_at) VALUES(?,?,?,'observe',10,'测试','2026-12-02 10:00')",
                                  [(rule,'600000','breakout')] * 49 + [(0,'600001.SH','ma55_signal')])
                    c.executemany("INSERT INTO trade_log(code,trade_time,direction,price,volume) VALUES(?,?,?,10,?)",
                                  [('600000.SH','2026-12-02 10:00','买入',60), ('600000','2026-12-02 10:00','买入',20),
                                   ('600000.SZ','2026-12-02 10:00','买入',90), ('600000','2026-12-01 10:00','买入',70),
                                   ('600000','2026-12-02 10:01','卖出',20)])
                    for key, qty, voided in [('a',10,None),('b',40,'2026-12-02')]:
                        c.execute("""INSERT INTO watch_executions(request_id,rule_id,quantity,voided_at,
                            payload_json,event_id,code,trade_log_id,before_json,after_json,created_at)
                            VALUES(?,?,?,?,'{}',1,'600000',0,'{}','{}','2026-12-02')""",(key,rule,qty,voided))
                    today = dt.date.today().isoformat()
                    c.execute("INSERT INTO stock_watchlist(code,enabled,updated_at) VALUES('600000',1,0)")
                    c.executemany("INSERT INTO intraday_snapshots(code,date,time) VALUES(?,?,?)", [
                        ('600000',today,'10:15'), ('600000','2000-01-01','15:00'), ('600001',today,'11:00')])
                queries = []
                connect = sqlite3.connect
                def trace(*args, **kw):
                    c = connect(*args, **kw)
                    c.set_trace_callback(queries.append)
                    return c
                with patch('sqlite3.connect', side_effect=trace) as connections:
                    events = db.get_recent_watch_events()
                self.assertEqual((connections.call_count,len(queries)), (1,1))
                self.assertEqual(len(events),50)
                ma55, item = events[:2]
                self.assertIsNone(ma55['sellable_without_tplus1'])
                self.assertEqual((ma55['strategy_source'],ma55['execution_status']), ('ma55','observe'))
                self.assertEqual((item['holding'], item['today_bought'], item['sellable_without_tplus1']), (200,80,120))
                self.assertEqual((item['filled_quantity'],item['last_execution_id']), (10,1))
                self.assertEqual(db.get_tplus1_position_snapshot('600000','2026-12-02')['today_bought'], 80)
                client = TestClient(app)
                try:
                    def page(params):
                        r = client.get('/api/watch_events', params=params); r.raise_for_status()
                        return [v['id'] for v in r.json()['events']]
                    self.assertEqual(page({'limit':2}), [49,50])
                    self.assertEqual(page({'after_id':2,'limit':2}), [3,4])
                    self.assertEqual(page({'after_id':0,'oldest_first':'true','limit':2}), [1,2])
                    self.assertEqual(client.get('/api/watch_health').json()['latest_time'], '10:15')
                finally:
                    client.close()

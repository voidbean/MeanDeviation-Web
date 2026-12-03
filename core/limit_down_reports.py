"""每日一份日报；跨 worker 抢占时点，结果与网页通知同事务提交。"""
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4


def init_schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS limit_down_reports (
        trade_date TEXT PRIMARY KEY, last_slot TEXT NOT NULL DEFAULT '',
        lease TEXT, lease_until INTEGER NOT NULL DEFAULT 0,
        last_attempt TEXT, as_of TEXT, check_note TEXT NOT NULL DEFAULT '',
        complete INTEGER NOT NULL DEFAULT 0, payload TEXT
    )""")


def claim(path, day, slot, now, *, manual=False):
    """同一个租约同时保护定时和手动任务。手动可补同批次缺数，不抢跑以后的时点。"""
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("""SELECT last_slot,complete,lease_until,check_note,
            CAST(strftime('%s',last_attempt || '+08:00') AS INTEGER)
            FROM limit_down_reports WHERE trade_date=?""", (day,)).fetchone()
        if row:
            last_slot, complete, lease_until, check_note, last_attempt = row
            if lease_until > now:
                return "busy", None
            if manual:
                if complete and not check_note:
                    return "complete", None
                if last_attempt is not None and now < last_attempt + 60:
                    return "cooldown", None
            elif last_slot >= slot or (complete and slot != "17:05"):
                return "done", None
        lease = uuid4().hex
        conn.execute("""INSERT INTO limit_down_reports(trade_date,lease,lease_until) VALUES(?,?,?)
            ON CONFLICT(trade_date) DO UPDATE SET lease=excluded.lease,lease_until=excluded.lease_until""",
            (day, lease, int(now) + 12 * 60))
        return "claimed", lease


def _notice_key(report):
    # 行业、常态量或开板统计晚到，只补正文，不为同一筛选结论再发提醒。
    return tuple(sorted((group, row["code"], row["shrinking"])
                        for group in ("new", "rebound", "continued") for row in report[group]))


def finish(path, day, slot, lease, timestamp, report, error=""):
    """复核失败保留已发布的完整快照，不能用空响应冲掉它。"""
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT payload,as_of FROM limit_down_reports WHERE trade_date=? AND lease=?",
                           (day, lease)).fetchone()
        if not row:
            return None
        old = json.loads(row[0]) if row[0] else None
        as_of = row[1]
        event = None
        if report is None or (old and not report["complete"] and (old["complete"] or report["total"] is None)):
            if report:
                count = report["missing"]
                error = f"复核仍缺 {count} 只的数据。" if count else "复核未取得完整的股票池或行情。"
            if old:
                error += " 仍展示上一次核对的快照。"
            report = old
        else:
            as_of = timestamp
            if report["complete"] and (not old or not old["complete"] or _notice_key(report) != _notice_key(old)):
                verb = "已更新" if old and old["complete"] else "已发布"
                message = (f"{day} 双跌停日报{verb}：新增双板 {len(report['new'])} 只"
                           f"（次日缩量 {sum(x['shrinking'] for x in report['new'])} 只），"
                           f"再次触板回升 {len(report['rebound'])} 只，三连及以上 {len(report['continued'])} 只。")
                cur = conn.execute("""INSERT INTO watch_events(rule_id,code,name,event_type,priority,price,message,triggered_at,report_date)
                    VALUES(0,'','双跌停日报','limit_down_report','observe',0,?,?,?)""", (message, timestamp, day))
                event = dict(id=cur.lastrowid, code="", name="双跌停日报", event_type="limit_down_report",
                             priority="observe", price=None, message=message, triggered_at=timestamp,
                             report_date=day, observation_only=True)
        conn.execute("""UPDATE limit_down_reports SET last_slot=?,last_attempt=?,check_note=?,as_of=?,complete=?,
            payload=?,lease=NULL,lease_until=0 WHERE trade_date=?""", (slot, timestamp, error, as_of,
            int(bool(report and report["complete"])), json.dumps(report, ensure_ascii=False) if report else None, day))
        return event


def read(path, day=None):
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        dates = [r[0] for r in conn.execute("SELECT trade_date FROM limit_down_reports ORDER BY trade_date DESC LIMIT 60")]
        selected = day or (dates[0] if dates else None)
        row = conn.execute("""SELECT trade_date,last_slot,last_attempt,as_of,check_note,payload,
            lease IS NOT NULL AND lease_until > CAST(strftime('%s','now') AS INTEGER) AS running
            FROM limit_down_reports WHERE trade_date=?""", (selected,)).fetchone()
        result = dict(row) if row else None
        if result:
            payload = result.pop("payload")
            result["report"] = json.loads(payload) if payload else None
        return dates, result

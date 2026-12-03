"""Manual execution feedback. One SQLite transaction owns ledger, cash and position.

This records actual fills, not orders. Undo is deliberately conservative: only
the latest active fill and only while its affected account state is unchanged.
"""
import datetime as dt
import json
import math
import sqlite3
import time
from decimal import Decimal, ROUND_HALF_UP

from core.db import get_tplus1_position_snapshot
from core.stock_codes import ledger_code, to_ts_code


def _money(value):
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _positive_int(value):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0 or value > 100_000_000:
        raise ValueError("股数必须为正整数")
    return value


def _number(value, zero=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("价格/费用必须为有效数字")
    if value < 0 or (not zero and value == 0) or value > 1_000_000_000:
        raise ValueError("价格/费用超出范围")
    return value


def _position(conn, code):
    row = conn.execute("SELECT * FROM portfolio WHERE code=?", (code,)).fetchone()
    return dict(row) if row else None


def _snapshot(conn, code, rule_ids):
    row = conn.execute("SELECT * FROM account_settings WHERE setting_key='available_cash'").fetchone()
    rules = []
    for rule_id in rule_ids:
        item = conn.execute("SELECT id,execution_status,target_quantity FROM watch_rules WHERE id=?", (rule_id,)).fetchone()
        if item:
            rules.append(dict(item))
    return {"position": _position(conn, code), "cash": dict(row) if row else None, "rules": rules}


def submit_feedback(db_path, event_id, body):
    if not isinstance(body, dict):
        raise ValueError("反馈格式无效")
    action = body.get("action")
    if action not in {"fill", "snooze", "ignore", "disable"}:
        raise ValueError("不支持的反馈动作")
    now = dt.datetime.now()
    conn = sqlite3.connect(db_path, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        payload = json.dumps({**body, "event_id": event_id}, sort_keys=True, ensure_ascii=False, allow_nan=False)
        if action == "fill":
            key = body.get("request_id")
            if not isinstance(key, str) or not 16 <= len(key) <= 100:
                raise ValueError("缺少有效的幂等请求编号")
            existing = conn.execute("SELECT * FROM watch_executions WHERE request_id=?", (key,)).fetchone()
            if existing:
                if existing["payload_json"] != payload:
                    raise ValueError("相同请求编号不能用于不同成交")
                return {"ok": True, "execution_id": existing["id"], "duplicate": True,
                        "voided": existing["voided_at"] is not None}
        event_kind = conn.execute('SELECT event_type FROM watch_events WHERE id=?', (event_id,)).fetchone()
        if event_kind and event_kind[0] == 'limit_down_report':
            raise ValueError('盘后日报不关联交易动作')
        if event_kind and event_kind[0] == 'ma55_signal':
            raise ValueError('55线形态观察不关联交易计划，不能记录成交或修改交易动作')
        if event_kind and event_kind[0] == 'breakout_followup':
            raise ValueError('持续走强仅为状态观察，不能记录成交或修改原交易动作；请使用原规则提醒')
        row = conn.execute("""SELECT r.*,p.code,p.name,p.trade_date,e.event_type FROM watch_events e
            JOIN watch_rules r ON r.id=e.rule_id JOIN watch_plans p ON p.id=r.plan_id WHERE e.id=?""", (event_id,)).fetchone()
        if not row:
            raise ValueError("提醒对应规则已不存在")
        if row["execution_status"] in {"completed", "disabled"}:
            raise ValueError("该动作已完成或停用；不要重复记账")
        if action != "fill":
            if row["trade_date"] != now.date().isoformat():
                raise ValueError("只能调整今日提醒")
            if action in {"snooze", "ignore"} and row["priority"] == "risk":
                raise ValueError("风险提醒不能被普通稍后/忽略操作屏蔽；如确需停用请明确选择今日停用")
            if action == "disable":
                conn.execute("UPDATE watch_rules SET execution_status='disabled' WHERE id=?", (row["id"],))
            elif action == "snooze":
                until = (now + dt.timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S")
                conn.execute("""UPDATE watch_rules SET snooze_until=?,state='waiting',consecutive_hits=0,
                    recovery_hits=0,ignore_until_recovery=0,active_event_id=NULL WHERE id=?""", (until, row["id"]))
            else:
                conn.execute("""UPDATE watch_rules SET ignore_until_recovery=1,snooze_until=NULL,
                    recovery_hits=0,active_event_id=NULL WHERE id=?""", (row["id"],))
            conn.commit()
            return {"ok": True}

        if row["action"] not in {"entry", "add", "reduce", "exit"} or row["event_type"] in {"near", "recovered", "calibration"}:
            raise ValueError("该提醒不是已确认的买卖动作，请使用交易复盘记录其他成交")
        direction = "买入" if row["action"] in {"entry", "add"} else "卖出"
        if body.get("direction") != direction:
            raise ValueError("成交方向与计划动作不一致")
        quantity = _positive_int(body.get("quantity"))
        if body.get("target_quantity") in {None, "", 0}:
            target = row["target_quantity"] if row["target_quantity"] is not None else quantity
        else:
            target = _positive_int(body.get("target_quantity"))
        price = _number(body.get("price"))
        fee = _number(body.get("fee", 0), zero=True)
        raw_trade_time = body.get("trade_time")
        if raw_trade_time:
            trade_time = dt.datetime.fromisoformat(str(raw_trade_time))
        else:
            trade_time = now
        if trade_time.tzinfo is not None or trade_time > now or trade_time.date().isoformat() != row["trade_date"]:
            raise ValueError("成交时间须为计划当日的本地时间，且不能在未来")
        filled = conn.execute("SELECT COALESCE(SUM(quantity),0) FROM watch_executions WHERE rule_id=? AND voided_at IS NULL",
                              (row["id"],)).fetchone()[0]
        if row["target_quantity"] is not None and target != row["target_quantity"]:
            raise ValueError("部分成交后不能改变本动作总股数；更正请先撤销最近成交")
        if filled + quantity > target:
            raise ValueError("累计成交不能超过本动作总股数")
        position = _position(conn, row["code"])
        held = int(position["quantity"] or 0) if position else 0
        cost = float(position["cost_price"] or 0) if position and held > 0 else 0
        cash_row = conn.execute("SELECT value FROM account_settings WHERE setting_key='available_cash'").fetchone()
        cash = float(cash_row[0]) if cash_row else 0
        gross = Decimal(str(price)) * quantity
        cash_delta = _money(-(gross + Decimal(str(fee))) if direction == "买入" else gross - Decimal(str(fee)))
        if direction == "卖出":
            t1_snapshot = get_tplus1_position_snapshot(row["code"], row["trade_date"])
            sellable = t1_snapshot["sellable_without_tplus1"]
            if quantity > sellable:
                raise ValueError(
                    f"不能卖出当日买入部分（T+1），本次可卖 {sellable} 股（今日已买 {t1_snapshot['today_bought']} 股）"
                )
            if quantity > held:
                raise ValueError("卖出股数超过账面持仓，请先核对持仓")
        if cash + cash_delta < -0.001:
            raise ValueError("账面现金不足，请先核对可用现金；不要重复记录已手动入账的成交")
        if direction == "买入" and row["action"] == "entry" and held > 0 and filled == 0:
            raise ValueError("已有持仓，首次建仓动作不适用；请核对是否已手动记账")
        if row["action"] == "add" and held <= 0:
            raise ValueError("没有持仓，补仓动作不适用")
        affected = [row["id"]]
        new_quantity = held + quantity if direction == "买入" else held - quantity
        if new_quantity == 0:
            affected += [r[0] for r in conn.execute("""SELECT r.id FROM watch_rules r JOIN watch_plans p ON p.id=r.plan_id
                WHERE p.code=? AND p.trade_date=? AND r.id!=? AND r.action IN ('add','reduce','exit')
                AND r.execution_status IN ('pending','partial')""", (row["code"], row["trade_date"], row["id"]))]
        elif direction == "买入":
            affected += [r[0] for r in conn.execute("""SELECT r.id FROM watch_rules r JOIN watch_plans p ON p.id=r.plan_id
                WHERE p.code=? AND p.trade_date=? AND r.id!=? AND r.action='entry'
                AND r.execution_status='pending'""", (row["code"], row["trade_date"], row["id"]))]
        before = _snapshot(conn, row["code"], affected)
        new_cost = round((cost * held + float(gross) + fee) / new_quantity, 4) if direction == "买入" else cost if new_quantity else 0
        conn.execute("""INSERT INTO portfolio(code,cost_price,quantity,stage_high,stage_low,max_price,updated_at)
            VALUES(?,?,?,?,?,?,?) ON CONFLICT(code) DO UPDATE SET cost_price=excluded.cost_price,
            quantity=excluded.quantity,max_price=excluded.max_price,updated_at=excluded.updated_at""",
            (row["code"], new_cost, new_quantity, position["stage_high"] if position else 0,
             position["stage_low"] if position else 0,
             max(float(position["max_price"] or 0) if position and held else 0, price) if new_quantity else 0, int(time.time())))
        conn.execute("""INSERT INTO account_settings(setting_key,value,updated_at) VALUES('available_cash',?,?)
            ON CONFLICT(setting_key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at""",
            (_money(cash + cash_delta), int(time.time())))
        conn.execute("UPDATE watch_rules SET execution_status=?,target_quantity=? WHERE id=?",
                     ("completed" if filled + quantity == target or new_quantity == 0 else "partial", target, row["id"]))
        for rule_id in affected[1:]:
            conn.execute("UPDATE watch_rules SET execution_status='disabled' WHERE id=?", (rule_id,))
        log_id = conn.execute("""INSERT INTO trade_log(code,name,trade_time,direction,price,volume,thought,emotion)
            VALUES(?,?,?,?,?,?,?,'冷静')""", (to_ts_code(row["code"]), row["name"], trade_time.strftime("%Y-%m-%d %H:%M:%S"),
            direction, price, quantity, f"盯盘成交反馈 #{event_id}；费用 {fee:.2f}；请勿再次手动入账")).lastrowid
        after = _snapshot(conn, row["code"], affected)
        execution_id = conn.execute("""INSERT INTO watch_executions(request_id,payload_json,event_id,rule_id,code,
            trade_log_id,quantity,before_json,after_json,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (key, payload, event_id, row["id"], row["code"], log_id, quantity,
             json.dumps(before, sort_keys=True), json.dumps(after, sort_keys=True), now.strftime("%Y-%m-%d %H:%M:%S"))).lastrowid
        conn.commit()
        return {"ok": True, "execution_id": execution_id, "execution_status": "completed" if filled + quantity == target or new_quantity == 0 else "partial"}
    finally:
        conn.close()


def undo_execution(db_path, execution_id):
    conn = sqlite3.connect(db_path, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM watch_executions WHERE id=?", (execution_id,)).fetchone()
        if not row:
            raise ValueError("成交记录不存在")
        if row["voided_at"]:
            return {"ok": True, "duplicate": True}
        latest = conn.execute("SELECT MAX(id) FROM watch_executions WHERE voided_at IS NULL").fetchone()[0]
        if latest != execution_id:
            raise ValueError("为避免覆盖后续账目，只能按逆序撤销最近成交")
        before, after = json.loads(row["before_json"]), json.loads(row["after_json"])
        rule_ids = [r["id"] for r in after["rules"]]
        if _snapshot(conn, row["code"], rule_ids) != after:
            raise ValueError("成交后持仓、现金或执行状态已被修改，不能自动回滚；请先核对账目")
        for table, key, value, saved in (("portfolio", "code", row["code"], before["position"]),
                                        ("account_settings", "setting_key", "available_cash", before["cash"])):
            conn.execute(f"DELETE FROM {table} WHERE {key}=?", (value,))
            if saved:
                conn.execute(f"INSERT INTO {table}({','.join(saved)}) VALUES({','.join('?' for _ in saved)})", tuple(saved.values()))
        for rule in before["rules"]:
            conn.execute("UPDATE watch_rules SET execution_status=?,target_quantity=? WHERE id=?",
                         (rule["execution_status"], rule["target_quantity"], rule["id"]))
        conn.execute("DELETE FROM trade_log WHERE id=?", (row["trade_log_id"],))
        conn.execute("UPDATE watch_executions SET voided_at=? WHERE id=?", (dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), execution_id))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def read_event_details(conn, *, after_id=0, limit=50, oldest_first=False, event_id=None):
    """先取有界事件页，再按规则、股票和交易日期汇总；整页和 SSE 共用同一读口径。"""
    if event_id is not None:
        page, params = "SELECT * FROM watch_events WHERE id=?", (event_id,)
    else:
        order = "ASC" if after_id or oldest_first else "DESC"  # 游标必须取紧随其后的 N 条，不能跳过积压
        page = f"SELECT * FROM watch_events WHERE id>? ORDER BY id {order} LIMIT ?"
        params = (after_id, limit)
    conn.create_function("ledger_code", 1, ledger_code, deterministic=True)
    cur = conn.execute(f"""
        WITH page AS ({page}),
        events AS (
            SELECT e.*,r.action,r.execution_status,r.target_quantity,r.snooze_until,
                   r.ignore_until_recovery,p.trade_date
            FROM page e LEFT JOIN watch_rules r ON r.id=e.rule_id
                        LEFT JOIN watch_plans p ON p.id=r.plan_id
        ), fills AS (
            SELECT rule_id,SUM(quantity) filled_quantity,MAX(id) last_execution_id
            FROM watch_executions WHERE voided_at IS NULL AND rule_id IN (SELECT rule_id FROM page)
            GROUP BY rule_id
        ), buy_keys AS (
            SELECT DISTINCT ledger_code(code) AS security,COALESCE(NULLIF(trade_date,''),date('now','localtime')) AS day
            FROM events WHERE event_type NOT IN ('ma55_signal','limit_down_report')
        ), buys AS (
            SELECT ledger_code(t.code) AS security,substr(t.trade_time,1,10) AS day,SUM(t.volume) quantity
            FROM trade_log t WHERE t.direction='买入' AND substr(t.trade_time,1,10) IN (SELECT day FROM buy_keys)
              AND (ledger_code(t.code),substr(t.trade_time,1,10)) IN (SELECT security,day FROM buy_keys)
            GROUP BY security,day
        )
        SELECT e.*,COALESCE(f.filled_quantity,0) filled_quantity,f.last_execution_id,
               COALESCE(h.quantity,0) holding,COALESCE(b.quantity,0) today_bought
        FROM events e LEFT JOIN fills f ON f.rule_id=e.rule_id
                      LEFT JOIN portfolio h ON h.code=e.code
                      LEFT JOIN buys b ON b.security=ledger_code(e.code) AND b.day=COALESCE(NULLIF(e.trade_date,''),date('now','localtime'))
        ORDER BY e.id DESC""", params)
    keys = [c[0] for c in cur.description]
    items = []
    for row in cur:
        item = dict(zip(keys, row))
        item['observation_only'] = item['event_type'] in {'breakout_followup', 'ma55_signal', 'limit_down_report'}
        if item['event_type'] in {'ma55_signal', 'limit_down_report'}:
            report = item['event_type'] == 'limit_down_report'
            if report:
                item['price'] = None  # 日报没有证券或成交价。
            item.update(strategy_source='limit_down_report' if report else 'ma55', execution_status='observe', action=None,
                        holding=None, today_bought=None, sellable_without_tplus1=None)
        else:
            item['today_bought'] = max(0, item['today_bought'])
            item['sellable_without_tplus1'] = max(0, item['holding'] - item['today_bought'])
        items.append(item)
    return items


def event_details(conn, event_id):
    items = read_event_details(conn, event_id=event_id)
    return items[0] if items else None

"""09:35 / 10:00 / 13:05 / 14:35 盘中计划校准。"""
from services.market_context import MARKET_GUIDANCE
import datetime as dt
import json
import math
from functools import lru_cache
import sqlite3
import time

from core.config import DB_PATH, SKILLS_DIR, logger
from core.ma55_codes import monitor_code
from services.eastmoney55 import STAMP, ends
from services.etf_kline import TZ
from services.intraday55 import VERSION as MA55_VERSION
from core.db import get_available_cash, get_portfolio, live55_context
from core.strategy import load_skills
from services.ai import call_ai_model
from services.watch_features import build_watch_context

CALIBRATION_SLOTS = (
    ("09:35", "open"),
    ("10:00", "morning"),
    ("13:05", "midday"),
    ("14:35", "close"),
)


def _now_text() -> str:
    return dt.datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")


def _claim_run(trade_date: str, slot: str) -> bool:
    # One batch per slot across restarts/workers, including a failed or interrupted
    # model call. A later slot evaluates fresh inputs instead of replaying stale advice.
    with sqlite3.connect(DB_PATH, timeout=10) as conn:
        return bool(conn.execute("""INSERT OR IGNORE INTO watch_calibration_runs
            (trade_date,slot,status,started_at) VALUES(?,?,'running',?)""",
            (trade_date, slot, _now_text())).rowcount)


def _finish_run(trade_date: str, slot: str, error: str = "") -> None:
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "UPDATE watch_calibration_runs SET status=?,completed_at=?,error=? WHERE trade_date=? AND slot=?",
        ("failed" if error else "completed", _now_text(), error[:1000], trade_date, slot),
    )
    conn.commit()
    conn.close()


def _active_plans(conn: sqlite3.Connection, trade_date: str) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT p.* FROM watch_plans p JOIN stock_watchlist w ON w.code=p.code AND w.enabled=1
           WHERE p.trade_date=? AND p.status='active' ORDER BY p.code""",
        (trade_date,),
    ).fetchall()


def _rules(conn: sqlite3.Connection, plan_id: int) -> list[dict]:
    rows = conn.execute(
        """SELECT id,rule_type,threshold,COALESCE(original_threshold,threshold),priority,state,
                  COALESCE(paused,0),message,COALESCE(pause_source,''),COALESCE(indicator_label,''),
                  conditions_json,shadow_result_json,action,execution_status,triggered_at,
                  followup_reference_price,followup_notified_at
           FROM watch_rules WHERE plan_id=? AND execution_status IN ('pending','partial') ORDER BY id""",
        (plan_id,),
    ).fetchall()
    keys = ("id", "type", "threshold", "original_threshold", "priority", "state", "paused", "message", "pause_source", "indicator",
            "conditions_json", "shadow_result_json", "action", "execution_status", "triggered_at",
            "followup_reference_price", "followup_notified_at")
    result = [dict(zip(keys, row)) for row in rows]
    for rule in result:
        rule["conditions"] = json.loads(rule.pop("conditions_json"))
        rule["shadow_result"] = json.loads(rule.pop("shadow_result_json"))
    return result


def _market_snapshot(conn: sqlite3.Connection, code: str, trade_date: str, slot: str) -> dict | None:
    rows = conn.execute(
        "SELECT time,price,open,high,low,vol FROM intraday_snapshots WHERE code=? AND date=? AND time<=? ORDER BY time",
        (code, trade_date, slot),
    ).fetchall()
    if not rows:
        return None
    target = dt.datetime.fromisoformat(f"{trade_date} {slot}")
    latest = dt.datetime.fromisoformat(f"{trade_date} {rows[-1][0]}")
    if (target - latest).total_seconds() > 150:
        return None  # The morning's last price cannot support an afternoon AI decision.
    prices = [float(r[1]) for r in rows if r[1]]
    vols = [float(r[5] or 0) for r in rows]
    if not prices:
        return None
    return {"first_time": rows[0][0], "last_time": rows[-1][0], "open": float(rows[-1][2] or prices[0]),
            "price": prices[-1], "high": max(prices), "low": min(prices),
            "minutes": len(rows), "total_volume": round(sum(vols), 2)}


def _save_revision(conn, plan, slot, source, decision, reason, original, applied) -> None:
    conn.execute(
        """INSERT OR REPLACE INTO watch_plan_revisions(
           plan_id,trade_date,slot,source,decision,reason,original_rules_json,applied_rules_json,created_at)
           VALUES(?,?,?,?,?,?,?,?,?)""",
        (plan["id"], plan["trade_date"], slot, source, decision, reason,
         json.dumps(original, ensure_ascii=False), json.dumps(applied, ensure_ascii=False), _now_text()),
    )


def run_open_calibration(trade_date: str) -> int:
    """09:35：只做确定性暂停，不调用 AI。"""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    count = 0
    try:
        for plan in _active_plans(conn, trade_date):
            snap = _market_snapshot(conn, plan["code"], trade_date, "09:35")
            if not snap:
                continue
            original = _rules(conn, plan["id"])
            prev = conn.execute(
                "SELECT close FROM daily_records WHERE code=? AND date<? AND close>0 ORDER BY date DESC LIMIT 1",
                (plan["code"], trade_date),
            ).fetchone()
            gap_pct = ((snap["open"] - float(prev[0])) / float(prev[0]) * 100) if prev and prev[0] else 0
            applied, decision, reason = [], "continue", f"开盘缺口 {gap_pct:.2f}%"
            breakdowns = [r["threshold"] for r in original if r["type"] == "breakdown"]
            if gap_pct >= 4:
                decision, reason = "pause_opportunity", f"高开 {gap_pct:.2f}%，暂停机会规则，避免追涨"
            elif breakdowns and snap["open"] <= max(breakdowns):
                decision, reason = "pause_opportunity", "开盘直接跌破风险线，暂停机会规则"
            if decision == "pause_opportunity":
                for rule in original:
                    if rule["priority"] == "opportunity" and rule["state"] != "triggered":
                        conn.execute("""UPDATE watch_rules SET paused=1,state='suspended',pause_source='open_gap',
                                     state_changed_at=?,revision_reason=? WHERE id=?""", (_now_text(), reason, rule["id"]))
                        applied.append({"rule_id": rule["id"], "action": "pause"})
            _save_revision(conn, plan, "09:35", "system", decision, reason, original, applied)
            count += 1
        conn.commit()
    finally:
        conn.close()
    return count


def _parse_array(text: str) -> list:
    text = (text or "").strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        value = json.loads(text[text.find("["):text.rfind("]") + 1])
    if not isinstance(value, list):
        raise ValueError("AI 校准结果不是 JSON 数组")
    return value


def _apply_ai_decision(conn, plan, proposal: dict, slot: str, market_price: float | None = None) -> dict | None:
    original = _rules(conn, plan["id"])
    by_id = {r["id"]: r for r in original}
    decision = str(proposal.get("decision", "continue"))
    if decision not in {"continue", "pause_opportunity", "invalidate", "tighten_risk"}:
        decision = "continue"
    reason = str(proposal.get("reason", ""))[:500]
    applied = []
    if decision == "continue":
        # 每个校准时点都带着最新价格、量能、持仓和市场上下文重新评估。
        # 因市场状态而暂停的机会可恢复；用户手动暂停和 INVALID 不在此处回滚。
        for rule in original:
            if rule["paused"] and rule["state"] != "invalid" and rule["pause_source"] in {"open_gap", "calibration"}:
                conn.execute("""UPDATE watch_rules SET paused=0,state='waiting',pause_source='',
                             consecutive_hits=0,recovery_hits=0,state_changed_at=?,revision_reason=? WHERE id=?""",
                             (_now_text(), f"{slot} 重新评估后恢复：{reason or '条件重新成立'}", rule["id"]))
                applied.append({"rule_id": rule["id"], "action": "resume"})
    if decision in {"pause_opportunity", "invalidate"}:
        for rule in original:
            should_pause = decision == "invalidate" and rule["priority"] != "risk"
            should_pause = should_pause or (decision == "pause_opportunity" and rule["priority"] == "opportunity")
            if should_pause and rule["state"] != "triggered":
                new_state = "invalid" if decision == "invalidate" else "suspended"
                source = "permanent" if decision == "invalidate" else "calibration"
                conn.execute("""UPDATE watch_rules SET paused=1,state=?,pause_source=?,state_changed_at=?,
                             revision_reason=? WHERE id=?""", (new_state, source, _now_text(), reason, rule["id"]))
                applied.append({"rule_id": rule["id"], "action": "invalidate" if decision == "invalidate" else "pause"})
    for change in (proposal.get("adjustments") or [])[:4]:
        if decision == "invalidate":
            break  # 永久失效优先级最高，单条调整不得把 INVALID 降回可恢复暂停。
        try:
            rule_id = int(change.get("rule_id")); rule = by_id[rule_id]
        except (TypeError, ValueError, KeyError):
            continue
        if rule["state"] == "triggered":
            continue
        action = change.get("action")
        if action == "pause":
            if rule["priority"] == "risk":
                continue  # Neither MA55 nor AI can suppress a hard risk alert.
            conn.execute("""UPDATE watch_rules SET paused=1,state='suspended',pause_source='calibration',
                         state_changed_at=?,revision_reason=? WHERE id=?""", (_now_text(), reason, rule_id))
            applied.append({"rule_id": rule_id, "action": "pause"})
        elif action == "update" and rule["type"] in {"breakout", "breakdown", "near"}:
            try:
                new_value = float(change.get("threshold")); old = float(rule["threshold"])
            except (TypeError, ValueError):
                continue
            max_delta = old * 0.01
            if not math.isfinite(new_value) or new_value == old or abs(new_value - old) > max_delta:
                continue
            if (rule["priority"] == "risk" or rule["type"] == "breakdown") and new_value < old:
                continue  # 风险线只允许收紧（上移）
            conn.execute(
                "UPDATE watch_rules SET threshold=?,revision_reason=?,consecutive_hits=0 WHERE id=?",
                (new_value, reason, rule_id),
            )
            applied.append({"rule_id": rule_id, "action": "update", "from": old, "to": new_value})
    _save_revision(conn, plan, slot, "ai", decision, reason, original, applied)
    state_changed = bool(applied)
    if (decision == "continue" and not state_changed) or market_price is None:
        return None
    # 校准决策和价格规则触发是两类事件。非 continue 决策也必须进入通知中心，
    # 否则页面关闭期间发生的清仓/减仓判断只能埋在审计时间线里。
    representative = next((r for r in original if r["priority"] == "risk"), original[0] if original else None)
    if not representative:
        return None
    priority = "risk" if decision in {"tighten_risk", "invalidate"} else "observe"
    now = _now_text()
    if decision == "continue":
        message = f"🔄 {slot} 校准恢复 · AI建议：{reason or '此前暂停条件已解除，计划重新进入观察'}"
    else:
        message = f"{slot} 校准 · AI建议（非规则触发）：{reason or decision}"
    changes = []
    for change in applied:
        if change["action"] == "update":
            changes.append(f"规则 #{change['rule_id']} 关键价 {change['from']:g} → {change['to']:g}")
        else:
            label = {"pause": "暂停", "resume": "恢复", "invalidate": "失效"}[change["action"]]
            changes.append(f"规则 #{change['rule_id']} {label}")
    result = "；".join(changes) if changes else "未修改任何规则，原规则未变（未实际收紧风险线）"
    message += f"。实际执行结果：{result}。本通知不是买卖规则触发确认，也不代表已成交。"
    cur = conn.execute(
        """INSERT INTO watch_events(rule_id,code,name,event_type,priority,price,message,triggered_at)
           VALUES(?,?,?,?,?,?,?,?)""",
        (representative["id"], plan["code"], plan["name"], "calibration", priority,
         float(market_price), message, now),
    )
    return {"id": cur.lastrowid, "code": plan["code"], "name": plan["name"],
            "event_type": "calibration", "priority": priority, "price": float(market_price),
            "message": message, "triggered_at": now, "read_at": None}


@lru_cache(maxsize=1)
def _ma55_skill():
    # Scoped to calibration; no runtime dependency on a Downloads file or a global chat skill.
    return (SKILLS_DIR / "monitor" / "a-share-ma55.md").read_text(encoding="utf-8")


def _ma55_evidence(conn, code, day, as_of):
    """No fetch here. A late calibration must not learn a bar verified after its input clock."""
    try:
        code = monitor_code(code)
    except ValueError:
        return None
    row = conn.execute("SELECT context_json FROM ma55_subscriptions WHERE code=? AND enabled=1", (code,)).fetchone()
    ctx = live55_context(row[0]) if row else {}
    last = ctx.get("last") or {}
    if ctx.get("version") != MA55_VERSION or ctx.get("day") != day or not isinstance(last, dict):
        return None
    cutoff = dt.datetime.fromisoformat(f"{day} {as_of}").replace(tzinfo=TZ)
    eligible = (cutoff - dt.timedelta(seconds=120)).strftime(STAMP)
    expected = max((t for t in ends(day, "15min") if t <= eligible), default=None)
    verified_at = last.get("verified_at")
    if expected and last.get("as_of") == expected and isinstance(verified_at, str) and verified_at <= cutoff.strftime(STAMP):
        return last
    return None


def run_ai_calibration(trade_date: str, slot: str) -> int:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    plans = _active_plans(conn, trade_date)
    payload, plan_by_code, market_price_by_code = [], {}, {}
    available_cash = get_available_cash()
    for plan in plans:
        snap = _market_snapshot(conn, plan["code"], trade_date, slot)
        if not snap:
            continue
        rules = _rules(conn, plan["id"])
        portfolio = get_portfolio(plan["code"])
        quantity = int(portfolio.get("quantity") or 0)
        price = float(snap.get("price") or 0)
        payload.append({"code": plan["code"], "name": plan["name"], "bias": plan["bias"],
                        "summary": plan["summary"], "market": snap, "rules": rules,
                        "ma55_closed": _ma55_evidence(conn, plan["code"], trade_date, min(slot, snap["last_time"])),
                        "technical_context": build_watch_context(conn, plan["code"], trade_date,
                            now=dt.datetime.fromisoformat(f"{trade_date} {snap['last_time']}")),
                        "position": {"holding": quantity > 0, "quantity": quantity,
                                     "cost_price": float(portfolio.get("cost") or 0)},
                        "account": {"available_cash": available_cash,
                                    "max_buy_lots_at_current_price":
                                        int(available_cash // (price * 100)) if price > 0 else 0}})
        plan_by_code[plan["code"]] = plan
        market_price_by_code[plan["code"]] = price
    conn.close()
    if not payload:
        return 0

    skills = load_skills(subset=("05", "06", "07"))
    focus = {
        "10:00": "判断上午主方向、突破质量与量价配合",
        "13:05": "根据上午完整走势决定午后继续、降级或失效",
        "14:35": ("执行尾盘隔夜决策：未持仓判断是否保留买入机会；已持仓判断持有、补仓机会或减仓风控。"
                  "不得临时创造新买点，不得追涨。available_cash是全账户共享现金，不可对多只股票重复分配；"
                  "不足一手（100股）时必须暂停买入/补仓机会。reason必须明确写出买入、补仓、持有、减仓或放弃机会"),
    }.get(slot, "根据当前走势决定继续、降级或失效")
    system_prompt = f"""你是A股盘中计划校准器。以下是量价、分时和风控方法参考：\n{skills}\n{_ma55_skill()}\n
只输出JSON数组，不要Markdown。每只股票输出code、decision、reason、adjustments。
decision仅允许continue/pause_opportunity/invalidate/tighten_risk。市场状态短暂破坏应使用pause_opportunity；
后续条件恢复应返回continue并说明恢复依据；只有时间窗口结束、结构根本破坏、明确止损/成交等不可逆情况才允许invalidate。
adjustments每项仅允许rule_id、action(pause/update)、threshold。不得修改已触发规则；
止损/跌破风险线只能上移，不能下调；关键价最多小幅修正1%；不要追着价格重写计划。
technical_context含已收盘日K、日线MACD、分钟量价序列与量能比较基准；注意as_of，null代表数据不足。
日线MACD仅作背景，不得冒充盘中MACD。conditions/shadow_result仅影子评估，不能修改其条件，
也不能仅因影子条件未满足或数据不足暂停机会或作废计划，以免间接把影子条件变成硬门槛。
如依据原有风控逻辑调整，reason必须引用实际数据；不要根据累计成交量单个数字断言放量。
ma55_closed 是独立观察通道截至该时点的已复核东财证据，null 表示不可用；只解释其中的形态、级别与失效条件。
signals 只代表该根收线匹配，last_matched_today 是此前匹配时间，不等于此刻触发、仍有效或已推送。
不得用报价、技术背景、历史案例或方法说明推测新55信号；不把55观察转为可执行规则或重复通知。
不得因黄线位置、55未确认、量能或MACD不足而暂停风险退出提醒。
state=triggered代表此前已确认，不是此刻首次触发；execution_status=pending仅表示尚未记录成交，不能推断实际未交易。
triggered_at及followup_reference_price/followup_notified_at提供既有触发和持续走强观察背景；后者只是通知基准，不是新买卖价。
持续站上原上轨不等于每次校准都重新触发减仓；请结合触发后的走势说明原防守判断是否仍适用。
reason是AI建议，不得将建议表述为新的规则触发或已经执行的成交；没有有效adjustments时不得声称风险线已收紧。
{slot}校准重点：{focus}。
"""
    raw = call_ai_model(system_prompt + MARKET_GUIDANCE, json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    proposals = _parse_array(raw)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    count = 0
    notification_events = []
    try:
        proposed_codes = set()
        for proposal in proposals:
            if not isinstance(proposal, dict):
                continue
            plan = plan_by_code.get(proposal.get("code"))
            if not plan:
                continue
            event = _apply_ai_decision(
                conn, plan, proposal, slot,
                market_price=market_price_by_code.get(plan["code"]),
            )
            if event:
                notification_events.append(event)
            proposed_codes.add(plan["code"]); count += 1
        for code, plan in plan_by_code.items():
            if code not in proposed_codes:
                _save_revision(conn, plan, slot, "ai", "continue", "AI未返回该股票，保持原计划", _rules(conn, plan["id"]), [])
        conn.commit()
    finally:
        conn.close()
    if notification_events:
        from services.monitor import publish_events
        publish_events(notification_events)
    return count


def run_due_calibrations(now: dt.datetime | None = None) -> list[str]:
    now = now or dt.datetime.now(TZ)
    if now.weekday() >= 5:
        return []
    trade_date = now.date().isoformat()
    minute = now.hour * 60 + now.minute
    completed = []
    for due, kind in CALIBRATION_SLOTS:
        hour, minutes = map(int, due.split(":"))
        # Do not replay a missed morning plan (or repeatedly bill a failed model call).
        if not 0 <= minute - (hour * 60 + minutes) < 3 or not _claim_run(trade_date, due):
            continue
        try:
            count = run_open_calibration(trade_date) if kind == "open" else run_ai_calibration(trade_date, due)
            _finish_run(trade_date, due)
            logger.info("watch calibration %s completed plans=%d", due, count)
            completed.append(due)
        except Exception as exc:
            logger.exception("watch calibration %s failed", due)
            _finish_run(trade_date, due, str(exc))
    return completed


def calibration_bg_loop() -> None:
    logger.info("calibration_bg_loop: 校准调度线程已启动")
    while True:
        try:
            run_due_calibrations()
        except Exception:
            logger.exception("calibration_bg_loop failed")
        time.sleep(20)

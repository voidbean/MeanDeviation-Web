"""首页自选信号：一批报价、已有持仓参数和纯策略；不运行个股详情或写历史。"""
import datetime as dt
import math

import tushare as ts

from core import db
from core.config import logger
from core.stock_codes import normalize_code, sina_batch, watchlist_symbols
from core.strategy import calculate_strategy


def refresh_window(now, session_on_or_after):
    """北京时间；休市只约一次下次唤醒，不在首屏等待外部交易日历。"""
    day = now.date()

    def at(d, h, m):
        return dt.datetime.combine(d, dt.time(h, m), now.tzinfo)

    if day.weekday() < 5:
        for start, end in [(at(day, 9, 30), at(day, 11, 30)), (at(day, 13, 0), at(day, 15, 0))]:
            if now < start:
                return False, start
            if now < end:
                session = session_on_or_after(day)
                if session != day:
                    return False, at(session, 9, 30)
                return True, min(now + dt.timedelta(seconds=30), end)
    day += dt.timedelta(days=1)
    while day.weekday() >= 5:
        day += dt.timedelta(days=1)
    return False, at(day, 9, 30)


def _realtime(symbols, today):
    requested = sina_batch(symbols)
    if not requested:
        return {}
    try:
        frame = ts.get_realtime_quotes(requested)
    except Exception as exc:
        logger.warning("自选股批量报价失败，使用有日期的本地行情：%s", exc)
        return {}
    prices = {}
    for row in frame.to_dict("records") if frame is not None else ():
        try:
            price, high, volume = (float(row[k]) for k in ("price", "high", "volume"))
            if not all(math.isfinite(v) and v > 0 for v in (price, high, volume)):
                continue
            if str(row["date"]) != today:
                continue
            stamp = dt.time.fromisoformat(str(row["time"])).isoformat()
            prices[str(row["code"])] = db.WatchlistQuote(price, high, f"{today} {stamp}", "实时报价", row.get("name"))
        except (KeyError, TypeError, ValueError):
            continue
    return {c: prices[s[2:]] for c, s in symbols.items() if s in requested and s[2:] in prices}


def watchlist_status(codes, now, session_on_or_after):
    codes = list(dict.fromkeys(codes))
    if not codes:
        return {"stocks": [], "refresh_after_ms": None}
    live, next_refresh = refresh_window(now, session_on_or_after)
    today = now.date().isoformat()
    symbols = watchlist_symbols(codes)
    quotes = _realtime(symbols, today) if live else {}
    # 存储保留调用方原代码；历史可能来自另一种写法，但不能把 000001.SZ 和上证指数混用。
    aliases = {}
    for c, s in symbols.items():
        if c not in quotes:
            number, exchange = s[2:], s[:2].upper()
            canonical = number + "." + exchange
            keys = [c, canonical, s]
            if normalize_code(number)[1] == canonical:
                keys.append(number)
            aliases[c] = keys
    cached = db.get_watchlist_cached_quotes(list(dict.fromkeys(k for keys in aliases.values() for k in keys)), today)
    for c, keys in aliases.items():
        candidates = [cached[k] for k in keys if k in cached]
        if candidates:
            quotes[c] = max(candidates, key=lambda quote: quote.as_of)  # ISO 日期/分钟，中选项使用真实的采样时点
    positions = db.get_watchlist_positions(codes)
    stocks = [_signal(code, quotes.get(code), positions.get(code)) for code in codes]
    return {"stocks": stocks, "refresh_after_ms": round((next_refresh - now).total_seconds() * 1000)}


def _signal(code, quote, pos):
    missing = {"code": code, "error": True}
    if not quote:
        return missing
    try:
        price, high = float(quote.price), float(quote.high)
        held = pos is not None and int(pos["quantity"] or 0) > 0
        cost = float(pos["cost_price"] or 0) if held else 0
        tracked = float(pos["max_price"] or 0) if cost > 0 else 0
        hi, lo = (float(pos["stage_high"] or 0), float(pos["stage_low"] or 0)) if pos else (0, 0)
    except (TypeError, ValueError, OverflowError):
        return missing
    if not all(map(math.isfinite, (price, high, cost, tracked, hi, lo))) or min(price, high) <= 0:
        return missing
    valid_range = hi > lo > 0
    strategy = calculate_strategy(price, cost, max(high, tracked), hi, lo, valid_range)
    stop = round(cost * 0.93, 2) if cost > 0 else round(lo, 2) if lo > 0 else None
    tip = []
    if valid_range:
        tip += [f"区间 {lo}~{hi}", "F382={f382} F618={f618} F786={f786}".format(**strategy)]
    if stop is not None:
        tip.append(f"止损 {stop}")
    if cost > 0:
        tip.append(f"成本 {cost}")
    return {"code": code, "name": quote.name if isinstance(quote.name, str) else "",
            "signal": strategy["signal"], "advice_class": strategy["advice_class"],
            "current_price": price, "stop_loss": stop, "tooltip": " | ".join(tip), "error": False,
            "as_of": quote.as_of, "source": quote.source}

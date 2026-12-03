"""盘后全 A 股形态复盘。按交易日拉未复权行情，不读写自选股的前复权价格。"""
import datetime as dt
import math
import re
from collections import Counter
from decimal import Decimal, InvalidOperation
from statistics import median
from typing import NamedTuple

from services.etf_kline import parse_calendar
from services.kline55 import DataError, safe_query


# 分页在接口单次上限内；重复页/错日绝不能被当作全市场。
PAGE = 4000
EQUITY = re.compile(r"(?:6\d{5}\.SH|(?:00|30)\d{4}\.SZ|(?:[48]\d{5}|92\d{4})\.BJ)")
FIELDS = {
    "stock_basic": "ts_code,name,market,curr_type,list_date,delist_date",
    "daily": "ts_code,trade_date,low,close,vol",
    "stk_limit": "ts_code,trade_date,down_limit,up_limit",
    "suspend_d": "ts_code,trade_date,suspend_type,suspend_timing",
    "bak_basic": "ts_code,trade_date,name,industry",
    "limit_list_d": "ts_code,trade_date,name,industry,open_times",
}


def market_days(day, query=safe_query):
    """没有完整交易日历就停止。未返回某天不等于那天是休市。"""
    start = day - dt.timedelta(days=45)
    frame = query("trade_cal", dict(exchange="SSE", start_date=start.strftime("%Y%m%d"),
                                    end_date=day.strftime("%Y%m%d")))
    calendar = parse_calendar(frame, start, day)
    return [d.replace("-", "") for d, opened in sorted(calendar.items()) if opened]


def _rows(query, endpoint, **params):
    result = {}
    size = min(PAGE, 2000) if endpoint == "limit_list_d" else PAGE
    offset = 0
    for _ in range(10):
        frame = query(endpoint, dict(params, limit=size, offset=offset), fields=FIELDS[endpoint])
        for row in frame.to_dict("records"):
            code = row["ts_code"]
            if not code or code in result or ("trade_date" in params and row.get("trade_date") != params["trade_date"]):
                raise DataError("invalid_data")
            result[code] = row
        if len(frame) < size and not frame.attrs.get("has_more"):
            return result
        if frame.empty:
            break
        offset += len(frame)
    raise DataError("invalid_data")


def _value(row, key):
    try:
        value = Decimal(str(row.get(key)))
        return value if value.is_finite() and value > 0 else None
    except (InvalidOperation, ValueError):
        return None


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _full_halts(rows):
    # R（复牌）和带日内时段的 S 不能排除全天。
    return {c for c, r in rows.items() if r.get("suspend_type") == "S" and "suspend_timing" in r and
            (r["suspend_timing"] is None or r["suspend_timing"] == "")}


class Bar(NamedTuple):
    close: Decimal
    low: Decimal
    limit: Decimal
    volume: Decimal

    @property
    def closed_at_limit(self):
        return self.close == self.limit


def _bar(code, listed, days, i, quotes, limits, halts) -> Bar | str:
    """返回不适用、待补，或 (收盘、最低、跌停价、成交量)；价格比较用十进制。"""
    day = days[i]
    if listed >= (day if code.endswith(".BJ") else days[i - 4]):
        return "排除"
    quote, limit = quotes.get(code, {}), limits.get(code, {})
    vol = _value(quote, "vol")
    if code in halts:
        return "排除" if vol is None else "停牌与成交记录冲突"
    down, up = _value(limit, "down_limit"), _value(limit, "up_limit")
    # Tushare 在无价格限制日也可能返回这一对占位价，并非可用的跌停价。
    if (down, up) == (Decimal("0.01"), Decimal("99999.999")):
        return "排除"
    close, low = _value(quote, "close"), _value(quote, "low")
    if None in (close, low, vol):
        return "缺有效未复权行情或成交量"
    if down is None or up is None:
        return "缺涨跌停价"
    if not down <= low <= close <= up or any(v * 100 != (v * 100).to_integral_value() for v in (down, close, low)):
        return "价格或报价单位不一致"
    return Bar(close, low, down, vol)


def _universe(load, day):
    # 用上市/摘牌生效日期重建股票池，不拿“今日有行情”的代码当作分母。
    # D/P 用于避免复盘旧日期时只剩今天仍在市的股票。
    pool, other_assets = {}, set()
    for state in ("L", "D", "P"):
        rows = load("stock_basic", list_status=state)
        if rows is None or (state == "L" and not rows):
            raise DataError("universe_unavailable")
        for code, r in rows.items():
            if not EQUITY.fullmatch(code):
                continue
            if not _text(r.get("curr_type")) or not _text(r.get("market")):
                raise DataError("universe_invalid")
            if r["curr_type"] != "CNY" or r["market"] == "CDR":
                other_assets.add(code)
                continue
            listed, delisted = _text(r.get("list_date")), _text(r.get("delist_date"))
            if not re.fullmatch(r"\d{8}", listed) or (state == "D" and not re.fullmatch(r"\d{8}", delisted)):
                raise DataError("universe_invalid")
            if listed <= day and (not delisted or day < delisted):
                pool[code] = listed
    if not pool:
        raise DataError("universe_unavailable")
    return pool, other_assets


def collect_report(days, query=safe_query):
    """days 必须来自已核实的交易日历、最后一天为本次目标。所有返回值可 JSON 序列化。"""
    if len(days) < 7:
        raise DataError("calendar_incomplete")
    d0, d1, d2 = days[-3:]
    issues = []

    def load(endpoint, **params):
        try:
            return _rows(query, endpoint, **params)
        except Exception as exc:
            reason = str(exc) if isinstance(exc, DataError) and str(exc) in {
                "missing_token", "network_error", "permission_denied", "rate_limited", "api_error"} else "invalid_data"
            issues.append(f"{endpoint} {params.get('trade_date', params.get('list_status', ''))}: {reason}")
            return None

    report = dict(previous=d1, total=None, checked=0, excluded=0, missing=None,
                  complete=False, reasons={}, issues=issues, new=[], continued=[], rebound=[], uncertain=[])
    try:
        pool, other_assets = _universe(load, d2)
    except DataError:
        issues.append("当日 A 股股票池未能核实")
        return report

    def inputs(day):
        quotes = load("daily", trade_date=day)
        limits = load("stk_limit", trade_date=day)
        for endpoint, data in (("daily", quotes), ("stk_limit", limits)):
            if data == {}:
                issues.append(f"{endpoint} {day}：整批数据尚未到齐")
        return quotes or {}, limits or {}, _full_halts(load("suspend_d", trade_date=day, suspend_type="S") or {})

    one, two = inputs(d1), inputs(d2)
    # 明细已出现但股票池缺失时也不签发“全市场”结果。
    unexpected = {c for c in two[0] if EQUITY.fullmatch(c) and c not in pool and c not in other_assets}
    if unexpected:
        issues.append("当日有行情但股票池无法确认：" + "、".join(sorted(unexpected)[:8]))
    report["total"] = len(pool) + len(unexpected)
    reasons = Counter()
    if unexpected:
        reasons["股票池待核"] = len(unexpected)
    matches = {}
    for code, listed in pool.items():
        a = _bar(code, listed, days, len(days) - 2, *one)
        b = _bar(code, listed, days, len(days) - 1, *two)
        if "排除" in (a, b):
            report["excluded"] += 1
        elif isinstance(a, str) or isinstance(b, str):
            reasons[a if isinstance(a, str) else b] += 1
        else:
            report["checked"] += 1
            if a.closed_at_limit and b.low == b.limit:
                matches[code] = a, b

    if matches:
        # 只在有复核对象时才补两板前的五个市场交易日；不因半数样本缺失而缩短窗口。
        history = {d: load("daily", trade_date=d) or {} for d in days[-7:-2]}
        has_double = any(b.closed_at_limit for _, b in matches.values())
        before = (history[d0], load("stk_limit", trade_date=d0) or {},
                  _full_halts(load("suspend_d", trade_date=d0, suspend_type="S") or {})) if has_double else None
        names = load("bak_basic", trade_date=d2) or {}
        details = load("limit_list_d", trade_date=d2, limit_type="D") or {}
        for code, (a, b) in sorted(matches.items()):
            group = "rebound"
            if b.closed_at_limit:
                prev = _bar(code, pool[code], days, len(days) - 3, *before)
                if isinstance(prev, str) and prev != "排除":
                    group = "uncertain"
                    reasons["双板前一交易日待核"] += 1
                    report["checked"] -= 1
                else:
                    group = "continued" if isinstance(prev, Bar) and prev.closed_at_limit else "new"
            ref = [_value(frame.get(code, {}), "vol") for frame in history.values()]
            meta, board = names.get(code, {}), details.get(code, {})
            name = _text(meta.get("name")) or _text(board.get("name"))
            opens = board.get("open_times")
            try:
                opens = float(opens)
                opens = int(opens) if math.isfinite(opens) and opens >= 0 and opens.is_integer() else None
            except (TypeError, ValueError):
                opens = None
            report[group].append(dict(code=code, name=name, industry=_text(meta.get("industry")) or _text(board.get("industry")),
                close1=float(a.close), limit1=float(a.limit), low2=float(b.low), close2=float(b.close), limit2=float(b.limit),
                vol1=float(a.volume), vol2=float(b.volume), ratio=float(b.volume / a.volume), shrinking=b.volume < a.volume,
                median5=float(median(ref)) if all(ref) else None,
                opens=None if "ST" in name.upper() else opens))
        for group in ("new", "continued", "rebound", "uncertain"):
            report[group].sort(key=lambda r: (r["ratio"], r["code"]))
    report["reasons"] = dict(reasons)
    report["missing"] = sum(reasons.values())
    report["complete"] = report["missing"] == 0 and all((one[0], one[1], two[0], two[1]))
    return report

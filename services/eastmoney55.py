"""Native Eastmoney qfq bars. No Tushare token, snapshot interpolation or mixed feeds."""
import datetime as dt
from functools import lru_cache
import math
import time

import requests

from services.etf_kline import grid

URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
KLT = {"D": 101, "60min": 60, "15min": 15}
# SMA55 + same-slot volume warmup + longest (48-quarter) setup. Do not require
# months of native H history: the upstream recent-minute window is bounded.
WINDOW = {"D": 80, "60min": 80, "15min": 160}
BENCHMARK = {"SH": "000001.SH", "SZ": "399001.SZ", "BJ": "899050.BJ"}
STAMP = "%Y-%m-%d %H:%M:%S"


class NotReady(ValueError):
    """Safe message for the subscription UI."""


@lru_cache(maxsize=1024)
def ends(day, period):
    return tuple(t.strftime(STAMP) for t in grid(dt.date.fromisoformat(day), period))


def parse(data, code, period):
    number, exchange = code.split(".")
    if not isinstance(data, dict) or (data.get("code"), str(data.get("market"))) != (number, str(int(exchange == "SH"))):
        raise NotReady("东财未返回对应证券行情")
    rows = data.get("klines")
    if not isinstance(rows, list) or not rows:
        raise NotReady("东财K线为空")
    result = []
    try:
        for row in rows:
            parts = row.split(",")
            t, op, cl, hi, lo, vol, amount = parts[:7]
            stamp = dt.datetime.strptime(t, "%Y-%m-%d" if period == "D" else "%Y-%m-%d %H:%M")
            key = stamp.date().isoformat() if period == "D" else stamp.strftime(STAMP)
            if stamp.weekday() >= 5 or (period != "D" and key not in ends(key[:10], period)):
                raise NotReady("出现非连续竞价周期的K线时间")
            if result and key <= result[-1]["time"]:
                raise NotReady("K线重复或顺序异常")
            o, c, h, l, v = map(float, (op, cl, hi, lo, vol))
            shares = v * 100
            if (not all(math.isfinite(n) for n in (o, c, h, l, shares))
                    or not 0 < l <= min(o, c) <= max(o, c) <= h or shares < 0):
                raise NotReady("K线量价无效")
            a = None if amount in ("", "-", "null") else float(amount)
            if a is not None and (not math.isfinite(a) or a < 0):
                raise NotReady("成交额无效")
            result.append(dict(time=key, open=o, close=c, high=h, low=l, volume=shares, amount=a))
    except (ValueError, TypeError, AttributeError) as exc:
        if isinstance(exc, NotReady):
            raise
        raise NotReady("东财K线格式变化") from None
    return result


def fetch(code, period, day):
    number, exchange = code.split(".")
    params = dict(secid=f"{int(exchange == 'SH')}.{number}", klt=KLT[period], fqt=1,
                  end=day.replace("-", ""), lmt=WINDOW[period] + 8,
                  fields1="f1,f2,f3,f4,f5,f6", fields2="f51,f52,f53,f54,f55,f56,f57")
    try:
        response = requests.get(URL, params=params, timeout=(3, 6), allow_redirects=False)
        response.raise_for_status()
        body = response.json()
    except (requests.RequestException, ValueError):
        raise NotReady("东财行情暂不可用") from None
    if not isinstance(body, dict) or body.get("rc") != 0:
        raise NotReady("东财行情请求未成功")
    return parse(body.get("data"), code, period)


@lru_cache(maxsize=12)
def session_days(exchange, day):
    # Independent of the instrument: a suspended stock must not define its own calendar.
    days, error = _probe_sessions(exchange, day, int(time.monotonic() // 30))
    if error:
        raise NotReady(error)
    return days


@lru_cache(maxsize=12)
def _probe_sessions(exchange, day, bucket):
    # Share inconclusive/holiday probes across symbols briefly, not for the whole day.
    try:
        days = tuple(r["time"] for r in fetch(BENCHMARK[exchange], "D", day))
    except NotReady as exc:
        return (), str(exc)
    if len(days) < WINDOW["D"] + 1 or days[-1] != day:
        return (), "未观察到本交易所当日指数日K，休市或行情未就绪"
    return days, None


def closed_window(rows, period, days, cutoff):
    day = cutoff[:10]
    if period == "D":
        # Only use prior sessions; require today's row as evidence of today's qfq snapshot.
        if not rows or rows[-1]["time"] != day:
            raise NotReady("当日日线前复权快照未就绪")
        expected = [d for d in days if d < day]
        rows = [r for r in rows if r["time"] < day]
    else:
        sessions = WINDOW[period] // (4 if period == "60min" else 16) + 2
        expected = [e for d in days[-sessions:]
                    for e in ends(d, period) if e <= cutoff]
        rows = [r for r in rows if r["time"] <= cutoff]
    n = WINDOW[period]
    rows = rows[-n:]
    if len(rows) != n or [r["time"] for r in rows] != expected[-n:]:
        raise NotReady(f"{period}已收K线不齐、停牌或时点不符")
    return rows

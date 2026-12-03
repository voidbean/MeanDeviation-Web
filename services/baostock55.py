"""Single anonymous BaoStock session. Used only by the isolated after-close worker."""
import math
import re
import signal
import time
from contextlib import contextmanager
from statistics import fmean

from services.eastmoney55 import WINDOW, ends
from services.intraday55 import NAMES, analyze

PERIODS = {"D": "d", "60min": "60", "15min": "15"}
BARS_PER_DAY = {"60min": 4, "15min": 16}
KEYS = ("open", "high", "low", "close", "volume", "amount")
PENDING = ("已突破，等缩量回踩", "已缩量回踩，等15分钟收阳守线")


class Missing(ValueError):
    """The stock cannot be evaluated; never a negative signal."""


class Ineligible(ValueError):
    """Verified reason the instrument has no eligible window on this date."""


class FeedPause(Exception):
    """A provider-wide problem: checkpoint the queue rather than failing every stock."""


class Blacklisted(FeedPause):
    pass


class BudgetReached(FeedPause):
    pass


class _Deadline(BaseException):
    # The SDK swallows Exception and its recv loop does not break on a clean EOF.
    pass


@contextmanager
def deadline():
    # POSIX worker's main thread only; never change the Web process's socket/signal defaults.
    def expired(*_):
        raise _Deadline()
    old = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, 25)
    try:
        yield
    except _Deadline:
        raise FeedPause("BaoStock 响应超时") from None
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


class BaoFeed:
    def __init__(self, charge, sdk=None):
        if sdk is None:
            import baostock as sdk
        self.sdk, self.charge = sdk, charge
        self.online = False
        self.last = 0.

    def _call(self, fn, *args, **kwargs):
        time.sleep(max(0., .5 - (time.monotonic() - self.last)))
        self.charge()  # reserve before network; counts auth and retries as well as data
        self.last = time.monotonic()
        with deadline():
            r = fn(*args, **kwargs)
        if r is not None and r.error_code == "10001011":
            self.online = False
            raise Blacklisted("BaoStock 已限制此出口 IP；请核实解封后再恢复")
        return r

    def _login(self):
        r = self._call(self.sdk.login)  # guest; no token, account or password
        self.online = r is not None and r.error_code == "0"
        if not self.online:
            raise FeedPause("BaoStock 匿名登录失败")

    @staticmethod
    def disconnect():
        # On timeout/blacklist do not send another request. SDK 0.9.4 keeps a global socket.
        from baostock.common import context
        sock = getattr(context, "default_socket", None)
        if sock is not None:
            sock.close()
            context.default_socket = None

    def close(self, graceful):
        try:
            if graceful and self.online:
                self._call(self.sdk.logout)
        finally:
            self.disconnect()
            self.online = False

    def fetch(self, code, period, start, end):
        num, ex = code.split(".")
        symbol = ex.lower() + "." + num
        extra = "tradestatus" if period == "D" else "time"
        fields = "date,code,open,high,low,close,volume,amount,adjustflag," + extra
        for attempt in range(2):
            if not self.online:
                self._login()
            rs = self._call(self.sdk.query_history_k_data_plus, symbol, fields, start_date=start,
                            end_date=end, frequency=PERIODS[period], adjustflag="2")
            if rs is not None and rs.error_code == "10001001" and not attempt:
                self.disconnect()
                self.online = False
                continue  # exactly one serial re-login for an expired guest session
            if rs is not None and rs.error_code in ("10004011", "10004015"):
                raise Missing("BaoStock 未提供该证券行情")
            if rs is None or rs.error_code != "0":
                raise FeedPause("BaoStock 查询失败（%s）" % (rs.error_code if rs is not None else "无响应"))
            if rs.fields != fields.split(","):
                raise FeedPause("BaoStock 返回字段变化")
            rows = []
            # Each bounded window has < 2,000 rows (SDK page size); no unmetered pagination.
            with deadline():
                while rs.next():
                    rows.append(dict(zip(rs.fields, rs.get_row_data())))
                    if len(rows) > 500:
                        raise Missing("返回行数超出单股预期窗口")
            if rs.error_code != "0":
                raise FeedPause("BaoStock 返回不完整")
            return rows


def parse(rows, code, period, days):
    number, exchange = code.split(".")
    symbol = exchange.lower() + "." + number
    stamps = days if period == "D" else [t for day in days for t in ends(day, period)]
    # Never forward-fill a missing slot or silently accept yesterday's close.
    if len(rows) != len(stamps):
        raise Missing(f"{period}收线不齐或尚未更新")
    out = []
    for row, t in zip(rows, stamps):
        if (row.get("code"), row.get("adjustflag"), row.get("date")) != (symbol, "2", t[:10]):
            raise Missing(f"{period}证券、复权或交易日期不符")
        if period == "D":
            if row.get("tradestatus") == "0":
                raise Ineligible("日线窗口内有已确认停牌")
            if row.get("tradestatus") != "1":
                raise Missing("日线交易状态不明")
        elif row.get("time") != re.sub("[- :]", "", t) + "000":
            raise Missing(f"{period}收线时点不符")
        try:
            op, hi, lo, cl, vol, amt = vals = [float(row[k]) for k in KEYS]
        except (TypeError, KeyError, ValueError):
            raise Missing(f"{period}缺少量价") from None
        if not (all(map(math.isfinite, vals)) and 0 < lo <= min(op, cl) <= max(op, cl) <= hi
                and vol >= 0 and amt >= 0 and (vol == 0) == (amt == 0)):
            raise Missing(f"{period}量价异常")
        if period == "D" and vol == 0:
            raise Missing("日线标为正常交易但缺少成交")
        out.append(dict(zip(KEYS, vals), time=t))
    return out


def minute_window(feed, code, period, days, daily, old):
    # Include a full *prior* warmup plus all today's bars: 09:45 must be as
    # reproducible as 15:00. Keep native hour bars, not synthetic quarter resamples.
    n = BARS_PER_DAY[period]
    days = days[-(WINDOW[period] // n + 1):]
    wanted = [t for day in days for t in ends(day, period)]
    if old and [b["time"] for b in old[-(len(wanted)-n):]] == wanted[:-n]:
        tail = parse(feed.fetch(code, period, days[-2], days[-1]), code, period, days[-2:])
        merged = old[-(len(wanted)-n):] + tail[n:]
        # Refetch on ex-rights / revisions. All retained session closes are also
        # checked against the freshly downloaded daily bars on the current qfq basis.
        if old[-n:] == tail[:n] and agree_daily(merged, daily):
            return merged
    bars = parse(feed.fetch(code, period, days[0], days[-1]), code, period, days)
    if not agree_daily(bars, daily):
        raise Missing(f"{period}与同源日线收盘价不符")
    return bars


def agree_daily(bars, daily):
    return all(abs(b["close"] - daily[b["time"][:10]]) <= .00015
               for b in bars if b["time"].endswith("15:00:00"))


def check_native(hours, quarters):
    native = {b["time"]: b for b in hours}
    for i in range(0, len(quarters), 4):
        q = quarters[i:i+4]
        h = native[q[-1]["time"]]
        values = (q[0]["open"], max(b["high"] for b in q), min(b["low"] for b in q), q[-1]["close"],
                  sum(b["volume"] for b in q), sum(b["amount"] for b in q))
        if any(abs(h[k]-v) > tol for k, v, tol in zip(KEYS, values, (.00015,)*4 + (.001, .11))):
            raise Missing("原生小时线与对应15分钟量价不一致")


def inspect_stock(feed, code, days, raw_close, cache=None):
    days = days[-(WINDOW["D"]+1):]
    if len(days) != WINDOW["D"]+1:
        raise Missing("交易日历预热不足")
    d = parse(feed.fetch(code, "D", days[0], days[-1]), code, "D", days)
    if not raw_close or not math.isfinite(raw_close) or abs(raw_close - d[-1]["close"]) > .00015:
        raise Missing("当日前复权收盘与目标日未复权报价无法对齐")
    daily = {b["time"]: b["close"] for b in d}
    fresh = {p: minute_window(feed, code, p, days, daily, (cache or {}).get(p))
             for p in BARS_PER_DAY}
    h, q = fresh["60min"], fresh["15min"]
    check_native(h, q)
    result = analyze(code, d[:-1], h, q, session_report=True)
    s = result["summary"]
    gap = (s["close"] / s["ma55_60min"] - 1) * 100
    reasons = [f"{NAMES[e['basis']]} {e['time'][11:16]} 确认；"
               + " → ".join(f"{e['evidence'][k]['time'][5:16]}（{e['evidence'][k]['ratio']:.2f}×）"
                             for k in ("breakout", "pullback", "confirmation")) for e in result["events"]]
    pending = [f"{NAMES[b]}：{state}" for b, state in s["states"].items() if state in PENDING]
    if reasons:
        group = "confirmed"
    elif pending:
        group = "pending_setup"
    elif -2 <= gap <= 0:
        group = "near"
        reasons.append(f"收盘距小时 MA55 {gap:.2f}%，仅观察，尚未确认")
    else:
        return None, fresh
    candidate = dict(group=group, reasons=reasons+pending, close=s["close"], ma60=s["ma55_60min"],
                     ma15=s["ma55_15min"], ma_day=fmean(b["close"] for b in d[-55:]), gap=gap,
                     states=s["states"], as_of=s["as_of"])
    # The rolling windows will advance. Freeze the evidence *with* this candidate,
    # including the prior day background used at trigger time, not today's daily MA.
    candidate["evidence"] = {k: s[k] for k in ("daily", "hour_as_of", "recent_bars", "signals", "pending", "vwap_reference")}
    mean_volume = fmean(b["volume"] for b in d[-6:-1])
    candidate["evidence"]["daily_at_close"] = dict(d[-1], prior_5d_mean_volume=mean_volume,
                                                    volume_ratio=d[-1]["volume"] / mean_volume)
    return candidate, fresh

"""Board-scoped 55-rule close report. Scheduled independently of the live Eastmoney monitor."""
import datetime as dt
import json
import os
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from core import config, ma55_reports as store
from services.baostock55 import BaoFeed, Blacklisted, BudgetReached, FeedPause, Ineligible, Missing, inspect_stock
from services.etf_kline import TZ, parse_calendar
from services.kline55 import DataError, safe_query
from services.limit_down import EQUITY, _rows, _universe, _value

BOARDS = {"main": "沪深主板", "chinext": "创业板", "star": "科创板"}
# Leave headroom below the provider's 50,000/IP/day; other programs on the IP are outside this counter.
DAILY_BUDGET = 24000
RETRY_SECONDS = 15 * 60


@dataclass(frozen=True)
class Settings:
    boards: tuple = ("main",)
    at: str = "20:10"
    enabled: bool = True

    @classmethod
    def from_env(cls):
        flags = set(x.strip().lower() for x in os.getenv("MA55_SCAN_BOARDS", "main").split(","))
        at = os.getenv("MA55_SCAN_TIME", "20:10").strip()
        enable = os.getenv("MA55_SCAN_ENABLED", "1").strip()
        if not flags <= BOARDS.keys() or "main" not in flags:
            raise ValueError("MA55_SCAN_BOARDS 必须含 main，只可附加 chinext、star")
        if not re.fullmatch(r"2[0-3]:[0-5]\d", at):
            raise ValueError("MA55_SCAN_TIME 须在北京时间 20:00 至 23:59")
        if enable not in ("0", "1"):
            raise ValueError("MA55_SCAN_ENABLED 只接受 0 或 1")
        return cls(tuple(b for b in BOARDS if b in flags), at, enable == "1")


def calendar(day, query=safe_query):
    start = day - dt.timedelta(days=160)
    frame = query("trade_cal", dict(exchange="SSE", start_date=start.strftime("%Y%m%d"), end_date=day.strftime("%Y%m%d")))
    return [d for d, is_open in sorted(parse_calendar(frame, start, day).items()) if is_open]


def classify(code, market):
    if code.endswith(".BJ"):
        return "北交所（无分钟数据）"
    if re.fullmatch(r"60\d{4}\.SH|00\d{4}\.SZ", code) and market in ("主板", "中小板"):
        return "main"
    if re.fullmatch(r"30\d{4}\.SZ", code) and market == "创业板":
        return "chinext"
    if re.fullmatch(r"68\d{4}\.SH", code) and market == "科创板":
        return "star"
    return "其他或板块未核实"


def closing_anchors(day, query=safe_query):
    quotes = _rows(query, "daily", trade_date=day.replace("-", ""))
    if not quotes:
        raise DataError("close_unavailable")
    def close(quote):
        value = _value(quote, "close") if _value(quote, "vol") else None
        return float(value) if value else None
    return {code: close(quote) for code, quote in quotes.items()}


def roster(day, days, boards, query=safe_query):
    meta = {}

    def load(endpoint, **params):
        part = _rows(query, endpoint, **params)
        meta.update(part)
        return part

    compact = day.replace("-", "")
    universe, other = _universe(load, compact)
    # Freeze a raw close as an independent date/adjustment anchor (not as an
    # indicator input). A prior report resumed after midnight must not silently reprice.
    anchors = closing_anchors(day, query)
    if any(EQUITY.fullmatch(c) and c not in universe and c not in other for c in anchors):
        raise DataError("universe_or_close_unavailable")
    stocks, outside = [], Counter()
    for code, listed in sorted(universe.items()):
        b = classify(code, meta[code]["market"])
        if b not in boards:
            outside[BOARDS.get(b, b)] += 1
            continue
        reason = "上市未满策略预热窗口" if listed > days[-81].replace("-", "") else ""
        name = meta[code].get("name")
        stocks.append((code, name.strip() if isinstance(name, str) else "", anchors.get(code), reason))
    if not stocks:
        raise DataError("universe_unavailable")
    return dict(outside), stocks


def clock():
    return dt.datetime.now(TZ)


def target(con, now, settings):
    """A late restart resumes the previous evening across midnight, never invents missed runs."""
    evening = now.strftime("%H:%M") >= settings.at
    day = (now.date() if evening else now.date() - dt.timedelta(days=1)).isoformat()
    r = con.execute("SELECT state,retry_at FROM runs WHERE day=?", (day,)).fetchone()
    if not r:
        return day if evening else None
    if r["state"] in ("closed", "complete", "partial") or r["retry_at"] > now.timestamp():
        return None
    return day


def _work(con, day, cfg, now, stop, get_days, get_roster, make_feed, get_anchors):
    t = lambda: now().timestamp()
    store.start(con, day, cfg.boards, t())
    row = con.execute("SELECT * FROM runs WHERE day=?", (day,)).fetchone()
    if row["calendar"]:
        days = json.loads(row["calendar"])
        missing_anchors = con.execute("""SELECT code FROM stocks WHERE day=? AND raw_close IS NULL
            AND state IN ('todo','missing') AND attempts<2""", (day,)).fetchall()
        if missing_anchors:
            # Late daily publication: fill only missing anchors, never change verified snapshots.
            try:
                anchors = get_anchors(day)
            except (DataError, ValueError, KeyError):
                store.status(con, day, "paused", t(), "目标日收盘报价暂不能补核", t()+RETRY_SECONDS)
                return
            with con:
                con.executemany("UPDATE stocks SET raw_close=? WHERE day=? AND code=? AND raw_close IS NULL",
                                ((anchors[c], day, c) for (c,) in missing_anchors if anchors.get(c)))
    else:
        try:
            days = get_days(dt.date.fromisoformat(day))
            if not days or len(days) < 81:
                raise DataError("calendar_incomplete")
            if day not in days:
                store.status(con, day, "closed", t())
                return
            if days[-1] != day or sorted(set(days)) != days:
                raise DataError("calendar_invalid")
            scope, stock_rows = get_roster(day, days, row["boards"].split(","))
            store.freeze(con, day, days, scope, stock_rows, t())
        except (DataError, ValueError, KeyError):
            store.status(con, day, "paused", t(), "交易日历、股票名单或收盘报价暂不能核实，未开始扫描", t()+RETRY_SECONDS)
            return

    store.status(con, day, "running", t())
    todo = con.execute("""SELECT code,raw_close FROM stocks WHERE day=? AND
        (state='todo' OR (state='missing' AND attempts<2)) ORDER BY attempts,code""", (day,)).fetchall()

    def charge():
        if stop.is_set():
            raise FeedPause("服务停止，已保存进度")
        if not store.reserve(con, now().astimezone(TZ).date().isoformat(), DAILY_BUDGET):
            raise BudgetReached("达到本机请求预算，等待下一个自然日")

    feed = make_feed(charge)
    graceful = False
    try:
        try:
            consecutive_missing = 0
            for code, raw_close in todo:
                if stop.is_set():
                    raise FeedPause("服务停止，已保存进度")
                try:
                    candidate, bars = inspect_stock(feed, code, days, raw_close, store.cache(con, code))
                    store.checkpoint(con, day, code, "checked", "", candidate, bars, t())
                    consecutive_missing = 0
                except (Missing, Ineligible) as exc:
                    state = "excluded" if isinstance(exc, Ineligible) else "missing"
                    store.checkpoint(con, day, code, state, str(exc), None, None, t())
                    consecutive_missing = consecutive_missing + 1 if state == "missing" else 0
                    if consecutive_missing >= 10:
                        raise FeedPause("连续 10 只行情待核，暂停一轮再续查") from None
            graceful = True
        finally:
            feed.close(graceful)
    except Blacklisted as exc:
        with con:
            con.execute("INSERT OR REPLACE INTO provider_block VALUES(1,?)", (str(exc),))
        store.status(con, day, "paused", t(), str(exc))
        return
    except BudgetReached as exc:
        tomorrow = now().astimezone(TZ).date()+dt.timedelta(days=1)
        store.status(con, day, "paused", t(), str(exc), dt.datetime.combine(tomorrow, dt.time(0, 5), TZ).timestamp())
        return
    except (FeedPause, OSError) as exc:
        note = str(exc) if isinstance(exc, FeedPause) else "行情连接暂不可用"
        store.status(con, day, "paused", t(), note, 0 if stop.is_set() else t()+RETRY_SECONDS)
        return

    missing = con.execute("SELECT MIN(attempts) FROM stocks WHERE day=? AND state='missing'", (day,)).fetchone()[0]
    if missing is None:
        store.status(con, day, "complete", t())
    elif missing < 2:
        store.status(con, day, "waiting", t(), "部分行情不齐，稍后仅补查缺数证券", t()+RETRY_SECONDS)
    else:
        store.status(con, day, "partial", t(), "已完成两轮核对；缺数证券仍待核，不计作无信号")


def run_due(path, cfg, stop, *, now=clock, get_days=calendar, get_roster=roster, make_feed=BaoFeed,
            get_anchors=closing_anchors):
    if not cfg.enabled or stop.is_set():
        return
    if not Path(path).exists() and now().astimezone(TZ).strftime("%H:%M") < cfg.at:
        return  # Before the very first due run there is nothing to resume or create.
    with store.exclusive(path) as owner:
        if not owner:
            return
        with store.writer(path) as con:
            if con.execute("SELECT 1 FROM provider_block").fetchone():
                return
            day = target(con, now().astimezone(TZ), cfg)
            if day:
                try:
                    _work(con, day, cfg, now, stop, get_days, get_roster, make_feed, get_anchors)
                except Exception:
                    config.logger.exception("55战法日报 %s 异常，保留断点", day)
                    store.status(con, day, "paused", now().timestamp(), "扫描中断，已保留进度", now().timestamp()+RETRY_SECONDS)


def scheduled(stop, path, cfg):
    if not cfg.enabled:
        return
    while not stop.is_set():
        try:
            run_due(path, cfg, stop)
        except Exception:
            config.logger.exception("55战法日报调度失败")
        stop.wait(60)

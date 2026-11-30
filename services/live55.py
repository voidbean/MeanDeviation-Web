"""Scheduled Eastmoney close verification; the quote/risk and AI workers stay independent."""
import datetime as dt
import hashlib
import json

from core import db
from core.config import logger
from services import eastmoney55 as em
from services.etf_kline import TZ, grid
from services.intraday55 import VERSION, analyze

DELAY, RECHECK, MAX_AGE, MAX_ATTEMPTS = 90, 30, 600, 4


def due_slot(now):
    local = now.astimezone(TZ)
    if local.weekday() < 5:
        for end in grid(local.date(), "15min"):
            if DELAY <= (local-end).total_seconds() <= MAX_AGE:
                return end
    return None


def collect(code, context, slot, now, fetch=em.fetch, sessions=em.session_days):
    day, cutoff = slot.date().isoformat(), slot.strftime(em.STAMP)
    if context.get("version") != VERSION or context.get("day") != day:
        baselined = context.get("version") == VERSION and context.get("baselined", False)
        context.clear()
        context.update(version=VERSION, day=day, baselined=baselined)
    days = context.get("session_days") or sessions(code.split(".")[1], day)
    if not days or days[-1] != day:
        raise em.NotReady("休市或交易时段未验证")
    # A restart need not re-prove an already observed session on the SAME day.
    # Never infer new sessions from a prior day's calendar or from stock quotes.
    context["session_days"] = days
    if "daily" not in context:
        context["daily"] = em.closed_window(fetch(code, "D", day), "D", days, cutoff)
    hour_end = max(t for d in days[-2:] for t in em.ends(d, "60min") if t <= cutoff)
    hours = context.get("hours") or []
    if not hours or hours[-1]["time"] != hour_end:
        hours = em.closed_window(fetch(code, "60min", day), "60min", days, cutoff)
    quarters = em.closed_window(fetch(code, "15min", day), "15min", days, cutoff)
    # Compare the closed inputs, not the changing forming row. Retain no provisional
    # hourly cache: on a shared boundary the second request checks native H as well.
    digest = hashlib.sha256(json.dumps([hours, quarters], separators=(",", ":")).encode()).hexdigest()
    observed = now()
    probe = context.get("probe", {})
    if (probe.get("slot"), probe.get("digest")) != (cutoff, digest):
        context["probe"] = dict(slot=cutoff, digest=digest, since=observed.timestamp())
        raise em.NotReady("等待第二次采集复核已收K线")
    if observed.timestamp() - probe["since"] < RECHECK:
        raise em.NotReady("两次收线复核间隔不足")
    result = analyze(code, context["daily"], hours, quarters)
    context["hours"] = hours
    context.pop("probe", None)
    return result


def run_once(now=None, *, fetch=None, sessions=None):
    clock = (lambda: now.astimezone(TZ)) if now is not None else (lambda: dt.datetime.now(TZ))
    start = clock()
    slot = due_slot(start)
    if not slot:
        return False
    job = db.live55_claim(slot.strftime(em.STAMP), start.timestamp(), MAX_ATTEMPTS)
    if not job:
        return False
    result = None
    try:
        result = collect(job["code"], job["context"], slot, clock, fetch or em.fetch, sessions or em.session_days)
        states = result["summary"]["states"]
        status = f"东财 {result['as_of']} · 60分钟波段：{states['60min']}；15分钟做T：{states['15min']}"
    except em.NotReady as exc:
        status = "待确认：" + str(exc)
    except Exception:
        logger.exception("55线评估失败 code=%s slot=%s", job["code"], job["slot"])
        status = "待确认：采集或校验失败"
    if result is None:
        status = f"东财 {job['slot']} · {status}"
        if job["attempt"] == MAX_ATTEMPTS:
            status += "（本根已停止重试）"
    finished = clock()
    events = db.live55_finish(job, job["context"], finished, status,
                              finished.timestamp() + RECHECK if result is None else 0, result)
    if events:
        from services.monitor import publish_events
        publish_events(events)
    return True


def background_loop(stop):
    while not stop.is_set():
        try:
            worked = run_once()
        except Exception:
            logger.exception("55线任务失败，原价格风控继续运行")
            worked = False
        stop.wait(1 if worked else 5)

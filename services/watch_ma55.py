"""Read verified MA55 evidence for plans; a written scenario is never an alert rule."""
import datetime as dt
from functools import lru_cache
import math
import re
from statistics import fmean
import unicodedata

from core.config import SKILLS_DIR
from core.db import live55_context
from core.ma55_codes import monitor_code
from services.eastmoney55 import STAMP, ends
from services.etf_kline import TZ
from services.intraday55 import SOURCE_LABEL, VERSION
from services.live55 import DELAY, RECHECK


@lru_cache(maxsize=1)
def ma55_skill(skills_dir=SKILLS_DIR):
    return (skills_dir / "monitor" / "a-share-ma55.md").read_text(encoding="utf-8")


def read_closed_ma55(conn, code, day, as_of, *, allow_prior_close=False):
    """Use the generation/calibration clock, never the future plan date. Cache only."""
    try:
        code = monitor_code(code)
    except ValueError:
        return None
    row = conn.execute("SELECT context_json FROM ma55_subscriptions WHERE code=? AND enabled=1", (code,)).fetchone()
    ctx = live55_context(row[0]) if row else {}
    last = ctx.get("last")
    if ctx.get("version") != VERSION or not isinstance(last, dict):
        return None
    cutoff = dt.datetime.fromisoformat(f"{day} {as_of}").replace(tzinfo=TZ)
    verification_delay = dt.timedelta(seconds=DELAY + RECHECK)
    eligible = (cutoff - verification_delay).strftime(STAMP)
    expected = max((t for t in ends(day, "15min") if t <= eligible), default=None) if cutoff.weekday() < 5 else None
    if not expected and allow_prior_close:
        # Before today's first confirmable close, or on a weekend: only an actual
        # preceding close is background. Never step over an unverified weekday.
        prior = cutoff.date() - dt.timedelta(days=1)
        while prior.weekday() >= 5:
            prior -= dt.timedelta(days=1)
        expected = f"{prior} 15:00:00"
    if not expected or ctx.get("day") != expected[:10] or last.get("as_of") != expected:
        return None
    try:
        verified = dt.datetime.strptime(last["verified_at"], STAMP).replace(tzinfo=TZ)
        closed = dt.datetime.strptime(expected, STAMP).replace(tzinfo=TZ)
        daily_day = dt.date.fromisoformat(last["daily"]["as_of"])
    except (KeyError, TypeError, ValueError):
        return None
    if (not closed + verification_delay <= verified <= cutoff or daily_day >= closed.date()
            or last.get("source") != SOURCE_LABEL
            or not all(_positive(last.get(k)) for k in ("close", "ma55_60min", "ma55_15min"))):
        return None
    hour = max((t for t in ends(expected[:10], "60min") if t <= expected), default=f"{daily_day} 15:00:00")
    if last.get("hour_as_of") != hour:
        return None
    # Older verified summaries have levels and states but not a candle tail.
    if "recent_bars" in last:
        tails = last["recent_bars"]
        for period, end in (("15min", expected), ("60min", hour)):
            rows = tails.get(period) if isinstance(tails, dict) else None
            if not isinstance(rows, list):
                return None
            grid = ends(daily_day.isoformat(), period) + ends(expected[:10], period)
            stamps = [r.get("time") if isinstance(r, dict) else None for r in rows]
            if stamps != [t for t in grid if t <= end][-3:]:
                return None
    return last


def _positive(value):
    return type(value) in (float, int) and math.isfinite(value) and value > 0


# Source IDs rather than the model's display label determine executable prices.
# A coincident genuine 8848 stop is still legitimate even if its price equals MA55.
LEVEL_LABELS = {
    "avg_price": "分时均价", "upper_line": "8848上轨", "lower_line": "8848下轨",
    "f382": "Fibonacci 0.382", "f618": "Fibonacci 0.618", "f786": "Fibonacci 0.786",
    "n20_high": "20日前高", "n20_low": "20日前低", "n40_high": "40日前高", "n40_low": "40日前低",
    "stage_high": "阶段高点", "stage_low": "阶段低点", "cost_price": "持仓成本", "daily_ma20": "日MA20",
}
_MA55_RULE = re.compile(r"(?:S?MA\s*55(?!\d)|55\s*(?:日|周期|均线|线|战法|MA)|均线\s*55|"
                        r"(?:15|60|十五|六十)\s*(?:分钟|min|m\b)|小时(?:K|线|均线)|做\s*T|回踩.{0,12}收阳)", re.I)


def executable_levels(item):
    levels = {k: item[k] for k in LEVEL_LABELS if _positive(item.get(k))}
    prices = [r.get("close") for r in item["technical_context"]["daily"]["bars"][-20:]]
    if len(prices) == 20 and all(_positive(p) for p in prices):
        levels["daily_ma20"] = round(fmean(prices), 4)
    return levels


def regular_rules(rules, levels):
    """Only non-55, attributable legacy triggers can leave the generation boundary."""
    accepted = []
    for rule in rules if isinstance(rules, list) else ():
        if not isinstance(rule, dict):
            continue
        labels = " ".join(str(rule.get(k, "")) for k in ("type", "indicator", "line_name", "message", "source", "price_source"))
        if _MA55_RULE.search(unicodedata.normalize("NFKC", labels)):
            continue
        kind, source = rule.get("type"), rule.get("price_source")
        if kind in ("near", "breakout", "breakdown"):
            if "price_source" not in rule and "price" in rule:
                # Older model output: require BOTH an exact known label and its input value.
                source = next((k for k in levels if LEVEL_LABELS[k] == (rule.get("indicator") or rule.get("line_name"))), None)
            if not isinstance(source, str) or source not in levels:
                continue
            price = levels[source]
            if "price" in rule and not (_positive(rule["price"]) and math.isclose(rule["price"], price, abs_tol=0.00005)):
                continue  # Do not relabel an unrelated threshold as a legitimate price.
            rule = {**rule, "price_source": source, "price": price, "indicator": LEVEL_LABELS[source]}
        elif kind not in ("rapid_move_5m", "volume_spike") or rule.get("price_source", kind) != kind:
            continue
        accepted.append(rule)
    return accepted[:4]


def build_ma55_note(proposal, evidence, now):
    """Trust the engine for timestamps/levels; accept only a non-executable narrative from AI."""
    note = {"basis": "observe", "generated_at": now.strftime(STAMP),
            "wait_for": "等独立监控复核下一根15分钟K线，并取得对应的已收小时线，再选观察级别。",
            "abandon_if": "没有有效收线依据，本次不按55形态操作；原有硬风控照常。"}
    if not evidence or not all(_positive(evidence.get(k)) for k in ("ma55_60min", "ma55_15min")):
        return note
    note["reference"] = {k: evidence.get(k) for k in (
        "source", "as_of", "verified_at", "close", "hour_as_of", "ma55_60min", "ma55_15min", "vwap_reference")}
    note["reference"]["daily_as_of"] = (evidence.get("daily") or {}).get("as_of")
    basis = proposal.get("basis") if isinstance(proposal, dict) else None
    if (basis in ("60min", "15min", "observe") and
            all(isinstance(proposal.get(k), str) and 0 < len(proposal[k].strip()) <= 240
                for k in ("wait_for", "abandon_if"))):
        note.update(basis=basis, wait_for=proposal["wait_for"].strip(), abandon_if=proposal["abandon_if"].strip())
    else:
        note.update(wait_for="AI 未给出完整的观察级别、等待和放弃条件，先观察下一次收线。",
                    abandon_if="条件未明确前，不把这一份预案当作进场依据。")
    return note

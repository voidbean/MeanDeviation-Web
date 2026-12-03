"""Replay the two MA55 setups on a closed 15-minute clock. No I/O or forward fills."""
from bisect import bisect_left, bisect_right
from collections import defaultdict, deque
from statistics import fmean

VERSION = "em55-v2"
SOURCE_LABEL = "东方财富·前复权"
NAMES = {"60min": "60分钟波段", "15min": "15分钟做T"}
TOUCH = 0.003           # Implementation tolerances, not thresholds quoted from the author.
SETUP_LIFE = {"60min": 48, "15min": 32}  # in closed quarters
RECLAIM_LIFE = 4


def indicators(rows, daily=False):
    bars, closes = [], []
    volumes = defaultdict(lambda: deque(maxlen=5))
    for row in rows:
        b = dict(row)
        closes.append(b["close"])
        for n in ((5, 10, 20, 55) if daily else (55,)):
            b[f"ma{n}"] = fmean(closes[-n:]) if len(closes) >= n else None
        past = volumes[b["time"][11:]]
        base = fmean(past) if len(past) == 5 else None
        b.update(volume_base=base, volume_ratio=b["volume"]/base if base else None)
        past.append(b["volume"])
        bars.append(b)
    return bars


def vwap_at(quarters, at):
    """Session to bar END; amounts in yuan, volume in shares/units; no lunch reset."""
    day = at[:10]
    rows = [q for q in quarters if q["time"][:10] == day and q["time"] <= at]
    if not rows or any(r["amount"] is None or (r["amount"] == 0) != (r["volume"] == 0) for r in rows):
        return None
    volume = sum(q["volume"] for q in rows)
    return sum(q["amount"] for q in rows)/volume if volume else None


def _daily_background(days, index):
    d = days[index]
    older = days[index-3]
    rising = [n for n in (5, 10, 20) if d[f"ma{n}"] > older[f"ma{n}"]]
    return {"as_of": d["time"], "close": d["close"], "ma55": d["ma55"],
            "rising_short_ma": rising, "supportive": d["close"] >= d["ma55"] and len(rising) >= 2}


def _candle(b, line):
    return {**{k: b[k] for k in ("time", "open", "high", "low", "close", "volume")},
            "target_ma55": line, "same_slot_mean_5d": b["volume_base"], "ratio": b["volume_ratio"]}


def _event(code, basis, setup, q, line, upper, previous_bars, vwap, source):
    b, p = setup["break"], setup["pull"]
    resistance = upper if upper > q["close"] else None
    label = "日MA55" if basis == "60min" else "60分钟MA55"
    if resistance is None:
        peaks = [r["high"] for r in previous_bars[-20:] if r["high"] > q["close"]]
        resistance, label = (max(peaks) if peaks else None), "同级近20根前高"
    title = f"【55线】{NAMES[basis]} · 15分钟收阳确认"
    vwap_side = "未知" if vwap is None else ("上方" if q["close"] >= vwap else "下方")
    yellow = "分时均价缺失" if vwap is None else f"收在分时均价 {vwap:.3f} {vwap_side}"
    volume = " → ".join(f"{r['volume_ratio']:.2f}" for r in (b, p, q))
    note = (f"收 {q['close']:.3f}；突破→回踩→确认量比 {volume}（各自前5日同时段）；"
            f"{yellow}（仅参考）；防守看{basis[:-3]}分钟MA55 {line:.3f}；"
            + (f"上方参考 {label} {resistance:.3f}" if resistance else "暂无已核实的上方压力"))
    if basis == "15min":
        note += "；做T另核可卖旧仓"
    prefix = VERSION if source == "eastmoney" else f"{source}:{VERSION}"
    return {"id": f"{prefix}:{code}:{basis}:{b['time']}", "rule_version": VERSION,
            "code": code, "source": source, "adjustment": "qfq",
            "title": title, "detail": note, "basis": basis, "trigger": "15min", "time": q["time"],
            "close": q["close"], "evidence": {
                "breakout": _candle(b, b["ma55"]), "pullback": _candle(p, setup["pull_line"]),
                "confirmation": _candle(q, line), "reexpanded": q["volume_ratio"] > p["volume_ratio"],
                "vwap": vwap, "vwap_side": vwap_side},
            "levels": {"defense_ma55": line, "pullback_low": p["low"],
                       "resistance": resistance, "resistance_source": label if resistance else None}}


def analyze(code, daily, hours, quarters, *, session_report=False):
    """Input is a complete, calendar-checked native qfq window, all on today's basis.

    Replay candidates to find the *first* confirmation; return only the tip, never
    historical events in live mode. The BaoStock after-close report explicitly
    requests every confirmation on the target date, not just the 15:00 tip.
    A native hourly breakout is not four synthetic quarter bars.
    """
    d, h, qs = indicators(daily, daily=True), indicators(hours), indicators(quarters)
    days, hours_at = [r["time"] for r in d], [r["time"] for r in h]
    tip = qs[-1]["time"]
    vwap = vwap_at(qs, tip)
    setups = {key: None for key in NAMES}
    states = dict.fromkeys(NAMES, "等待放量突破")
    events, matched_today = [], {}
    for i, q in enumerate(qs):
        if not i:
            continue
        t = q["time"]
        j, k = bisect_right(hours_at, t)-1, bisect_left(days, t[:10])-1
        if j < 1 or k < 3 or not d[k]["ma55"] or not h[j]["ma55"]:
            continue
        day, hour = _daily_background(d, k), h[j]
        for basis in NAMES:
            swing = basis == "60min"
            basis_bar, prev = (hour, h[j-1]) if swing else (q, qs[i-1])
            line = basis_bar["ma55"]
            if not line or not prev["ma55"]:
                continue
            if basis_bar["time"] == t and prev["close"] <= prev["ma55"] and basis_bar["close"] > line:
                rv = basis_bar["volume_ratio"]
                setups[basis] = {"i": i, "break": basis_bar, "pull": None} if rv and rv > 1 else None
                states[basis] = "已突破，等缩量回踩" if setups[basis] else "突破量不足，等新形态"
                continue  # breakout itself can never also be its retest
            setup = setups[basis]
            if not setup:
                continue
            pull = setup["pull"]
            # A small intrahour dip does not invalidate a 60-minute position. Here
            # we only expire the pending setup, never generate a sell instruction.
            lost = basis_bar["time"] == t and basis_bar["close"] < line*(1-TOUCH)
            failed_retest = q["close"] < line*(1-TOUCH) and (pull is not None or (q["volume_ratio"] or 0) >= 1)
            if (lost or failed_retest or i-setup["i"] > SETUP_LIFE[basis]
                    or (pull and i-setup["pull_i"] > RECLAIM_LIFE)):
                setups[basis], states[basis] = None, "形态失效，等新突破"
                continue
            if not q["volume_ratio"]:
                continue
            if pull and q["close"] > q["open"] and q["close"] >= line:
                allowed = (hour["close"] >= hour["ma55"]) or (not swing and day["supportive"])
                states[basis] = ("已收线确认" if t == tip else "等待新突破") if allowed else "大级别承压，仅观察"
                if allowed and t[:10] == tip[:10]:
                    matched_today[basis] = t
                if allowed and (t == tip or (session_report and t[:10] == tip[:10])):
                    # A completed earlier hour (e.g. 10:30 for an 11:00 trigger) is
                    # a legitimate prior high. Exclude only the trigger interval itself.
                    prior = h[:j + int(hour["time"] < t)] if swing else qs[:i]
                    event = _event(code, basis, setup, q, line, day["ma55"] if swing else hour["ma55"],
                                   prior, vwap if t == tip else vwap_at(qs, t),
                                   "baostock" if session_report else "eastmoney")
                    event["evidence"].update(daily=day, hour_as_of=hour["time"], hour_ma55=hour["ma55"])
                    events.append(event)
                setups[basis] = None
                continue
            previous_line = prev["ma55"] if basis_bar["time"] == t else line
            from_above = qs[i-1]["close"] >= previous_line
            falling = q["close"] < qs[i-1]["close"] or q["close"] < q["open"]
            if (not pull and from_above and falling and q["low"] <= line*(1+TOUCH) and q["high"] >= line
                    and q["close"] >= line*(1-TOUCH)
                    and q["volume_ratio"] < setup["break"]["volume_ratio"]):
                setup.update(pull=q, pull_i=i, pull_line=line)
                states[basis] = "已缩量回踩，等15分钟收阳守线"
    j, k = bisect_right(hours_at, tip)-1, bisect_left(days, tip[:10])-1
    summary = {"source": "BaoStock·前复权" if session_report else SOURCE_LABEL, "as_of": tip, "daily": _daily_background(d, k),
               "hour_as_of": h[j]["time"], "ma55_60min": h[j]["ma55"], "ma55_15min": qs[-1]["ma55"],
               "close": qs[-1]["close"], "vwap_reference": vwap, "states": states,
               # Planning context only: actual closed candles, not a second signal evaluator.
               "recent_bars": {"15min": [_candle(b, b["ma55"]) for b in qs[-3:]],
                               "60min": [_candle(b, b["ma55"]) for b in h[max(0, j - 2):j + 1]]},
               "last_matched_today": matched_today,
               "signals": [{"basis": e["basis"], "evidence": e["evidence"], "levels": e["levels"]} for e in events]}
    if session_report:
        summary["pending"] = {
            basis: {"breakout": _candle(setup["break"], setup["break"]["ma55"]),
                    "pullback": _candle(setup["pull"], setup["pull_line"]) if setup["pull"] else None}
            for basis, setup in setups.items() if setup}
    return {"as_of": tip, "events": events, "summary": summary}

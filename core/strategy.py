"""
core/strategy.py — 核心业务逻辑
包含：8848 策略计算、斐波那契信号、AI prompt 构建、技能库加载等。
"""
import sqlite3
import statistics
import time
import math

import tushare as ts

import core.config as _cfg
from core.config import logger, DB_PATH, SKILLS_DIR, pro
from core.db import (
    get_cached_name, set_cached_name,
    save_daily_record, get_portfolio, save_portfolio,
    get_n_day_stats, calc_atr, get_latest_valuation,
    get_valuation_history_series, upsert_valuation_history,
    is_valuation_cache_fresh, VALUATION_HIST_LIMIT,
    get_financial_indicators, upsert_financial_indicators,
)
from services.indicators import (
    analyze_rousu_lines, analyze_rousu_lines_intraday,
    _calc_macd, _calc_boll, _calc_yidong,
    _get_intraday_points, _build_intraday_candles,
    _get_daily_records_for_rousu,
    get_volatility_stats,
    detect_box_consolidation,
)
from services.watch_ma55 import ma55_skill


def to_ts_code(code: str) -> str:
    """将各种格式的股票代码规范化为 Tushare Pro ts_code 格式。"""
    raw = code.strip().lower()
    if "." in raw:
        return raw.upper()
    elif raw.startswith(("sh", "sz")) and len(raw) >= 8:
        num = raw[-6:]
        market = "SH" if raw.startswith("sh") else "SZ"
        return f"{num}.{market}"
    elif len(raw) == 6 and raw.isdigit():
        if raw.startswith(("600", "601", "603", "605", "688", "689")):
            return f"{raw}.SH"
        else:
            return f"{raw}.SZ"
    return ""


_AI_SYSTEM_PREFIX = (
    "你是 A 股分析助手。用本次提供的行情、持仓与工具数据独立分析；模型知识用于解释，不代替当期事实。\n"
    "【重要规则】A 股实行 T+1 交易制度：当日买入的股票最早在下一交易日才能卖出（非下一自然日）；"
    "日内做T只能卖出此前持有且当日可卖的部分，当日新买入部分不得同日卖出。\n"
    "【交易数量硬约束】先确认股票所属市场、板块及适用的申报数量规则。"
    "沪深主板、创业板股票买入须为100股或其整数倍；卖出按整手及零股余额规则办理，"
    "不足100股的零股余额须一次性卖出，不得主动将整手拆成多个零股卖出。"
    "科创板、北交所等须遵守各自的最低申报数量和递增单位，不得一律套用100股规则；"
    "无法确认适用规则时不得编造可执行股数。"
    "提出减半、分批止盈或补仓时，必须结合实际持仓股数、可卖数量和申报规则核算具体股数，"
    "各笔卖出合计不得超过可卖数量，也不得在不同条件单中重复占用同一仓位。"
    "例如沪深主板仅持有100股时，不得建议卖50股留50股；应说明无法减半，"
    "根据策略在持有或满足可卖条件后整手卖出之间选择，不得为了凑整擅自扩大交易规模。"
    "持仓股数未知时不得臆测；买入日期或当日可卖数量未知时不得把总持仓当作可卖数量，"
    "卖出建议须明确以核实券商可卖数量为前提。"
    "交易可行性约束优先于条件预案。\n"
    "【按需取证】盘中如需核对指数、个股量价或近期大单净流入，可分别调用 get_index_intraday、"
    "get_intraday_lines 或 get_moneyflow。指数工具的 avg 来自成交额与成交量，不是指数点位均线，"
    "不可与点位比较来判多空或大小盘强弱；大单净流入不能单独证明买方身份或意图。\n\n"
)


def load_skills(*, include_personal: bool = False, include_volume_price: bool = False) -> str:
    """显式加载场景所需的规则，不扫描历史材料或专用盯盘策略。"""
    discipline = (SKILLS_DIR / "analysis_discipline.md").read_text(encoding="utf-8")
    if include_volume_price:
        discipline += "\n\n" + (SKILLS_DIR / "volume_price.md").read_text(encoding="utf-8")
    if include_personal:
        profile = SKILLS_DIR / "personal" / "trading_profile.md"
        if profile.is_file():
            discipline += ("\n\n## 个人交易画像（仅用于偏好和行为提醒，不是行情、持仓或买卖依据）\n\n"
                           + profile.read_text(encoding="utf-8"))
    return discipline


def build_ai_system_prompt() -> str:
    """个股与追问共享纪律和可选的 55 参考；不改变其他分析场景。"""
    return (_AI_SYSTEM_PREFIX + load_skills(include_personal=True, include_volume_price=True)
            + "\n\n【个股分析：55 战法只作参考】不要求每次点评或单列 55，不作为买卖触发器，"
              "不取代本次量价判断和硬止损。需要核对本标的的形态时，可用 get_ma55_reference 读取已复核收线。"
              "引用时标明标的、周期和收线时点；不把晚于所分析时点的证据、上一交易日收线或上轮回答当作当时的新信号。"
              "没有相应证据时不编造均线或确认形态；非用户专问即可略过，继续原分析。\n\n"
            + ma55_skill(SKILLS_DIR))


_ANCHOR_HIST_LIMIT = VALUATION_HIST_LIMIT
_ANCHOR_MIN_SAMPLES = 60   # 至少约 3 个月样本才计算分位
_VALUATION_INCREMENTAL_LIMIT = 10  # 缓存过期时只增量拉最近 N 天


def _is_etf_ts_code(ts_code: str) -> bool:
    parts = ts_code.upper().split(".")
    if len(parts) != 2:
        return False
    num, market = parts[0], parts[1]
    return (market == "SH" and num.startswith("5")) or (market == "SZ" and num.startswith("1"))


def _price_decimals(code: str) -> int:
    short = code.split(".")[0] if "." in code else code
    return 3 if short.startswith(("51", "15", "16", "18")) else 2


def _percentile_rank(value: float, series: list[float]) -> float:
    below = sum(1 for v in series if v < value)
    equal = sum(1 for v in series if v == value)
    return round((below + equal * 0.5) / len(series) * 100, 1)


def _linear_percentile(sorted_vals: list[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    k = (len(sorted_vals) - 1) * p / 100.0
    f = int(k)
    c = min(f + 1, len(sorted_vals) - 1)
    if f == c:
        return sorted_vals[f]
    return sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f)


def _valuation_position(pct: float | None) -> tuple[str, str]:
    if pct is None:
        return "数据不足", "secondary"
    if pct <= 20:
        return "历史偏低（估值支撑）", "success"
    if pct <= 40:
        return "偏低区间", "info"
    if pct <= 60:
        return "合理区间", "secondary"
    if pct <= 80:
        return "偏高区间", "warning"
    return "历史偏高（注意泡沫）", "danger"


def _daily_basic_df_to_series(df) -> dict:
    current: dict[str, float] = {}
    row0 = df.iloc[0]
    for field in ("pe", "pe_ttm", "pb"):
        raw = row0.get(field)
        if raw is not None and raw == raw:
            current[field] = round(float(raw), 1)

    pe_hist: list[float] = []
    pb_hist: list[float] = []
    for _, row in df.iterrows():
        for field, bucket in (("pe_ttm", pe_hist), ("pb", pb_hist)):
            raw = row.get(field)
            if raw is not None and raw == raw and float(raw) > 0:
                bucket.append(float(raw))

    return {"current": current, "pe_ttm_hist": pe_hist, "pb_hist": pb_hist}


def _daily_basic_df_to_records(df, code: str) -> list[tuple]:
    records = []
    for _, row in df.iterrows():
        trade_date = str(row["trade_date"])
        date = f"{trade_date[:4]}-{trade_date[4:6]}-{trade_date[6:8]}"
        pe_raw = row.get("pe_ttm")
        pb_raw = row.get("pb")
        pe_ttm = float(pe_raw) if pe_raw is not None and pe_raw == pe_raw else None
        pb = float(pb_raw) if pb_raw is not None and pb_raw == pb_raw else None
        records.append((date, code, pe_ttm, pb))
    return records


def _fetch_daily_basic_series(code: str) -> dict | None:
    """获取估值序列：优先读本地 valuation_history，过期则增量/全量拉取并落库。"""
    ts_code = to_ts_code(code)
    if not pro or not ts_code or _is_etf_ts_code(ts_code):
        return None

    local = get_valuation_history_series(code, limit=_ANCHOR_HIST_LIMIT)
    if local and local.get("count", 0) >= _ANCHOR_MIN_SAMPLES and is_valuation_cache_fresh(code):
        logger.info("_fetch_daily_basic_series: cache hit %s (%d rows)", code, local["count"])
        return local

    fetch_limit = _ANCHOR_HIST_LIMIT
    if local and local.get("count", 0) >= _ANCHOR_MIN_SAMPLES:
        fetch_limit = _VALUATION_INCREMENTAL_LIMIT
        logger.info("_fetch_daily_basic_series: incremental refresh %s (limit=%d)", code, fetch_limit)
    else:
        logger.info("_fetch_daily_basic_series: full backfill %s (limit=%d)", code, fetch_limit)

    try:
        df = pro.daily_basic(
            ts_code=ts_code,
            fields="trade_date,pe,pe_ttm,pb",
            limit=fetch_limit,
        )
    except Exception as e:
        logger.warning("_fetch_daily_basic_series API failed for %s: %s", code, e)
        return local

    if df is None or df.empty:
        return local

    upsert_valuation_history(_daily_basic_df_to_records(df, code))

    refreshed = get_valuation_history_series(code, limit=_ANCHOR_HIST_LIMIT)
    if refreshed and refreshed.get("count", 0) >= _ANCHOR_MIN_SAMPLES:
        return refreshed

    series = _daily_basic_df_to_series(df)
    if local and local.get("count", 0) > len(series.get("pe_ttm_hist", [])):
        return local
    return series


def _calc_valuation_anchor(
    code: str,
    current_price: float,
    valuation: dict,
    series: dict,
) -> dict | None:
    """基于已拉取的 daily_basic 序列计算估值锚（历史分位 + 合理价区间）。"""
    if current_price <= 0:
        return None

    pe_ttm = valuation.get("pe_ttm")
    pb = valuation.get("pb")
    use_pb = pe_ttm is None or pe_ttm <= 0
    metric = "PB" if use_pb else "PE(TTM)"
    current_metric = pb if use_pb else pe_ttm
    hist = series["pb_hist"] if use_pb else series["pe_ttm_hist"]

    if current_metric is None or current_metric <= 0:
        if not use_pb and pb and pb > 0:
            use_pb = True
            metric = "PB"
            current_metric = pb
            hist = series["pb_hist"]
        else:
            return {
                "error": "亏损股，PE失效",
                "position": "亏损股（PE失效）",
                "advice_class": "secondary",
                "is_loss": True,
            }

    if len(hist) < _ANCHOR_MIN_SAMPLES:
        return {
            "error": "历史数据不足",
            "position": "数据不足",
            "advice_class": "secondary",
            "samples": len(hist),
        }

    hist_sorted = sorted(hist)
    pct = _percentile_rank(current_metric, hist)
    p25 = _linear_percentile(hist_sorted, 25)
    p50 = statistics.median(hist_sorted)
    p75 = _linear_percentile(hist_sorted, 75)
    position, advice_class = _valuation_position(pct)

    dec = _price_decimals(code)
    eps = current_price / current_metric
    fair_low = round(eps * p25, dec)
    fair_mid = round(eps * p50, dec)
    fair_high = round(eps * p75, dec)
    discount_pct = round((current_price - fair_mid) / fair_mid * 100, 1) if fair_mid > 0 else None

    return {
        "metric": metric,
        "current": round(current_metric, 1),
        "percentile": pct,
        "p25": round(p25, 1),
        "p50": round(p50, 1),
        "p75": round(p75, 1),
        "fair_price_low": fair_low,
        "fair_price_mid": fair_mid,
        "fair_price_high": fair_high,
        "discount_pct": discount_pct,
        "position": position,
        "advice_class": advice_class,
        "window_label": "近3年",
        "samples": len(hist),
    }


def _get_valuation(code: str, series: dict | None = None) -> dict:
    """获取 pe / pe_ttm / pb：API 序列优先，否则本地 daily_records 回退。"""
    valuation = get_latest_valuation(code)
    if series and series.get("current"):
        valuation.update(series["current"])
        return valuation
    ts_code = to_ts_code(code)
    if pro and ts_code:
        try:
            df = pro.daily_basic(ts_code=ts_code, limit=1)
            if df is not None and not df.empty:
                row = df.iloc[0]
                for field in ("pe", "pe_ttm", "pb"):
                    raw = row.get(field)
                    if raw is not None and raw == raw:
                        valuation[field] = round(float(raw), 1)
        except Exception as e:
            logger.warning("_get_valuation daily_basic failed for %s: %s", code, e)
    return valuation


def _safe_float(value):
    try:
        result = float(value)
        return result if result == result else None
    except (TypeError, ValueError):
        return None


def _fetch_financial_indicators(code: str) -> list[dict]:
    """获取最近财报指标；24 小时内优先使用本地缓存。"""
    cached = get_financial_indicators(code)
    if cached and time.time() - int(cached[0].get("fetched_at") or 0) < 86400:
        return cached

    ts_code = to_ts_code(code)
    if not pro or not ts_code or _is_etf_ts_code(ts_code):
        return cached
    fields = (
        "ts_code,ann_date,end_date,dt_netprofit_yoy,netprofit_yoy,"
        "q_netprofit_yoy,q_sales_yoy,basic_eps_yoy,update_flag"
    )
    try:
        df = pro.fina_indicator(ts_code=ts_code, fields=fields)
    except Exception as e:
        logger.warning("_fetch_financial_indicators API failed for %s: %s", code, e)
        return cached
    if df is None or df.empty:
        return cached

    # 同一报告期可能有更正记录；公告日较新的记录优先。
    df = df.sort_values(["end_date", "ann_date"], ascending=False).drop_duplicates("end_date")
    fetched_at = int(time.time())
    records = []
    for _, row in df.head(8).iterrows():
        end_date = str(row.get("end_date") or "")
        if len(end_date) != 8:
            continue
        end_fmt = f"{end_date[:4]}-{end_date[4:6]}-{end_date[6:8]}"
        ann_date = str(row.get("ann_date") or "")
        ann_fmt = f"{ann_date[:4]}-{ann_date[4:6]}-{ann_date[6:8]}" if len(ann_date) == 8 else None
        records.append((
            code, end_fmt, ann_fmt,
            _safe_float(row.get("dt_netprofit_yoy")),
            _safe_float(row.get("netprofit_yoy")),
            _safe_float(row.get("q_netprofit_yoy")),
            _safe_float(row.get("q_sales_yoy")),
            _safe_float(row.get("basic_eps_yoy")), fetched_at,
        ))
    upsert_financial_indicators(records)
    return get_financial_indicators(code)


def _calc_earnings_valuation(pe_ttm: float | None, reports: list[dict]) -> dict | None:
    """用最新已公告盈利增速校正 PE；不把异常高增长包装成精确 PEG。"""
    if not reports:
        return None
    latest = reports[0]
    growth_field = "dt_netprofit_yoy" if latest.get("dt_netprofit_yoy") is not None else "netprofit_yoy"
    growth_label = "扣非净利润同比" if growth_field == "dt_netprofit_yoy" else "归母净利润同比"
    growth = _safe_float(latest.get(growth_field))
    previous_growth = None
    for report in reports[1:]:
        previous_growth = _safe_float(report.get(growth_field))
        if previous_growth is not None:
            break

    result = {
        "report_date": latest.get("end_date"),
        "ann_date": latest.get("ann_date"),
        "growth": round(growth, 1) if growth is not None else None,
        "growth_label": growth_label,
        "q_profit_growth": round(latest["q_netprofit_yoy"], 1) if latest.get("q_netprofit_yoy") is not None else None,
        "revenue_growth": round(latest["q_sales_yoy"], 1) if latest.get("q_sales_yoy") is not None else None,
        "previous_growth": round(previous_growth, 1) if previous_growth is not None else None,
    }
    if growth is not None and previous_growth is not None:
        result["acceleration"] = round(growth - previous_growth, 1)

    if pe_ttm is None or pe_ttm <= 0:
        result.update(status="PE失效", advice_class="secondary", note="亏损或缺少有效 PE，无法计算增长校正估值")
    elif growth is None:
        result.update(status="数据不足", advice_class="secondary", note="最新财报缺少可用的利润同比数据")
    elif growth <= 0:
        result.update(status="盈利收缩", advice_class="danger", note="利润同比未增长，PEG 不适用，当前 PE 缺少增长支撑")
    elif growth > 200:
        result.update(status="高增长待核验", advice_class="warning", note="利润增速超过 200%，可能受低基数或一次性因素影响，不展示 PEG")
    else:
        peg = round(pe_ttm / growth, 2)
        if peg <= 1:
            status, css = "盈利支撑较强", "success"
        elif peg <= 1.5:
            status, css = "估值基本匹配", "info"
        elif peg <= 2:
            status, css = "估值略有透支", "warning"
        else:
            status, css = "估值偏离盈利", "danger"
        result.update(peg=peg, status=status, advice_class=css, note="PEG 仅作增长校正参考，不替代行业和盈利质量判断")
    return result


def calculate_strategy(now, cost, st_high, stage_high, stage_low, stage_params_set: bool = False):
    signal = "观望"
    advice_class = "secondary"

    if stage_params_set:
        diff = stage_high - stage_low
        f382 = stage_high - diff * 0.382
        f618 = stage_high - diff * 0.618
        f786 = stage_high - diff * 0.786
    else:
        diff = f382 = f618 = f786 = 0.0

    is_break_low = False

    if cost > 0:
        max_profit_rate = (st_high - cost) / cost if cost > 0 else 0

        if now < cost * 0.93:
            signal = "止损离场"
            advice_class = "danger"
        elif max_profit_rate >= 0.20:
            profit_limit = st_high - (st_high - cost) * 0.3
            if now <= profit_limit:
                signal = "动态止盈"
                advice_class = "warning"
            else:
                signal = "奔跑中"
                advice_class = "info"
        elif max_profit_rate >= 0.10:
            profit_limit = max(st_high - (st_high - cost) * 0.5, cost * 1.03)
            if now <= profit_limit:
                signal = "落袋/保本"
                advice_class = "warning"
            else:
                signal = "持有中"
                advice_class = "info"
        else:
            signal = "持有中"
            advice_class = "info"
    else:
        if not stage_params_set:
            if stage_high > 0 and now > stage_high:
                signal = "突破跟进"
                advice_class = "danger"
            else:
                signal = "观望"
                advice_class = "secondary"
        else:
            if now < stage_low:
                is_break_low = True
                signal = "破位严禁"
                advice_class = "danger"
            elif now <= f786:
                signal = "黄金坑"
                advice_class = "warning"
            elif now <= f618:
                signal = "强支撑"
                advice_class = "primary"
            elif now <= f382:
                signal = "常规买点"
                advice_class = "info"
            elif now > stage_high:
                signal = "突破跟进"
                advice_class = "danger"
            else:
                signal = "观望"
                advice_class = "secondary"

    return {
        "signal": signal,
        "advice_class": advice_class,
        "f382": round(f382, 4),
        "f618": round(f618, 4),
        "f786": round(f786, 4),
        "is_break_low": is_break_low,
    }


def calculate_8848(code: str):
    try:
        df = ts.get_realtime_quotes(code)
        if df is None or df.empty:
            return {"error": "Stock code not found or data unavailable."}

        name = str(df.loc[0, "name"])
        set_cached_name(code, name)
        price = float(df.loc[0, "price"])
        high = float(df.loc[0, "high"])
        low = float(df.loc[0, "low"])
        open_ = float(df.loc[0, "open"])
        volume = float(df.loc[0, "volume"])
        amount = float(df.loc[0, "amount"])

        if volume == 0:
            return {"error": "Volume is 0, cannot calculate average price (Market might be closed or just opened)."}
        if price == 0:
            return {"error": "Current price is 0, cannot calculate (Stock might be suspended)."}

        avg_price = amount / volume
        if abs(avg_price - price) / price > 0.5:
            if abs((avg_price * 100) - price) / price < 0.5:
                avg_price *= 100

        save_daily_record(code, name, {
            "price": price, "high": high, "low": low, "avg_price": avg_price, "open": open_
        })

        portfolio = get_portfolio(code)
        cost_price = portfolio["cost"]
        stage_high = portfolio["stage_high"]
        stage_low = portfolio["stage_low"]
        max_price = portfolio["max_price"]
        quantity = portfolio["quantity"]

        if cost_price > 0 and high > max_price:
            max_price = high
            save_portfolio(code, cost_price, stage_high, stage_low, max_price, quantity)

        st_high = max_price if max_price > 0 else high
        stage_params_set = (
            stage_high > 0 and stage_low > 0 and stage_high > stage_low
        )

        strat = calculate_strategy(price, cost_price, st_high, stage_high, stage_low, stage_params_set)

        upper_line = avg_price / 0.98848
        lower_line = avg_price * 0.98848

        n_day = get_n_day_stats(code)
        atr_val = calc_atr(code)

        _short_code = code.split(".")[0] if "." in code else code
        _decimals = 3 if _short_code.startswith(("51", "15", "16", "18")) else 2

        def _ddp(support_price):
            if atr_val is None or support_price is None or support_price <= 0:
                return None
            return round(support_price - 0.5 * atr_val, _decimals)

        ddp_lower = _ddp(lower_line)
        ddp_f618 = _ddp(strat["f618"]) if stage_params_set else None

        boll_data = _calc_boll(code)
        macd_data = _calc_macd(code)

        stock_pct = None
        if boll_data and boll_data.get("recent_closes"):
            rc = boll_data["recent_closes"]
            if rc and rc[0]["close"]:
                base = rc[0]["close"]
                stock_pct = [
                    round((r["close"] - base) / base * 100, 2) if r["close"] else None
                    for r in rc
                ]

        _pts = _get_intraday_points(code)
        _daily_recs = _get_daily_records_for_rousu(code, n=15)
        _vol_stats = get_volatility_stats(code)
        _box = detect_box_consolidation(code)
        _basic_series = _fetch_daily_basic_series(code)
        _valuation = _get_valuation(code, _basic_series)
        _val_anchor = (
            _calc_valuation_anchor(code, price, _valuation, _basic_series)
            if _basic_series else None
        )
        _earnings_valuation = _calc_earnings_valuation(
            _valuation.get("pe_ttm"), _fetch_financial_indicators(code)
        )

        return {
            "code": code,
            "name": name,
            "current_price": price,
            "quote_date": df.loc[0].get("date"),
            "quote_time": df.loc[0].get("time"),
            "quote_amount_yuan": amount,
            "open": open_,
            "avg_price": round(avg_price, 4),
            "upper_line": round(upper_line, 4),
            "lower_line": round(lower_line, 4),
            "status": "success",
            "high": high,
            "low": low,
            "cost_price": cost_price,
            "quantity": quantity,
            "stage_high": stage_high,
            "stage_low": stage_low,
            "max_price": round(max_price, 4),
            "stage_params_set": stage_params_set,
            "signal": strat["signal"],
            "advice_class": strat["advice_class"],
            "f382": strat["f382"],
            "f618": strat["f618"],
            "f786": strat["f786"],
            "n20_high": n_day["n20_high"],
            "n20_low": n_day["n20_low"],
            "n40_high": n_day["n40_high"],
            "n40_low": n_day["n40_low"],
            "n60_high": n_day["n60_high"],
            "n60_low": n_day["n60_low"],
            "box": _box,
            "intraday_points": _pts,
            "intraday_candles_5": _build_intraday_candles(_pts, window_minutes=5),
            "intraday_candles_15": _build_intraday_candles(_pts, window_minutes=15),
            "rousu_daily": analyze_rousu_lines(_daily_recs, n=10, label="日K"),
            "rousu_intraday": analyze_rousu_lines_intraday(code),
            "boll": boll_data,
            "macd": macd_data,
            "stock_pct": stock_pct,
            "yidong": _calc_yidong(code, price),
            "atr": atr_val,
            "ddp_lower": ddp_lower,
            "ddp_f618": ddp_f618,
            "vol_stats": _vol_stats,
            "pe": _valuation.get("pe"),
            "pe_ttm": _valuation.get("pe_ttm"),
            "pb": _valuation.get("pb"),
            "val_anchor": _val_anchor,
            "earnings_valuation": _earnings_valuation,
        }
    except Exception as e:
        return {"error": str(e)}


def calculate_8848_history(code: str, days: int = 20):
    """计算最近 days 个交易日的 8848 上下轨信息。"""
    if pro is None:
        logger.warning("calculate_8848_history: pro client is None, skip. code=%s", code)
        return []

    try:
        ts_code = to_ts_code(code)
        if not ts_code:
            logger.warning("calculate_8848_history: unrecognized code format code=%s", code)
            return []
        df = pro.daily(ts_code=ts_code, limit=days * 5)
    except Exception:
        logger.exception("Failed to fetch history for code=%s", code)
        return []

    if df is None or df.empty:
        return []

    records = []
    for _, row in df.iterrows():
        try:
            close_price = float(row["close"])
        except Exception:
            continue

        amount = float(row.get("amount", 0))
        volume = float(row.get("vol", 0))

        if volume > 0 and amount > 0:
            avg_price = (amount * 1000) / (volume * 100)
        else:
            avg_price = close_price

        upper_line = avg_price / 0.98848
        lower_line = avg_price * 0.98848

        if close_price > upper_line:
            position = "high"
        elif close_price < lower_line:
            position = "low"
        else:
            position = "neutral"

        try:
            open_price = float(row.get("open", close_price))
        except Exception:
            open_price = close_price

        records.append({
            "date": str(row.get("trade_date", "")),
            "open": round(open_price, 4),
            "close": round(close_price, 4),
            "high": round(float(row.get("high", close_price)), 4),
            "low": round(float(row.get("low", close_price)), 4),
            "avg_price": round(avg_price, 4),
            "upper_line": round(upper_line, 4),
            "lower_line": round(lower_line, 4),
            "position": position,
            "amount_yi": round(amount / 100000, 2) if amount > 0 else 0,
        })

    return sorted(records, key=lambda x: x["date"], reverse=True)[:days]


def get_stock_volume_chart_data(history_results: list) -> dict | None:
    """将 calculate_8848_history() 返回的 records 转换为 ECharts 格式。"""
    if not history_results:
        return None

    records = list(reversed(history_results))
    dates = [r["date"] for r in records]
    amounts = [r.get("amount_yi", 0) for r in records]
    closes = [r.get("close", None) for r in records]
    colors: list[str] = []
    labels: list[str] = []

    for i, amt in enumerate(amounts):
        if i == 0 or amounts[i - 1] == 0:
            colors.append("#9e9e9e")
            labels.append("—")
        else:
            if amt > amounts[i - 1]:
                colors.append("#ef5350")
                labels.append("放量")
            else:
                colors.append("#9e9e9e")
                labels.append("缩量")

    return {
        "dates": dates,
        "amounts": amounts,
        "colors": colors,
        "labels": labels,
        "closes": closes,
        "opens": [r.get("open", None) for r in records],
        "highs": [r.get("high", None) for r in records],
        "lows": [r.get("low", None) for r in records],
        "upper_lines": [r.get("upper_line", None) for r in records],
        "lower_lines": [r.get("lower_line", None) for r in records],
        "avg_prices": [r.get("avg_price", None) for r in records],
    }


def build_review_prompt(trade: dict, stock_klines: list, index_klines: list) -> tuple:
    """构建单笔复盘的 system_prompt 和 user_prompt。"""
    skills_text = load_skills(include_personal=True)

    system_prompt = (
        "你是 A 股交易复盘助手。用交易记录和操作当时可得的行情评价决策过程；"
        "盘中交易不能把当日收盘或之后的走势当作已知。\n"
        "A 股股票当日买入的部分最早下一交易日才可卖出，不能将总持仓视为当日可卖数量。\n\n"
        + skills_text
        + "\n\n请简述操作理由有哪些证据支持或反驳、是否遵守原计划和风险边界。"
        "情绪和后续盈亏仅作对照，不反推操作动机。"
        "对有记录可判断的执行质量给出 A/B/C/D 评分并解释，资料不足则标明无法评分。"
        "最后给出一项下次能验证的改进。用 Markdown 输出。"
    )

    def fmt_klines(klines: list, center: str) -> str:
        if not klines:
            return "（无数据）"
        lines = ["日期 | 开 | 高 | 低 | 收", "---|---|---|---|---"]
        for k in klines:
            marker = " ◀ 操作日" if k["date"] == center else ""
            lines.append(
                f"{k['date']}{marker} | {k['open']} | {k['high']} | {k['low']} | {k['close']}"
            )
        return "\n".join(lines)

    trade_date = trade["trade_time"][:10]
    user_prompt = (
        f"## 待复盘的交易记录\n\n"
        f"- **股票**：{trade['name']}（{trade['code']}）\n"
        f"- **操作时间**：{trade['trade_time']}\n"
        f"- **操作方向**：{trade['direction']}\n"
        f"- **成交价格**：{trade['price']} 元\n"
        f"- **操作手数**：{trade['volume']} 手（{trade['volume'] * 100} 股）\n"
        f"- **当时想法**：{trade['thought'] or '（未记录）'}\n"
        f"- **情绪状态**：{trade['emotion']}\n\n"
        f"---\n\n## {trade['name']}（{trade['code']}）K 线（操作日前后各约10个交易日）\n\n"
        f"{fmt_klines(stock_klines, trade_date)}\n\n"
        f"---\n\n## 上证指数同期走势\n\n"
        f"{fmt_klines(index_klines, trade_date)}\n\n"
        "请复盘这笔操作，分开评估决策过程与事后结果。"
    )
    return system_prompt, user_prompt


def build_ai_prompt(result: dict, history: list, mode: str = "intraday", user_hint: str = "", index_data: dict = None, rousu_data: dict = None) -> str:
    """将股票数据 + 持仓参数 + 历史数据 + 大盘指数数据组装成分析 prompt。"""
    import json
    from services.market_context import load_market_context, MARKET_GUIDANCE
    market_context = load_market_context(DB_PATH)

    def positive(value, unit="", divisor=1):
        number = _safe_float(value)
        if number is None or not math.isfinite(number) or number <= 0:
            return "未提供"
        return f"{number / divisor:.8g}{unit}"

    history_text = "\n".join(
        f"  {r['date']}: 开{positive(r.get('open'))} 收{positive(r.get('close'))}"
        f" 高{positive(r.get('high'))} 低{positive(r.get('low'))} 均价{positive(r.get('avg_price'))}"
        f" 成交额{positive(r.get('amount'), '亿元', 100000)} 成交量{positive(r.get('vol'), '股/份')}"
        for r in history
    )
    holding = result["cost_price"] > 0

    def _fmt_rousu(patterns: list) -> str:
        if not patterns:
            return "  （未返回匹配形态，可能是样本不足）"
        lines = []
        for p in patterns:
            lines.append(
                f"  {p['date']} [{p['label']}] {p['trend']} {p['color']}，占全幅："
                f"实体 {p['body_ratio']:.1%}，上影 {p['upper_shadow_ratio']:.1%}，下影 {p['lower_shadow_ratio']:.1%}"
            )
        return "\n".join(lines)

    if rousu_data:
        stock_daily_text = _fmt_rousu(rousu_data.get("stock_daily", []))
        stock_intraday_text = _fmt_rousu(rousu_data.get("stock_intraday", []))
        index_rousu_parts = []
        for ts_code, idx_info in (rousu_data.get("index_daily") or {}).items():
            idx_name = idx_info.get("name", ts_code)
            idx_patterns = _fmt_rousu(idx_info.get("patterns", []))
            index_rousu_parts.append(f"{idx_name}（{ts_code}）：\n{idx_patterns}")
        index_rousu_text = "\n\n".join(index_rousu_parts) if index_rousu_parts else "  （暂无数据）"
        rousu_block = f"""
【揉搓线形态分析】
说明：揉搓线 = 小实体（实体占比<40%）+ 双侧长影线（上下影各>20%）。
日K与30分钟K的形态筛选均只看聚合后的开高低收，不能据此判定高低点先后或资金意图。
趋势标签仅比较本根收盘与此前数根收盘均值；要验证先冲后落或先踩后拉，须另查同一时段的分时记录。

▌个股历史日K 揉搓线（报价日另列，最近10条历史样本）：
{stock_daily_text}

▌个股今日30分钟K 揉搓线：
{stock_intraday_text}

▌大盘指数日K 揉搓线（近5日）：
{index_rousu_text}
"""
    else:
        rousu_block = ""

    fib_text = (
        f"斐波那契 38.2%: {result['f382']}  61.8%: {result['f618']}  78.6%: {result['f786']}"
        if result.get("stage_params_set")
        else "（未设置阶段高低点，斐波那契不可用）"
    )

    if mode == "intraday":
        mode_context = "【分析时机】盘中分析，未收盘的观察不要当成收盘确认。"
        plan_focus = ("结合可卖数量判断是否继续持有或需要保护仓位。" if holding else
                      "判断是否已出现可验证的介入条件，还是继续观望。")
    else:
        mode_context = "【分析时机】盘后复盘，为下一交易日做准备。"
        plan_focus = ("检验持仓理由是否仍成立，说明继续持有与退出的条件。" if holding else
                      "说明入场前需要看到的确认信号，以及何时放弃。")
        plan_focus += ("若证据足够，可给出次日条件单的参考价、触发和失效条件；"
                       "若分批则先核实可卖数量和申报单位，不允许拆分时不要硬凑。")

    if index_data:
        index_sections = []
        for ts_code, data in index_data.items():
            name = data.get("name", ts_code)
            records = data.get("records", [])
            if records:
                lines = "\n".join(
                    f"  {r['date']}: 收{r['close']} 高{r['high']} 低{r['low']} 成交额{positive(r.get('amount_yi'), '亿元')}"
                    for r in records
                )
                index_sections.append(f"{name}（{ts_code}）：\n{lines}")
            else:
                index_sections.append(f"{name}（{ts_code}）：暂无数据（请先运行 fetch_history.py）")
        index_text = "\n\n".join(index_sections)
    else:
        index_text = "暂无数据（请先运行 fetch_history.py 拉取指数数据）"

    atr_val = result.get("atr")
    ddp_lower = result.get("ddp_lower")
    ddp_f618 = result.get("ddp_f618")
    vol_stats = result.get("vol_stats")

    if atr_val is not None:
        atr_line = f"ATR(14)波动幅度：{atr_val}"
        ddp_parts = []
        if ddp_lower is not None:
            ddp_parts.append(f"基于8848下轨={ddp_lower}")
        if ddp_f618 is not None:
            ddp_parts.append(f"基于F618={ddp_f618}")
        ddp_line = "动态防守价（支撑 − 0.5×ATR）：" + "  ".join(ddp_parts) if ddp_parts else ""
    else:
        atr_line = "ATR(14)波动幅度：暂无（历史数据不足14日）"
        ddp_line = ""

    if vol_stats:
        _src_label = f"近{vol_stats['days_used']}日分时快照" if vol_stats["source"] == "intraday" else f"近{vol_stats['days_used']}日K线影线"
        vol_stats_line = (
            f"日内波动特征（{_src_label}）：\n"
            f"  冲高后典型回落幅度（上影线均值）：{vol_stats['avg_upper_shadow_pct']}%\n"
            f"  低点后典型反弹幅度（下影线均值）：{vol_stats['avg_lower_shadow_pct']}%\n"
            f"  日内平均总振幅：{vol_stats['avg_daily_range_pct']}%（历史统计，不是条件单参数）"
        )
    else:
        vol_stats_line = "日内波动特征：暂无数据（COMMON_STOCKS 列表外的票需积累分时快照后可用）"

    box = result.get("box")
    if box and not box.get("error"):
        box_line = (
            f"箱体震荡检测：{box['label']}（置信度 {box['confidence']}%，{box['window_days']}日窗口）\n"
            f"  箱顶={box['box_top']}  箱底={box['box_bottom']}  箱体高度={box['box_height_pct']}%\n"
            f"  触顶/触底次数={box['top_touches']}/{box['bottom_touches']}（聚类摆动点）  "
            f"均线粘合度={box.get('ma_spread_pct')}%  收盘在箱内比例={box['in_box_ratio']}\n"
            f"  当前位置：{box['position']}（箱内 {box['position_pct']}% 处）"
        )
        if box.get("multi_window_consistent"):
            box_line += "\n  多周期（20/30/40/60日）高低点一致，箱体结构较稳固"
    elif box and box.get("error"):
        box_line = f"箱体震荡检测：{box['error']}"
    else:
        box_line = "箱体震荡检测：暂无数据（请先运行 fetch_history.py 拉取历史K线）"

    earnings = result.get("earnings_valuation")
    if earnings:
        earnings_line = (
            f"盈利校正估值（{earnings.get('report_date') or '最新财报'}）："
            f"PE(TTM)={result.get('pe_ttm', '暂无')}，"
            f"{earnings['growth_label']}={earnings.get('growth', '暂无')}%，"
            f"单季营收同比={earnings.get('revenue_growth', '暂无')}%，"
            f"PEG={earnings.get('peg', '不适用')}，判断={earnings['status']}。"
        )
    else:
        earnings_line = "盈利校正估值：暂无可用财报指标"

    return f"""{mode_context}

【当前股票信息】
股票代码：{result['code']}
股票名称：{result['name']}
行情日期：{result.get('quote_date') or '未提供'}  行情时间：{result.get('quote_time') or '未提供'}
报价：{result['current_price']}（当日开:{positive(result.get('open'))} 高:{result['high']} 低:{result['low']}）
截至报价时点的累计成交额：{positive(result.get('quote_amount_yuan'), '亿元', 100000000)}（盘中不与历史全日直接比较）
VWAP均价：{result['avg_price']}
静态8848上轨：{result['upper_line']}
静态8848下轨：{result['lower_line']}
{atr_line}
{ddp_line + chr(10) if ddp_line else ""}{vol_stats_line}
{box_line}
{earnings_line}
持仓状态：{"持仓中，成本价 " + str(result['cost_price']) if holding else "未持仓"}
持仓股数：{str(result['quantity']) + " 股" if result.get('quantity') is not None else "未知（未提供，不得推算股数）"}
当日可卖数量：未提供；总持仓不等于可卖数量，卖出前须核实券商可卖数量及T+1限制。
阶段高点：{result['stage_high'] if result['stage_high'] > 0 else "未设置"}
阶段低点：{result['stage_low'] if result['stage_low'] > 0 else "未设置"}
{fib_text}
20日高点：{result.get('n20_high') or '暂无'}  20日低点：{result.get('n20_low') or '暂无'}
40日高点：{result.get('n40_high') or '暂无'}  40日低点：{result.get('n40_low') or '暂无'}
60日高点：{result.get('n60_high') or '暂无'}  60日低点：{result.get('n60_low') or '暂无'}
静态规则信号参考：{result['signal']}

【个股历史缓存（不含报价日；报价日期缺失时不含今日，最多60条，日期倒序）】
历史采集的日线价格为前复权，缓存也可能含查询时留下的报价快照；未经核对不能把快照当收盘价、或与现价跨复权基准比较。
成交额和成交量是未复权的实际量额；缺失或零占位不作缩量证据。
{history_text if history_text else "暂无历史数据"}
{rousu_block}
【盘中指数量价与预计全天成交额】
{json.dumps(market_context, ensure_ascii=False)}
{MARKET_GUIDANCE}

【大盘风向标（近20日，按日期倒序）】
{index_text}

【分析要求】
先回答当下最值得关注的判断，再给出支撑判断的行情、指标或工具证据，以及反证或关键缺口。
选用与问题有关的角度（如大盘、个股量价、估值与盈利），不必逐项分析；静态规则信号和形态解读只作待验证的假设。
{plan_focus}
说明什么变化会推翻判断。没有依据的触发价、仓位比例或股数不要填；证据不足时可以不操作。

注意：分析基于当前有限数据，仅供参考，不构成投资建议。
{"" if not user_hint else chr(10) + "【用户补充说明】" + chr(10) + user_hint.strip()}"""

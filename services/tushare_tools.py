"""
services/tushare_tools.py — Tushare 工具定义、执行层及 AI provider 格式构建器
"""
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from core.config import DB_PATH, logger, pro
from services.etf_kline import local_now
from services.watch_ma55 import read_closed_ma55
from services.indicators import (
    _get_intraday_points,
    _today_str,
    _calc_boll,
    detect_box_consolidation,
)

MAX_TOOL_ROUNDS = 5

TOOL_DEFINITIONS = [
    {
        "name": "get_ma55_reference",
        "description": "按需只读本地已复核的个股日线背景、60/15分钟 MA55 和形态状态，附各自收线时间。ma55_closed 为 null 表示无可用参考。不开启订阅、不拉行情，不是买卖信号。",
        "parameters": {
            "ts_code": {"type": "string", "description": "本次分析的证券代码，如 600519.SH"},
        },
        "required": ["ts_code"],
    },
    {
        "name": "get_intraday_lines",
        "description": "读取个股今天已有的本地分时快照：采样时间、现价、累计成交均价、时段增量成交量及相对本日已采样时段的量比。无快照返回 error。",
        "parameters": {
            "ts_code": {"type": "string", "description": "股票代码，标准格式如 600519.SH 或 000001.SZ"},
        },
        "required": ["ts_code"],
    },
    {
        "name": "get_index_intraday",
        "description": "读取上证指数、深证成指和创业板指今天已有的本地快照：指数点位、增量成交量及量比。按指数分别返回数据或 error；avg 不是不加权指数。",
        "parameters": {},
        "required": [],
    },
    {
        "name": "get_moneyflow",
        "description": "返回个股最近至多5条日度资金流向记录：超大单和大单买卖量额、净流入量额。订单规模不是交易者身份。",
        "parameters": {
            "ts_code": {"type": "string", "description": "股票代码，标准格式如 600519.SH"},
        },
        "required": ["ts_code"],
    },
    {
        "name": "get_top_list",
        "description": "查询个股近期龙虎榜，按日期返回至多10条记录（上榜原因、净买入额等可用字段），未查到时 records 为空。不含席位明细。",
        "parameters": {
            "ts_code": {"type": "string", "description": "股票代码，标准格式如 600519.SH"},
        },
        "required": ["ts_code"],
    },
    {
        "name": "get_daily_basic",
        "description": "返回个股最新可用交易日的估值、换手率、量比及总/流通市值等字段，以 trade_date 为准。",
        "parameters": {
            "ts_code": {"type": "string", "description": "股票代码，标准格式如 600519.SH"},
        },
        "required": ["ts_code"],
    },
    {
        "name": "get_technical_indicators",
        "description": "读取本地日线的 MA5/10/20、BOLL、箱体检测和近20条收盘价。latest_date 表示数据日期，样本不足的指标可能为空。",
        "parameters": {
            "ts_code": {"type": "string", "description": "股票代码，标准格式如 600519.SH 或 000001.SZ"},
        },
        "required": ["ts_code"],
    },
    {
        "name": "get_margin_data",
        "description": "将融资、融券及两融余额按交易日合计，返回最近至多10条记录和融资余额环比变化，不区分投资者类型。",
        "parameters": {},
        "required": [],
    },
    {
        "name": "get_sector_flow",
        "description": "查询预设行业指数的日线，返回有数据的板块中最新日涨幅前五、后五及至多5条收盘价的首尾涨跌幅排名；不是净资金流。",
        "parameters": {
            "trade_date": {"type": "string", "description": "查询截止日期 YYYYMMDD，默认今天；起点为今天往前10天"},
        },
        "required": [],
    },
    {
        "name": "get_futures_positions",
        "description": "按交易日汇总 IF 股指期货返回的持仓记录，列出最近至多5日的多头、空头数量和两者差额；没有持仓目的或最终投资者身份。",
        "parameters": {},
        "required": [],
    },
    {
        "name": "get_disclosure_calendar",
        "description": "查询个股财报披露记录，返回报告期、公告日、预计及实际披露日等可用字段（至多6条）。预计日期不等于已披露。",
        "parameters": {
            "ts_code": {"type": "string", "description": "股票代码，标准格式如 600519.SH"},
        },
        "required": ["ts_code"],
    },
    {
        "name": "get_share_reduction",
        "description": "查询个股近90天股东增减持公告，返回可辨认方向的记录计数及最近至多10条明细，不等同于未来交易计划。",
        "parameters": {
            "ts_code": {"type": "string", "description": "股票代码，标准格式如 600519.SH"},
        },
        "required": ["ts_code"],
    },
    {
        "name": "get_etf_flow",
        "description": "查询预设 ETF 的最近日线，返回最新收盘价、日涨跌幅和最近至多5条的成交额合计；不提供申赎净额或交易者身份。",
        "parameters": {},
        "required": [],
    },
    {
        "name": "get_chip_distribution",
        "description": "查询个股近14天内可用的筹码成本分布，包括成本分位数、加权均价和获利筹码比例。该比例不是未来交易胜率。",
        "parameters": {
            "ts_code": {"type": "string", "description": "股票代码，标准格式如 600519.SH"},
        },
        "required": ["ts_code"],
    },
    {
        "name": "get_technical_factors",
        "description": "返回个股最近至多3条不复权技术因子记录：MACD、RSI6/12、KDJ 的 K/D 和 BOLL 上中下轨。缺失值为 null。",
        "parameters": {
            "ts_code": {"type": "string", "description": "股票代码，标准格式如 600519.SH"},
        },
        "required": ["ts_code"],
    },
]

# ── 常量 ─────────────────────────────────────────────────────────────────────

SECTOR_INDEX_CODES = {
    "801080.SI": "电子",    "801010.SI": "农林牧渔",  "801750.SI": "计算机",
    "801760.SI": "传媒",    "801770.SI": "通信",      "801050.SI": "有色金属",
    "801020.SI": "采掘",    "801030.SI": "化工",      "801110.SI": "家用电器",
    "801120.SI": "食品饮料","801150.SI": "医药生物",  "801160.SI": "公用事业",
    "801170.SI": "交通运输","801180.SI": "房地产",    "801190.SI": "银行",
    "801200.SI": "非银金融","801210.SI": "综合",      "801230.SI": "综合金融",
    "801710.SI": "建筑材料","801720.SI": "建筑装饰",  "801730.SI": "电气设备",
    "801740.SI": "国防军工","801880.SI": "汽车",      "801890.SI": "机械设备",
}

KEY_ETF_CODES = {
    "510300.SH": "沪深300ETF（华泰柏瑞）",
    "510500.SH": "中证500ETF",
    "588000.SH": "科创50ETF",
    "159915.SZ": "创业板ETF",
    "512010.SH": "医疗ETF",
    "512660.SH": "军工ETF",
    "512480.SH": "半导体ETF",
    "159869.SZ": "游戏ETF",
}


# ── 工具实现 ─────────────────────────────────────────────────────────────────

def _tool_get_ma55_reference(ts_code: str) -> dict:
    now = local_now()
    result = {"ts_code": ts_code, "checked_at": now.isoformat(), "ma55_closed": None}
    try:
        uri = Path(DB_PATH).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            last = read_closed_ma55(conn, ts_code, now.date().isoformat(), now.strftime("%H:%M:%S"),
                                    allow_prior_close=True)
    except sqlite3.Error:
        logger.warning("MA55 reference cache unavailable for %s", ts_code, exc_info=True)
        return result
    if last:
        # Keep evidence and its clock, not historical alerts, executable levels or pending probes.
        result["ma55_closed"] = {k: last[k] for k in (
            "source", "as_of", "verified_at", "daily", "hour_as_of", "ma55_60min",
            "ma55_15min", "states", "close", "vwap_reference", "recent_bars",
        ) if k in last}
    return result


def _tool_get_intraday_lines(ts_code: str) -> dict:
    code = ts_code.split(".")[0]
    points = _get_intraday_points(code)
    if not points:
        return {"error": "今日尚无该标的本地分时快照"}

    vols = [p["vol"] for p in points if p["vol"] > 0]
    avg_vol = sum(vols) / len(vols) if vols else 0
    annotated = []
    for p in points:
        vol_ratio = round(p["vol"] / avg_vol, 2) if avg_vol > 0 else None
        annotated.append({
            "time":      p["time"],
            "price":     p["price"],
            "avg":       p["avg"],
            "vol":       p["vol"],
            "vol_ratio": vol_ratio,
        })

    latest = annotated[-1]
    if latest["price"] is None or not latest["avg"]:
        white_vs_yellow = "数据不足"
    elif latest["price"] == latest["avg"]:
        white_vs_yellow = "两线相等"
    else:
        white_vs_yellow = "白线在上" if latest["price"] > latest["avg"] else "黄线在上"
    return {
        "ts_code":        ts_code,
        "date":           _today_str(),
        "latest_price":   latest["price"],
        "latest_avg":     latest["avg"],
        "white_vs_yellow": white_vs_yellow,
        "points":         annotated,
        "note": (
            "price=快照现价，avg=截至该快照的累计成交额/累计成交量；"
            "vol_ratio=本时段增量成交量/今日已采样的正增量成交量均值，非历史同期量比。"
        ),
    }


def _tool_get_index_intraday() -> dict:
    INDEX_STORE_CODES = [
        ("000001.SH", "上证指数"),
        ("399001.SZ", "深证成指"),
        ("399006.SZ", "创业板指"),
    ]
    today = _today_str()
    result = {}

    for store_code, name in INDEX_STORE_CODES:
        points = _get_intraday_points(store_code)
        if not points:
            result[store_code] = {"name": name, "error": "暂无分时数据"}
            continue

        vols = [p["vol"] for p in points if p["vol"] > 0]
        avg_vol = sum(vols) / len(vols) if vols else 0

        annotated = []
        for p in points:
            vol_ratio = round(p["vol"] / avg_vol, 2) if avg_vol > 0 else None
            annotated.append({
                "time":      p["time"],
                "price":     p["price"],
                "avg":       p["avg"],
                "vol":       p["vol"],
                "vol_ratio": vol_ratio,
            })

        latest_a = annotated[-1]
        result[store_code] = {
            "name":            name,
            "date":            today,
            "latest_price":    latest_a["price"],
            "latest_avg":      latest_a["avg"],
            "white_vs_yellow": "不适用（avg 与指数点位口径不同）",
            "points":          annotated,
        }

    return {
        "indexes": result,
        "note": (
            "price=指数点位；avg 由累计成交额/累计成交量得到，不是均价指数或市场宽度。"
            "vol_ratio=本时段增量成交量/今日已采样的正增量成交量均值。"
        ),
    }


def _tool_get_moneyflow(ts_code: str, trade_date: str = "") -> dict:
    if pro is None:
        return {"error": "未配置 TUSHARE_TOKEN"}
    try:
        df = pro.moneyflow(ts_code=ts_code, limit=5)
    except Exception as e:
        return {"error": f"moneyflow 调用失败: {e}"}
    if df is None or df.empty:
        return {"error": "暂无资金流向数据"}
    fields = ["trade_date", "buy_elg_vol", "buy_elg_amount", "sell_elg_vol", "sell_elg_amount",
              "buy_lg_vol", "buy_lg_amount", "sell_lg_vol", "sell_lg_amount",
              "net_mf_vol", "net_mf_amount"]
    available = [f for f in fields if f in df.columns]
    records = df[available].sort_values("trade_date", ascending=False).head(5).to_dict("records")
    return {"ts_code": ts_code, "records": records,
            "note": "elg=超大单，lg=大单，net_mf=接口统计的净流入，vol单位手，amount单位万元"}


def _tool_get_top_list(ts_code: str, trade_date: str = "") -> dict:
    if pro is None:
        return {"error": "未配置 TUSHARE_TOKEN"}
    try:
        from datetime import datetime, timedelta
        end = datetime.today()
        start = end - timedelta(days=14)
        df = pro.top_list(
            ts_code=ts_code,
            start_date=start.strftime("%Y%m%d"),
            end_date=end.strftime("%Y%m%d"),
        )
    except Exception as e:
        return {"error": f"top_list 调用失败: {e}"}
    if df is None or df.empty:
        return {"ts_code": ts_code, "records": [], "note": "查询窗口内未返回上榜记录"}
    fields = ["trade_date", "reason", "buy_amount", "sell_amount", "net_amount", "turnover_rate"]
    available = [f for f in fields if f in df.columns]
    records = df[available].sort_values("trade_date", ascending=False).head(10).to_dict("records")
    return {"ts_code": ts_code, "records": records, "note": "金额为源接口原值，未换算；不含席位明细"}


def _tool_get_daily_basic(ts_code: str, trade_date: str = "") -> dict:
    if pro is None:
        return {"error": "未配置 TUSHARE_TOKEN"}
    try:
        df = pro.daily_basic(ts_code=ts_code, limit=1)
    except Exception as e:
        return {"error": f"daily_basic 调用失败: {e}"}
    if df is None or df.empty:
        return {"error": "暂无基本面数据"}
    fields = ["trade_date", "pe", "pe_ttm", "pb", "ps_ttm", "dv_ttm",
              "total_mv", "circ_mv", "turnover_rate", "turnover_rate_f", "volume_ratio"]
    available = [f for f in fields if f in df.columns]
    record = df[available].iloc[0].to_dict()
    return {"ts_code": ts_code, "data": record,
            "note": "pe=市盈率，pb=市净率，total_mv=总市值(万元)，turnover_rate=换手率(%)"}


def _tool_get_technical_indicators(ts_code: str) -> dict:
    boll_data = _calc_boll(ts_code)
    if boll_data is None:
        return {"error": "暂无历史K线数据，请先运行 fetch_history.py 拉取数据"}
    box_data = detect_box_consolidation(ts_code)
    closes     = [r["close"] for r in boll_data["recent_closes"]]
    n          = boll_data["data_points"]
    boll_upper = boll_data["upper"]
    boll_mid   = boll_data["mid"]
    boll_lower = boll_data["lower"]
    ma5        = boll_data["ma5"]
    ma10       = boll_data["ma10"]
    ma20       = boll_data["ma20"]
    latest_close = closes[-1] if closes else None
    latest_date  = boll_data["recent_closes"][-1]["date"] if boll_data["recent_closes"] else ""
    ma_trend = "数据不足"
    if ma5 and ma10 and ma20:
        if ma5 > ma10 > ma20:
            ma_trend = "MA5>MA10>MA20"
        elif ma5 < ma10 < ma20:
            ma_trend = "MA5<MA10<MA20"
        else:
            ma_trend = "三条均线未严格同向排列"
    boll_position = boll_data["position"]
    if boll_upper and boll_lower and boll_mid and latest_close:
        if latest_close >= boll_upper:
            boll_position = "收盘价大于等于上轨"
        elif latest_close <= boll_lower:
            boll_position = "收盘价小于等于下轨"
        elif latest_close > boll_mid:
            boll_position = "收盘价在中轨与上轨之间"
        else:
            boll_position = "收盘价在下轨以上、中轨或以下"
    return {
        "ts_code": ts_code,
        "latest_date": latest_date,
        "latest_close": latest_close,
        "data_points": n,
        "ma": {"ma5": ma5, "ma10": ma10, "ma20": ma20, "trend": ma_trend},
        "boll": {"upper": boll_upper, "mid": boll_mid, "lower": boll_lower, "position": boll_position},
        "box": box_data,
        "recent_closes": boll_data["recent_closes"],
        "note": "BOLL参数：20日，2倍标准差；均线：简单移动平均；"
                "箱体：摆动高/低点聚类中位数（±2%容差），孤立尖刺降权",
    }


def _tool_get_margin_data() -> dict:
    if pro is None:
        return {"error": "未配置 TUSHARE_TOKEN，无法获取融资融券数据"}
    try:
        from datetime import datetime, timedelta
        end = datetime.today()
        start = end - timedelta(days=20)
        df = pro.margin(
            start_date=start.strftime("%Y%m%d"),
            end_date=end.strftime("%Y%m%d"),
        )
    except Exception as e:
        return {"error": f"margin 调用失败: {e}"}
    if df is None or df.empty:
        return {"error": "暂无融资融券数据"}
    try:
        agg = (
            df.groupby("trade_date")[["rzye", "rqye", "rzrqye"]]
            .sum()
            .reset_index()
            .sort_values("trade_date", ascending=False)
            .head(10)
        )
        records = agg.to_dict("records")
        for i in range(len(records) - 1):
            prev_rzye = records[i + 1].get("rzye", 0)
            curr_rzye = records[i].get("rzye", 0)
            if prev_rzye and prev_rzye != 0:
                records[i]["rzye_chg_pct"] = round((curr_rzye - prev_rzye) / prev_rzye * 100, 2)
            else:
                records[i]["rzye_chg_pct"] = None
        if records:
            records[-1]["rzye_chg_pct"] = None
        recent5 = [r.get("rzye", 0) for r in records[:5] if r.get("rzye")]
        trend = "数据不足"
        if len(recent5) >= 3:
            if recent5[0] > recent5[1] > recent5[2]:
                trend = "最近三条有效记录的融资余额连续上升"
            elif recent5[0] < recent5[1] < recent5[2]:
                trend = "最近三条有效记录的融资余额连续下降"
            else:
                trend = "最近三条有效记录的融资余额未连续同向变化"
        return {
            "records": records,
            "trend": trend,
            "note": "rzye=融资余额(元)，rqye=融券余额(元)，rzrqye=两融合计余额(元)，rzye_chg_pct=融资余额相对上一条记录变化(%)",
        }
    except Exception as e:
        return {"error": f"数据处理失败: {e}"}


def _tool_get_sector_flow(trade_date: str = "") -> dict:
    if pro is None:
        return {"error": "未配置 TUSHARE_TOKEN，无法获取板块数据"}
    from datetime import datetime, timedelta
    if not trade_date:
        trade_date = datetime.today().strftime("%Y%m%d")
    start_date = (datetime.today() - timedelta(days=10)).strftime("%Y%m%d")
    try:
        all_rows = []
        for ts_code in SECTOR_INDEX_CODES:
            try:
                df = pro.index_daily(
                    ts_code=ts_code,
                    start_date=start_date,
                    end_date=trade_date,
                    limit=5,
                )
                if df is not None and not df.empty:
                    df["sector_name"] = SECTOR_INDEX_CODES[ts_code]
                    all_rows.append(df)
            except Exception:
                continue
        if not all_rows:
            return {"error": "未能获取任何板块数据，可能需要更高 Tushare 权限"}
        import pandas as pd
        combined = pd.concat(all_rows, ignore_index=True)
        latest_date = combined["trade_date"].max()
        latest = combined[combined["trade_date"] == latest_date].copy()
        latest = latest.sort_values("pct_chg", ascending=False)
        top5_up   = latest.head(5)[["sector_name", "ts_code", "close", "pct_chg", "amount"]].to_dict("records")
        top5_down = latest.tail(5)[["sector_name", "ts_code", "close", "pct_chg", "amount"]].to_dict("records")
        sector_5d = []
        for ts_code, name in SECTOR_INDEX_CODES.items():
            sub = combined[combined["ts_code"] == ts_code].sort_values("trade_date")
            if len(sub) >= 2:
                chg_5d = round(
                    (sub.iloc[-1]["close"] - sub.iloc[0]["close"]) / sub.iloc[0]["close"] * 100, 2
                )
                sector_5d.append({"sector_name": name, "ts_code": ts_code, "chg_5d_pct": chg_5d})
        sector_5d.sort(key=lambda x: x["chg_5d_pct"], reverse=True)
        return {
            "latest_date": latest_date,
            "top5_gainers_today": top5_up,
            "top5_losers_today": top5_down,
            "sector_5d_ranking": sector_5d,
            "note": "pct_chg=当日涨跌幅(%)，chg_5d_pct=最近至多5条日线的首尾收盘价涨跌幅(%)，amount=成交额(千元)",
        }
    except Exception as e:
        return {"error": f"板块数据处理失败: {e}"}


def _tool_get_futures_positions() -> dict:
    if pro is None:
        return {"error": "未配置 TUSHARE_TOKEN，无法获取期指数据"}
    from datetime import datetime, timedelta
    end = datetime.today()
    start = end - timedelta(days=14)
    try:
        df = pro.fut_holding(
            symbol="IF",
            start_date=start.strftime("%Y%m%d"),
            end_date=end.strftime("%Y%m%d"),
        )
    except Exception as e:
        return {"error": f"fut_holding 调用失败: {e}"}
    if df is None or df.empty:
        return {"error": "暂无期指持仓数据，可能需要更高 Tushare 权限"}
    try:
        agg = (
            df.groupby("trade_date")[["long_hld", "short_hld"]]
            .sum()
            .reset_index()
            .sort_values("trade_date", ascending=False)
            .head(5)
        )
        records = agg.to_dict("records")
        for r in records:
            r["net_long"] = round(r.get("long_hld", 0) - r.get("short_hld", 0), 0)
        trend = "数据不足"
        if len(records) >= 2:
            net_latest = records[0].get("net_long", 0)
            net_prev   = records[1].get("net_long", 0)
            if net_latest > net_prev:
                trend = "样本多空差额较上条记录增加"
            elif net_latest < net_prev:
                trend = "样本多空差额较上条记录减少"
            else:
                trend = "样本多空差额与上条记录相同"
        return {
            "symbol": "IF（沪深300股指期货）",
            "records": records,
            "trend": trend,
            "note": "long_hld=多头持仓量，short_hld=空头持仓量，net_long=净多头（多-空）",
        }
    except Exception as e:
        return {"error": f"数据处理失败: {e}"}


def _tool_get_disclosure_calendar(ts_code: str) -> dict:
    if pro is None:
        return {"error": "未配置 TUSHARE_TOKEN，无法获取财报日历"}
    from datetime import datetime, timedelta
    today = datetime.today()
    start = (today - timedelta(days=30)).strftime("%Y%m%d")
    end   = (today + timedelta(days=90)).strftime("%Y%m%d")
    try:
        df = pro.disclosure_date(ts_code=ts_code, start_date=start, end_date=end)
    except Exception as e:
        return {"error": f"disclosure_date 调用失败: {e}"}
    if df is None or df.empty:
        return {"ts_code": ts_code, "records": [], "note": "未查到近期财报披露计划"}
    fields = ["ann_date", "end_date", "pre_date", "actual_date", "modify_date"]
    available = [f for f in fields if f in df.columns]
    records = df[available].sort_values("end_date", ascending=False).to_dict("records")
    today_str = today.strftime("%Y%m%d")
    # 预计日可能变更，已披露的记录不能再用来生成未来提醒。
    upcoming_dates = [
        r["pre_date"] for r in records
        if isinstance(r.get("pre_date"), str) and r["pre_date"] >= today_str
        and not (isinstance(r.get("actual_date"), str) and r["actual_date"])
    ]
    warning = f"最近一项预计披露日：{min(upcoming_dates)}" if upcoming_dates else None
    return {
        "ts_code": ts_code,
        "records": records[:6],
        "upcoming_warning": warning,
        "note": "ann_date=公告日，end_date=报告期，pre_date=预计披露日，actual_date=实际披露日",
    }


def _tool_get_share_reduction(ts_code: str) -> dict:
    if pro is None:
        return {"error": "未配置 TUSHARE_TOKEN，无法获取增减持数据"}
    from datetime import datetime, timedelta
    end   = datetime.today()
    start = end - timedelta(days=90)
    try:
        df = pro.stk_holdertrade(
            ts_code=ts_code,
            start_date=start.strftime("%Y%m%d"),
            end_date=end.strftime("%Y%m%d"),
        )
    except Exception as e:
        return {"error": f"stk_holdertrade 调用失败: {e}"}
    if df is None or df.empty:
        return {"ts_code": ts_code, "records": [], "note": "查询窗口内未返回增减持记录"}
    fields = ["ann_date", "holder_name", "holder_type", "in_de", "change_vol", "change_ratio",
              "after_share", "after_ratio", "avg_price", "total_share"]
    available = [f for f in fields if f in df.columns]
    records = df[available].sort_values("ann_date", ascending=False).head(10).to_dict("records")
    directions = df.get("in_de")
    summary, signal = "无可识别的增减持方向", "数据不足"
    if directions is not None:
        increase_count = int(directions.isin(["IN", "增持"]).sum())
        reduction_count = int(directions.isin(["DE", "减持"]).sum())
        if increase_count or reduction_count:
            summary = f"近90天可辨认方向的记录：增持{increase_count}条，减持{reduction_count}条"
            if reduction_count > increase_count:
                signal = "减持记录多于增持"
            elif increase_count > reduction_count:
                signal = "增持记录多于减持"
            else:
                signal = "增减持记录数相同"
    return {
        "ts_code": ts_code,
        "summary": summary,
        "signal": signal,
        "records": records,
        "note": "in_de=方向（IN增持/DE减持），change_vol=变动股数，change_ratio=占流通股比例(%)，avg_price=均价",
    }


def _tool_get_etf_flow() -> dict:
    if pro is None:
        return {"error": "未配置 TUSHARE_TOKEN，无法获取ETF数据"}
    from datetime import datetime, timedelta
    end   = datetime.today()
    start = end - timedelta(days=10)
    try:
        etf_results = []
        for ts_code, name in KEY_ETF_CODES.items():
            try:
                df = pro.fund_daily(
                    ts_code=ts_code,
                    start_date=start.strftime("%Y%m%d"),
                    end_date=end.strftime("%Y%m%d"),
                )
                if df is None or df.empty:
                    continue
                df = df.sort_values("trade_date", ascending=False).head(5)
                latest = df.iloc[0]
                total_amount = df["amount"].sum() if "amount" in df.columns else None
                etf_results.append({
                    "ts_code": ts_code,
                    "name": name,
                    "latest_date": latest.get("trade_date"),
                    "latest_close": round(float(latest.get("close", 0)), 4),
                    "pct_chg": round(float(latest.get("pct_chg", 0)), 2) if "pct_chg" in df.columns else None,
                    "amount_5d_yi": round(float(total_amount) / 100000, 2) if total_amount else None,
                })
            except Exception:
                continue
        if not etf_results:
            return {"error": "未能获取ETF数据，可能需要更高 Tushare 权限"}
        etf_results.sort(key=lambda x: x.get("amount_5d_yi") or 0, reverse=True)
        return {
            "etf_list": etf_results,
            "gjd_signal": "成交数据不提供交易者身份",
            "note": "amount_5d_yi=最近至多5条日线成交额合计(亿元)，不是资金净流入；pct_chg=最新日涨跌幅(%)",
        }
    except Exception as e:
        return {"error": f"ETF数据处理失败: {e}"}


def _tool_get_chip_distribution(ts_code: str) -> dict:
    if pro is None:
        return {"error": "未配置 TUSHARE_TOKEN"}
    try:
        import datetime
        end   = datetime.date.today().strftime("%Y%m%d")
        start = (datetime.date.today() - datetime.timedelta(days=14)).strftime("%Y%m%d")
        df = pro.cyq_perf(ts_code=ts_code, start_date=start, end_date=end)
    except Exception as e:
        return {"error": f"cyq_perf 调用失败: {e}"}
    if df is None or df.empty:
        return {"error": "暂无筹码数据"}
    df = df.sort_values("trade_date", ascending=False).reset_index(drop=True)
    records = []
    for _, row in df.iterrows():
        records.append({
            "date":        str(row["trade_date"]),
            "cost_5pct":   round(float(row["cost_5pct"]),  2),
            "cost_15pct":  round(float(row["cost_15pct"]), 2),
            "cost_50pct":  round(float(row["cost_50pct"]), 2),
            "cost_85pct":  round(float(row["cost_85pct"]), 2),
            "cost_95pct":  round(float(row["cost_95pct"]), 2),
            "weight_avg":  round(float(row["weight_avg"]),  2),
            "winner_rate": round(float(row["winner_rate"]), 2),
        })
    latest = records[0]
    return {
        "ts_code": ts_code,
        "latest_winner_rate": latest["winner_rate"],
        "latest_weight_avg":  latest["weight_avg"],
        "records": records,
        "note": (
            "winner_rate=获利筹码比例(%)，不是预测上涨的概率；"
            "cost_50pct=中位成本价；"
            "weight_avg=筹码加权均价"
        ),
    }


def _tool_get_technical_factors(ts_code: str) -> dict:
    if pro is None:
        return {"error": "未配置 TUSHARE_TOKEN"}
    try:
        df = pro.stk_factor_pro(
            ts_code=ts_code,
            start_date=(
                __import__("datetime").date.today()
                - __import__("datetime").timedelta(days=14)
            ).strftime("%Y%m%d"),
            end_date=__import__("datetime").date.today().strftime("%Y%m%d"),
        )
    except Exception as e:
        return {"error": f"stk_factor_pro 调用失败: {e}"}
    if df is None or df.empty:
        return {"error": "暂无技术因子数据"}
    df = df.sort_values("trade_date", ascending=False).head(3).reset_index(drop=True)
    FIELDS = {
        "macd_bfq":        "macd",
        "rsi_bfq_6":       "rsi6",
        "rsi_bfq_12":      "rsi12",
        "kdj_k_bfq":       "kdj_k",
        "kdj_d_bfq":       "kdj_d",
        "boll_upper_bfq":  "boll_upper",
        "boll_mid_bfq":    "boll_mid",
        "boll_lower_bfq":  "boll_lower",
    }
    records = []
    for _, row in df.iterrows():
        rec = {"date": str(row["trade_date"])}
        for src, dst in FIELDS.items():
            val = row.get(src)
            rec[dst] = round(float(val), 3) if val is not None and val == val else None
        records.append(rec)
    return {
        "ts_code": ts_code,
        "records": records,
        "note": "取自 stk_factor_pro 的 bfq（不复权）字段；按交易日期倒序，缺失指标为 null。",
    }


# ── 执行入口 ─────────────────────────────────────────────────────────────────

def execute_tool(tool_name: str, tool_args: dict) -> str:
    logger.info("execute_tool: name=%s args=%s", tool_name, tool_args)
    try:
        if tool_name == "get_ma55_reference":
            result = _tool_get_ma55_reference(tool_args["ts_code"])
        elif tool_name == "get_intraday_lines":
            result = _tool_get_intraday_lines(tool_args["ts_code"])
        elif tool_name == "get_index_intraday":
            result = _tool_get_index_intraday()
        elif tool_name == "get_moneyflow":
            result = _tool_get_moneyflow(tool_args["ts_code"], tool_args.get("trade_date", ""))
        elif tool_name == "get_top_list":
            result = _tool_get_top_list(tool_args["ts_code"], tool_args.get("trade_date", ""))
        elif tool_name == "get_daily_basic":
            result = _tool_get_daily_basic(tool_args["ts_code"], tool_args.get("trade_date", ""))
        elif tool_name == "get_technical_indicators":
            result = _tool_get_technical_indicators(tool_args["ts_code"])
        elif tool_name == "get_margin_data":
            result = _tool_get_margin_data()
        elif tool_name == "get_sector_flow":
            result = _tool_get_sector_flow(tool_args.get("trade_date", ""))
        elif tool_name == "get_futures_positions":
            result = _tool_get_futures_positions()
        elif tool_name == "get_disclosure_calendar":
            result = _tool_get_disclosure_calendar(tool_args["ts_code"])
        elif tool_name == "get_share_reduction":
            result = _tool_get_share_reduction(tool_args["ts_code"])
        elif tool_name == "get_etf_flow":
            result = _tool_get_etf_flow()
        elif tool_name == "get_chip_distribution":
            result = _tool_get_chip_distribution(tool_args["ts_code"])
        elif tool_name == "get_technical_factors":
            result = _tool_get_technical_factors(tool_args["ts_code"])
        else:
            result = {"error": f"未知工具: {tool_name}"}
    except Exception as e:
        logger.error("execute_tool error: name=%s error=%s", tool_name, e)
        result = {"error": str(e)}
    return json.dumps(result, ensure_ascii=False)


# ── AI provider 工具格式构建器 ────────────────────────────────────────────────

def _build_claude_tools(definitions=TOOL_DEFINITIONS) -> list:
    return [
        {
            "name": t["name"],
            "description": t["description"],
            "input_schema": {
                "type": "object",
                "properties": {k: v for k, v in t["parameters"].items()},
                "required": t["required"],
            },
        }
        for t in definitions
    ]


def _build_openai_tools(definitions=TOOL_DEFINITIONS) -> list:
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t["description"],
                "parameters": {
                    "type": "object",
                    "properties": {k: v for k, v in t["parameters"].items()},
                    "required": t["required"],
                },
            },
        }
        for t in definitions
    ]


def _build_gemini_tools(definitions=TOOL_DEFINITIONS):
    from google.generativeai import protos
    declarations = []
    for t in definitions:
        props = {
            param_name: protos.Schema(
                type=protos.Type.STRING,
                description=param_info.get("description", ""),
            )
            for param_name, param_info in t["parameters"].items()
        }
        declarations.append(
            protos.FunctionDeclaration(
                name=t["name"],
                description=t["description"],
                parameters=protos.Schema(
                    type=protos.Type.OBJECT,
                    properties=props,
                    required=t["required"],
                ),
            )
        )
    return protos.Tool(function_declarations=declarations)

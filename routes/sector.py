import math
import time
import uuid

from fastapi import Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

import core.config as _cfg
from core.config import logger, DB_PATH, pro
from core.db import (
    get_cached_name,
    save_temp_result, load_temp_result,
    get_index_market_data,
)
from services.ai import call_ai_model_with_tools

# app 和 templates 在注册时注入
_app = None
_templates = None


def _has_number(value) -> bool:
    try:
        return math.isfinite(float(value))
    except (ValueError, TypeError):
        return False


def _period_return(records: list[dict], days: int) -> float | None:
    """计算按日期倒序的行情记录在给定窗口内的累计涨跌幅。"""
    if days < 2 or len(records) < days:
        return None
    latest_close = records[0].get("close")
    base_close = records[days - 1].get("close")
    if not all(_has_number(v) and v > 0 for v in (latest_close, base_close)):
        return None
    return round((latest_close / base_close - 1) * 100, 2)


def _sector_volume_ratio(records: list[dict]) -> float | None:
    """同一指数按日期倒序的日线：最新日成交量 / 此前五条记录的均量。"""
    window = records[:6]
    dates = {r["trade_date"] for r in window}
    if len(dates) != 6 or not all(len(d) == 8 and d.isdigit() for d in dates):
        return None
    vols = [r.get("vol") for r in window]
    if not all(_has_number(v) and v > 0 for v in vols):
        return None
    return vols[0] / (sum(vols[1:]) / 5)


def _summarize_index_records(records: list[dict]) -> dict:
    """将指数历史压缩为带样本长度的趋势和量能摘要。"""
    if not records:
        return {}
    latest = records[0]
    recent20 = records[:20]
    highs = [r.get("high") for r in recent20]
    lows = [r.get("low") for r in recent20]
    amounts = [r.get("amount_yi") for r in records[:25]]
    amount_change = None
    if len(amounts) == 25 and all(_has_number(v) and v > 0 for v in amounts):
        amount_change = round(((sum(amounts[:5]) / 5) / (sum(amounts[5:]) / 20) - 1) * 100, 1)
    return {
        "sample_days": len(records),
        "latest_close": latest.get("close", 0),
        "return_5d": _period_return(records, 5),
        "return_20d": _period_return(records, 20),
        "return_60d": _period_return(records, 60),
        "high_20d": round(max(highs), 2) if len(highs) == 20 and all(_has_number(v) and v > 0 for v in highs) else None,
        "low_20d": round(min(lows), 2) if len(lows) == 20 and all(_has_number(v) and v > 0 for v in lows) else None,
        "amount_5d_vs_prev20_pct": amount_change,
    }


def register(app, templates):
    global _app, _templates
    _app = app
    _templates = templates
    _register_routes(app, templates)


def _register_routes(app, templates):

    @app.get("/sector", response_class=HTMLResponse)
    async def sector_page(request: Request, result_id: str = None):
        """板块轮动分析页面入口（GET，渲染空页面或从临时结果恢复）。"""
        defaults = {
            "ai_analysis": None,
            "ai_error":    None,
            "sector_data": None,
            "ai_provider": _cfg.AI_PROVIDER,
            "user_hint":   "",
        }
        ctx = load_temp_result(result_id) if result_id else {}
        return templates.TemplateResponse("sector.html", {"request": request, **defaults, **ctx})

    @app.post("/sector_analyze", response_class=HTMLResponse)
    async def sector_analyze(request: Request, user_hint: str = Form("")):
        """触发板块轮动 AI 分析。"""
        logger.info("sector_analyze: start provider=%s", _cfg.AI_PROVIDER)

        sector_data = build_sector_prompt_data()
        logger.info(
            "sector_analyze: data ready sectors=%d hsgt=%d errors=%d",
            len(sector_data["sector_perf"]),
            len(sector_data["hsgt_flow"]),
            len(sector_data["errors"]),
        )

        from core.strategy import load_skills
        system_prompt = (
            "你是 A 股板块分析助手。依据本次指数、行业、成分股样本及必要的工具数据，独立判断相对强弱。"
            "区分成交额和净流入；数据覆盖不到的行业、个股或资金去向不要下结论。"
            "涉及交易时，遵守标的交易制度；不得建议将当日买入的普通 A 股股票当日卖出。\n\n"
            + load_skills(include_volume_price=True)
        )
        user_prompt = build_sector_ai_prompt(sector_data, user_hint=user_hint)

        ai_analysis = None
        ai_error = None
        try:
            ai_analysis = call_ai_model_with_tools(system_prompt, user_prompt)
            logger.info("sector_analyze: done")
        except Exception as e:
            ai_error = str(e)
            logger.error("sector_analyze: failed error=%s", e)

        rid = str(uuid.uuid4())
        save_temp_result(rid, {
            "ai_analysis": ai_analysis,
            "ai_error":    ai_error,
            "sector_data": sector_data,
            "ai_provider": _cfg.AI_PROVIDER,
            "user_hint":   user_hint,
        })
        return RedirectResponse(url=f"/sector?result_id={rid}", status_code=303)


def build_sector_prompt_data() -> dict:
    """
    拉取板块轮动分析所需的原始数据，返回结构化 dict。
    每个 Tushare 接口独立 try/except，失败时 logger.warning 并填充空值，不崩溃。
    """
    from datetime import datetime, timedelta
    from core.strategy import to_ts_code

    result = {
        "sector_perf": [],
        "hsgt_flow": [],
        "sector_stocks": {},
        "errors": [],
    }

    if pro is None:
        result["errors"].append("Tushare Pro 未初始化（缺少 TUSHARE_TOKEN）")
        return result

    today = datetime.today()
    # 90 个自然日通常可取得约 60 个交易日，也为 20/60 日强弱比较留出样本。
    start_date = (today - timedelta(days=90)).strftime("%Y%m%d")
    end_date = today.strftime("%Y%m%d")

    sector_list = []
    try:
        df_idx = pro.ths_index(exchange="A", type="N")
        if df_idx is not None and not df_idx.empty:
            sector_list = df_idx[["ts_code", "name"]].dropna().to_dict("records")
            logger.info("build_sector_prompt_data: got %d ths_index sectors", len(sector_list))
        else:
            result["errors"].append("ths_index: 返回空数据")
    except Exception as e:
        logger.warning("build_sector_prompt_data: ths_index failed: %s", e)
        result["errors"].append(f"ths_index: {e}")

    sector_daily = {}
    if sector_list:
        try:
            df_daily = pro.ths_daily(start_date=start_date, end_date=end_date)
            if df_daily is not None and not df_daily.empty:
                for _, row in df_daily.iterrows():
                    code = str(row.get("ts_code", ""))
                    if not code:
                        continue
                    if code not in sector_daily:
                        sector_daily[code] = []
                    sector_daily[code].append({
                        "trade_date": str(row.get("trade_date", "")),
                        "close":      float(row.get("close", 0) or 0),
                        "pct_change": float(row["pct_change"]) if _has_number(row.get("pct_change")) else None,
                        "vol":        float(row["vol"]) if _has_number(row.get("vol")) else None,
                    })
                logger.info("build_sector_prompt_data: got ths_daily for %d sectors", len(sector_daily))
            else:
                result["errors"].append("ths_daily: 返回空数据")
        except Exception as e:
            logger.warning("build_sector_prompt_data: ths_daily failed: %s", e)
            result["errors"].append(f"ths_daily: {e}")

    sector_code_to_name = {s["ts_code"]: s["name"] for s in sector_list}
    perf_list = []
    for ts_code, records in sector_daily.items():
        records_sorted = sorted(records, key=lambda x: x["trade_date"], reverse=True)
        pct_1d = records_sorted[0]["pct_change"]
        pct_5d = _period_return(records_sorted, 5)
        if pct_5d is None:
            continue  # 无法计算排名依据，不把缺失窗口当作持平。
        perf_list.append({
            "ts_code":       ts_code,
            "name":          sector_code_to_name.get(ts_code, ts_code),
            "trade_date":    records_sorted[0]["trade_date"],
            "pct_change_1d": round(pct_1d, 2) if pct_1d is not None else None,
            "pct_change_5d": pct_5d,
            "pct_change_20d": _period_return(records_sorted, 20),
            "pct_change_60d": _period_return(records_sorted, 60),
            "volume_ratio_1d_prev5": _sector_volume_ratio(records_sorted),
            "days_data":     len(records_sorted),
        })

    perf_list.sort(key=lambda x: x["pct_change_5d"], reverse=True)
    # 保留全量用于弱势板块和扩散度判断；页面仍只展示前 20，保持原有 UI 简洁。
    result["sector_perf_all"] = perf_list
    result["sector_perf"] = perf_list[:20]
    logger.info("build_sector_prompt_data: sector_perf built, top=%s",
                result["sector_perf"][0]["name"] if result["sector_perf"] else "N/A")

    try:
        df_hsgt = pro.moneyflow_hsgt(start_date=start_date, end_date=end_date)
        if df_hsgt is not None and not df_hsgt.empty:
            df_hsgt = df_hsgt.sort_values("trade_date", ascending=False).head(5)
            for _, row in df_hsgt.iterrows():
                if not _has_number(row.get("north_money")):
                    continue
                result["hsgt_flow"].append({
                    "trade_date":  str(row.get("trade_date", "")),
                    "north_money": round(float(row["north_money"]), 2),
                    "south_money": round(float(row["south_money"]), 2) if _has_number(row.get("south_money")) else None,
                })
            logger.info("build_sector_prompt_data: got %d hsgt records", len(result["hsgt_flow"]))
        else:
            result["errors"].append("moneyflow_hsgt: 返回空数据")
    except Exception as e:
        logger.warning("build_sector_prompt_data: moneyflow_hsgt failed: %s", e)
        result["errors"].append(f"moneyflow_hsgt: {e}")

    top_sectors = result["sector_perf"][:8]
    for sector in top_sectors:
        sector_ts_code = sector["ts_code"]
        sector_name = sector["name"]
        stocks_in_sector = []

        member_codes = []
        try:
            df_members = pro.ths_member(ts_code=sector_ts_code)
            if df_members is not None and not df_members.empty:
                member_codes = df_members["con_code"].dropna().tolist()[:30]
                logger.info("build_sector_prompt_data: sector=%s members=%d", sector_name, len(member_codes))
            else:
                result["errors"].append(f"ths_member({sector_name}): 返回空数据")
        except Exception as e:
            logger.warning("build_sector_prompt_data: ths_member(%s) failed: %s", sector_name, e)
            result["errors"].append(f"ths_member({sector_name}): {e}")

        for raw_code in member_codes[:20]:
            ts_code_stock = to_ts_code(str(raw_code))
            if not ts_code_stock:
                continue
            try:
                df_basic = pro.daily_basic(
                    ts_code=ts_code_stock, limit=1,
                    fields="ts_code,trade_date,pe_ttm,total_mv,turnover_rate"
                )
                if df_basic is not None and not df_basic.empty:
                    row = df_basic.iloc[0]
                    stock_name = get_cached_name(ts_code_stock) or ts_code_stock
                    if not _has_number(row.get("turnover_rate")):
                        continue  # 无换手率，不能参选活跃样本。
                    stocks_in_sector.append({
                        "ts_code": ts_code_stock,
                        "name": stock_name,
                        "trade_date": str(row.get("trade_date", "")),
                        "turnover_rate": round(float(row["turnover_rate"]), 2),
                        "pe_ttm": round(float(row["pe_ttm"]), 1) if _has_number(row.get("pe_ttm")) else None,
                        "total_mv_yi": round(float(row["total_mv"]) / 10000, 1) if _has_number(row.get("total_mv")) else None,
                    })
            except Exception as e:
                logger.warning("build_sector_prompt_data: daily_basic(%s) failed: %s", ts_code_stock, e)

        stocks_in_sector.sort(key=lambda x: x["turnover_rate"], reverse=True)
        result["sector_stocks"][sector_name] = stocks_in_sector[:5]

    return result


def build_sector_ai_prompt(data: dict, user_hint: str = "") -> str:
    """将 build_sector_prompt_data() 的结果组装成 AI 分析 prompt。"""
    today_str = time.strftime("%Y-%m-%d")

    # 保留最近 5 日明细，方便核对摘要的日期和量价。
    index_data = get_index_market_data(days=60)
    index_sections = []
    for ts_code, idata in index_data.items():
        name = idata.get("name", ts_code)
        records = idata.get("records", [])
        if records:
            summary = _summarize_index_records(records)
            lines = "\n".join(
                f"  {r['date']}: 收{r['close']} 高{r['high']} 低{r['low']} "
                f"成交额（亿元）{r.get('amount_yi') or 'N/A'}"
                for r in records[:5]
            )
            index_sections.append(
                f"{name}（{ts_code}，样本{summary['sample_days']}日）："
                f"5日{summary['return_5d'] if summary['return_5d'] is not None else 'N/A'}%，"
                f"20日{summary['return_20d'] if summary['return_20d'] is not None else 'N/A'}%，"
                f"60日{summary['return_60d'] if summary['return_60d'] is not None else 'N/A'}%；"
                f"近20日高/低 {summary['high_20d']}/{summary['low_20d']}；"
                f"近5日成交额相对前20日 {summary['amount_5d_vs_prev20_pct'] if summary['amount_5d_vs_prev20_pct'] is not None else 'N/A'}%\n"
                f"最近5日明细：\n{lines}"
            )
        else:
            index_sections.append(f"{name}（{ts_code}）：暂无数据")
    index_text = "\n\n".join(index_sections) if index_sections else "暂无大盘数据"

    if data["hsgt_flow"]:
        hsgt_text = "\n".join(
            f"  {r['trade_date']}: 北向净流入 {r['north_money']:.1f} 百万元"
            for r in data["hsgt_flow"]
        )
    else:
        hsgt_text = "暂无数据（接口不可用或无权限）"

    if data["sector_perf"]:
        top5d = data["sector_perf"][:10]

        def perf_line(s: dict) -> str:
            ret1 = f"{s['pct_change_1d']:+.2f}%" if s.get("pct_change_1d") is not None else "N/A"
            ret20 = f"{s['pct_change_20d']:+.2f}%" if s.get("pct_change_20d") is not None else "N/A"
            ratio = s.get("volume_ratio_1d_prev5")
            vol = f"{ratio:.2f}倍" if ratio is not None else "N/A（缺有效日量样本）"
            return (f"  {s['name']}（{s['ts_code']}）截至 {s.get('trade_date') or '日期未知'}："
                    f"近5日{s['pct_change_5d']:+.2f}% 近20日{ret20} "
                    f"最近一日{ret1}（样本{s['days_data']}日）；同板块日量比较 {vol}")

        perf_lines_5d = "\n".join(perf_line(s) for s in top5d)
        # 弱势板块从全量可排名行业中选取，而不是从涨幅前 20 倒排。
        all_sector_perf = data.get("sector_perf_all") or data["sector_perf"]
        bottom5d = sorted(all_sector_perf, key=lambda x: x["pct_change_5d"])[:5]
        perf_lines_bottom = "\n".join(perf_line(s) for s in bottom5d)
        sector_text = f"近5日涨幅前10：\n{perf_lines_5d}\n\n近5日排名后5（仅表示相对靠后）：\n{perf_lines_bottom}"
    else:
        sector_text = "无足够的板块行情样本可用于排名"

    stocks_sections = []
    for sector_name, stocks in data["sector_stocks"].items():
        if not stocks:
            continue
        stock_lines = "\n".join(
            f"    {s['ts_code']} {s['name']}（{s.get('trade_date') or '日期未知'}）: 换手{s['turnover_rate']:.1f}% "
            f"PE(TTM) {s['pe_ttm'] if s['pe_ttm'] is not None else 'N/A'}；总市值（亿）{s['total_mv_yi'] if s['total_mv_yi'] is not None else 'N/A'}"
            for s in stocks
        )
        stocks_sections.append(f"  【{sector_name}】活跃个股（按换手率排序）：\n{stock_lines}")
    stocks_text = "\n\n".join(stocks_sections) if stocks_sections else "暂无个股基本面数据"

    if data["errors"]:
        errors_text = "（以下接口数据不可用，分析时请忽略对应部分）：\n" + "\n".join(f"  - {e}" for e in data["errors"])
    else:
        errors_text = "（未记录接口异常；样本覆盖以各栏为准）"

    user_hint_text = f"\n【用户补充说明】\n{user_hint.strip()}" if user_hint and user_hint.strip() else ""

    return f"""【报告生成日期（不等于行情日期）】{today_str}

【大盘风向标（60日趋势摘要 + 最近5日，按日期倒序）】
{index_text}

【北向资金（沪深港通，近5日）】
{hsgt_text}

【同花顺行业板块涨跌幅排名（多日涨跌幅按窗口首尾收盘计算；日量比较=最新日成交量÷本板块此前5条日线均量，单位均为手，不是成交额或资金净流入）】
{sector_text}

【涨幅前8板块的成分股抽样（每个板块抽样内换手率前5，非全市场排名）】
{stocks_text}

【数据说明】{errors_text}
{user_hint_text}

【分析要求】
比较样本期内指数和行业的强弱与持续性，根据需要调用 get_sector_flow 等工具核对。引用实际日期和数据，
说明哪些是已观察到的变化，哪些只是对轮动的推测；不从成交额或换手排名推断买方身份。
如有值得跟踪的板块或个股，说明选择依据、下一步观察什么、什么情况会推翻判断。
覆盖不足或证据冲突时可以不给候选，写清还缺哪项证据，不凑推荐数量。"""

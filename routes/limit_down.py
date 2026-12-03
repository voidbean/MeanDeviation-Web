"""查看存档是纯 GET；只有独立的 POST 按钮可以生成或补查今天的日报。"""
import datetime as dt
import sqlite3

from fastapi import BackgroundTasks, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from core import config, limit_down_reports


MESSAGES = {
    "early": "北京时间 16:00 后才能生成当日盘后日报，本次未扫描。",
    "closed": "交易日历确认今天休市，不生成日报。",
    "calendar_unavailable": "暂时无法核实交易日历，未启动扫描。请稍后再试。",
    "cooldown": "上一轮刚核对过，仍有数据待补；请在上次核对满 1 分钟后再试。",
    "complete": "该交易日已有完整日报，已直接打开；没有重复扫描或发送通知。",
}


def register(app, templates):
    @app.get("/limit-down", response_class=HTMLResponse)
    def limit_down_page(request: Request, day: dt.date | None = None, notice: str = ""):
        selected = day.isoformat() if day else None
        try:
            dates, entry = limit_down_reports.read(config.DB_PATH, selected)
        except sqlite3.Error:
            config.logger.exception("双跌停日报存档读取失败")
            return templates.TemplateResponse(request=request, name="limit_down.html", status_code=503,
                context=dict(dates=[], entry=None, selected=selected or "", archive_unavailable=True))
        # 状态提示可能来自收藏的旧 URL；完整与否只能以当前存档为准。
        if notice == "complete" and not (entry and entry["report"] and entry["report"]["complete"] and not entry["check_note"]):
            notice = ""
        return templates.TemplateResponse(request=request, name="limit_down.html",
            context=dict(dates=dates, entry=entry, selected=selected or (dates[0] if dates else ""),
                         notice=MESSAGES.get(notice)))

    @app.post("/limit-down/run-today")
    def run_today(request: Request, background: BackgroundTasks):
        site, origin = request.headers.get("sec-fetch-site"), request.headers.get("origin")
        if site in ("cross-site", "same-site") or (not site and origin and origin != f"{request.url.scheme}://{request.url.netloc}"):
            raise HTTPException(403, "请从本站盘后日报页面触发")
        scheduler = getattr(request.app.state, "limit_down_scheduler", None)
        if scheduler is None:
            raise HTTPException(503, "日报服务尚未就绪，请稍后再试")
        try:
            day, status = scheduler.request_today(background.add_task)
        except sqlite3.Error:
            config.logger.exception("双跌停日报未能取得任务状态")
            raise HTTPException(503, "日报存档暂不可用，未启动扫描") from None
        url = f"/limit-down?day={day}"
        if status in MESSAGES:
            url += "&notice=" + status
        return RedirectResponse(url, status_code=303)

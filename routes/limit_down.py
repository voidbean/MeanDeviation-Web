"""日报页面只读已保存的快照；刷新网页不会发起全市场扫描。"""
import datetime as dt
import sqlite3

from fastapi import Request
from fastapi.responses import HTMLResponse

from core import config, limit_down_reports


def register(app, templates):
    @app.get("/limit-down", response_class=HTMLResponse)
    def limit_down_page(request: Request, day: dt.date | None = None):
        selected = day.isoformat() if day else None
        try:
            dates, entry = limit_down_reports.read(config.DB_PATH, selected)
        except sqlite3.Error:
            config.logger.exception("双跌停日报存档读取失败")
            return templates.TemplateResponse(request=request, name="limit_down.html", status_code=503,
                context=dict(dates=[], entry=None, selected=selected or "", archive_unavailable=True))
        return templates.TemplateResponse(request=request, name="limit_down.html",
            context=dict(dates=dates, entry=entry, selected=selected or (dates[0] if dates else "")))

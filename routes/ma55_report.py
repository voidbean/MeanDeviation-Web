"""Read-only archive: no HTTP request starts a scan."""
import datetime as dt
import sqlite3

from fastapi import Request
from fastapi.responses import HTMLResponse

from core import config, ma55_reports as store
from services.ma55_scan import BOARDS, DAILY_BUDGET, Settings, TZ


def register(app, templates):
    @app.get("/ma55-report", response_class=HTMLResponse)
    def ma55_report(request: Request, day: dt.date | None = None):
        try:
            cfg = Settings.from_env()
        except ValueError:
            cfg = None
        selected = day.isoformat() if day else None
        error = False
        try:
            dates, entry, block = store.read(store.db_path(), selected)
        except sqlite3.Error:
            config.logger.exception("55战法日报读取失败")
            dates, entry, block, error = [], None, "", True
        if entry:
            entry["stamp"] = dt.datetime.fromtimestamp(entry["updated"], TZ).strftime("%m-%d %H:%M")
            if entry["state"] == "running" and dt.datetime.now(TZ).timestamp() - entry["updated"] > 300:
                entry["state"] = "stalled"  # stale checkpoint is not evidence of an active worker
        scope = entry["boards"].split(",") if entry else (cfg.boards if cfg else ())
        return templates.TemplateResponse(request=request, name="ma55_report.html", status_code=503 if error else 200,
            context=dict(dates=dates, entry=entry, block=block, error=error, cfg=cfg, budget=DAILY_BUDGET,
                         scope_label="、".join(BOARDS[b] for b in scope),
                         selected=selected or (dates[0] if dates else "")))

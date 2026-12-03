"""No HTTP request starts a scan; only explicit selection starts an Agent review."""
import datetime as dt
import sqlite3
from urllib.parse import urlencode

from fastapi import BackgroundTasks, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from core import config, ma55_reports as store, ma55_reviews as archive
from services import ma55_review as agent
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
                         max_picks=archive.MAX_PICKS, ai_provider=config.AI_PROVIDER,
                         scope_label="、".join(BOARDS[b] for b in scope),
                         selected=selected or (dates[0] if dates else "")))

    def reviews_page(request, day, rows=(), error="", status=200):
        return templates.TemplateResponse(request=request, name="ma55_reviews.html", status_code=status,
            context=dict(day=day, rows=rows, error=error, active=any(r["state"] == "working" for r in rows)))

    @app.post("/ma55-report/analyze")
    def analyze(request: Request, background: BackgroundTasks, day: dt.date = Form(), codes: list[str] = Form(default=[])):
        site, origin = request.headers.get("sec-fetch-site"), request.headers.get("origin")
        if site in ("cross-site", "same-site") or (not site and origin and origin != f"{request.url.scheme}://{request.url.netloc}"):
            raise HTTPException(403, "请从本站 55 战法日报勾选并发起复核。")
        day = day.isoformat()
        try:
            agent.submit(store.db_path(), day, codes, background.add_task)
        except ValueError as exc:
            return reviews_page(request, day, error=str(exc), status=422)
        except agent.ReviewBusy:
            return reviews_page(request, day, error="另一批复核尚未结束，本次没有新增调用。请稍后再提交。", status=409)
        except (OSError, sqlite3.Error):
            config.logger.exception("55 战法 Agent 任务未能提交")
            return reviews_page(request, day, error="复核存档暂不可用，请稍后再试。", status=503)
        return RedirectResponse("/ma55-report/reviews?" + urlencode({"day": day, "codes": codes}, doseq=True), status_code=303)

    @app.get("/ma55-report/reviews", response_class=HTMLResponse)
    def reviews(request: Request, day: dt.date, codes: list[str] = Query(default=[])):
        day = day.isoformat()
        try:
            if codes:
                archive.validate_codes(codes)
            path = store.db_path()
            rows = archive.results(path, day, codes)
            if any(r["state"] == "working" for r in rows) and not archive.running(path):
                # The worker may have committed its last answer between the first read and the lock probe.
                rows = archive.results(path, day, codes)
                for row in rows:
                    if row["state"] == "working":
                        row["state"] = "interrupted"
        except ValueError as exc:
            return reviews_page(request, day, error=str(exc), status=422)
        except (OSError, sqlite3.Error):
            return reviews_page(request, day, error="复核存档暂不可读。", status=503)
        return reviews_page(request, day, rows)

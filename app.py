import multiprocessing
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.templating import Jinja2Templates

from core.config import logger
from core.db import init_db
from services.indicators import _intraday_bg_loop
from services.calibration import calibration_bg_loop
from services.limit_down_schedule import ReportScheduler, background_loop as report_loop


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    t = threading.Thread(target=_intraday_bg_loop, daemon=True, name="intraday-fetcher")
    t.start()
    calibration_thread = threading.Thread(target=calibration_bg_loop, daemon=True, name="watch-calibrator")
    calibration_thread.start()
    logger.info("lifespan: 后台分时快照线程已启动")
    logger.info("lifespan: 盘中校准线程已启动")
    from services.live55 import background_loop
    live55_stop = threading.Event()
    live55_thread = threading.Thread(target=background_loop, args=(live55_stop,), daemon=True, name="ma55-monitor")
    live55_thread.start()
    report_stop = threading.Event()
    app.state.limit_down_scheduler = ReportScheduler()
    threading.Thread(target=report_loop, args=(report_stop, app.state.limit_down_scheduler),
                     daemon=True, name="limit-down-reports").start()
    # BaoStock has process-global sockets; keep deadlines and its session outside FastAPI.
    from core.ma55_reports import db_path as scan_db_path
    from services.ma55_scan import Settings, scheduled
    scan = None
    try:
        scan_cfg = Settings.from_env()
        if scan_cfg.enabled:
            ctx = multiprocessing.get_context("spawn")
            scan_stop = ctx.Event()
            scan = ctx.Process(target=scheduled, args=(scan_stop, scan_db_path(), scan_cfg),
                               daemon=True, name="ma55-after-close")
            scan.start()
    except (ValueError, OSError, RuntimeError):
        scan = None
        logger.exception("55战法盘后任务未启动；不影响其他日报")
    try:
        yield
    finally:
        report_stop.set()
        live55_stop.set()
        if scan is not None:
            scan_stop.set()
            scan.join(timeout=2)
            if scan.is_alive():
                scan.terminate()
                scan.join(timeout=2)


app = FastAPI(lifespan=lifespan)
templates = Jinja2Templates(directory="templates")

import routes.main
import routes.sector
import routes.review
import routes.kline
import routes.limit_down
import routes.ma55_report

routes.main.register(app, templates)
routes.sector.register(app, templates)
routes.review.register(app, templates)
routes.kline.register(app, templates)
routes.limit_down.register(app, templates)
routes.ma55_report.register(app, templates)

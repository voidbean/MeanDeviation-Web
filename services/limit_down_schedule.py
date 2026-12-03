"""8848 服务内的交易日盘后任务；不需要 cron 或打开网页。"""
import datetime as dt
import threading
from zoneinfo import ZoneInfo

from core import config, limit_down_reports as store
from services.limit_down import collect_report, market_days
from services.monitor import publish_events


TZ = ZoneInfo("Asia/Shanghai")
SLOTS = ("16:00", "16:15", "16:30", "17:05")


class ReportScheduler:
    def __init__(self, path=None, calendar=market_days, collect=collect_report, clock=None, publish=publish_events):
        self.path = path or config.DB_PATH
        self.calendar, self.collect, self.publish = calendar, collect, publish
        self.clock = clock or (lambda: dt.datetime.now(TZ))
        self.handled = self.calendar_day = self.days = None
        self._calendar_lock = threading.Lock()
        self._calendar_retry_at = 0

    def _days(self, now, manual):
        # 按钮与调度器共享本进程日历；首次并发点击只查一次，失败不按工作日猜。
        day = now.date()
        with self._calendar_lock:
            if self.calendar_day == day:
                return self.days
            if manual and now.timestamp() < self._calendar_retry_at:
                return None
            try:
                self.days = self.calendar(day)
                self.calendar_day = day
                return self.days
            except Exception:
                self._calendar_retry_at = now.timestamp() + 60
                config.logger.warning("双跌停日报 %s：交易日历不可用，未扫描", day)
                return None

    def _collect_and_save(self, day, slot, lease, days):
        report, error = None, ""
        try:
            report = self.collect(days)
        except Exception:
            error = "本次扫描失败，未取得可核对的结果。"
            config.logger.warning("双跌停日报 %s %s：扫描失败", day, slot)
        stamp = self.clock().astimezone(TZ).strftime("%Y-%m-%d %H:%M:%S")
        event = store.finish(self.path, day, slot, lease, stamp, report, error)
        config.logger.info("双跌停日报 %s %s：%s，可判=%s，待补=%s", day, slot,
                           "完整" if report and report["complete"] else "待补",
                           report["checked"] if report else None, report["missing"] if report else None)
        if event:
            self.publish([event])

    def tick(self):
        self._run()

    def request_today(self, enqueue):
        """仅接受服务端的北京时间。先抢占，再把耗时扫描交给响应后的后台任务。"""
        return self._run(enqueue)

    def _run(self, enqueue=None):
        now = self.clock().astimezone(TZ)
        day = now.date().isoformat()
        slot = next((s for s in reversed(SLOTS) if s <= now.strftime("%H:%M")), None)
        key = (day, slot)
        manual = enqueue is not None
        if not slot:
            return day, "early"
        if not manual and key == self.handled:
            return day, "done"
        days = self._days(now, manual)
        if days is None:
            status = "calendar_unavailable"
        elif now.strftime("%Y%m%d") not in days:
            status = "closed"
        else:
            status, lease = store.claim(self.path, day, slot, now.timestamp(), manual=manual)
            if lease:
                if manual:
                    enqueue(self._collect_and_save, day, slot, lease, days)
                else:
                    self._collect_and_save(day, slot, lease, days)
        if not manual and status != "busy":
            self.handled = key
        return day, status


def background_loop(stop, scheduler=None):
    scheduler = scheduler or ReportScheduler()
    while not stop.is_set():
        try:
            scheduler.tick()
        except Exception:
            config.logger.exception("双跌停日报调度失败")
        stop.wait(30)  # 时点外不查询行情或 SQLite；服务晚启动会补做当天最近的到期时点。

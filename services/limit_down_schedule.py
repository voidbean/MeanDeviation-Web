"""8848 服务内的交易日盘后任务；不需要 cron 或打开网页。"""
import datetime as dt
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

    def tick(self):
        now = self.clock().astimezone(TZ)
        day = now.date()
        slot = next((s for s in reversed(SLOTS) if s <= now.strftime("%H:%M")), None)
        key = (day, slot)
        if not slot or key == self.handled:
            return
        if self.calendar_day != day:
            try:
                self.days = self.calendar(day)
                self.calendar_day = day
            except Exception:
                # 日历故障不建“休市/0只”记录；后续时点重试。绝不按工作日猜是否开市。
                config.logger.warning("双跌停日报 %s %s：交易日历不可用，未扫描", day, slot)
                self.handled = key
                return
        if day.strftime("%Y%m%d") not in self.days:
            self.handled = key
            return
        status, lease = store.claim(self.path, day.isoformat(), slot, now.timestamp())
        if status == "busy":
            return  # 另一个 worker 或进程重启，租约过期后可以恢复。
        if lease:
            report, error = None, ""
            try:
                report = self.collect(self.days)
            except Exception:
                error = "本次扫描失败，未取得可核对的结果。"
                config.logger.warning("双跌停日报 %s %s：扫描失败", day, slot)
            stamp = self.clock().astimezone(TZ).strftime("%Y-%m-%d %H:%M:%S")
            event = store.finish(self.path, day.isoformat(), slot, lease, stamp, report, error)
            config.logger.info("双跌停日报 %s %s：%s，可判=%s，待补=%s", day, slot,
                               "完整" if report and report["complete"] else "待补",
                               report["checked"] if report else None, report["missing"] if report else None)
            if event:
                self.publish([event])
        self.handled = key


def background_loop(stop):
    scheduler = ReportScheduler()
    while not stop.is_set():
        try:
            scheduler.tick()
        except Exception:
            config.logger.exception("双跌停日报调度失败")
        stop.wait(30)  # 时点外不查询行情或 SQLite；服务晚启动会补做当天最近的到期时点。

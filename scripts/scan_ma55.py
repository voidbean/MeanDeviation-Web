"""Single due-date tick using the Web worker's lock, calendar, budget and checkpoints."""
import argparse
import threading

from core import ma55_reports as store
from services.ma55_scan import Settings, run_due


def main():
    p = argparse.ArgumentParser(description="55战法盘后扫描：只处理已到时的交易日，按断点续跑")
    p.add_argument("--clear-provider-block", action="store_true", help="仅在已确认出口 IP 解封后使用；只清除本地暂停，不连接行情")
    args = p.parse_args()
    path = store.db_path()
    if args.clear_provider_block:
        with store.exclusive(path) as owner:
            if not owner:
                p.exit(1, "扫描进程正在使用数据库。\n")
            with store.writer(path) as con, con:
                con.execute("DELETE FROM provider_block")
        print("已清除本地 IP 暂停标志；未启动扫描。")
    else:
        run_due(path, Settings.from_env(), threading.Event())
        days, entry, blocked = store.read(path)
        print(blocked or (f"{days[0]} {entry['state']} {entry['counts']}" if entry else "暂无到期的交易日报。"))


if __name__ == "__main__":
    main()

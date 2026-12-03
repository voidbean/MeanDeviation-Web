"""Dated Agent reviews kept alongside, but never written into, the scanner's snapshots."""
import json
import re
import sqlite3
from contextlib import closing, contextmanager

from core.ma55_reports import GROUPS

MAX_PICKS = 5


def validate_codes(codes):
    if not 1 <= len(codes) <= MAX_PICKS:
        raise ValueError(f"请从本期候选中勾选 1 至 {MAX_PICKS} 只股票。")
    if len(set(codes)) != len(codes) or not all(re.fullmatch(r"[0-9]{6}\.(SH|SZ)", c) for c in codes):
        raise ValueError("股票代码无效或重复，请从本期候选中重新勾选。")


@contextmanager
def connect(path, *, write=False):
    # Never create a missing report file, even on a forged POST.
    with closing(sqlite3.connect(path.resolve().as_uri() + ("?mode=rw" if write else "?mode=ro"),
                                 uri=True, timeout=8)) as con:
        con.row_factory = sqlite3.Row
        with con:
            yield con


def candidates(path, day, codes):
    validate_codes(codes)
    found = {}
    if path.is_file():
        with connect(path) as con:
            for row in con.execute(f"""SELECT s.code,s.name,s.candidate FROM stocks s JOIN runs r ON r.day=s.day
                    WHERE s.day=? AND r.state!='closed' AND s.state='checked' AND s.candidate IS NOT NULL
                    AND s.code IN ({','.join('?' for _ in codes)})""", (day, *codes)):
                item = json.loads(row["candidate"])
                if isinstance(item, dict) and item.get("as_of") == day + " 15:00:00" and item.get("group") in GROUPS:
                    found[row["code"]] = dict(item, code=row["code"], name=row["name"])
    if len(found) != len(codes):
        raise ValueError("选项不属于该交易日已核对的收盘候选，请返回原日报重新勾选。")
    return [found[c] for c in codes]


def results(path, day, codes=()):
    if not path.is_file():
        return []
    with connect(path) as con:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_reviews'").fetchone():
            return []  # archives made before Agent reviews; GET must not migrate them
        clause = " AND a.code IN (" + ",".join("?" for _ in codes) + ")" if codes else ""
        return [dict(r) for r in con.execute("""SELECT a.code,s.name,a.state,a.body,a.provider,a.full_evidence FROM agent_reviews a
                JOIN stocks s ON s.day=a.day AND s.code=a.code WHERE a.day=?""" + clause + " ORDER BY a.code",
                (day, *codes))]


def queue(path, day, items, provider):
    """Caller owns the dedicated review lock. One completed result per trading day/security."""
    with connect(path, write=True) as con:
        con.execute("""CREATE TABLE IF NOT EXISTS agent_reviews (
            day TEXT NOT NULL, code TEXT NOT NULL, state TEXT NOT NULL, body TEXT NOT NULL DEFAULT '',
            provider TEXT NOT NULL, full_evidence INTEGER NOT NULL, PRIMARY KEY(day,code))""")
        # No worker owns these now: a previous process may have stopped mid-batch.
        con.execute("UPDATE agent_reviews SET state='interrupted' WHERE state='working'")
        todo = []
        for item in items:
            if con.execute("""INSERT INTO agent_reviews(day,code,state,provider,full_evidence) VALUES(?,?,'working',?,?)
                    ON CONFLICT(day,code) DO UPDATE SET state='working',provider=excluded.provider,
                    full_evidence=excluded.full_evidence,body='' WHERE agent_reviews.state!='done'""",
                    (day, item["code"], provider, bool(item.get("evidence")))).rowcount:
                todo.append(item)
        return todo


def finish(path, day, code, state, body):
    with connect(path, write=True) as con:
        con.execute("UPDATE agent_reviews SET state=?,body=? WHERE day=? AND code=?", (state, body, day, code))


def lock_path(path):
    return str(path) + "-reviews"


def running(path):
    """Read-only probe; the OS releases the exclusive batch lock even on a hard restart."""
    import fcntl  # macOS/Linux, like the after-close collector; not needed to import the Web app
    try:
        with open(lock_path(path) + "-lock", "r") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    except FileNotFoundError:
        pass
    return False

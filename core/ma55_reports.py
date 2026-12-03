"""Independent nightly report DB. No watchlist, portfolio, live events or quotes are mutated."""
import json
import sqlite3
import zlib
from contextlib import closing, contextmanager
from pathlib import Path

GROUPS = ("confirmed", "pending_setup", "near")


def db_path():
    from core import config
    return Path(config.DB_PATH).with_name("ma55_scan.db")


@contextmanager
def writer(path):
    with closing(sqlite3.connect(path, timeout=8)) as con:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript("""
            CREATE TABLE IF NOT EXISTS runs (
                day TEXT PRIMARY KEY, boards TEXT NOT NULL, state TEXT NOT NULL, calendar TEXT,
                scope TEXT, note TEXT NOT NULL DEFAULT '', retry_at REAL NOT NULL DEFAULT 0, updated REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS stocks (
                day TEXT NOT NULL, code TEXT NOT NULL, name TEXT NOT NULL, raw_close REAL,
                state TEXT NOT NULL DEFAULT 'todo', reason TEXT NOT NULL DEFAULT '',
                attempts INTEGER NOT NULL DEFAULT 0, candidate TEXT, PRIMARY KEY(day,code));
            CREATE TABLE IF NOT EXISTS windows (code TEXT PRIMARY KEY, payload BLOB NOT NULL);
            CREATE TABLE IF NOT EXISTS usage (day TEXT PRIMARY KEY, count INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS provider_block (id INTEGER PRIMARY KEY CHECK(id=1), reason TEXT NOT NULL);
        """)
        yield con


@contextmanager
def exclusive(path):
    """Kernel lock, not an expiring lease: even a slow request cannot create two sessions."""
    import fcntl  # macOS/Linux deployment
    with open(str(path) + "-lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def reserve(con, wall_day, limit):
    # The provider counts by today's date, not by the report's trading date.
    with con:
        changed = con.execute("""INSERT INTO usage VALUES(?,1) ON CONFLICT(day) DO UPDATE
            SET count=count+1 WHERE count < ?""", (wall_day, limit)).rowcount
    return changed == 1


def start(con, day, boards, now):
    with con:
        con.execute("INSERT OR IGNORE INTO runs(day,boards,state,updated) VALUES(?,?,'preparing',?)",
                    (day, ",".join(boards), now))


def freeze(con, day, days, scope, stocks, now):
    # Snapshot membership and calendar atomically; a restart never reinterprets yesterday's scope.
    with con:
        con.executemany("INSERT INTO stocks(day,code,name,raw_close,state,reason) VALUES(?,?,?,?,?,?)",
                        ((day, code, name, close, "excluded" if reason else "todo", reason)
                         for code, name, close, reason in stocks))
        con.execute("UPDATE runs SET calendar=?,scope=?,state='running',updated=?,note='' WHERE day=?",
                    (json.dumps(days), json.dumps(scope, ensure_ascii=False), now, day))


def status(con, day, state, now, note="", retry_at=0):
    with con:
        con.execute("UPDATE runs SET state=?,updated=?,note=?,retry_at=? WHERE day=?",
                    (state, now, note, retry_at, day))


def cache(con, code):
    row = con.execute("SELECT payload FROM windows WHERE code=?", (code,)).fetchone()
    if row:
        try:
            return json.loads(zlib.decompress(row[0]))
        except (zlib.error, ValueError, UnicodeError):
            return None  # A damaged optional cache must trigger a cold fetch, not stall the queue.


def checkpoint(con, day, code, state, reason, candidate, windows, now):
    with con:
        if windows:
            data = zlib.compress(json.dumps(windows, separators=(",", ":"), allow_nan=False).encode(), 1)
            con.execute("INSERT OR REPLACE INTO windows VALUES(?,?)", (code, data))
        con.execute("""UPDATE stocks SET state=?,reason=?,attempts=attempts+1,candidate=?
                       WHERE day=? AND code=?""",
                    (state, reason, json.dumps(candidate, ensure_ascii=False, allow_nan=False) if candidate else None, day, code))
        con.execute("UPDATE runs SET updated=? WHERE day=?", (now, day))


def counts(con, day):
    return dict(con.execute("SELECT state,COUNT(*) FROM stocks WHERE day=? GROUP BY state", (day,)).fetchall())


def read(path, day=None):
    if not Path(path).exists():
        return [], None, ""
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        con.execute("BEGIN")  # consistent progress/candidate snapshot while the worker is writing
        recent = [r[0] for r in con.execute("SELECT day FROM runs WHERE state!='closed' ORDER BY day DESC LIMIT 60")]
        block = con.execute("SELECT reason FROM provider_block").fetchone()
        row = con.execute("SELECT * FROM runs WHERE day=? AND state!='closed'", (day or (recent or [""])[0],)).fetchone()
        if not row:
            return recent, None, block[0] if block else ""
        entry = dict(row)
        entry["scope"] = json.loads(row["scope"]) if row["scope"] else None
        entry["counts"] = counts(con, row["day"])
        entry["total"] = sum(entry["counts"].values()) if entry["scope"] is not None else None
        usage = con.execute("SELECT count FROM usage WHERE day=?", (row["day"],)).fetchone()
        entry["requests"] = usage[0] if usage else 0
        entry["issues"] = list(con.execute("""SELECT reason,COUNT(*) FROM stocks WHERE day=?
            AND state IN ('excluded','missing') GROUP BY reason ORDER BY COUNT(*) DESC""", (row["day"],)))
        groups = {g: [] for g in GROUPS}
        for c, name, payload in con.execute("""SELECT code,name,candidate FROM stocks
                WHERE day=? AND state='checked' AND candidate IS NOT NULL""", (row["day"],)):
            r = json.loads(payload)
            r.pop("evidence", None)  # do not carry thousands of stocks' detailed bars into the HTML list
            groups[r["group"]].append(dict(r, code=c, name=name))
        for group, rows in groups.items():
            rows.sort(key=lambda r: (abs(r["gap"]) if group == "near" else 0, r["code"]))
        entry["groups"] = groups
        return recent, entry, block[0] if block else ""

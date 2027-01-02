import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

# On a server / in Docker you can point this at a persistent folder:  DB_PATH=/data/inventory.db
DB_PATH = Path(os.getenv("DB_PATH") or (Path(__file__).parent / "inventory.db"))

# Bump when the meaning of keys changes. A bump wipes old rows and re-seeds silently.
SCHEMA = "2"   # v2: FirstCry keys are real product IDs

# A car only counts as "out of stock" after it has been missing from at least MISS_THRESHOLD scans in a row AND for at
# least OUT_AFTER_SECONDS. With scans every ~30 s this stops a one-scan glitch from causing a fake "back in stock".
MISS_THRESHOLD = 2
OUT_AFTER_SECONDS = int(os.getenv("OUT_AFTER_SECONDS") or 120)

# Never alert about the same car more than once per this many minutes (stock that flickers in and out).
COOLDOWN_MINUTES = int(os.getenv("COOLDOWN_MINUTES") or 10)


def _now() -> datetime:
    return datetime.utcnow()


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


@contextmanager
def _conn():
    conn = sqlite3.connect(DB_PATH)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with _conn() as c:
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS inventory (
                key        TEXT PRIMARY KEY,
                platform   TEXT NOT NULL,
                title      TEXT,
                link       TEXT,
                status     TEXT NOT NULL DEFAULT 'in',   -- 'in' or 'out'
                miss_count INTEGER NOT NULL DEFAULT 0,
                first_seen TEXT,
                last_seen  TEXT
            )
            """
        )
        c.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
        cols = {r[1] for r in c.execute("PRAGMA table_info(inventory)")}
        if "last_alert" not in cols:
            c.execute("ALTER TABLE inventory ADD COLUMN last_alert TEXT")
        if "miss_since" not in cols:
            c.execute("ALTER TABLE inventory ADD COLUMN miss_since TEXT")
        if "hold_until" not in cols:
            c.execute("ALTER TABLE inventory ADD COLUMN hold_until TEXT")
        row = c.execute("SELECT v FROM meta WHERE k='schema'").fetchone()
        if row is None or row[0] != SCHEMA:
            c.execute("DELETE FROM inventory")
            c.execute("DELETE FROM meta WHERE k='seeded'")
            c.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('schema', ?)", (SCHEMA,))


def is_first_run() -> bool:
    """True until the bot has successfully seen products at least once."""
    with _conn() as c:
        return c.execute("SELECT 1 FROM meta WHERE k='seeded'").fetchone() is None


def mark_seeded():
    with _conn() as c:
        c.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('seeded', '1')")


def check_item(key: str, platform: str, title: str, link: str):
    """
    Call for every car currently seen IN STOCK. Returns:
      'new'      a car never seen before                      -> alert
      'restock'  a car that was out of stock and is back      -> alert (unless alerted very recently)
      None       nothing to report
    """
    now = _now()
    with _conn() as c:
        row = c.execute("SELECT status, last_alert, hold_until FROM inventory WHERE key = ?", (key,)).fetchone()
        if row is None:
            c.execute(
                "INSERT INTO inventory (key, platform, title, link, status, miss_count, first_seen, last_seen) "
                "VALUES (?, ?, ?, ?, 'in', 0, ?, ?)",
                (key, platform, title, link, _iso(now), _iso(now)),
            )
            return "new"

        status, last_alert, hold_until = row
        if status == "out":
            if hold_until:
                try:
                    if now < datetime.fromisoformat(hold_until):
                        return None                      # its product page said "out" a moment ago: don't re-check every scan
                except ValueError:
                    pass
            c.execute(
                "UPDATE inventory SET status='in', miss_count=0, miss_since=NULL, hold_until=NULL, title=?, link=?, last_seen=? WHERE key=?",
                (title, link, _iso(now), key),
            )
            if last_alert:
                try:
                    if now - datetime.fromisoformat(last_alert) < timedelta(minutes=COOLDOWN_MINUTES):
                        return None                      # flicker: we told you about this car a moment ago
                except ValueError:
                    pass
            return "restock"

        # still in stock: only touch the DB if a miss counter needs resetting
        c.execute("UPDATE inventory SET miss_count=0, miss_since=NULL WHERE key=? AND miss_count<>0", (key,))
        return None


def mark_alerted(key: str):
    with _conn() as c:
        c.execute("UPDATE inventory SET last_alert=? WHERE key=?", (_iso(_now()), key))


def mark_missing(platform: str, seen_keys: set) -> int:
    """After a successful scan of `platform`: cars not seen are marked 'out' once missing long enough."""
    flipped = 0
    now = _now()
    with _conn() as c:
        rows = c.execute(
            "SELECT key, miss_count, miss_since FROM inventory WHERE platform = ? AND status = 'in'", (platform,)
        ).fetchall()
        for key, miss, since in rows:
            if key in seen_keys:
                continue
            miss += 1
            since = since or _iso(now)
            try:
                missing_for = (now - datetime.fromisoformat(since)).total_seconds()
            except ValueError:
                missing_for = 0
            if miss >= MISS_THRESHOLD and missing_for >= OUT_AFTER_SECONDS:
                c.execute("UPDATE inventory SET status='out', miss_count=?, miss_since=? WHERE key=?", (miss, since, key))
                flipped += 1
            else:
                c.execute("UPDATE inventory SET miss_count=?, miss_since=? WHERE key=?", (miss, since, key))
    return flipped


def mark_out(key: str, hold_seconds: int = 0):
    """
    The listing said in stock but the product page said otherwise: treat as out and alert on a real restock.
    hold_seconds: do not look at this car again for that long (saves re-checking it on every scan).
    """
    now = _now()
    hold = _iso(now + timedelta(seconds=hold_seconds)) if hold_seconds else None
    with _conn() as c:
        c.execute("UPDATE inventory SET status='out', miss_count=?, miss_since=?, hold_until=? WHERE key=?",
                  (MISS_THRESHOLD, _iso(now), hold, key))


def forget(key: str):
    """Remove a car so the next scan treats it as new again (used when an alert could not be sent)."""
    with _conn() as c:
        c.execute("DELETE FROM inventory WHERE key=?", (key,))

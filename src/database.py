import logging
import math
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.append(str(Path(__file__).parent.parent))
from config import DATABASE_PATH, DEFAULT_MAX_POINTS, LEGACY_LOCAL_TZ, RAW_HISTORY_MAX_HOURS

log = logging.getLogger("bme280.db")

# All timestamps are stored as UTC text in this exact format, which sorts
# lexicographically and compares directly against SQLite's datetime('now', ...),
# so range queries can use idx_timestamp.
TS_FORMAT = "%Y-%m-%d %H:%M:%S"
HOUR_FORMAT = "%Y-%m-%d %H:00:00"

SCHEMA_VERSION = 2

_HOURLY_SELECT = """
    SELECT strftime('%Y-%m-%d %H:00:00', timestamp) AS hour, COUNT(*),
           AVG(temperature), MIN(temperature), MAX(temperature),
           AVG(pressure),    MIN(pressure),    MAX(pressure),
           AVG(humidity),    MIN(humidity),    MAX(humidity)
    FROM readings
"""
_HOURLY_COLUMNS = "(hour, n, t_avg, t_min, t_max, p_avg, p_min, p_max, h_avg, h_min, h_max)"


def _now_utc() -> str:
    return datetime.now(timezone.utc).strftime(TS_FORMAT)


class SensorDB:
    def __init__(self, db_path=DATABASE_PATH):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(exist_ok=True)
        self._init_db()

    @contextmanager
    def get_connection(self):
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ── Schema ────────────────────────────────────────────────────────────

    def _init_db(self):
        with self.get_connection() as conn:
            # WAL mode is persistent in the database file; set it once here.
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS readings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    temperature REAL NOT NULL,
                    pressure REAL NOT NULL,
                    humidity REAL NOT NULL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_timestamp ON readings(timestamp)")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS readings_hourly (
                    hour TEXT PRIMARY KEY,
                    n INTEGER NOT NULL,
                    t_avg REAL, t_min REAL, t_max REAL,
                    p_avg REAL, p_min REAL, p_max REAL,
                    h_avg REAL, h_min REAL, h_max REAL
                )
            """)

            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version < 1:
                self._migrate_legacy_timestamps(conn)
            if version < 2:
                self._rebuild_hourly(conn)
            if version < SCHEMA_VERSION:
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @staticmethod
    def _migrate_legacy_timestamps(conn):
        """Convert naive local-time ISO timestamps ('2025-09-03T17:49:24.273616')
        written by the original logger into UTC 'YYYY-MM-DD HH:MM:SS'."""
        tz = ZoneInfo(LEGACY_LOCAL_TZ)
        rows = conn.execute(
            "SELECT id, timestamp FROM readings WHERE timestamp LIKE '%T%'"
        ).fetchall()
        updates = [
            (
                datetime.fromisoformat(ts).replace(tzinfo=tz)
                .astimezone(timezone.utc).strftime(TS_FORMAT),
                row_id,
            )
            for row_id, ts in rows
        ]
        conn.executemany("UPDATE readings SET timestamp = ? WHERE id = ?", updates)
        log.info("Migrated %d legacy local-time timestamps to UTC", len(updates))

    @staticmethod
    def _rebuild_hourly(conn):
        conn.execute("DELETE FROM readings_hourly")
        conn.execute(
            f"INSERT INTO readings_hourly {_HOURLY_COLUMNS} {_HOURLY_SELECT} GROUP BY hour"
        )
        n = conn.execute("SELECT COUNT(*) FROM readings_hourly").fetchone()[0]
        log.info("Built hourly rollup table (%d hours)", n)

    # ── Writes ────────────────────────────────────────────────────────────

    def insert_reading(self, temp, pressure, humidity) -> int:
        """Insert a reading, refresh its hourly rollup, and return the new row id."""
        now = datetime.now(timezone.utc)
        hour_start = now.strftime(HOUR_FORMAT)
        hour_end = (now.replace(minute=0, second=0, microsecond=0)
                    + timedelta(hours=1)).strftime(TS_FORMAT)
        with self.get_connection() as conn:
            cur = conn.execute(
                "INSERT INTO readings (timestamp, temperature, pressure, humidity)"
                " VALUES (?, ?, ?, ?)",
                (now.strftime(TS_FORMAT), temp, pressure, humidity),
            )
            # Recompute just this hour's rollup (≈12 rows) from the raw data.
            conn.execute(
                f"INSERT OR REPLACE INTO readings_hourly {_HOURLY_COLUMNS}"
                f" {_HOURLY_SELECT} WHERE timestamp >= ? AND timestamp < ? GROUP BY hour",
                (hour_start, hour_end),
            )
            return cur.lastrowid

    def delete_old_readings(self, days=90) -> int:
        with self.get_connection() as conn:
            cursor = conn.execute(
                "DELETE FROM readings WHERE timestamp < datetime('now', ?)",
                (f"-{days} days",),
            )
            return cursor.rowcount

    # ── Reads ─────────────────────────────────────────────────────────────

    def get_latest_id(self) -> int:
        with self.get_connection() as conn:
            return conn.execute("SELECT COALESCE(MAX(id), 0) FROM readings").fetchone()[0]

    def get_latest_reading(self):
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT id, timestamp, temperature, pressure, humidity"
                " FROM readings ORDER BY id DESC LIMIT 1"
            ).fetchone()
            return dict(row) if row else None

    def get_first_timestamp(self):
        with self.get_connection() as conn:
            return conn.execute("SELECT MIN(timestamp) FROM readings").fetchone()[0]

    def get_recent_readings(self, hours=24, max_points=None):
        """Chronological readings for the last `hours` (see get_history)."""
        end = datetime.now(timezone.utc)
        return self.get_history(end - timedelta(hours=hours), end, max_points)

    def get_history(self, start: datetime, end: datetime, max_points=None):
        """Chronological readings in (start, end], both UTC.

        Spans up to RAW_HISTORY_MAX_HOURS return raw rows. Longer spans are
        built from the hourly rollups, grouped into buckets of whole hours so
        the result has at most `max_points` rows (DEFAULT_MAX_POINTS if not
        given); those rows also carry *_min / *_max fields.
        """
        span_hours = (end - start).total_seconds() / 3600
        s, e = start.strftime(TS_FORMAT), end.strftime(TS_FORMAT)
        with self.get_connection() as conn:
            if span_hours <= RAW_HISTORY_MAX_HOURS:
                rows = conn.execute(
                    "SELECT timestamp, temperature, pressure, humidity FROM readings"
                    " WHERE timestamp > ? AND timestamp <= ? ORDER BY timestamp",
                    (s, e),
                ).fetchall()
                return [dict(r) for r in rows]

            bucket_hours = max(1, math.ceil(span_hours / (max_points or DEFAULT_MAX_POINTS)))
            rows = conn.execute("""
                SELECT
                    datetime(CAST(strftime('%s', hour) AS INTEGER) / :b * :b, 'unixepoch')
                        AS timestamp,
                    ROUND(SUM(t_avg * n) / SUM(n), 2) AS temperature,
                    ROUND(SUM(p_avg * n) / SUM(n), 2) AS pressure,
                    ROUND(SUM(h_avg * n) / SUM(n), 2) AS humidity,
                    MIN(t_min) AS temperature_min, MAX(t_max) AS temperature_max,
                    MIN(p_min) AS pressure_min,    MAX(p_max) AS pressure_max,
                    MIN(h_min) AS humidity_min,    MAX(h_max) AS humidity_max
                FROM readings_hourly
                WHERE hour >= strftime('%Y-%m-%d %H:00:00', :s) AND hour <= :e
                GROUP BY 1
                ORDER BY 1
            """, {"b": bucket_hours * 3600, "s": s, "e": e}).fetchall()
            return [dict(r) for r in rows]

    def iter_raw(self, start: datetime, end: datetime, chunk=2000):
        """Yield raw rows in (start, end] as tuples, a chunk at a time (for CSV export).

        The connection is opened on whichever thread first iterates, and may be
        resumed on another, hence check_same_thread=False.
        """
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        try:
            cur = conn.execute(
                "SELECT timestamp, temperature, humidity, pressure FROM readings"
                " WHERE timestamp > ? AND timestamp <= ? ORDER BY timestamp",
                (start.strftime(TS_FORMAT), end.strftime(TS_FORMAT)),
            )
            while rows := cur.fetchmany(chunk):
                yield rows
        finally:
            conn.close()

    def get_stats(self, hours=24):
        """Min / max / mean of each quantity over the last `hours`, computed in SQL."""
        since = f"-{hours} hours"
        with self.get_connection() as conn:
            if hours <= RAW_HISTORY_MAX_HOURS:
                row = conn.execute("""
                    SELECT COUNT(*) AS count,
                        MIN(temperature) AS t_min, MAX(temperature) AS t_max, AVG(temperature) AS t_avg,
                        MIN(humidity)    AS h_min, MAX(humidity)    AS h_max, AVG(humidity)    AS h_avg,
                        MIN(pressure)    AS p_min, MAX(pressure)    AS p_max, AVG(pressure)    AS p_avg
                    FROM readings WHERE timestamp > datetime('now', ?)
                """, (since,)).fetchone()
            else:
                row = conn.execute("""
                    SELECT COALESCE(SUM(n), 0) AS count,
                        MIN(t_min) AS t_min, MAX(t_max) AS t_max, SUM(t_avg * n) / SUM(n) AS t_avg,
                        MIN(h_min) AS h_min, MAX(h_max) AS h_max, SUM(h_avg * n) / SUM(n) AS h_avg,
                        MIN(p_min) AS p_min, MAX(p_max) AS p_max, SUM(p_avg * n) / SUM(n) AS p_avg
                    FROM readings_hourly
                    WHERE hour >= strftime('%Y-%m-%d %H:00:00', 'now', ?)
                """, (since,)).fetchone()

        if not row["count"]:
            return None
        r = lambda v: round(v, 2)
        return {
            "count": row["count"],
            "temperature": {"min": r(row["t_min"]), "max": r(row["t_max"]), "avg": r(row["t_avg"]), "unit": "C"},
            "humidity":    {"min": r(row["h_min"]), "max": r(row["h_max"]), "avg": r(row["h_avg"])},
            "pressure":    {"min": r(row["p_min"]), "max": r(row["p_max"]), "avg": r(row["p_avg"])},
        }

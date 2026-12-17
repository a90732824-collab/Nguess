
"""
db_compat.py - lets the existing sqlite-style bot code run on Neon/PostgreSQL.

Usage in bot.py:
    from db_compat import connect_db, IntegrityError
    conn = connect_db()          # reads DATABASE_URL
    cur = conn.cursor()

It translates the small set of SQLite-only SQL used by the bot (?, INSERT OR
IGNORE/REPLACE, PRAGMA, AUTOINCREMENT, ...) to PostgreSQL, reconnects when Neon
puts the compute to sleep, and imports the old waifu_bot.db once.
"""
import os
import re
import sqlite3

import psycopg2
import psycopg2.extras

IntegrityError = psycopg2.IntegrityError

# Primary keys needed to turn "INSERT OR REPLACE" into an upsert.
_REPLACE_PK = {
    "daily": ["user_id"],
    "weekly_rewards": ["user_id"],
    "slot_plays": ["user_id"],
    "favorites": ["user_id"],
    "bans": ["user_id"],
    "eventmsg_settings": ["chat_id"],
    "eventmsg_allgc": ["id"],
    "shop_meta": ["key"],
}

# Tables whose "id" column is auto generated (for lastrowid / sequence reset).
_SERIAL_TABLES = ("characters", "collection", "gift_requests")

_CORE_SCHEMA = [
    """CREATE TABLE IF NOT EXISTS users (
        user_id BIGINT PRIMARY KEY,
        name TEXT,
        coins BIGINT NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS characters (
        id BIGSERIAL PRIMARY KEY,
        name TEXT NOT NULL,
        anime TEXT,
        rarity TEXT,
        image_file_id TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS collection (
        id BIGSERIAL PRIMARY KEY,
        user_id BIGINT NOT NULL,
        character_id BIGINT NOT NULL,
        method TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_collection_user ON collection (user_id)",
    "CREATE INDEX IF NOT EXISTS idx_collection_char ON collection (character_id)",
    """CREATE TABLE IF NOT EXISTS favorites (
        user_id BIGINT PRIMARY KEY,
        character_id BIGINT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS daily (
        user_id BIGINT PRIMARY KEY,
        last_claim TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS slot_plays (
        user_id BIGINT PRIMARY KEY,
        plays BIGINT NOT NULL DEFAULT 0,
        last_play TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS group_spawn_settings (
        chat_id BIGINT PRIMARY KEY,
        spawn_messages BIGINT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS group_messages (
        chat_id BIGINT PRIMARY KEY,
        message_count BIGINT NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS active_spawn (
        id BIGINT PRIMARY KEY,
        character_id BIGINT NOT NULL,
        chat_id BIGINT NOT NULL,
        messages_since_spawn BIGINT NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS banned_groups (
        chat_id BIGINT PRIMARY KEY,
        banned_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE TABLE IF NOT EXISTS bans (
        user_id BIGINT PRIMARY KEY,
        until_time DOUBLE PRECISION
    )""",
    """CREATE TABLE IF NOT EXISTS daily_user_messages (
        chat_id BIGINT NOT NULL,
        user_id BIGINT NOT NULL,
        day TEXT NOT NULL,
        message_count BIGINT NOT NULL DEFAULT 0,
        PRIMARY KEY (chat_id, user_id, day)
    )""",
    """CREATE TABLE IF NOT EXISTS bot_meta (
        key TEXT PRIMARY KEY,
        value TEXT
    )""",
]


def _translate(sql, has_params):
    """Return (postgres_sql, kind). kind: None | 'noop' | 'lastrowid'."""
    s = sql.strip().rstrip(";").strip()
    up = s.upper()

    if up.startswith("PRAGMA TABLE_INFO"):
        m = re.search(r"\(\s*['\"]?(\w+)['\"]?\s*\)", s)
        table = m.group(1).lower()
        return (
            "SELECT ordinal_position - 1 AS cid, column_name AS name "
            "FROM information_schema.columns "
            f"WHERE table_schema = current_schema() AND table_name = '{table}' "
            "ORDER BY ordinal_position",
            None,
        )
    if up.startswith("PRAGMA") or up in ("BEGIN", "BEGIN IMMEDIATE", "BEGIN TRANSACTION"):
        return None, "noop"
    if "FROM SQLITE_MASTER" in up:
        return (
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = current_schema()",
            None,
        )

    kind = None

    # INSERT OR IGNORE -> ON CONFLICT DO NOTHING
    if re.match(r"INSERT\s+OR\s+IGNORE\s+INTO", s, re.I):
        s = re.sub(r"INSERT\s+OR\s+IGNORE\s+INTO", "INSERT INTO", s, count=1, flags=re.I)
        s += " ON CONFLICT DO NOTHING"

    # INSERT OR REPLACE -> upsert
    elif re.match(r"INSERT\s+OR\s+REPLACE\s+INTO", s, re.I):
        m = re.match(r"INSERT\s+OR\s+REPLACE\s+INTO\s+(\w+)\s*\(([^)]*)\)", s, re.I)
        if not m:
            raise ValueError("Unsupported INSERT OR REPLACE: " + s[:80])
        table = m.group(1).lower()
        cols = [c.strip() for c in m.group(2).split(",")]
        pk = _REPLACE_PK.get(table)
        if not pk:
            raise ValueError("No primary key registered for table " + table)
        s = re.sub(r"INSERT\s+OR\s+REPLACE\s+INTO", "INSERT INTO", s, count=1, flags=re.I)
        updates = [c for c in cols if c not in pk]
        if updates:
            sets = ", ".join(f'"{c}" = EXCLUDED."{c}"' for c in updates)
            s += f" ON CONFLICT ({', '.join(pk)}) DO UPDATE SET {sets}"
        else:
            s += f" ON CONFLICT ({', '.join(pk)}) DO NOTHING"

    # DDL differences
    if up.startswith("CREATE TABLE") or up.startswith("ALTER TABLE"):
        s = re.sub(r"INTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT", "BIGSERIAL PRIMARY KEY", s, flags=re.I)
        s = re.sub(r"\bINTEGER\b", "BIGINT", s, flags=re.I)
        s = re.sub(r"\bREAL\b", "DOUBLE PRECISION", s, flags=re.I)

    s = re.sub(r"\s+COLLATE\s+NOCASE", "", s, flags=re.I)

    # auto-generated ids -> RETURNING id so cursor.lastrowid works
    if re.match(r"INSERT\s+INTO\s+(characters|gift_requests)\b", s, re.I) and "RETURNING" not in s.upper():
        s += " RETURNING id"
        kind = "lastrowid"

    if has_params:
        s = s.replace("%", "%%").replace("?", "%s")
    return s, kind


class _Cursor:
    def __init__(self, conn):
        self._c = conn
        self._raw = None
        self._gen = -1
        self.lastrowid = None
        self._empty = False

    def _ensure_raw(self):
        if self._raw is None or self._gen != self._c._gen or self._raw.closed:
            self._raw = self._c._raw.cursor()
            self._gen = self._c._gen

    def execute(self, sql, params=None):
        q, kind = _translate(sql, params is not None)
        self.lastrowid = None
        if kind == "noop":
            self._empty = True
            return self
        self._empty = False

        is_write = not q.lstrip().upper().startswith("SELECT")
        for attempt in (1, 2):
            try:
                self._c._ensure_alive()
                self._ensure_raw()
                self._raw.execute(q, params) if params is not None else self._raw.execute(q)
                break
            except (psycopg2.OperationalError, psycopg2.InterfaceError):
                had_writes = self._c._dirty
                self._c._reconnect()
                self._raw = None
                if attempt == 2 or had_writes:
                    raise
            except Exception:
                try:
                    self._c._raw.rollback()
                except Exception:
                    pass
                self._c._dirty = False
                raise

        if is_write:
            self._c._dirty = True
        if kind == "lastrowid":
            row = self._raw.fetchone()
            self.lastrowid = row[0] if row else None
        return self

    def executemany(self, sql, seq):
        for params in seq:
            self.execute(sql, params)
        return self

    def fetchone(self):
        if self._empty or self._raw is None or self._raw.description is None:
            return None
        return self._raw.fetchone()

    def fetchall(self):
        if self._empty or self._raw is None or self._raw.description is None:
            return []
        return self._raw.fetchall()

    def fetchmany(self, size=None):
        if self._empty or self._raw is None or self._raw.description is None:
            return []
        return self._raw.fetchmany(size) if size else self._raw.fetchmany()

    def __iter__(self):
        return iter(self.fetchall())

    @property
    def rowcount(self):
        return -1 if self._raw is None else self._raw.rowcount

    @property
    def description(self):
        return None if self._raw is None else self._raw.description

    def close(self):
        pass


class _Connection:
    def __init__(self, dsn):
        self._dsn = dsn
        self._raw = None
        self._gen = 0
        self._dirty = False
        self._connect()

    def _connect(self):
        self._raw = psycopg2.connect(
            self._dsn,
            connect_timeout=15,
            keepalives=1,
            keepalives_idle=30,
            keepalives_interval=10,
            keepalives_count=5,
        )
        self._dirty = False

    def _reconnect(self):
        try:
            self._raw.close()
        except Exception:
            pass
        self._connect()
        self._gen += 1

    def _ensure_alive(self):
        if self._raw.closed:
            self._reconnect()

    def cursor(self):
        return _Cursor(self)

    def execute(self, sql, params=None):
        return self.cursor().execute(sql, params)

    def commit(self):
        try:
            self._raw.commit()
        finally:
            self._dirty = False

    def rollback(self):
        try:
            self._raw.rollback()
        except Exception:
            pass
        self._dirty = False

    @property
    def in_transaction(self):
        try:
            return self._raw.status == psycopg2.extensions.STATUS_IN_TRANSACTION
        except Exception:
            return False

    def close(self):
        try:
            self._raw.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# One-time import of the old SQLite database
# ---------------------------------------------------------------------------
_TYPE_MAP = {"INTEGER": "BIGINT", "INT": "BIGINT", "REAL": "DOUBLE PRECISION"}


def _pg_type(sqlite_type):
    t = (sqlite_type or "TEXT").upper().split("(")[0].strip()
    return _TYPE_MAP.get(t, t if t in ("TEXT", "TIMESTAMP") else "TEXT")


def _import_sqlite(conn, sqlite_path):
    src = sqlite3.connect(sqlite_path)
    try:
        tables = [
            r[0] for r in src.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        cur = conn.cursor()
        for table in tables:
            info = src.execute(f'PRAGMA table_info("{table}")').fetchall()
            cols = [r[1] for r in info]
            pks = [r[1] for r in sorted(info, key=lambda r: r[5]) if r[5] > 0]

            # Make sure the table exists (core tables already do).
            col_defs = ", ".join(f'"{r[1]}" {_pg_type(r[2])}' for r in info)
            pk_def = f", PRIMARY KEY ({', '.join(chr(34) + p + chr(34) for p in pks)})" if pks else ""
            conn._raw.cursor().execute(f'CREATE TABLE IF NOT EXISTS "{table}" ({col_defs}{pk_def})')
            conn.commit()

            # Only copy columns the target actually has.
            cur.execute(f"PRAGMA table_info({table})")
            target_cols = {r[1] for r in cur.fetchall()}
            use = [c for c in cols if c in target_cols]
            if not use:
                continue

            rows = src.execute(
                f'SELECT {", ".join(chr(34) + c + chr(34) for c in use)} FROM "{table}"'
            ).fetchall()
            if not rows:
                continue

            placeholders = ", ".join(["%s"] * len(use))
            insert = (
                f'INSERT INTO "{table}" ({", ".join(chr(34) + c + chr(34) for c in use)}) '
                f"VALUES ({placeholders}) ON CONFLICT DO NOTHING"
            )

            # Values outside the BIGINT range are clamped instead of crashing the import.
            lo, hi = -(2 ** 63), 2 ** 63 - 1
            clean = []
            for row in rows:
                fixed = []
                for col, v in zip(use, row):
                    if isinstance(v, int) and not isinstance(v, bool) and not (lo <= v <= hi):
                        new_v = max(lo, min(hi, v))
                        print(f"CLAMPED {table}.{col}: {v} -> {new_v}")
                        v = new_v
                    fixed.append(v)
                clean.append(tuple(fixed))

            raw = conn._raw.cursor()
            try:
                psycopg2.extras.execute_batch(raw, insert, clean, page_size=200)
                conn.commit()
                ok, bad = len(clean), 0
            except Exception as e:
                conn.rollback()
                print(f"BATCH FAILED for {table} ({e}); retrying row by row")
                raw = conn._raw.cursor()
                ok = bad = 0
                for row in clean:
                    raw.execute("SAVEPOINT imp_row")
                    try:
                        raw.execute(insert, row)
                        raw.execute("RELEASE SAVEPOINT imp_row")
                        ok += 1
                    except Exception as e2:
                        raw.execute("ROLLBACK TO SAVEPOINT imp_row")
                        bad += 1
                        if bad <= 5:
                            print(f"SKIPPED row in {table}: {str(row)[:120]} -> {e2}")
                conn.commit()
            print(f"MIGRATED {table}: {ok} rows ({bad} skipped)")

        # Fix auto-increment counters after copying explicit ids.
        raw = conn._raw.cursor()
        for table in _SERIAL_TABLES:
            raw.execute(
                f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), "
                f"COALESCE((SELECT MAX(id) FROM {table}), 0) + 1, false)"
            )
        conn.commit()
    finally:
        src.close()


def _maybe_migrate(conn):
    cur = conn.cursor()
    cur.execute("SELECT value FROM bot_meta WHERE key = 'sqlite_import_done'")
    if cur.fetchone():
        return
    path = os.path.abspath(os.getenv("DB_PATH", "waifu_bot.db"))
    if not os.path.isfile(path):
        print(f"SQLITE IMPORT SKIPPED: {path} not found")
        return
    print(f"SQLITE IMPORT STARTED from {path}")
    _import_sqlite(conn, path)
    cur.execute(
        "INSERT INTO bot_meta (key, value) VALUES ('sqlite_import_done', '1') "
        "ON CONFLICT (key) DO NOTHING"
    )
    conn.commit()
    print("SQLITE IMPORT DONE")


def _widen_columns(conn):
    """Older tables in Neon may use 32-bit INTEGER/REAL; Telegram IDs need BIGINT."""
    raw = conn._raw.cursor()
    raw.execute(
        "SELECT table_name, column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = current_schema() "
        "AND data_type IN ('integer', 'smallint', 'real') "
        "AND table_name IN (SELECT table_name FROM information_schema.tables "
        "WHERE table_schema = current_schema() AND table_type = 'BASE TABLE') "
        "AND table_name <> 'playing_with_neon'"
    )
    cols = raw.fetchall()
    for table, column, dtype in cols:
        new_type = "DOUBLE PRECISION" if dtype == "real" else "BIGINT"
        try:
            raw.execute(f'ALTER TABLE "{table}" ALTER COLUMN "{column}" TYPE {new_type}')
            conn.commit()
            print(f"WIDENED {table}.{column} -> {new_type}")
        except Exception as e:
            conn.rollback()
            print(f"WIDEN FAILED {table}.{column}: {e}")


def connect_db(dsn=None):
    dsn = dsn or os.getenv("DATABASE_URL")
    if not dsn:
        raise RuntimeError(
            "DATABASE_URL set nahi hai. Render > Environment me Neon ki connection string daalo."
        )
    # SQLAlchemy-style prefixes are not valid for psycopg2.
    dsn = dsn.replace("postgresql+asyncpg://", "postgresql://").replace("postgres://", "postgresql://", 1)
    # channel_binding is not needed and can break some drivers.
    dsn = dsn.replace("?channel_binding=require&", "?").replace("?channel_binding=prefer&", "?")
    dsn = re.sub(r"[&?]channel_binding=\w+", "", dsn)

    conn = _Connection(dsn)
    raw = conn._raw.cursor()
    for stmt in _CORE_SCHEMA:
        raw.execute(stmt)
    conn.commit()
    _widen_columns(conn)
    try:
        _maybe_migrate(conn)
    except Exception as e:
        import traceback
        conn.rollback()
        print("SQLITE IMPORT FAILED (bot will still start):", e)
        traceback.print_exc()
    return conn

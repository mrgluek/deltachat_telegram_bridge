import os
import re
import sqlite3
import threading
import time
from typing import Optional

DB_PATH = os.getenv("DB_PATH", "bridge.db")
_lock = threading.Lock()
_shared_conn: Optional[sqlite3.Connection] = None
_shared_db_path: Optional[str] = None

class _SharedConnectionProxy:
    """Proxy wrapping the shared sqlite3 connection so conn.close() is a no-op."""
    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn

    def close(self):
        # Do not close underlying shared connection
        pass

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def __setattr__(self, name, value):
        if name == "_conn":
            super().__setattr__(name, value)
        else:
            setattr(self._conn, name, value)

def _connect() -> _SharedConnectionProxy:
    global _shared_conn, _shared_db_path
    if _shared_conn is not None:
        if _shared_db_path != DB_PATH or (DB_PATH != ":memory:" and not os.path.exists(DB_PATH)):
            try:
                _shared_conn.close()
            except Exception:
                pass
            _shared_conn = None

    if _shared_conn is None:
        conn = sqlite3.connect(DB_PATH, timeout=5.0, check_same_thread=False)
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA busy_timeout = 5000")
        _shared_conn = conn
        _shared_db_path = DB_PATH
    return _SharedConnectionProxy(_shared_conn)

def close_db():
    """Explicitly close the shared database connection (for tests or clean shutdown)."""
    global _shared_conn, _shared_db_path
    with _lock:
        if _shared_conn is not None:
            try:
                _shared_conn.close()
            except Exception:
                pass
            _shared_conn = None
            _shared_db_path = None

def init_db():
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS bridges (
                    dc_chat_id INTEGER,
                    tg_chat_id INTEGER,
                    reactions_count INTEGER DEFAULT 0,
                    created_by_tg_id INTEGER,
                    created_at INTEGER DEFAULT (strftime('%s','now')),
                    PRIMARY KEY (dc_chat_id, tg_chat_id)
                )
            ''')
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS config (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
            ''')
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS message_map (
                    dc_msg_id INTEGER,
                    dc_chat_id INTEGER,
                    tg_msg_id INTEGER,
                    tg_chat_id INTEGER,
                    content_hash TEXT,
                    created_at INTEGER DEFAULT 0,
                    PRIMARY KEY (dc_msg_id, dc_chat_id, tg_msg_id, tg_chat_id)
                )
            ''')
            # Migration: ensure message_map composite primary key includes tg_msg_id
            cursor.execute("SAVEPOINT migrate_message_map")
            try:
                columns = cursor.execute("PRAGMA table_info(message_map)").fetchall()
                pk_cols = [c[1] for c in columns if c[5] > 0]
                if pk_cols and 'tg_msg_id' not in pk_cols:
                    old_columns = {c[1] for c in columns}
                    cursor.execute("ALTER TABLE message_map RENAME TO message_map_old")
                    cursor.execute('''
                        CREATE TABLE message_map (
                            dc_msg_id INTEGER,
                            dc_chat_id INTEGER,
                            tg_msg_id INTEGER,
                            tg_chat_id INTEGER,
                            content_hash TEXT,
                            created_at INTEGER DEFAULT 0,
                            PRIMARY KEY (dc_msg_id, dc_chat_id, tg_msg_id, tg_chat_id)
                        )
                    ''')
                    names = ['dc_msg_id', 'dc_chat_id', 'tg_msg_id', 'tg_chat_id', 'content_hash', 'created_at']
                    values = [name if name in old_columns else ('0' if name == 'created_at' else 'NULL') for name in names]
                    cursor.execute(
                        f"INSERT INTO message_map ({', '.join(names)}) "
                        f"SELECT {', '.join(values)} FROM message_map_old"
                    )
                    cursor.execute("DROP TABLE message_map_old")
                cursor.execute("RELEASE SAVEPOINT migrate_message_map")
            except Exception as e:
                cursor.execute("ROLLBACK TO SAVEPOINT migrate_message_map")
                cursor.execute("RELEASE SAVEPOINT migrate_message_map")
                raise RuntimeError("Failed to migrate message_map; original mappings preserved") from e
            # Clean up old mappings (keep last 10000)
            cursor.execute('''
                DELETE FROM message_map WHERE rowid NOT IN (
                    SELECT rowid FROM message_map ORDER BY rowid DESC LIMIT 10000
                )
            ''')
            # Migration: add created_at to message_map if missing
            try:
                col_names = [c[1] for c in cursor.execute("PRAGMA table_info(message_map)").fetchall()]
                if 'created_at' not in col_names:
                    cursor.execute("ALTER TABLE message_map ADD COLUMN created_at INTEGER DEFAULT 0")
            except Exception:
                pass
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS polls (
                    poll_id TEXT PRIMARY KEY,
                    tg_chat_id INTEGER,
                    dc_chat_id INTEGER,
                    created_at INTEGER DEFAULT 0
                )
            ''')
            # Migration: polls get an age so old ones can be pruned (existing rows start aging now)
            try:
                if 'created_at' not in [c[1] for c in cursor.execute("PRAGMA table_info(polls)").fetchall()]:
                    cursor.execute("ALTER TABLE polls ADD COLUMN created_at INTEGER DEFAULT 0")
                    cursor.execute("UPDATE polls SET created_at = ?", (int(time.time()),))
            except Exception:
                pass
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_tg_msg ON message_map (tg_msg_id, tg_chat_id)')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_dc_msg ON message_map (dc_msg_id, dc_chat_id)')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_dc_chat ON message_map (dc_chat_id)')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_tg_chat ON message_map (tg_chat_id)')
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS channels (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tg_channel_username TEXT UNIQUE,
                    tg_channel_id INTEGER UNIQUE,
                    dc_chat_id INTEGER NOT NULL,
                    invite_link TEXT,
                    reactions_count INTEGER DEFAULT 0,
                    created_at INTEGER DEFAULT (strftime(\'%s\',\'now\')),
                    created_by_tg_id INTEGER,
                    last_msg_id INTEGER DEFAULT 0,
                    tg_participants_count INTEGER DEFAULT 0
                )
            ''')
            # Migrate old channels table: allow NULL username and add UNIQUE on tg_channel_id
            try:
                col_info = cursor.execute("PRAGMA table_info(channels)").fetchall()
                for col in col_info:
                    # col = (cid, name, type, notnull, default_value, pk)
                    if col[1] == 'tg_channel_username' and col[3] == 1:  # notnull == 1
                        cursor.execute("ALTER TABLE channels RENAME TO channels_old")
                        cursor.execute('''
                            CREATE TABLE channels (
                                id INTEGER PRIMARY KEY AUTOINCREMENT,
                                tg_channel_username TEXT UNIQUE,
                                tg_channel_id INTEGER UNIQUE,
                                dc_chat_id INTEGER NOT NULL,
                                invite_link TEXT,
                                created_at INTEGER DEFAULT (strftime(\'%s\',\'now\'))
                            )
                        ''')
                        cursor.execute('''
                            INSERT INTO channels (id, tg_channel_username, tg_channel_id, dc_chat_id, invite_link, created_at)
                            SELECT id, tg_channel_username, tg_channel_id, dc_chat_id, invite_link, created_at
                            FROM channels_old
                        ''')
                        cursor.execute("DROP TABLE channels_old")
                        break
            except Exception:
                pass
            # Hourly Delta Chat send statistics for capacity planning (/status).
            # Kept separately from message_map, which is trimmed to 10000 rows.
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS send_stats_hourly (
                    hour_ts INTEGER PRIMARY KEY,
                    group_sent INTEGER DEFAULT 0,
                    channel_sent INTEGER DEFAULT 0,
                    rate_wait_sec REAL DEFAULT 0,
                    outbox_wait_sec REAL DEFAULT 0,
                    max_backlog INTEGER DEFAULT 0
                )
            ''')
            # Admins table
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS admins (
                    tg_user_id INTEGER PRIMARY KEY,
                    created_at INTEGER DEFAULT (strftime(\'%s\',\'now\'))
                )
            ''')
            # Delta Chat sub-admins (identified by key fingerprint)
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS dc_subadmins (
                    fingerprint TEXT PRIMARY KEY,
                    email TEXT NOT NULL,
                    created_at INTEGER DEFAULT (strftime(\'%s\',\'now\'))
                )
            ''')
            # Delta Chat senders (bots) whose messages are not relayed to Telegram (by key fingerprint)
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS dc_filtered_bots (
                    fingerprint TEXT PRIMARY KEY,
                    email TEXT DEFAULT '',
                    name TEXT DEFAULT '',
                    created_at INTEGER DEFAULT (strftime(\'%s\',\'now\'))
                )
            ''')
            # Migration: sub-admin display name; channel creator key
            try:
                col_names = [c[1] for c in cursor.execute("PRAGMA table_info(dc_subadmins)").fetchall()]
                if 'name' not in col_names:
                    cursor.execute("ALTER TABLE dc_subadmins ADD COLUMN name TEXT DEFAULT ''")
                col_names = [c[1] for c in cursor.execute("PRAGMA table_info(channels)").fetchall()]
                if 'created_by_dc_fp' not in col_names:
                    cursor.execute("ALTER TABLE channels ADD COLUMN created_by_dc_fp TEXT")
            except Exception:
                pass
            # Migration: add created_by_dc_fp to bridges
            try:
                col_names = [c[1] for c in cursor.execute("PRAGMA table_info(bridges)").fetchall()]
                if 'created_by_dc_fp' not in col_names:
                    cursor.execute("ALTER TABLE bridges ADD COLUMN created_by_dc_fp TEXT")
            except Exception:
                pass
            # Migration: add created_by_tg_id to bridges
            try:
                col_names = [c[1] for c in cursor.execute("PRAGMA table_info(bridges)").fetchall()]
                if 'created_by_tg_id' not in col_names:
                    cursor.execute("ALTER TABLE bridges ADD COLUMN created_by_tg_id INTEGER")
            except Exception:
                pass
            # Migration: add created_by_tg_id to channels
            try:
                col_names = [c[1] for c in cursor.execute("PRAGMA table_info(channels)").fetchall()]
                if 'created_by_tg_id' not in col_names:
                    cursor.execute("ALTER TABLE channels ADD COLUMN created_by_tg_id INTEGER")
            except Exception:
                pass
            # Migration: add last_msg_id to channels
            try:
                col_names = [c[1] for c in cursor.execute("PRAGMA table_info(channels)").fetchall()]
                if 'last_msg_id' not in col_names:
                    cursor.execute("ALTER TABLE channels ADD COLUMN last_msg_id INTEGER DEFAULT 0")
            except Exception:
                pass
            # Migration: add tg_participants_count to channels
            try:
                col_names = [c[1] for c in cursor.execute("PRAGMA table_info(channels)").fetchall()]
                if 'tg_participants_count' not in col_names:
                    cursor.execute("ALTER TABLE channels ADD COLUMN tg_participants_count INTEGER DEFAULT 0")
            except Exception:
                pass
            # Migration: add reactions_count to bridges
            try:
                col_names = [c[1] for c in cursor.execute("PRAGMA table_info(bridges)").fetchall()]
                if 'reactions_count' not in col_names:
                    cursor.execute("ALTER TABLE bridges ADD COLUMN reactions_count INTEGER DEFAULT 0")
            except Exception:
                pass
            # Migration: add created_at to bridges
            try:
                col_names = [c[1] for c in cursor.execute("PRAGMA table_info(bridges)").fetchall()]
                if 'created_at' not in col_names:
                    # SQLite forbids non-constant defaults in ADD COLUMN, so backfill separately
                    cursor.execute("ALTER TABLE bridges ADD COLUMN created_at INTEGER DEFAULT 0")
                    cursor.execute("UPDATE bridges SET created_at = strftime(\'%s\',\'now\')")
            except Exception:
                pass
            # Migration: add content_hash to message_map
            try:
                col_names = [c[1] for c in cursor.execute("PRAGMA table_info(message_map)").fetchall()]
                if 'content_hash' not in col_names:
                    cursor.execute("ALTER TABLE message_map ADD COLUMN content_hash TEXT")
            except Exception:
                pass
            # Migration: which side a mapped message was written on (1: Delta Chat). Rows from before
            # the column count as written in Telegram.
            if 'from_dc' not in [c[1] for c in cursor.execute("PRAGMA table_info(message_map)").fetchall()]:
                cursor.execute("ALTER TABLE message_map ADD COLUMN from_dc INTEGER DEFAULT 0")

            # Transport statistics
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS transport_stats (
                    addr TEXT PRIMARY KEY,
                    msgs_sent INTEGER DEFAULT 0,
                    msgs_received INTEGER DEFAULT 0,
                    last_sent_at INTEGER,
                    last_received_at INTEGER
                )
            ''')

            # Message content filters
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS message_filters (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    pattern TEXT UNIQUE NOT NULL,
                    created_at INTEGER DEFAULT (strftime(\'%s\',\'now\'))
                )
            ''')

            # Processed media groups / albums tracking (for reliable deduplication across restarts and edit events)
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS processed_media_groups (
                    group_id TEXT PRIMARY KEY,
                    tg_channel_id INTEGER,
                    dc_msg_id INTEGER,
                    created_at INTEGER DEFAULT (strftime(\'%s\',\'now\'))
                )
            ''')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_pmg_created ON processed_media_groups (created_at)')

            # Telegram post cache (for direct t.me link previews)
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS telegram_post_cache (
                    cache_key TEXT PRIMARY KEY,
                    post_type TEXT NOT NULL,
                    text TEXT,
                    file_path TEXT,
                    created_at INTEGER NOT NULL
                )
            ''')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_tg_post_cache_created ON telegram_post_cache (created_at)')

            # DC messages of bridged chats whose large attachment is being downloaded before the relay
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS pending_downloads (
                    dc_msg_id INTEGER PRIMARY KEY,
                    dc_chat_id INTEGER NOT NULL,
                    created_at INTEGER NOT NULL
                )
            ''')

            conn.commit()
        finally:
            conn.close()
        try:
            os.chmod(DB_PATH, 0o600)
        except Exception:
            pass

def set_config(key: str, value: str):
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("INSERT OR REPLACE INTO config (key, value) VALUES (?, ?)", (key, str(value) if value is not None else None))
            conn.commit()
        finally:
            conn.close()

def get_config(key: str) -> str | None:
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT value FROM config WHERE key = ?", (key,))
            row = cursor.fetchone()
            return row[0] if row else None
        finally:
            conn.close()

def get_rich_mode() -> str:
    """Get rich mode configuration ('webxdc', 'split', 'both', 'off'). Default is 'webxdc'."""
    val = get_config("rich_mode")
    if val in ("webxdc", "split", "both", "off"):
        return val
    return "webxdc"

def set_rich_mode(mode: str) -> bool:
    """Set rich mode configuration."""
    if mode in ("webxdc", "split", "both", "off"):
        set_config("rich_mode", mode)
        return True
    return False

def get_cached_tg_post(cache_key: str, max_age_seconds: int = 86400) -> Optional[dict]:
    """Retrieve cached telegram post by cache_key (e.g. 'channel/123') if not expired."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            now = int(time.time())
            min_time = now - max_age_seconds
            cursor.execute(
                "SELECT cache_key, post_type, text, file_path, created_at FROM telegram_post_cache WHERE cache_key = ? AND created_at >= ?",
                (cache_key.lower(), min_time)
            )
            row = cursor.fetchone()
            if not row:
                return None
            
            file_path = row[3]
            # If post expects a file, ensure the file still exists on disk
            if file_path and not os.path.exists(file_path):
                return None
            
            return {
                "cache_key": row[0],
                "post_type": row[1],
                "text": row[2],
                "file_path": file_path,
                "created_at": row[4]
            }
        finally:
            conn.close()

def add_cached_tg_post(cache_key: str, post_type: str, text: str, file_path: Optional[str] = None):
    """Store telegram post into cache."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            now = int(time.time())
            cursor.execute(
                "INSERT OR REPLACE INTO telegram_post_cache (cache_key, post_type, text, file_path, created_at) VALUES (?, ?, ?, ?, ?)",
                (cache_key.lower(), post_type, text, file_path, now)
            )
            conn.commit()
        finally:
            conn.close()

def clear_tg_post_cache():
    """Delete every telegram post cache entry (the caller removes the files)."""
    with _lock:
        conn = _connect()
        try:
            conn.cursor().execute("DELETE FROM telegram_post_cache")
            conn.commit()
        finally:
            conn.close()

def clear_expired_tg_post_cache(max_age_seconds: int = 86400):
    """Delete expired telegram post cache entries and delete orphan cached files."""
    with _lock:
        conn = _connect()
        try:
            now = int(time.time())
            min_time = now - max_age_seconds
            cursor = conn.cursor()
            cursor.execute(
                "SELECT file_path FROM telegram_post_cache WHERE created_at <= ? AND file_path IS NOT NULL",
                (min_time,)
            )
            for row in cursor.fetchall():
                fpath = row[0]
                if fpath and os.path.exists(fpath):
                    try:
                        os.unlink(fpath)
                    except Exception:
                        pass
            cursor.execute("DELETE FROM telegram_post_cache WHERE created_at <= ?", (min_time,))
            conn.commit()
        finally:
            conn.close()

def add_bridge(dc_chat_id: int, tg_chat_id: int, created_by_tg_id: int | None = None, created_by_dc_fp: str | None = None):
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("INSERT INTO bridges (dc_chat_id, tg_chat_id, created_by_tg_id, created_by_dc_fp, reactions_count, created_at) VALUES (?, ?, ?, ?, 0, strftime(\'%s\',\'now\'))", (dc_chat_id, tg_chat_id, created_by_tg_id, _norm_fp(created_by_dc_fp) if created_by_dc_fp else None))
            conn.commit()
            return True
        except sqlite3.IntegrityError:
            return False
        finally:
            conn.close()

def remove_bridge(dc_chat_id: int) -> list[int]:
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT tg_chat_id FROM bridges WHERE dc_chat_id = ?", (dc_chat_id,))
            tg_chat_ids = [row[0] for row in cursor.fetchall()]
            cursor.execute("DELETE FROM bridges WHERE dc_chat_id = ?", (dc_chat_id,))
            cursor.execute("DELETE FROM message_map WHERE dc_chat_id = ?", (dc_chat_id,))
            conn.commit()
            return tg_chat_ids
        finally:
            conn.close()

def remove_bridge_by_tg(tg_chat_id: int):
    """Remove all bridges for a given TG chat ID."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM bridges WHERE tg_chat_id = ?", (tg_chat_id,))
            deleted = cursor.rowcount > 0
            cursor.execute("DELETE FROM message_map WHERE tg_chat_id = ?", (tg_chat_id,))
            conn.commit()
            return deleted
        finally:
            conn.close()

def remove_bridge_pair(dc_chat_id: int, tg_chat_id: int) -> bool:
    """Remove a specific bridge pair and its message mappings."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM bridges WHERE dc_chat_id = ? AND tg_chat_id = ?", (dc_chat_id, tg_chat_id))
            deleted = cursor.rowcount > 0
            cursor.execute("DELETE FROM message_map WHERE dc_chat_id = ? AND tg_chat_id = ?", (dc_chat_id, tg_chat_id))
            conn.commit()
            return deleted
        finally:
            conn.close()

def add_pending_download(dc_msg_id: int, dc_chat_id: int):
    with _lock:
        conn = _connect()
        try:
            conn.cursor().execute(
                "INSERT OR REPLACE INTO pending_downloads (dc_msg_id, dc_chat_id, created_at) VALUES (?, ?, ?)",
                (dc_msg_id, dc_chat_id, int(time.time())))
            conn.commit()
        finally:
            conn.close()

def is_pending_download(dc_msg_id: int) -> bool:
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT 1 FROM pending_downloads WHERE dc_msg_id = ?", (dc_msg_id,))
            return cursor.fetchone() is not None
        finally:
            conn.close()

def pop_pending_download(dc_msg_id: int) -> bool:
    """Removes the entry; True only for the one caller that removed it (so a message is relayed once)."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM pending_downloads WHERE dc_msg_id = ?", (dc_msg_id,))
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()

def get_pending_downloads() -> list[tuple[int, int, int]]:
    """(dc_msg_id, dc_chat_id, created_at) of all messages still waiting for their attachment."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT dc_msg_id, dc_chat_id, created_at FROM pending_downloads")
            return cursor.fetchall()
        finally:
            conn.close()

def get_tg_chats(dc_chat_id: int) -> list[int]:
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT tg_chat_id FROM bridges WHERE dc_chat_id = ?", (dc_chat_id,))
            rows = cursor.fetchall()
            return [row[0] for row in rows]
        finally:
            conn.close()

def count_bridges_for_tg(tg_chat_id: int) -> int:
    """Return the total number of bridges (group or channel) for a given TG ID."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM bridges WHERE tg_chat_id = ?", (tg_chat_id,))
            count = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM channels WHERE tg_channel_id = ?", (tg_chat_id,))
            count += cursor.fetchone()[0]
            return count
        finally:
            conn.close()

def get_dc_chats(tg_chat_id: int) -> list[int]:
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT dc_chat_id FROM bridges WHERE tg_chat_id = ?", (tg_chat_id,))
            rows = cursor.fetchall()
            return [row[0] for row in rows]
        finally:
            conn.close()

def _normalize_tg_id_variants(val: int | str) -> tuple[int, int]:
    """Return (id_with_prefix, id_without_prefix) for a Telegram channel/chat ID."""
    try:
        n = int(val)
        s = str(n)
        if s.startswith("-100"):
            clean = s[4:]
            return int(f"-100{clean}"), int(clean)
        elif n < 0:
            return n, n
        else:
            clean = s
            if clean.startswith("100") and len(clean) > 10:
                clean = clean[3:]
            return int(f"-100{clean}"), int(clean)
    except (ValueError, TypeError):
        return 0, 0

def save_message_map(dc_msg_id: int, dc_chat_id: int, tg_msg_id: int, tg_chat_id: int, content_hash: str | None = None,
                     from_dc: bool = False):
    """Save a mapping between a DC message and a TG message.

    from_dc: the message was written in Delta Chat (the Telegram one is the bot's copy). Saving the
    same mapping again (an edit) keeps the mark."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT OR REPLACE INTO message_map (dc_msg_id, dc_chat_id, tg_msg_id, tg_chat_id, content_hash, created_at, from_dc) "
                "VALUES (?, ?, ?, ?, ?, ?, MAX(?, COALESCE((SELECT from_dc FROM message_map "
                "WHERE dc_msg_id = ? AND dc_chat_id = ? AND tg_msg_id = ? AND tg_chat_id = ?), 0)))",
                (dc_msg_id, dc_chat_id, tg_msg_id, tg_chat_id, content_hash, int(time.time()), int(from_dc),
                 dc_msg_id, dc_chat_id, tg_msg_id, tg_chat_id)
            )
            conn.commit()
        except Exception as e:
            print(f"Error saving message map (dc={dc_msg_id}, tg={tg_msg_id}, tg_chat={tg_chat_id}): {e}")
        finally:
            conn.close()

def get_dc_msgs_by_tg_msg_id(tg_msg_id: int, tg_chat_id: int) -> list[tuple[int, int]]:
    """Return all (dc_msg_id, dc_chat_id) pairs for a given TG message (across all DC chats)."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            v1, v2 = _normalize_tg_id_variants(tg_chat_id)
            cursor.execute(
                "SELECT dc_msg_id, dc_chat_id FROM message_map WHERE tg_msg_id = ? AND tg_chat_id IN (?, ?)",
                (tg_msg_id, v1, v2)
            )
            rows = cursor.fetchall()
            return rows
        finally:
            conn.close()

def delete_message_map_entry_by_dc(dc_msg_id: int, dc_chat_id: int | None = None) -> None:
    """Remove a message map entry by DC message ID."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            if dc_chat_id is not None:
                cursor.execute("DELETE FROM message_map WHERE dc_msg_id = ? AND dc_chat_id = ?", (dc_msg_id, dc_chat_id))
            else:
                cursor.execute("DELETE FROM message_map WHERE dc_msg_id = ?", (dc_msg_id,))
            conn.commit()
        finally:
            conn.close()

def delete_message_map_entry_by_tg(tg_msg_id: int, tg_chat_id: int | None = None) -> None:
    """Remove message map entries by TG message ID."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            if tg_chat_id is not None:
                v1, v2 = _normalize_tg_id_variants(tg_chat_id)
                cursor.execute("DELETE FROM message_map WHERE tg_msg_id = ? AND tg_chat_id IN (?, ?)", (tg_msg_id, v1, v2))
            else:
                cursor.execute("DELETE FROM message_map WHERE tg_msg_id = ?", (tg_msg_id,))
            conn.commit()
        finally:
            conn.close()

def get_tg_msg_id(dc_msg_id: int, dc_chat_id: int, tg_chat_id: int) -> int | None:
    """Look up the TG message ID for a given DC message."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            v1, v2 = _normalize_tg_id_variants(tg_chat_id)
            cursor.execute(
                "SELECT tg_msg_id FROM message_map WHERE dc_msg_id = ? AND dc_chat_id = ? AND tg_chat_id IN (?, ?)",
                (dc_msg_id, dc_chat_id, v1, v2)
            )
            row = cursor.fetchone()
            return row[0] if row else None
        finally:
            conn.close()

def get_tg_mappings_by_dc_msg_id(dc_msg_id: int) -> list[tuple]:
    """Look up all (tg_msg_id, tg_chat_id, dc_chat_id, created_at) mappings for a given DC message."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT tg_msg_id, tg_chat_id, dc_chat_id, created_at, from_dc FROM message_map WHERE dc_msg_id = ?",
                (dc_msg_id,)
            )
            rows = cursor.fetchall()
            return rows
        finally:
            conn.close()

def get_tg_mappings_with_hash_by_dc_msg_id(dc_msg_id: int) -> list[tuple]:
    """Look up all (tg_msg_id, tg_chat_id, dc_chat_id, created_at, content_hash) mappings for a given DC message."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT tg_msg_id, tg_chat_id, dc_chat_id, created_at, content_hash FROM message_map WHERE dc_msg_id = ?",
                (dc_msg_id,)
            )
            rows = cursor.fetchall()
            return rows
        finally:
            conn.close()

def get_dc_msg_id(tg_msg_id: int, tg_chat_id: int, dc_chat_id: int) -> int | None:
    """Look up the DC message ID for a given TG message."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            v1, v2 = _normalize_tg_id_variants(tg_chat_id)
            cursor.execute(
                "SELECT dc_msg_id FROM message_map WHERE tg_msg_id = ? AND tg_chat_id IN (?, ?) AND dc_chat_id = ?",
                (tg_msg_id, v1, v2, dc_chat_id)
            )
            row = cursor.fetchone()
            return row[0] if row else None
        finally:
            conn.close()

def get_message_content_hash(tg_msg_id: int, tg_chat_id: int, dc_chat_id: int) -> str | None:
    """Look up the stored content hash for a TG message."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            v1, v2 = _normalize_tg_id_variants(tg_chat_id)
            cursor.execute(
                "SELECT content_hash FROM message_map WHERE tg_msg_id = ? AND tg_chat_id IN (?, ?) AND dc_chat_id = ?",
                (tg_msg_id, v1, v2, dc_chat_id)
            )
            row = cursor.fetchone()
            return row[0] if row else None
        finally:
            conn.close()

def save_poll_context(poll_id: str, tg_chat_id: int, dc_chat_id: int):
    """Save context for a telegram poll so we know where to send updates."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT OR REPLACE INTO polls (poll_id, tg_chat_id, dc_chat_id, created_at) VALUES (?, ?, ?, ?)",
                (poll_id, tg_chat_id, dc_chat_id, int(time.time()))
            )
            conn.commit()
        except Exception:
            pass
        finally:
            conn.close()

def get_poll_context(poll_id: str) -> tuple[int, int] | None:
    """Retrieve chat IDs associated with a poll."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT tg_chat_id, dc_chat_id FROM polls WHERE poll_id = ?",
                (poll_id,)
            )
            row = cursor.fetchone()
            return row if row else None
        finally:
            conn.close()

def update_bridge_tg_chat_id(old_tg_id: int, new_tg_id: int):
    """Update all references when a TG group migrates to a supergroup."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("UPDATE bridges SET tg_chat_id = ? WHERE tg_chat_id = ?", (new_tg_id, old_tg_id))
            cursor.execute("UPDATE message_map SET tg_chat_id = ? WHERE tg_chat_id = ?", (new_tg_id, old_tg_id))
            cursor.execute("UPDATE polls SET tg_chat_id = ? WHERE tg_chat_id = ?", (new_tg_id, old_tg_id))
            conn.commit()
            print(f"Database updated for migration: {old_tg_id} -> {new_tg_id}")
        except Exception as e:
            conn.rollback()
            print(f"Error updating database for migration: {e}")
        finally:
            conn.close()

def get_all_bridges() -> list[tuple]:
    """Return all bridge info as (dc_chat_id, tg_chat_id, reactions_count)."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT dc_chat_id, tg_chat_id, reactions_count FROM bridges")
            rows = cursor.fetchall()
            return rows
        finally:
            conn.close()

def get_bridge_message_counts() -> dict:
    """Relayed message counts of all bridge pairs in one query: {(dc_chat_id, tg_chat_id): count}."""
    with _lock:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT dc_chat_id, tg_chat_id, COUNT(*) FROM message_map GROUP BY dc_chat_id, tg_chat_id"
            ).fetchall()
            return {(r[0], r[1]): r[2] for r in rows}
        finally:
            conn.close()


def get_bridge_message_count(dc_chat_id: int, tg_chat_id: int) -> int:
    """Return the number of relayed messages for a specific bridge pair."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT COUNT(*) FROM message_map WHERE dc_chat_id = ? AND tg_chat_id = ?",
                (dc_chat_id, tg_chat_id)
            )
            row = cursor.fetchone()
            return row[0] if row else 0
        finally:
            conn.close()

def cleanup_old_messages(limit=10000):
    """Run this periodically to prevent DB bloat."""
    cleanup_old_records(limit=limit)
    prune_send_stats()


SEND_STATS_RETENTION_DAYS = 30


def record_send_stats(group_sent: int, channel_sent: int, rate_wait_sec: float, outbox_wait_sec: float, backlog: int, now: float | None = None):
    """Add send counters to the current hour's row (backlog keeps the hour's maximum)."""
    hour_ts = int((now if now is not None else time.time()) // 3600 * 3600)
    with _lock:
        conn = _connect()
        try:
            conn.execute(
                """INSERT INTO send_stats_hourly (hour_ts, group_sent, channel_sent, rate_wait_sec, outbox_wait_sec, max_backlog)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(hour_ts) DO UPDATE SET
                       group_sent = group_sent + excluded.group_sent,
                       channel_sent = channel_sent + excluded.channel_sent,
                       rate_wait_sec = rate_wait_sec + excluded.rate_wait_sec,
                       outbox_wait_sec = outbox_wait_sec + excluded.outbox_wait_sec,
                       max_backlog = MAX(max_backlog, excluded.max_backlog)""",
                (hour_ts, group_sent, channel_sent, rate_wait_sec, outbox_wait_sec, backlog)
            )
            conn.commit()
        finally:
            conn.close()


def get_send_stats(since_ts: float) -> list[dict]:
    """Hourly send statistics since since_ts, oldest first."""
    with _lock:
        conn = _connect()
        try:
            cur = conn.execute(
                "SELECT hour_ts, group_sent, channel_sent, rate_wait_sec, outbox_wait_sec, max_backlog "
                "FROM send_stats_hourly WHERE hour_ts >= ? ORDER BY hour_ts",
                (int(since_ts // 3600 * 3600),)
            )
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]
        finally:
            conn.close()


def get_top_dc_chats_by_volume(since_ts: float, limit: int = 5) -> list[tuple[int, int]]:
    """(dc_chat_id, messages) with the most relayed messages since since_ts."""
    with _lock:
        conn = _connect()
        try:
            return [tuple(r) for r in conn.execute(
                """SELECT dc_chat_id, COUNT(DISTINCT dc_msg_id) AS n FROM message_map
                   WHERE created_at >= ? GROUP BY dc_chat_id ORDER BY n DESC LIMIT ?""",
                (int(since_ts), limit)
            ).fetchall()]
        finally:
            conn.close()


def get_relayed_message_count(since_ts: float) -> int:
    """Distinct relayed DC messages since since_ts (from message_map)."""
    with _lock:
        conn = _connect()
        try:
            return conn.execute(
                "SELECT COUNT(*) FROM (SELECT DISTINCT dc_msg_id, dc_chat_id FROM message_map WHERE created_at >= ?)",
                (int(since_ts),)
            ).fetchone()[0]
        finally:
            conn.close()


def prune_send_stats():
    cutoff = int(time.time()) - SEND_STATS_RETENTION_DAYS * 86400
    with _lock:
        conn = _connect()
        try:
            conn.execute("DELETE FROM send_stats_hourly WHERE hour_ts < ?", (cutoff,))
            conn.commit()
        finally:
            conn.close()

def increment_bridge_reaction_count(dc_chat_id: int, tg_chat_id: int):
    """Increment the reaction counter for a specific bridge."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE bridges SET reactions_count = reactions_count + 1 WHERE dc_chat_id = ? AND tg_chat_id = ?",
                (dc_chat_id, tg_chat_id)
            )
            conn.commit()
        finally:
            conn.close()

def increment_channel_reaction_count(tg_channel_id: int):
    """Increment the reaction counter for a specific channel."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            v1, v2 = _normalize_tg_id_variants(tg_channel_id)
            cursor.execute(
                "UPDATE channels SET reactions_count = reactions_count + 1 WHERE tg_channel_id IN (?, ?)",
                (v1, v2)
            )
            conn.commit()
        finally:
            conn.close()

def get_bridge_reaction_count(dc_chat_id: int, tg_chat_id: int) -> int:
    """Return the reaction count for a specific bridge."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT reactions_count FROM bridges WHERE dc_chat_id = ? AND tg_chat_id = ?",
                (dc_chat_id, tg_chat_id)
            )
            row = cursor.fetchone()
            return row[0] if row else 0
        finally:
            conn.close()

def get_channel_reaction_count(tg_channel_id: int) -> int:
    """Return the reaction count for a specific channel."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            v1, v2 = _normalize_tg_id_variants(tg_channel_id)
            cursor.execute(
                "SELECT reactions_count FROM channels WHERE tg_channel_id IN (?, ?)",
                (v1, v2)
            )
            row = cursor.fetchone()
            return row[0] if row else 0
        finally:
            conn.close()

def add_channel(tg_username: str, dc_chat_id: int, invite_link: str | None = None, created_by_tg_id: int | None = None) -> int | None:
    """Add a TG channel -> DC broadcast mapping by username. Returns the row id."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO channels (tg_channel_username, dc_chat_id, invite_link, created_by_tg_id, reactions_count) VALUES (?, ?, ?, ?, 0)",
                (tg_username.lower(), dc_chat_id, invite_link, created_by_tg_id)
            )
            conn.commit()
            return cursor.lastrowid
        except sqlite3.IntegrityError:
            return None
        finally:
            conn.close()

def add_channel_by_id(tg_channel_id: int, dc_chat_id: int, invite_link: str | None = None, username: str | None = None, created_by_tg_id: int | None = None, created_by_dc_fp: str | None = None) -> int | None:
    """Add a TG channel -> DC broadcast mapping by numeric ID (for private channels). Returns the row id."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO channels (tg_channel_username, tg_channel_id, dc_chat_id, invite_link, created_by_tg_id, created_by_dc_fp, reactions_count) VALUES (?, ?, ?, ?, ?, ?, 0)",
                (username.lower() if username else None, tg_channel_id, dc_chat_id, invite_link, created_by_tg_id, _norm_fp(created_by_dc_fp) if created_by_dc_fp else None)
            )
            conn.commit()
            return cursor.lastrowid
        except sqlite3.IntegrityError:
            return None
        finally:
            conn.close()

def get_channel_by_id(channel_id: int) -> dict | None:
    """Get a channel row by its autoincrement id."""
    with _lock:
        conn = _connect()
        try:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM channels WHERE id = ?", (channel_id,))
            row = cursor.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

def get_channel_by_tg_username(username: str) -> dict | None:
    """Get a channel row by TG username."""
    with _lock:
        conn = _connect()
        try:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM channels WHERE tg_channel_username = ?", (username.lower(),))
            row = cursor.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

def get_unresolved_channel_by_username(username: str) -> dict | None:
    """The channel row added by this @username whose numeric ID is not known yet, if any. Only such a
    row is matched by name; once the ID is stored, posts are matched by the ID."""
    ch = get_channel_by_tg_username(username)
    return ch if ch and not ch.get('tg_channel_id') else None

def sync_channel_username(tg_channel_id: int, username: str | None) -> bool:
    """Make the stored @username of the channel with this numeric ID match Telegram (None: it has
    none). A name another channel row still holds is taken from that row. True if changed."""
    username = username.lower() if username else None
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            v1, v2 = _normalize_tg_id_variants(tg_channel_id)
            cursor.execute("SELECT id, tg_channel_username FROM channels WHERE tg_channel_id IN (?, ?)", (v1, v2))
            row = cursor.fetchone()
            if not row or row[1] == username:
                return False
            if username:
                cursor.execute("UPDATE channels SET tg_channel_username = NULL WHERE tg_channel_username = ? "
                               "AND id != ? AND tg_channel_id IS NOT NULL", (username, row[0]))
            cursor.execute("UPDATE OR IGNORE channels SET tg_channel_username = ? WHERE id = ?", (username, row[0]))
            changed = cursor.rowcount > 0
            conn.commit()
            return changed
        finally:
            conn.close()

def get_channel_by_tg_id(tg_channel_id: int) -> dict | None:
    """Get a channel row by TG numeric channel ID."""
    with _lock:
        conn = _connect()
        try:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            v1, v2 = _normalize_tg_id_variants(tg_channel_id)
            cursor.execute("SELECT * FROM channels WHERE tg_channel_id IN (?, ?)", (v1, v2))
            row = cursor.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

def find_channel_by_any_id(raw_id: int | str) -> dict | None:
    """Find a channel by numeric ID with or without -100 prefix, internal row ID, or username."""
    with _lock:
        conn = _connect()
        try:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            
            # 1. Try direct integer match against tg_channel_id or internal id
            try:
                val = int(raw_id)
                cursor.execute("SELECT * FROM channels WHERE tg_channel_id = ? OR id = ?", (val, val))
                row = cursor.fetchone()
                if row:
                    return dict(row)
                
                # 2. Try prefix variations (-100 prefix vs raw positive ID)
                clean_str = str(abs(val))
                if clean_str.startswith("100"):
                    clean_str = clean_str[3:]
                
                id_with_prefix = int(f"-100{clean_str}")
                id_without_prefix = int(clean_str)
                
                cursor.execute("SELECT * FROM channels WHERE tg_channel_id IN (?, ?)", (id_with_prefix, id_without_prefix))
                row = cursor.fetchone()
                if row:
                    return dict(row)
            except (ValueError, TypeError):
                pass

            # 3. Try username match
            if isinstance(raw_id, str):
                clean_name = raw_id.strip().lstrip('@').lower()
                cursor.execute("SELECT * FROM channels WHERE tg_channel_username = ?", (clean_name,))
                row = cursor.fetchone()
                if row:
                    return dict(row)

            return None
        finally:
            conn.close()

def update_channel_info(channel_id: int, participants_count: int = None, username: str = None, title: str = None):
    """Update metadata for a channel."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            if participants_count is not None:
                cursor.execute("UPDATE channels SET tg_participants_count = ? WHERE id = ?", (participants_count, channel_id))
            if username is not None:
                cursor.execute("UPDATE channels SET tg_channel_username = ? WHERE id = ?", (username.lower(), channel_id))
            conn.commit()
        finally:
            conn.close()

def get_all_channels() -> list[dict]:
    """Return all channel rows."""
    with _lock:
        conn = _connect()
        try:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM channels ORDER BY id")
            rows = cursor.fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

def remove_channel(channel_id: int) -> int | None:
    """Remove a channel by its id and return its tg_channel_id."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT dc_chat_id, tg_channel_id FROM channels WHERE id = ?", (channel_id,))
            row = cursor.fetchone()
            tg_channel_id = None
            if row:
                dc_chat_id, tg_channel_id = row
                cursor.execute("DELETE FROM message_map WHERE dc_chat_id = ?", (dc_chat_id,))
            cursor.execute("DELETE FROM channels WHERE id = ?", (channel_id,))
            conn.commit()
            return tg_channel_id
        finally:
            conn.close()

def update_channel_tg_id(username: str, tg_channel_id: int):
    """Set the numeric TG channel ID once we receive the first post."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE channels SET tg_channel_id = ? WHERE tg_channel_username = ?",
                (tg_channel_id, username.lower())
            )
            conn.commit()
        finally:
            conn.close()

def update_channel_invite_link(channel_id: int, invite_link: str):
    """Update the invite_link for a channel by its autoincrement id."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE channels SET invite_link = ? WHERE id = ?",
                (invite_link, channel_id)
            )
            conn.commit()
        finally:
            conn.close()

def get_dc_channel_chat_id(tg_channel_id: int, exact: bool = False) -> int | None:
    """Get the DC broadcast chat ID for a TG channel.

    exact: match the stored ID as it is, without the -100 form of a positive one (a positive ID in a
    live Telegram event is a user or a bot, never a channel)."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            v1, v2 = (tg_channel_id, tg_channel_id) if exact else _normalize_tg_id_variants(tg_channel_id)
            cursor.execute("SELECT dc_chat_id FROM channels WHERE tg_channel_id IN (?, ?)", (v1, v2))
            row = cursor.fetchone()
            return row[0] if row else None
        finally:
            conn.close()

def get_channel_by_dc_chat_id(dc_chat_id: int) -> dict | None:
    """Get a channel row by its Delta Chat chat ID."""
    with _lock:
        conn = _connect()
        try:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM channels WHERE dc_chat_id = ?", (dc_chat_id,))
            row = cursor.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

def get_channel_last_msg_id(tg_channel_id: int) -> int:
    """Get the message ID of the last post forwarded to Delta Chat for a channel."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            v1, v2 = _normalize_tg_id_variants(tg_channel_id)
            cursor.execute("SELECT last_msg_id FROM channels WHERE tg_channel_id IN (?, ?)", (v1, v2))
            row = cursor.fetchone()
            return row[0] if row and row[0] is not None else 0
        finally:
            conn.close()

def update_channel_last_msg_id(tg_channel_id: int, last_msg_id: int):
    """Update the message ID of the last post forwarded to Delta Chat for a channel (monotonically)."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            v1, v2 = _normalize_tg_id_variants(tg_channel_id)
            cursor.execute("UPDATE channels SET last_msg_id = MAX(COALESCE(last_msg_id, 0), ?) WHERE tg_channel_id IN (?, ?)", (last_msg_id, v1, v2))
            conn.commit()
        finally:
            conn.close()

def is_media_group_processed(group_id: str | int) -> bool:
    """Check if a Telegram media group / album has already been processed."""
    if not group_id:
        return False
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT 1 FROM processed_media_groups WHERE group_id = ?", (str(group_id),))
            return cursor.fetchone() is not None
        finally:
            conn.close()

def get_media_group_dc_msg_id(group_id: str | int) -> Optional[int]:
    """DC message that carried a Telegram album, or None if it was filtered / not sent."""
    if not group_id:
        return None
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT dc_msg_id FROM processed_media_groups WHERE group_id = ?", (str(group_id),))
            row = cursor.fetchone()
            return row[0] if row and row[0] else None
        finally:
            conn.close()

def mark_media_group_processed(group_id: str | int, tg_channel_id: int, dc_msg_id: Optional[int] = None):
    """Mark a Telegram media group / album as processed in persistent storage."""
    if not group_id:
        return
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT OR REPLACE INTO processed_media_groups (group_id, tg_channel_id, dc_msg_id) VALUES (?, ?, ?)",
                (str(group_id), tg_channel_id, dc_msg_id)
            )
            conn.commit()
        finally:
            conn.close()

def add_admin(tg_user_id: int) -> bool:
    """Add a sub-admin. Returns False if already exists."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("INSERT INTO admins (tg_user_id) VALUES (?)", (tg_user_id,))
            conn.commit()
            return True
        except sqlite3.IntegrityError:
            return False
        finally:
            conn.close()

def remove_admin(tg_user_id: int) -> bool:
    """Remove a sub-admin. Returns False if not found."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM admins WHERE tg_user_id = ?", (tg_user_id,))
            deleted = cursor.rowcount > 0
            conn.commit()
            return deleted
        finally:
            conn.close()

def get_all_admins() -> list[int]:
    """Return all sub-admin TG user IDs."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT tg_user_id FROM admins ORDER BY created_at")
            return [row[0] for row in cursor.fetchall()]
        finally:
            conn.close()

def is_admin(tg_user_id: int) -> bool:
    """Check if a TG user is a sub-admin."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT 1 FROM admins WHERE tg_user_id = ?", (tg_user_id,))
            return cursor.fetchone() is not None
        finally:
            conn.close()

def is_owner_or_admin(tg_user_id: int) -> bool:
    """Check if a TG user is the owner or a sub-admin."""
    admin_tg_id = get_config("admin_tg_id")
    if admin_tg_id and str(tg_user_id) == str(admin_tg_id):
        return True
    return is_admin(tg_user_id)

def is_owner(tg_user_id: int) -> bool:
    admin_tg_id = get_config("admin_tg_id")
    return bool(admin_tg_id and str(tg_user_id) == str(admin_tg_id))

def _norm_fp(fp: str | None) -> str:
    return re.sub(r"[\s:]", "", (fp or "").upper())

def is_valid_dc_fingerprint(fingerprint: str | None) -> bool:
    """Whether a fingerprint is an OpenPGP v4 or v6 key fingerprint."""
    return re.fullmatch(r"(?:[0-9A-F]{40}|[0-9A-F]{64})", _norm_fp(fingerprint)) is not None

def add_dc_subadmin(fingerprint: str, email: str, name: str = "") -> bool:
    """Add a Delta Chat sub-admin key. Returns False if the fingerprint is invalid or already present."""
    fp = _norm_fp(fingerprint)
    if not is_valid_dc_fingerprint(fp) or not email:
        return False
    with _lock:
        conn = _connect()
        try:
            conn.cursor().execute("INSERT INTO dc_subadmins (fingerprint, email, name) VALUES (?, ?, ?)", (fp, email.strip().lower(), (name or "").strip()))
            conn.commit()
            return True
        except sqlite3.IntegrityError:
            return False
        finally:
            conn.close()

def remove_dc_subadmin(ident: str) -> int:
    """Remove sub-admin keys by e-mail or by (the end of) a fingerprint. Returns the number of removed keys."""
    ident = (ident or "").strip().lower()
    suffix = _norm_fp(ident)
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM dc_subadmins WHERE email = ?", (ident,))
            n = cursor.rowcount
            if n == 0 and "@" not in ident and re.fullmatch(r"[0-9A-F]{8,64}", suffix):
                cursor.execute("DELETE FROM dc_subadmins WHERE fingerprint LIKE ?", ("%" + suffix,))
                n = cursor.rowcount
            conn.commit()
            return n
        finally:
            conn.close()

def update_dc_subadmin_info(fingerprint: str, email: str, name: str) -> None:
    """Remember the latest address and display name a sub-admin key was seen with."""
    email = (email or "").strip().lower()
    with _lock:
        conn = _connect()
        try:
            conn.cursor().execute(
                "UPDATE dc_subadmins SET email = CASE WHEN ? != '' THEN ? ELSE email END, name = CASE WHEN ? != '' THEN ? ELSE name END WHERE fingerprint = ?",
                (email, email, (name or "").strip(), (name or "").strip(), _norm_fp(fingerprint)))
            conn.commit()
        finally:
            conn.close()

def get_dc_subadmins() -> list[tuple[str, str, str]]:
    """Return (email, fingerprint, name) triples of all DC sub-admin keys."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT email, fingerprint, COALESCE(name, '') FROM dc_subadmins ORDER BY created_at, email")
            return [(r[0], r[1], r[2]) for r in cursor.fetchall()]
        finally:
            conn.close()

def is_dc_subadmin_fp(fingerprints) -> str | None:
    """Return the matching sub-admin fingerprint from a comma-separated string or iterable, else None."""
    if isinstance(fingerprints, str):
        fingerprints = fingerprints.split(",")
    wanted = {_norm_fp(f) for f in (fingerprints or []) if f}
    wanted.discard("")
    if not wanted:
        return None
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            for fp in wanted:
                cursor.execute("SELECT 1 FROM dc_subadmins WHERE fingerprint = ?", (fp,))
                if cursor.fetchone():
                    return fp
            return None
        finally:
            conn.close()

def add_filtered_bot(fingerprint: str, email: str = "", name: str = "") -> bool:
    """Do not relay messages of this key to Telegram. False if the fingerprint is invalid or already listed."""
    fp = _norm_fp(fingerprint)
    if not is_valid_dc_fingerprint(fp):
        return False
    with _lock:
        conn = _connect()
        try:
            conn.cursor().execute("INSERT INTO dc_filtered_bots (fingerprint, email, name) VALUES (?, ?, ?)", (fp, (email or "").strip().lower(), (name or "").strip()))
            conn.commit()
            return True
        except sqlite3.IntegrityError:
            return False
        finally:
            conn.close()

def remove_filtered_bot(ident: str) -> int:
    """Remove filtered keys by e-mail, exact name (any case) or the end (8+ hex digits) of a fingerprint. Returns the number removed."""
    ident = (ident or "").strip()
    low = ident.lower()
    suffix = _norm_fp(ident)
    if not ident:
        return 0
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM dc_filtered_bots WHERE (email != '' AND email = ?) OR (name != '' AND lower(name) = ?)", (low, low))
            n = cursor.rowcount
            if n == 0 and re.fullmatch(r"[0-9A-F]{8,64}", suffix):
                cursor.execute("DELETE FROM dc_filtered_bots WHERE fingerprint LIKE ?", ("%" + suffix,))
                n = cursor.rowcount
            conn.commit()
            return n
        finally:
            conn.close()

def get_filtered_bots() -> list[tuple[str, str, str]]:
    """Return (email, fingerprint, name) triples of all filtered keys."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT COALESCE(email, ''), fingerprint, COALESCE(name, '') FROM dc_filtered_bots ORDER BY created_at, fingerprint")
            return [(r[0], r[1], r[2]) for r in cursor.fetchall()]
        finally:
            conn.close()

def update_filtered_bot_info(fingerprint: str, email: str, name: str) -> None:
    """Remember the latest address and display name a filtered key was seen with."""
    email = (email or "").strip().lower()
    name = (name or "").strip()
    with _lock:
        conn = _connect()
        try:
            conn.cursor().execute(
                "UPDATE dc_filtered_bots SET email = CASE WHEN ? != '' THEN ? ELSE email END, name = CASE WHEN ? != '' THEN ? ELSE name END WHERE fingerprint = ?",
                (email, email, name, name, _norm_fp(fingerprint)))
            conn.commit()
        finally:
            conn.close()

def get_bridge_dc_creator(dc_chat_id: int) -> str | None:
    """Fingerprint of the DC sub-admin who created the bridge of this DC chat, or None."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT created_by_dc_fp FROM bridges WHERE dc_chat_id = ?", (dc_chat_id,))
            row = cursor.fetchone()
            return row[0] if row and row[0] else None
        finally:
            conn.close()

def get_bridges_by_dc_creator(fingerprint: str) -> list[tuple[int, int]]:
    """Bridge pairs (dc_chat_id, tg_chat_id) created by a DC sub-admin key."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT dc_chat_id, tg_chat_id FROM bridges WHERE created_by_dc_fp = ?", (_norm_fp(fingerprint),))
            return cursor.fetchall()
        finally:
            conn.close()

def get_bridge_creator(dc_chat_id: int) -> int | None:
    """Get the TG user ID of the bridge creator, or None."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT created_by_tg_id FROM bridges WHERE dc_chat_id = ?", (dc_chat_id,))
            row = cursor.fetchone()
            return row[0] if row else None
        finally:
            conn.close()

def get_bridge_creator_by_tg(tg_chat_id: int) -> int | None:
    """Get the TG user ID of the bridge creator by TG chat ID, or None."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT created_by_tg_id FROM bridges WHERE tg_chat_id = ?", (tg_chat_id,))
            row = cursor.fetchone()
            return row[0] if row else None
        finally:
            conn.close()

def get_bridges_by_creator(tg_user_id: int) -> list[tuple[int, int]]:
    """Return bridge pairs created by a specific TG user."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT dc_chat_id, tg_chat_id FROM bridges WHERE created_by_tg_id = ?", (tg_user_id,))
            rows = cursor.fetchall()
            return rows
        finally:
            conn.close()

def get_channel_creator(channel_id: int) -> int | None:
    """Get the TG user ID of the channel creator, or None."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT created_by_tg_id FROM channels WHERE id = ?", (channel_id,))
            row = cursor.fetchone()
            return row[0] if row else None
        finally:
            conn.close()

def get_channel_dc_creator(channel_id: int) -> str | None:
    """Fingerprint of the DC sub-admin who added this channel, or None."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT created_by_dc_fp FROM channels WHERE id = ?", (channel_id,))
            row = cursor.fetchone()
            return row[0] if row and row[0] else None
        finally:
            conn.close()

def get_channels_by_creator(tg_user_id: int) -> list[dict]:
    """Return channel rows created by a specific TG user."""
    with _lock:
        conn = _connect()
        try:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM channels WHERE created_by_tg_id = ? ORDER BY id", (tg_user_id,))
            rows = cursor.fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

# Transport statistics tracking (buffered in memory)
_transport_stats_buffer: dict[str, dict[str, int]] = {}
_transport_stats_lock = threading.Lock()
_last_transport_flush = time.time()
TRANSPORT_FLUSH_INTERVAL = 30.0  # seconds

def increment_transport_sent(addr: str):
    """Increment the sent counter for a transport address (buffered in memory)."""
    if not addr or not isinstance(addr, str) or "@" not in addr:
        return
    now = int(time.time())
    should_flush = False
    with _transport_stats_lock:
        if addr not in _transport_stats_buffer:
            _transport_stats_buffer[addr] = {"sent": 0, "recv": 0, "last_sent": 0, "last_recv": 0}
        _transport_stats_buffer[addr]["sent"] += 1
        _transport_stats_buffer[addr]["last_sent"] = now
        global _last_transport_flush
        if now - _last_transport_flush >= TRANSPORT_FLUSH_INTERVAL:
            should_flush = True
    if should_flush:
        flush_transport_stats()

def increment_transport_received(addr: str):
    """Increment the received counter for a transport address (buffered in memory)."""
    if not addr or not isinstance(addr, str) or "@" not in addr:
        return
    now = int(time.time())
    should_flush = False
    with _transport_stats_lock:
        if addr not in _transport_stats_buffer:
            _transport_stats_buffer[addr] = {"sent": 0, "recv": 0, "last_sent": 0, "last_recv": 0}
        _transport_stats_buffer[addr]["recv"] += 1
        _transport_stats_buffer[addr]["last_recv"] = now
        global _last_transport_flush
        if now - _last_transport_flush >= TRANSPORT_FLUSH_INTERVAL:
            should_flush = True
    if should_flush:
        flush_transport_stats()

def flush_transport_stats():
    """Flush buffered transport stats to the database in a single transaction."""
    global _last_transport_flush
    with _transport_stats_lock:
        if not _transport_stats_buffer:
            _last_transport_flush = time.time()
            return
        pending = dict(_transport_stats_buffer)
        _transport_stats_buffer.clear()
        _last_transport_flush = time.time()

    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            for addr, counts in pending.items():
                if not isinstance(addr, str) or "@" not in addr:
                    continue
                sent = int(counts.get("sent", 0))
                recv = int(counts.get("recv", 0))
                last_s = counts.get("last_sent") or None
                last_r = counts.get("last_recv") or None
                cursor.execute('''
                    INSERT INTO transport_stats (addr, msgs_sent, msgs_received, last_sent_at, last_received_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(addr) DO UPDATE SET
                        msgs_sent = msgs_sent + excluded.msgs_sent,
                        msgs_received = msgs_received + excluded.msgs_received,
                        last_sent_at = COALESCE(excluded.last_sent_at, transport_stats.last_sent_at),
                        last_received_at = COALESCE(excluded.last_received_at, transport_stats.last_received_at)
                ''', (addr, sent, recv, last_s, last_r))
            conn.commit()
        finally:
            conn.close()

def get_all_transport_stats() -> list[dict]:
    """Get statistics for all tracked transports."""
    flush_transport_stats()
    with _lock:
        conn = _connect()
        try:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM transport_stats ORDER BY msgs_sent + msgs_received DESC")
            rows = cursor.fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

def get_recent_message_maps(limit: int = 5) -> list[dict]:
    """Get the most recent message map entries with channel username if available."""
    with _lock:
        conn = _connect()
        try:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("""
                SELECT m.*, c.tg_channel_username 
                FROM message_map m
                LEFT JOIN channels c ON m.tg_chat_id = c.tg_channel_id
                ORDER BY m.created_at DESC, m.rowid DESC 
                LIMIT ?
            """, (limit,))
            rows = cursor.fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

# ---------------------------------------------------------
# MESSAGE FILTERS
# ---------------------------------------------------------

def add_filter(pattern: str) -> int | None:
    """Add a keyword or phrase filter (normalized lowercase). Returns row id or None if exists."""
    clean = pattern.strip().strip('"\'').lower()
    if not clean:
        return None
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("INSERT INTO message_filters (pattern) VALUES (?)", (clean,))
            conn.commit()
            return cursor.lastrowid
        except sqlite3.IntegrityError:
            return None
        finally:
            conn.close()

def remove_filter(target: str | int) -> tuple[bool, str | None]:
    """
    Remove a filter by ID number or by pattern string.
    Returns (success, deleted_pattern).
    """
    with _lock:
        conn = _connect()
        try:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            deleted_pattern = None

            # 1. Try removing by ID if target is integer or numeric string
            try:
                val = int(target)
                cursor.execute("SELECT pattern FROM message_filters WHERE id = ?", (val,))
                row = cursor.fetchone()
                if row:
                    deleted_pattern = row['pattern']
                    cursor.execute("DELETE FROM message_filters WHERE id = ?", (val,))
                    conn.commit()
                    return True, deleted_pattern
            except (ValueError, TypeError):
                pass

            # 2. Try removing by pattern string
            clean = str(target).strip().strip('"\'').lower()
            if clean:
                cursor.execute("SELECT pattern FROM message_filters WHERE pattern = ?", (clean,))
                row = cursor.fetchone()
                if row:
                    deleted_pattern = row['pattern']
                    cursor.execute("DELETE FROM message_filters WHERE pattern = ?", (clean,))
                    conn.commit()
                    return True, deleted_pattern

            return False, None
        finally:
            conn.close()

def get_all_filters() -> list[dict]:
    """Get all configured filters sorted by ID."""
    with _lock:
        conn = _connect()
        try:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM message_filters ORDER BY id ASC")
            rows = cursor.fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

def get_all_filter_patterns() -> list[str]:
    """Get all active filter patterns as a list of strings."""
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT pattern FROM message_filters ORDER BY id ASC")
            rows = cursor.fetchall()
            return [r[0] for r in rows]
        finally:
            conn.close()

POLL_RETENTION_DAYS = 30


def cleanup_old_records(limit: int = 10000) -> dict[str, int]:
    """Clean up old message mappings, polls and media-group rows, and flush buffered transport stats.

    The row cap is one range delete on the rowid (rows older than the newest `limit` rowids), not a
    scan of the whole table with NOT IN; it is meant to run hourly."""
    flush_transport_stats()
    with _lock:
        conn = _connect()
        try:
            cursor = conn.cursor()
            cursor.execute('''
                DELETE FROM message_map WHERE rowid <= (SELECT MAX(rowid) FROM message_map) - ?
            ''', (limit,))
            pruned = cursor.rowcount

            cursor.execute('''
                DELETE FROM processed_media_groups WHERE rowid <= (SELECT MAX(rowid) FROM processed_media_groups) - ?
            ''', (limit,))
            pruned_pmg = cursor.rowcount

            cursor.execute("DELETE FROM polls WHERE created_at < ?", (int(time.time()) - POLL_RETENTION_DAYS * 86400,))
            pruned_polls = cursor.rowcount

            conn.commit()
            return {"message_map": pruned, "processed_media_groups": pruned_pmg, "polls": pruned_polls}
        finally:
            conn.close()

def get_admin_email() -> str | None:
    db_val = get_config("admin_dc_email")
    if db_val and db_val.strip():
        return db_val.strip().lower()
    env_val = os.getenv("ADMIN_DC_EMAIL")
    return env_val.strip().lower() if env_val else None

def set_admin_email(email: str):
    if email:
        email = email.strip().lower()
    set_config("admin_dc_email", email)

def get_admin_fingerprint() -> str | None:
    fp = get_config("admin_dc_fingerprint")
    if not fp:
        fp = os.getenv("ADMIN_DC_FINGERPRINT", "")
    if fp:
        cleaned = fp.strip().replace(" ", "").replace(":", "").upper()
        if re.match(r"^[0-9A-F]{32,64}$", cleaned):
            return cleaned
    return None

def set_admin_fingerprint(fp: str):
    if fp:
        cleaned = fp.strip().replace(" ", "").replace(":", "").upper()
        set_config("admin_dc_fingerprint", cleaned)
    else:
        set_config("admin_dc_fingerprint", "")

def is_authorized_sender(sender_addr: str, fingerprint: str | None = None) -> bool:
    admin_email = get_admin_email()
    admin_fp = get_config("admin_dc_fingerprint") or get_admin_fingerprint()

    if not admin_email and not admin_fp:
        return False

    sender_addr_clean = (sender_addr or "").strip().lower()

    if admin_fp:
        target = admin_fp.strip().replace(" ", "").replace(":", "").upper()
        if not re.fullmatch(r"[0-9A-F]{32,64}", target):
            return False
        fingerprints = (fingerprint or "").split(",")
        return target in {fp.strip().replace(" ", "").replace(":", "").upper() for fp in fingerprints}

    return bool(admin_email and sender_addr_clean == admin_email)

init_db()

"""Shared SQLite engine infrastructure for social-media backends.

``SqliteSocialEngineBase`` factors out the platform-agnostic machinery shared by
the twitter-like and reddit-like engines: a thread-local connection pool (WAL +
busy-timeout), the async write queue + background writer thread, and the common
operations (users, direct messages, block list, mutes, reports) plus the schema
those operations need and the recommendation schema.

Subclasses implement their own tables (``_init_platform_schema``), post parsing
(``_parse_posts``), feeds, and the recommendation algorithms, and set
``default_db_path`` plus the trending hooks.
"""

from __future__ import annotations

import concurrent.futures
import logging
import os
import queue
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, ClassVar

logger = logging.getLogger("SqliteSocialEngine")


def _recsys_source(recsys_type: str | None) -> str:
    """Exposure-source tag for a recommender-sourced post."""
    return f"recsys:{recsys_type}" if recsys_type else "recsys"


def _tag_source(posts: list[dict], source: str) -> list[dict]:
    """Annotate each post dict with its timeline ``source`` (for exposure logging).

    Applied at the ``get_timeline`` dispatch (not in the underlying feed/recsys
    queries, whose other callers must stay untouched), on the freshly-built dicts
    those queries return. Formatters read a fixed field set, so the extra key
    leaves observation text unchanged.
    """
    for post in posts:
        if isinstance(post, dict):
            post["source"] = source
    return posts


class SqliteSocialEngineBase:
    """SQLite-backed social engine: shared connection/queue + common operations."""

    default_db_path: ClassVar[str] = "social.db"
    # Recommender types this engine's ``init_recsys`` accepts. Declared without a
    # default: a subclass that forgets it fails loudly.
    SUPPORTED_RECSYS_TYPES: ClassVar[frozenset[str]]
    # Timeline strategies ``get_timeline`` dispatches; a subclass adding one extends it.
    SUPPORTED_TIMELINE_MODES: ClassVar[frozenset[str]] = frozenset(
        {"follower_chronological", "pure_recsys", "hybrid_recsys_follower"}
    )

    def __init__(self, db_path: str | None = None, use_queue: bool = True, read_only: bool = False):
        """Open (and, unless ``read_only``, create) the platform database.

        ``read_only`` opens an existing database without creating or migrating
        anything — the platform viewers use it so viewing a run never writes to it.
        """
        self.db_path = db_path or self.default_db_path
        self.read_only = read_only
        self._local = threading.local()
        # Initialized recommenders: recsys type -> its state (model, caches).
        # Empty until init_recsys; a checkpoint restore rebuilds the engine empty.
        self._recsys_types: dict[str, dict[str, Any]] = {}
        # username -> id memo. Users are never renamed or deleted during a run,
        # so entries stay valid until the whole DB is replaced. Shipped apps
        # rebuild the entire platform object on checkpoint restore (fresh empty
        # cache); a custom backend that swaps the DB file in place instead must
        # call invalidate_user_id_cache(). Saves 1-2 SELECT round-trips on
        # nearly every action.
        self._user_id_cache: dict[str, int] = {}
        # Registry of every connection handed out by get_connection(), keyed to
        # its owning thread, so they can all be closed on shutdown() AND so
        # connections stranded by dead threads can be reaped as new ones open.
        # Without reaping, per-step thread pools (a fresh pool per step under
        # the threads executor) leak one open connection per worker per step —
        # thousands of fds over a long run.
        self._connections: dict[sqlite3.Connection, threading.Thread] = {}
        self._connections_lock = threading.Lock()
        # Recommendation order: the stored rank; a read-only view of a database
        # written before ranks were stored (it cannot migrate) falls back to
        # insertion order, which is how rows were ranked then.
        self._recommendation_order = "r.rank, r.recsys_type"
        if read_only:
            if not os.path.isfile(self.db_path):
                raise FileNotFoundError(f"Platform database not found: {self.db_path}")
            use_queue = False
            with self.get_connection() as conn:
                columns = {row[1] for row in conn.execute("PRAGMA table_info(recommendations)")}
            if "rank" not in columns:
                self._recommendation_order = "r.rowid"
        else:
            # Schema is created synchronously (DDL only) before the writer thread
            # starts: a concurrent writer connection would contend with _init_db's
            # `PRAGMA journal_mode=WAL` and risk a "database is locked" error.
            self._init_db()
        self.use_queue = use_queue

        if self.use_queue:
            self._write_queue: queue.Queue[Any] = queue.Queue()
            self._stop_event = threading.Event()
            self._writer_thread = threading.Thread(target=self._writer_loop, daemon=True)
            self._writer_thread.start()

    def _init_db(self) -> None:
        """Create the full schema: PRAGMAs, platform tables, shared tables, recsys."""
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        try:
            with conn:
                # Enable WAL mode for high concurrency
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                conn.execute("PRAGMA busy_timeout=5000;")
                conn.execute("PRAGMA foreign_keys=ON;")
                self._init_platform_schema(conn)
                self._init_shared_schema(conn)
                self._init_recommendation_schema(conn)
        finally:
            conn.close()

    def _init_platform_schema(self, conn: sqlite3.Connection) -> None:
        """Create the platform's own tables (users, posts, ...). Per subclass."""
        raise NotImplementedError

    def _init_shared_schema(self, conn: sqlite3.Connection) -> None:
        """Create the tables the shared operations on this class read and write.

        Blocks, direct messages, mutes, and reports back :meth:`send_dm`,
        :meth:`unblock`, :meth:`mute_user`, and :meth:`report_post`, so their DDL
        lives with them rather than being restated by each platform schema. Every
        foreign key here targets a table the platform schema creates first.
        """
        conn.execute("""
            CREATE TABLE IF NOT EXISTS blocks (
                blocker_id INTEGER NOT NULL,
                blocked_id INTEGER NOT NULL,
                created_at REAL,
                PRIMARY KEY (blocker_id, blocked_id),
                FOREIGN KEY(blocker_id) REFERENCES users(id),
                FOREIGN KEY(blocked_id) REFERENCES users(id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS direct_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sender_id INTEGER NOT NULL,
                receiver_id INTEGER NOT NULL,
                content TEXT,
                created_at REAL,
                read BOOLEAN DEFAULT FALSE,
                FOREIGN KEY(sender_id) REFERENCES users(id),
                FOREIGN KEY(receiver_id) REFERENCES users(id)
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_dms ON direct_messages(receiver_id, sender_id)"
        )
        # Mutes table (one-directional: muter hides mutee from their feed)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS mutes (
                muter_id INTEGER NOT NULL,
                mutee_id INTEGER NOT NULL,
                created_at REAL,
                PRIMARY KEY (muter_id, mutee_id),
                FOREIGN KEY(muter_id) REFERENCES users(id),
                FOREIGN KEY(mutee_id) REFERENCES users(id)
            )
        """)
        # Reports table (moderation reports; multiple allowed per user/post)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                post_id INTEGER NOT NULL,
                reason TEXT,
                created_at REAL,
                FOREIGN KEY(user_id) REFERENCES users(id),
                FOREIGN KEY(post_id) REFERENCES posts(id)
            )
        """)

    @staticmethod
    def _iter_in_chunks(ids: Sequence[Any], size: int = 500) -> Iterator[Sequence[Any]]:
        """Yield ``ids`` in chunks safe for one ``IN (?,...)`` clause.

        SQLite's bound-variable cap (``SQLITE_MAX_VARIABLE_NUMBER``) is 999 on
        older builds; a population-scaled id list (e.g. active users at 1000+
        agents) blown into a single IN clause raises "too many SQL variables".
        Chunking keeps every statement well under the cap.
        """
        for start in range(0, len(ids), size):
            yield ids[start : start + size]

    @staticmethod
    def _limit(limit: Any, maximum: int = 100) -> int:
        """Clamp an agent-supplied row limit to ``1..maximum``.

        SQLite reads ``LIMIT -1`` (or NULL) as "no limit", so an unclamped value
        could dump a whole table into an agent prompt.
        """
        return max(1, min(int(limit), maximum))

    @staticmethod
    def _write_result(cursor: sqlite3.Cursor, sql: str) -> Any:
        """Choose the result for a main write statement.

        For INSERT/REPLACE return the new ``lastrowid``; for other statements
        (UPDATE/DELETE) return ``rowcount`` instead. ``lastrowid`` is sticky on a
        long-lived connection, so it would otherwise echo a stale prior insert id
        for non-insert statements.
        """
        keyword = sql.lstrip().split(None, 1)[0].upper() if sql.strip() else ""
        if keyword in ("INSERT", "REPLACE"):
            return cursor.lastrowid if cursor.lastrowid is not None else cursor.rowcount
        return cursor.rowcount

    @contextmanager
    def get_connection(self):
        """Yields a thread-local database connection (reused across calls)."""
        conn = getattr(self._local, "conn", None)
        if conn is None:
            # check_same_thread=False so shutdown() can close the connection from
            # whichever thread runs it, even though it is reused thread-locally.
            if self.read_only:
                conn = sqlite3.connect(
                    f"{Path(self.db_path).resolve().as_uri()}?mode=ro",
                    uri=True,
                    timeout=5.0,
                    check_same_thread=False,
                )
            else:
                conn = sqlite3.connect(self.db_path, timeout=5.0, check_same_thread=False)
                conn.execute("PRAGMA journal_mode=WAL;")
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute("PRAGMA foreign_keys=ON;")
            self._local.conn = conn
            with self._connections_lock:
                self._reap_dead_connections_locked()
                self._connections[conn] = threading.current_thread()
        try:
            yield conn
        except sqlite3.Error:
            # On a database error, discard the connection so next call gets a fresh one.
            # Ordinary rejections (ValueError) raised inside the block keep it.
            with suppress(Exception):
                conn.close()
            with self._connections_lock:
                self._connections.pop(conn, None)
            self._local.conn = None
            raise

    def _reap_dead_connections_locked(self) -> None:
        """Close connections whose owning thread has exited (lock held).

        A thread-local connection is only ever used by its owning thread, so
        once that thread is dead the handle is unreachable and safe to close.
        Called on the new-connection path — exactly when pool churn happens —
        so steady-state per-call overhead is zero.
        """
        dead = [c for c, t in self._connections.items() if not t.is_alive()]
        for conn in dead:
            del self._connections[conn]
            with suppress(Exception):
                conn.close()

    def _writer_loop(self):
        """Background thread that consumes from the queue and batches writes."""
        # NOTE: ``with sqlite3.connect(...) as conn`` commits/rolls back on exit but
        # does NOT close the connection, so the writer connection is owned explicitly
        # and closed in the finally below when the loop stops.
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute("PRAGMA foreign_keys=ON;")

            while not self._stop_event.is_set() or not self._write_queue.empty():
                try:
                    item = self._write_queue.get(timeout=0.1)
                except queue.Empty:
                    continue

                if item is None:
                    continue

                batch = self._drain_write_batch(item)
                try:
                    results = self._apply_write_batch(conn, batch)
                except Exception as e:
                    conn.rollback()
                    logger.error(f"Batch write transaction failed entirely: {e}")
                    for _, future in batch:
                        if future and not future.done():
                            future.set_exception(e)
                    continue

                # Resolve futures after successful commit
                for future, res, err in results:
                    if future and not future.done():
                        if err:
                            future.set_exception(err)
                        else:
                            future.set_result(res)
        finally:
            conn.close()

    def _drain_write_batch(self, first_item: Any) -> list[Any]:
        """Collect ``first_item`` plus whatever is already queued (up to 1000, stop at a sentinel)."""
        batch = [first_item]
        while len(batch) < 1000:
            try:
                next_item = self._write_queue.get_nowait()
                if next_item is None:
                    break
                batch.append(next_item)
            except queue.Empty:
                break
        return batch

    @staticmethod
    def _apply_write_batch(
        conn: sqlite3.Connection, batch: list[Any]
    ) -> list[tuple[Any, Any, Exception | None]]:
        """Run a batch in one committed transaction; return ``(future, result, error)`` per item.

        A failure of the transaction itself (BEGIN, a rollback, the commit)
        propagates so the writer loop can roll back and fail the whole batch.
        """
        # One SAVEPOINT per item so a per-item failure rolls back only that
        # item's partial writes (e.g. an INSERT that succeeded before a later
        # FK violation), not the whole batch.
        results: list[tuple[Any, Any, Exception | None]] = []
        conn.execute("BEGIN TRANSACTION")
        for idx, (work, future) in enumerate(batch):
            savepoint = f"item_{idx}"
            try:
                conn.execute(f"SAVEPOINT {savepoint}")
                res = work(conn)
                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                results.append((future, res, None))
            except Exception as e:
                # Undo this item's partial writes, keep the rest of the batch.
                conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                results.append((future, None, e))

        conn.commit()
        return results

    def _execute_write(self, queries: list[tuple[str, tuple[Any, ...]]]) -> Any:
        """Run a list of ``(sql, params)`` statements as one write transaction.

        Returns the first statement's new row id (INSERT) or row count (otherwise).
        """

        def work(conn: sqlite3.Connection) -> Any:
            main_sql, main_params = queries[0]
            res = self._write_result(conn.execute(main_sql, main_params), main_sql)
            for sql, params in queries[1:]:
                conn.execute(sql, params)
            return res

        return self._run_write(work)

    def _run_write(self, work: Callable[[sqlite3.Connection], Any]) -> Any:
        """Run ``work(conn)`` atomically on the single write path; return its result.

        Every write goes through here: queued to the writer thread when
        ``use_queue`` (one SAVEPOINT per item), else run on this thread's
        connection inside ``BEGIN IMMEDIATE``. Either way ``work``'s reads and
        writes form one transaction, so check-then-write operations cannot race.
        """
        if not self.use_queue:
            with self.get_connection() as conn:
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    res = work(conn)
                    conn.commit()
                    return res
                except Exception:
                    conn.rollback()
                    raise
        if self._stop_event.is_set():
            raise RuntimeError(f"{type(self).__name__} is shut down; cannot write.")
        future: concurrent.futures.Future[Any] = concurrent.futures.Future()
        self._write_queue.put((work, future))
        return future.result()

    def active_recsys_types(self) -> frozenset[str]:
        """Return the recommender types initialized on this engine."""
        return frozenset(self._recsys_types)

    def shutdown(self):
        """Clean shutdown of the writer thread and all read/direct connections."""
        if self.use_queue:
            self._stop_event.set()
            # Push a sentinel value to wake up the queue
            self._write_queue.put(None)
            self._writer_thread.join()

        # Close every connection get_connection() opened (across all threads). The
        # writer thread owns and closes its own connection in _writer_loop's finally
        # (joined above), so it is intentionally not part of this registry.
        with self._connections_lock:
            connections = list(self._connections)
            self._connections.clear()
        for conn in connections:
            with suppress(Exception):
                conn.close()
        # Drop the cached connection on the calling thread so a post-shutdown
        # get_connection() opens a fresh one rather than reusing a closed handle.
        self._local.conn = None

    def _init_recommendation_schema(self, conn: sqlite3.Connection) -> None:
        """Initialize optional recommendation extension schema.

        Recommendation-driven timelines rely on this table at runtime.
        """
        conn.execute("""
            CREATE TABLE IF NOT EXISTS recommendations (
                user_id INTEGER NOT NULL,
                post_id INTEGER NOT NULL,
                recsys_type TEXT NOT NULL,
                rank INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, post_id, recsys_type),
                FOREIGN KEY(user_id) REFERENCES users(id),
                FOREIGN KEY(post_id) REFERENCES posts(id)
            )
        """)
        # Databases written before recommendation ranks were stored lack the column.
        columns = {row[1] for row in conn.execute("PRAGMA table_info(recommendations)")}
        if "rank" not in columns:
            conn.execute("ALTER TABLE recommendations ADD COLUMN rank INTEGER NOT NULL DEFAULT 0")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_recommendations_user_type ON recommendations(user_id, recsys_type)"
        )

    # ------------------------------------------------------------------ #
    # Shared user / DM / moderation operations
    # ------------------------------------------------------------------ #

    def get_user_id(self, username: str) -> int | None:
        cached = self._user_id_cache.get(username)
        if cached is not None:
            return cached
        with self.get_connection() as conn:
            row = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
            if row:
                self._user_id_cache[username] = int(row["id"])
                return int(row["id"])
            return None

    def invalidate_user_id_cache(self) -> None:
        """Drop the username->id memo. Call whenever the DB is replaced wholesale
        (checkpoint restore), where ids may no longer match the cached mapping.
        """
        self._user_id_cache.clear()

    def create_users(self, users: Sequence[tuple[str, str]]) -> Any:
        """Bulk-register users in ONE queued transaction (init fast path).

        ``users`` is ``(username, bio)`` pairs; existing usernames are skipped
        (same idempotency as :meth:`create_user`). At setup scale this replaces
        N serialized create round-trips with a single writer-queue item.
        """
        now = time.time()
        queries = [
            (
                "INSERT OR IGNORE INTO users (username, bio, created_at) VALUES (?, ?, ?)",
                (username, bio, now),
            )
            for username, bio in users
        ]
        if not queries:
            return None
        return self._execute_write(queries)

    def create_user(self, username: str, bio: str = "") -> int:
        """Register a user and return its id (an existing username returns its id)."""

        def work(conn: sqlite3.Connection) -> int:
            conn.execute(
                "INSERT OR IGNORE INTO users (username, bio, created_at) VALUES (?, ?, ?)",
                (username, bio, time.time()),
            )
            return int(
                conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()[0]
            )

        user_id = int(self._run_write(work))
        self._user_id_cache[username] = user_id
        return user_id

    def view_profile(self, username: str) -> dict[str, Any] | None:
        """View a user's full profile including basic stats."""
        with self.get_connection() as conn:
            row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
            if row:
                return dict(row)
            return None

    def update_profile(self, username: str, bio: str) -> Any:
        """Replace a user's bio."""
        user_id = self.get_user_id(username)
        if not user_id:
            raise ValueError(f"User {username} not found")
        return self._execute_write([("UPDATE users SET bio = ? WHERE id = ?", (bio, user_id))])

    def send_dm(self, username: str, target_username: str, content: str) -> Any:
        # Prevent blocked DMs
        sender_id = self.get_user_id(username)
        receiver_id = self.get_user_id(target_username)
        if not sender_id or not receiver_id:
            missing = username if not sender_id else target_username
            raise ValueError(f"send_dm: user '{missing}' not found")

        with self.get_connection() as conn:
            if conn.execute(
                "SELECT 1 FROM blocks WHERE blocker_id = ? AND blocked_id = ?",
                (receiver_id, sender_id),
            ).fetchone():
                raise ValueError("Cannot send DM, blocked.")

        queries = [
            (
                "INSERT INTO direct_messages (sender_id, receiver_id, content, created_at) VALUES (?, ?, ?, ?)",
                (sender_id, receiver_id, content, time.time()),
            )
        ]
        return self._execute_write(queries)

    def view_dms_with(
        self, username: str, target_username: str, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Return the DM thread between two users, marking the viewer's unread ones read."""
        user_id = self.get_user_id(username)
        target_id = self.get_user_id(target_username)
        if not user_id or not target_id:
            missing = username if not user_id else target_username
            raise ValueError(f"view_dms_with: user '{missing}' not found")

        with self.get_connection() as conn:
            rows = conn.execute(
                """
                SELECT dm.*, u1.username as sender_username, u2.username as receiver_username
                FROM direct_messages dm
                JOIN users u1 ON dm.sender_id = u1.id
                JOIN users u2 ON dm.receiver_id = u2.id
                WHERE (dm.sender_id = ? AND dm.receiver_id = ?)
                   OR (dm.sender_id = ? AND dm.receiver_id = ?)
                ORDER BY dm.id DESC
                LIMIT ?
                """,
                (user_id, target_id, target_id, user_id, self._limit(limit)),
            ).fetchall()
        # The most recent ``limit`` messages, oldest first.
        messages = [dict(r) for r in reversed(rows)]
        unread_ids = [m["id"] for m in messages if m["receiver_id"] == user_id and not m["read"]]
        if unread_ids:
            placeholders = ",".join(["?"] * len(unread_ids))
            self._execute_write(
                [
                    (
                        f"UPDATE direct_messages SET read = 1 WHERE id IN ({placeholders})",
                        tuple(unread_ids),
                    )
                ]
            )
        return messages

    def unblock(self, username: str, target_username: str) -> Any:
        blocker_id = self.get_user_id(username)
        blocked_id = self.get_user_id(target_username)
        if not blocker_id or not blocked_id:
            missing = username if not blocker_id else target_username
            raise ValueError(f"unblock: user '{missing}' not found")

        queries = [
            ("DELETE FROM blocks WHERE blocker_id = ? AND blocked_id = ?", (blocker_id, blocked_id))
        ]
        return self._execute_write(queries)

    def mute_user(self, username: str, target_username: str) -> bool:
        """Mute another user; False when already muted or muting oneself."""
        user_id = self.get_user_id(username)
        target_id = self.get_user_id(target_username)
        if not user_id or not target_id:
            raise ValueError("User not found")
        if user_id == target_id:
            return False
        return bool(
            self._run_write(
                lambda conn: (
                    conn.execute(
                        "INSERT OR IGNORE INTO mutes (muter_id, mutee_id, created_at) VALUES (?, ?, ?)",
                        (user_id, target_id, time.time()),
                    ).rowcount
                )
            )
        )

    def unmute_user(self, username: str, target_username: str) -> bool:
        """Unmute a user; False when they were not muted."""
        user_id = self.get_user_id(username)
        target_id = self.get_user_id(target_username)
        if not user_id or not target_id:
            raise ValueError("User not found")
        return bool(
            self._execute_write(
                [("DELETE FROM mutes WHERE muter_id = ? AND mutee_id = ?", (user_id, target_id))]
            )
        )

    def report_post(self, username: str, post_id: int, reason: str = "") -> bool:
        """Report a post (several reports per user and post are allowed)."""
        user_id = self.get_user_id(username)
        if not user_id:
            raise ValueError(f"User {username} not found")

        def work(conn: sqlite3.Connection) -> bool:
            if not conn.execute("SELECT 1 FROM posts WHERE id = ?", (post_id,)).fetchone():
                raise ValueError(f"Post {post_id} not found")
            conn.execute(
                "INSERT INTO reports (user_id, post_id, reason, created_at) VALUES (?, ?, ?, ?)",
                (user_id, post_id, reason, time.time()),
            )
            return True

        return bool(self._run_write(work))

    # Trending hooks. ``_trending_engagement_sql`` is the platform's engagement
    # expression over ``posts p``; ``_trending_post_fields`` names the extra columns
    # it projects alongside the shared id/user/created_at/username/score fields.
    # Declared without defaults: a subclass that forgets them fails loudly.
    _trending_engagement_sql: ClassVar[str]
    _trending_post_fields: ClassVar[tuple[str, ...]]

    def get_trending_posts(self, limit: int = 10, days: int = 7) -> list[dict]:
        """Get trending posts based on engagement."""
        # The window is measured back from the newest post, not the wall clock, so
        # a run resumed days later still sees the same trending set.
        query = f"""
            SELECT p.*, u.username,
                   {self._trending_engagement_sql} as engagement
            FROM posts p
            JOIN users u ON p.user_id = u.id
            WHERE p.created_at > (SELECT MAX(created_at) FROM posts) - ?
            ORDER BY engagement DESC, p.created_at DESC
            LIMIT ?
        """
        with self.get_connection() as conn:
            rows = conn.execute(query, (days * 86400, self._limit(limit))).fetchall()
        # Named access (sqlite3.Row) so a schema column reorder can't
        # silently corrupt the projection.
        return [
            {
                "id": row["id"],
                "user_id": row["user_id"],
                **{name: row[name] for name in self._trending_post_fields},
                "created_at": row["created_at"],
                "username": row["username"],
                "engagement_score": row["engagement"],
            }
            for row in rows
        ]

    def _parse_posts(self, rows: Sequence[Any]) -> list[dict]:
        """Project post query rows into post dicts. Implemented by each subclass."""
        raise NotImplementedError

    def _paged_feed(self, query: str, params: tuple[Any, ...]) -> dict[str, Any]:
        """Run a cursor-paginated post query, returning ``{posts, next_cursor}``.

        Every feed here pages on the last returned post's id, so the tail is the
        same regardless of how the query itself filters or orders.
        """
        with self.get_connection() as conn:
            rows = conn.execute(query, params).fetchall()
            posts = self._parse_posts(rows)
            return {"posts": posts, "next_cursor": posts[-1]["id"] if posts else None}

    def _recommendation_posts(self, rows: list[sqlite3.Row]) -> list[dict]:
        """Project recommendation query rows into post dicts.

        The default is a plain row->dict mapping; a backend that enriches posts
        (e.g. Twitter's ``_parse_posts``) overrides this.
        """
        return [dict(r) for r in rows]

    def get_recommendations(
        self, username: str, limit: int = 10, recsys_type: str | None = None
    ) -> list[dict]:
        """Return a user's stored recommendations in rank order (muted/blocked authors dropped)."""
        user_id = self.get_user_id(username)
        if not user_id:
            return []
        with self.get_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT p.*, u.username
                FROM recommendations r
                JOIN posts p ON r.post_id = p.id
                JOIN users u ON p.user_id = u.id
                WHERE r.user_id = ? AND (? IS NULL OR r.recsys_type = ?)
                AND p.user_id NOT IN (SELECT blocked_id FROM blocks WHERE blocker_id = r.user_id)
                AND p.user_id NOT IN (SELECT mutee_id FROM mutes WHERE muter_id = r.user_id)
                ORDER BY {self._recommendation_order}
                LIMIT ?
                """,
                (user_id, recsys_type, recsys_type, self._limit(limit)),
            ).fetchall()
        return self._recommendation_posts(rows)

    def _recsys_users(
        self, conn: sqlite3.Connection, active_user_ids: Sequence[int] | None
    ) -> list[dict[str, Any]]:
        """Fetch ``{id, username, bio}`` for the users a recommendation pass covers."""
        rows: list[Any] = []
        if active_user_ids:
            for chunk in self._iter_in_chunks(active_user_ids):
                placeholders = ",".join("?" * len(chunk))
                rows.extend(
                    conn.execute(
                        f"SELECT id, username, bio FROM users WHERE id IN ({placeholders})", chunk
                    ).fetchall()
                )
        else:
            rows = conn.execute("SELECT id, username, bio FROM users").fetchall()
        return [{"id": r[0], "username": r[1], "bio": r[2] or ""} for r in rows]

    def _store_recommendations(
        self,
        rec_matrices: dict[str, dict[int, list[int]]],
        active_user_ids: Sequence[int] | None,
    ) -> int:
        """Swap in freshly computed recommendations; return the number of rows written.

        ``rec_matrices`` maps recsys type -> user id -> ranked post ids. Callers
        compute everything first, so the delete + insert is one short write
        transaction and a failed computation leaves the previous rows in place.
        A scoped pass replaces only ``active_user_ids``' rows.
        """
        rows = [
            (user_id, post_id, recsys_type, rank)
            for recsys_type, matrix in rec_matrices.items()
            for user_id, post_ids in matrix.items()
            for rank, post_id in enumerate(post_ids)
        ]

        def work(conn: sqlite3.Connection) -> int:
            if active_user_ids:
                for chunk in self._iter_in_chunks(active_user_ids):
                    placeholders = ",".join("?" * len(chunk))
                    conn.execute(
                        f"DELETE FROM recommendations WHERE user_id IN ({placeholders})", chunk
                    )
            else:
                conn.execute("DELETE FROM recommendations")
            cursor = conn.executemany(
                "INSERT OR IGNORE INTO recommendations (user_id, post_id, recsys_type, rank) "
                "VALUES (?, ?, ?, ?)",
                rows,
            )
            return max(int(cursor.rowcount or 0), 0)

        return int(self._run_write(work))

    # get_feed is provided by each subclass (signatures vary per backend); the shared
    # timeline dispatch below calls it as get_feed(strategy, username, limit=...).
    get_feed: Callable[..., dict[str, Any]]

    # Feed strategy name for the "follower" source in get_timeline's blends. Twitter
    # overrides this to "chronological_home"; Reddit inherits the default "home". A
    # class attribute so subclasses pick their own home-feed name without
    # reimplementing the (identical) strategy dispatch and blend below.
    _follower_feed_strategy: str = "home"

    def get_timeline(
        self,
        strategy: str,
        username: str,
        limit: int = 10,
        recsys_type: str | None = None,
        **timeline_config: Any,
    ) -> list[dict]:
        """Resolve a timeline strategy shared across the SQLite social backends.

        Handles the strategies common to every backend (``follower_chronological``,
        ``pure_recsys``, ``hybrid_recsys_follower``). A subclass with extra strategies
        (e.g. Twitter's ``curated_global``) handles those first and delegates the rest
        here via ``super().get_timeline``.
        """
        if strategy == "follower_chronological":
            feed = self.get_feed(self._follower_feed_strategy, username, limit=limit)
            return _tag_source((feed or {}).get("posts", []), "follower")
        if strategy == "pure_recsys":
            posts = self.get_recommendations(username, limit, recsys_type=recsys_type)
            return _tag_source(posts, _recsys_source(recsys_type))
        if strategy == "hybrid_recsys_follower":
            return self._blend_recsys_and_follower(
                username, limit, recsys_type=recsys_type, **timeline_config
            )
        raise ValueError(f"Unknown timeline strategy: {strategy}")

    def _blend_recsys_and_follower(
        self,
        username: str,
        limit: int,
        recsys_type: str | None = None,
        **timeline_config: Any,
    ) -> list[dict]:
        """Blend recommendations (higher priority) with the follower feed, deduped by id."""
        recsys_ratio = timeline_config.get("recsys_ratio", 0.6)
        follower_ratio = timeline_config.get("follower_ratio", 0.4)
        rec_count = max(1, int(limit * recsys_ratio))
        follower_count = max(1, int(limit * follower_ratio))
        rec_posts = _tag_source(
            self.get_recommendations(username, rec_count, recsys_type=recsys_type),
            _recsys_source(recsys_type),
        )
        follow_feed = self.get_feed(self._follower_feed_strategy, username, limit=follower_count)
        follow_posts = _tag_source((follow_feed or {}).get("posts", []), "follower")
        # Recsys first (higher priority), then the follower feed; dedup by post id.
        seen_ids: set[Any] = set()
        combined: list[dict] = []
        for post in list(rec_posts or []) + list(follow_posts):
            post_id = post.get("id", post.get("post_id"))
            if post_id not in seen_ids:
                combined.append(post)
                seen_ids.add(post_id)
        return combined[:limit]

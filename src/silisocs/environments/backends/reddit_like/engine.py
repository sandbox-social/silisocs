"""SQLite engine behind the Reddit-like backend: schema, queries, and recommendation."""

from __future__ import annotations

import logging
import math
import sqlite3
import time
from dataclasses import dataclass
from typing import Any

from silisocs.environments.backends.social.sqlite_engine import SqliteSocialEngineBase

logger = logging.getLogger("RedditLikePlatform")


@dataclass
class Post:
    id: int
    user_id: int
    username: str
    subreddit_id: int
    subreddit_name: str
    title: str
    content: str
    created_at: float
    upvotes: int
    downvotes: int
    comment_count: int
    formatted_date: str = ""

    def to_dict(self):
        return {
            "id": self.id,
            "user_id": self.user_id,
            "username": self.username,
            "subreddit_id": self.subreddit_id,
            "subreddit_name": self.subreddit_name,
            "title": self.title,
            "content": self.content,
            "created_at": self.created_at,
            "upvotes": self.upvotes,
            "downvotes": self.downvotes,
            "score": self.upvotes - self.downvotes,
            "comment_count": self.comment_count,
            "formatted_date": self.formatted_date,
        }


@dataclass
class Comment:
    id: int
    post_id: int
    parent_id: int | None
    user_id: int
    username: str
    content: str
    created_at: float
    upvotes: int
    downvotes: int
    formatted_date: str = ""

    def to_dict(self):
        return {
            "id": self.id,
            "post_id": self.post_id,
            "parent_id": self.parent_id,
            "user_id": self.user_id,
            "username": self.username,
            "content": self.content,
            "created_at": self.created_at,
            "upvotes": self.upvotes,
            "downvotes": self.downvotes,
            "score": self.upvotes - self.downvotes,
            "formatted_date": self.formatted_date,
        }


class RedditLikePlatform(SqliteSocialEngineBase):
    SUPPORTED_RECSYS_TYPES = frozenset({"reddit", "twhin"})
    default_db_path = "reddit_like.db"
    # Trending hooks read by SqliteSocialEngineBase.get_trending_posts.
    _trending_engagement_sql = "(p.upvotes + p.comment_count)"
    _trending_post_fields = ("title", "content", "upvotes", "downvotes")

    def _init_platform_schema(self, conn: sqlite3.Connection) -> None:
        """Create the Reddit-like tables (the shared ones live on the base)."""
        # Users table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                bio TEXT,
                created_at REAL,
                karma INTEGER DEFAULT 0
            )
        """)

        # Subreddits table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS subreddits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                description TEXT,
                created_at REAL,
                members_count INTEGER DEFAULT 0
            )
        """)

        # Subreddit Members
        conn.execute("""
            CREATE TABLE IF NOT EXISTS subreddit_members (
                user_id INTEGER NOT NULL,
                subreddit_id INTEGER NOT NULL,
                created_at REAL,
                PRIMARY KEY (user_id, subreddit_id),
                FOREIGN KEY(user_id) REFERENCES users(id),
                FOREIGN KEY(subreddit_id) REFERENCES subreddits(id)
            )
        """)

        # Posts table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                subreddit_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                content TEXT,
                created_at REAL,
                upvotes INTEGER DEFAULT 0,
                downvotes INTEGER DEFAULT 0,
                comment_count INTEGER DEFAULT 0,
                episode INTEGER DEFAULT 0,
                FOREIGN KEY(user_id) REFERENCES users(id),
                FOREIGN KEY(subreddit_id) REFERENCES subreddits(id)
            )
        """)
        # Databases written before posts recorded their simulation episode.
        if "episode" not in {row[1] for row in conn.execute("PRAGMA table_info(posts)")}:
            conn.execute("ALTER TABLE posts ADD COLUMN episode INTEGER DEFAULT 0")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_posts_sub_created ON posts(subreddit_id, created_at DESC)"
        )
        # The subreddit feed orders by id, not created_at (see get_subreddit_posts).
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_posts_sub_id_desc ON posts(subreddit_id, id DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_posts_user_created ON posts(user_id, created_at DESC)"
        )
        # Plain created_at index backs the recsys candidate query
        # (ORDER BY created_at DESC LIMIT 1000), which the composite
        # (subreddit_id|user_id, created_at) indexes cannot serve.
        conn.execute("CREATE INDEX IF NOT EXISTS idx_posts_created ON posts(created_at DESC)")

        # Comments table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS comments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                post_id INTEGER NOT NULL,
                parent_id INTEGER,
                user_id INTEGER NOT NULL,
                content TEXT NOT NULL,
                created_at REAL,
                upvotes INTEGER DEFAULT 0,
                downvotes INTEGER DEFAULT 0,
                FOREIGN KEY(post_id) REFERENCES posts(id),
                FOREIGN KEY(parent_id) REFERENCES comments(id),
                FOREIGN KEY(user_id) REFERENCES users(id)
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_comments_post ON comments(post_id)")

        # Votes table (Handles both posts and comments)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS votes (
                user_id INTEGER NOT NULL,
                target_id INTEGER NOT NULL,
                target_type TEXT NOT NULL, -- 'post' or 'comment'
                vote_value INTEGER NOT NULL, -- 1 for upvote, -1 for downvote
                created_at REAL,
                PRIMARY KEY (user_id, target_id, target_type),
                FOREIGN KEY(user_id) REFERENCES users(id)
            )
        """)

        # Activities/Notifications table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS activities (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                target_user_id INTEGER NOT NULL,
                source_user_id INTEGER NOT NULL,
                action_type TEXT NOT NULL, -- 'upvote', 'reply', 'mention'
                target_type TEXT NOT NULL, -- 'post' or 'comment'
                reference_id INTEGER, -- The post or comment id
                created_at REAL,
                read BOOLEAN DEFAULT FALSE,
                FOREIGN KEY(target_user_id) REFERENCES users(id),
                FOREIGN KEY(source_user_id) REFERENCES users(id)
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_activities_target ON activities(target_user_id, created_at DESC)"
        )

    # --- Read / Helper Operations ---

    def get_subreddit_id(self, name: str) -> int | None:
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT id FROM subreddits WHERE name = ?", (name.removeprefix("r/"),)
            ).fetchone()
            return row["id"] if row else None

    # --- Write Actions: Users & Subreddits ---
    #
    # Each write runs as ONE atomic unit on the single write path (``_run_write``),
    # so its checks and writes commit together. A ``ValueError`` is a rejection the
    # acting agent sees; ``False`` is an idempotent no-op.

    def _membership_ids(self, username: str, subreddit_name: str) -> tuple[int, int]:
        user_id = self.get_user_id(username)
        sub_id = self.get_subreddit_id(subreddit_name)
        if not user_id or not sub_id:
            raise ValueError("User or Subreddit not found")
        return user_id, sub_id

    def create_subreddit(self, name: str, description: str = "") -> int | bool:
        """Create a subreddit and return its id; False when the name already exists."""
        name = name.removeprefix("r/").strip()
        if not name:
            raise ValueError("A subreddit needs a name")

        def work(conn: sqlite3.Connection) -> int | bool:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO subreddits (name, description, created_at) VALUES (?, ?, ?)",
                (name, description, time.time()),
            )
            return int(cursor.lastrowid or 0) if cursor.rowcount else False

        return self._run_write(work)

    def join_subreddit(self, username: str, subreddit_name: str) -> bool:
        """Join a subreddit; False when already a member."""
        user_id, sub_id = self._membership_ids(username, subreddit_name)

        def work(conn: sqlite3.Connection) -> bool:
            if not conn.execute(
                "INSERT OR IGNORE INTO subreddit_members (user_id, subreddit_id, created_at) "
                "VALUES (?, ?, ?)",
                (user_id, sub_id, time.time()),
            ).rowcount:
                return False
            conn.execute(
                "UPDATE subreddits SET members_count = members_count + 1 WHERE id = ?", (sub_id,)
            )
            return True

        return bool(self._run_write(work))

    def leave_subreddit(self, username: str, subreddit_name: str) -> bool:
        """Leave a subreddit; False when not a member."""
        user_id, sub_id = self._membership_ids(username, subreddit_name)

        def work(conn: sqlite3.Connection) -> bool:
            if not conn.execute(
                "DELETE FROM subreddit_members WHERE user_id = ? AND subreddit_id = ?",
                (user_id, sub_id),
            ).rowcount:
                return False
            conn.execute(
                "UPDATE subreddits SET members_count = MAX(0, members_count - 1) WHERE id = ?",
                (sub_id,),
            )
            return True

        return bool(self._run_write(work))

    def block(self, username: str, target_username: str) -> bool:
        """Block a user; False for self or an existing block."""
        blocker_id = self.get_user_id(username)
        blocked_id = self.get_user_id(target_username)
        if not blocker_id or not blocked_id:
            raise ValueError("User not found")
        if blocker_id == blocked_id:
            return False
        return bool(
            self._run_write(
                lambda conn: (
                    conn.execute(
                        "INSERT OR IGNORE INTO blocks (blocker_id, blocked_id, created_at) "
                        "VALUES (?, ?, ?)",
                        (blocker_id, blocked_id, time.time()),
                    ).rowcount
                )
            )
        )

    # --- Write Actions: Content & Votes ---

    def create_post(
        self, username: str, subreddit_name: str, title: str, content: str = "", episode: int = 0
    ) -> Any:
        """Create a post; ``episode`` (the simulation step) drives its hot-score recency."""
        user_id, sub_id = self._membership_ids(username, subreddit_name)
        if not str(title or "").strip():
            raise ValueError("A post needs a title")
        return self._execute_write(
            [
                (
                    "INSERT INTO posts (user_id, subreddit_id, title, content, created_at, episode) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (user_id, sub_id, title, content, time.time(), int(episode)),
                )
            ]
        )

    def create_comment(
        self,
        username: str,
        post_id: int,
        content: str,
        parent_id: int | None = None,
    ) -> Any:
        user_id = self.get_user_id(username)
        if not user_id:
            raise ValueError(f"User {username} not found")
        if not str(content or "").strip():
            raise ValueError("A comment needs some text")

        def work(conn: sqlite3.Connection) -> int:
            post = conn.execute("SELECT user_id FROM posts WHERE id = ?", (post_id,)).fetchone()
            if not post:
                raise ValueError("Post not found")
            target_user_id = post["user_id"]
            if parent_id is not None:
                parent = conn.execute(
                    "SELECT user_id FROM comments WHERE id = ? AND post_id = ?",
                    (parent_id, post_id),
                ).fetchone()
                if not parent:
                    raise ValueError(f"Comment {parent_id} not found on post {post_id}")
                target_user_id = parent["user_id"]
            comment_id = conn.execute(
                "INSERT INTO comments (post_id, parent_id, user_id, content, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (post_id, parent_id, user_id, content, time.time()),
            ).lastrowid
            conn.execute(
                "UPDATE posts SET comment_count = comment_count + 1 WHERE id = ?", (post_id,)
            )
            if target_user_id != user_id:
                conn.execute(
                    "INSERT INTO activities (target_user_id, source_user_id, action_type, "
                    "target_type, reference_id, created_at) VALUES (?, ?, 'reply', ?, ?, ?)",
                    (
                        target_user_id,
                        user_id,
                        "comment" if parent_id is not None else "post",
                        parent_id if parent_id is not None else post_id,
                        time.time(),
                    ),
                )
            return int(comment_id or 0)

        return self._run_write(work)

    def vote(
        self,
        username: str,
        target_id: int,
        target_type: str,
        vote_value: int,
        *,
        only_if: int | None = None,
    ) -> bool:
        """Set a vote: 1 upvote, -1 downvote, 0 revoke; False when nothing changes.

        ``only_if`` applies the change only when the user's current vote equals it
        (e.g. revoke an upvote but not a downvote). Voting on your own content is
        recorded but earns no karma.
        """
        if target_type not in ("post", "comment"):
            raise ValueError("target_type must be post or comment")
        if vote_value not in (-1, 0, 1):
            raise ValueError("vote_value must be -1, 0, or 1")
        user_id = self.get_user_id(username)
        if not user_id:
            raise ValueError("User not found")
        table = f"{target_type}s"  # one of two fixed table names, never agent text

        def work(conn: sqlite3.Connection) -> bool:
            target = conn.execute(
                f"SELECT user_id FROM {table} WHERE id = ?", (target_id,)
            ).fetchone()
            if not target:
                raise ValueError(f"{target_type.capitalize()} not found")
            existing = conn.execute(
                "SELECT vote_value FROM votes WHERE user_id = ? AND target_id = ? AND target_type = ?",
                (user_id, target_id, target_type),
            ).fetchone()
            current = existing["vote_value"] if existing else 0
            if current == vote_value or (only_if is not None and current != only_if):
                return False
            conn.execute(
                "DELETE FROM votes WHERE user_id = ? AND target_id = ? AND target_type = ?",
                (user_id, target_id, target_type),
            )
            if vote_value:
                conn.execute(
                    "INSERT INTO votes (user_id, target_id, target_type, vote_value, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (user_id, target_id, target_type, vote_value, time.time()),
                )
            up_delta = (vote_value == 1) - (current == 1)
            down_delta = (vote_value == -1) - (current == -1)
            conn.execute(
                f"UPDATE {table} SET upvotes = upvotes + (?), downvotes = downvotes + (?) "
                "WHERE id = ?",
                (up_delta, down_delta, target_id),
            )
            if target["user_id"] != user_id:
                conn.execute(
                    "UPDATE users SET karma = karma + (?) WHERE id = ?",
                    (up_delta - down_delta, target["user_id"]),
                )
            return True

        return bool(self._run_write(work))

    # --- Read / Feed Methods ---

    def search_subreddits(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        # Escape LIKE wildcards so an agent's '%' or '_' matches literally.
        escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        with self.get_connection() as conn:
            search_term = f"%{escaped}%"
            rows = conn.execute(
                "SELECT * FROM subreddits WHERE name LIKE ? ESCAPE '\\' "
                "OR description LIKE ? ESCAPE '\\' LIMIT ?",
                (search_term, search_term, self._limit(limit)),
            ).fetchall()
            return [dict(r) for r in rows]

    def _parse_posts(self, rows) -> list[dict]:
        posts = []
        for row in rows:
            post = Post(
                id=row["id"],
                user_id=row["user_id"],
                username=row["username"],
                subreddit_id=row["subreddit_id"],
                subreddit_name=row["subreddit_name"],
                title=row["title"],
                content=row["content"],
                created_at=row["created_at"],
                upvotes=row["upvotes"],
                downvotes=row["downvotes"],
                comment_count=row["comment_count"],
                formatted_date=time.strftime(
                    "%Y-%m-%d %H:%M:%S", time.localtime(row["created_at"])
                ),
            )
            posts.append(post.to_dict())
        return posts

    def get_feed(
        self,
        feed_type: str,
        username: str | None = None,
        limit: int = 25,
        cursor: int | None = None,
    ) -> dict[str, Any]:
        """Generic feed router. Supported types: 'home', 'popular'."""
        limit = self._limit(limit)
        if feed_type == "home":
            assert username is not None, "username required for home feed"
            return self._feed_home(username, limit, cursor)
        if feed_type == "popular":
            return self._feed_popular(limit, cursor)
        raise ValueError(f"Unknown feed_type: {feed_type}")

    def _feed_home(
        self, username: str, limit: int = 25, cursor: int | None = None
    ) -> dict[str, Any]:
        """Posts from subreddits the user has joined, ordered by creation."""
        user_id = self.get_user_id(username)
        if not user_id:
            raise ValueError("User not found")

        query = """
            SELECT p.*, u.username, s.name as subreddit_name
            FROM posts p
            JOIN users u ON p.user_id = u.id
            JOIN subreddits s ON p.subreddit_id = s.id
            WHERE p.subreddit_id IN (SELECT subreddit_id FROM subreddit_members WHERE user_id = ?)
            AND (? IS NULL OR p.id < ?)
            AND p.user_id NOT IN (SELECT blocked_id FROM blocks WHERE blocker_id = ?)
            AND p.user_id NOT IN (SELECT mutee_id FROM mutes WHERE muter_id = ?)
            ORDER BY p.id DESC
            LIMIT ?
        """
        return self._paged_feed(query, (user_id, cursor, cursor, user_id, user_id, limit))

    def get_subreddit_feed(
        self, subreddit_name: str, limit: int = 25, cursor: int | None = None
    ) -> dict[str, Any]:
        sub_id = self.get_subreddit_id(subreddit_name)
        if not sub_id:
            raise ValueError("Subreddit not found")

        # Newest first (id order), paged by id.
        query = """
            SELECT p.*, u.username, s.name as subreddit_name
            FROM posts p
            JOIN users u ON p.user_id = u.id
            JOIN subreddits s ON p.subreddit_id = s.id
            WHERE p.subreddit_id = ?
            AND (? IS NULL OR p.id < ?)
            ORDER BY p.id DESC
            LIMIT ?
        """
        return self._paged_feed(query, (sub_id, cursor, cursor, self._limit(limit)))

    def _feed_popular(self, limit: int = 25, cursor: int | None = None) -> dict[str, Any]:
        """Positive-score posts, highest score first.

        Score order does not follow id order, so this feed pages by OFFSET:
        ``cursor`` is the number of posts already returned.
        """
        offset = int(cursor or 0)
        with self.get_connection() as conn:
            rows = conn.execute(
                """
                SELECT p.*, u.username, s.name as subreddit_name
                FROM posts p
                JOIN users u ON p.user_id = u.id
                JOIN subreddits s ON p.subreddit_id = s.id
                WHERE (p.upvotes - p.downvotes) > 0
                ORDER BY (p.upvotes - p.downvotes) DESC, p.id DESC
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()
        posts = self._parse_posts(rows)
        return {"posts": posts, "next_cursor": offset + len(posts) if posts else None}

    def get_user_feed(
        self, username: str, limit: int = 25, cursor: int | None = None
    ) -> dict[str, Any]:
        user_id = self.get_user_id(username)
        if not user_id:
            raise ValueError("User not found")
        query = """
            SELECT p.*, u.username, s.name as subreddit_name
            FROM posts p
            JOIN users u ON p.user_id = u.id
            JOIN subreddits s ON p.subreddit_id = s.id
            WHERE p.user_id = ?
            AND (? IS NULL OR p.id < ?)
            ORDER BY p.id DESC
            LIMIT ?
        """
        return self._paged_feed(query, (user_id, cursor, cursor, self._limit(limit)))

    def get_post_comments(
        self, post_id: int, limit: int = 100, as_tree: bool = True
    ) -> list[dict[str, Any]]:
        """Fetch comments for a post. If as_tree is True, returns nested comments (Reddit style),
        otherwise returns a flat list.
        """
        query = """
            SELECT c.*, u.username
            FROM comments c
            JOIN users u ON c.user_id = u.id
            WHERE c.post_id = ?
            ORDER BY (c.upvotes - c.downvotes) DESC, c.id ASC
            LIMIT ?
        """
        with self.get_connection() as conn:
            rows = conn.execute(query, (post_id, self._limit(limit, maximum=500))).fetchall()

            flat_comments = {}
            top_level = []

            for row in rows:
                c = Comment(
                    id=row["id"],
                    post_id=row["post_id"],
                    parent_id=row["parent_id"],
                    user_id=row["user_id"],
                    username=row["username"],
                    content=row["content"],
                    created_at=row["created_at"],
                    upvotes=row["upvotes"],
                    downvotes=row["downvotes"],
                    formatted_date=time.strftime(
                        "%Y-%m-%d %H:%M:%S", time.localtime(row["created_at"])
                    ),
                )
                cdict = c.to_dict()
                if as_tree:
                    cdict["replies"] = []  # Prepare nesting
                    flat_comments[cdict["id"]] = cdict
                else:
                    top_level.append(cdict)

            if not as_tree:
                return top_level

            # Build Tree
            for cdict in flat_comments.values():
                if cdict.get("parent_id"):
                    parent = flat_comments.get(cdict["parent_id"])
                    if parent:
                        parent["replies"].append(cdict)
                    else:
                        top_level.append(cdict)  # Parent wasn't fetched, treat as top level
                else:
                    top_level.append(cdict)

            return top_level

    # --- DMs and Activities ---

    # ================================================================ #
    # Timeline Selection Strategies (mirrored from Twitter)
    # ================================================================ #

    TIMELINE_STRATEGIES = {
        "follower_chronological": {
            "description": "Home feed from subscribed subreddits (chronological)",
            "internal_feed": "home",
        },
        "pure_recsys": {
            "description": "Pure recommendation algorithm feed",
            "internal_feed": None,  # Uses get_recommendations()
        },
        "hybrid_recsys_follower": {
            "description": "Hybrid: recommendations + home feed (configurable split)",
            "internal_feed": None,  # Uses both
        },
    }

    # get_timeline (follower_chronological / pure_recsys / hybrid_recsys_follower) is
    # inherited from SqliteSocialEngineBase; Reddit uses the default "home" follower
    # feed, so no override is needed.

    # ================================================================ #
    # Extended social methods (mirrored from Twitter)
    # ================================================================ #

    # These route through the canonical ``vote()`` (votes table), so a downvote
    # shares one source of truth with the ``downvote`` action and cannot
    # double-count ``posts.downvotes``. False means nothing changed.

    def dislike_post(self, username: str, post_id: int) -> bool:
        """Downvote a post."""
        return self.vote(username, post_id, "post", -1)

    def unlike_post(self, username: str, post_id: int) -> bool:
        """Remove the user's upvote from a post."""
        return self.vote(username, post_id, "post", 0, only_if=1)

    def undo_dislike_post(self, username: str, post_id: int) -> bool:
        """Remove the user's downvote from a post."""
        return self.vote(username, post_id, "post", 0, only_if=-1)

    # ================================================================ #
    # Recommendation system
    # ================================================================ #

    def init_recsys(self, recsys_type: str = "reddit") -> None:
        """Initialize recommendation system for a specific algorithm type.

        Args:
            recsys_type: Algorithm type ("reddit" or "twhin")
                        Can be called multiple times to enable multiple algorithms simultaneously.
        """
        recsys_type = str(recsys_type or "").strip().lower()
        if recsys_type not in self.SUPPORTED_RECSYS_TYPES:
            raise ValueError(
                "Unsupported recsys_type for Reddit-like backend: "
                f"'{recsys_type}'. Supported: {sorted(self.SUPPORTED_RECSYS_TYPES)}"
            )

        # Add this algorithm type to the set (cumulative, not overwriting)
        self._recsys_types[recsys_type] = {
            "type": recsys_type,
            "embeddings_cache": {},
            "model": None,
        }

        # Load the embedding model if needed. A missing dependency is a CONFIG
        # error, not a degraded run: silently disabling embeddings left a scenario
        # that asked for recsys_type 'twhin' running with no recommender at all.
        if recsys_type == "twhin":
            try:
                from sentence_transformers import SentenceTransformer
            except ImportError as err:
                raise RuntimeError(
                    f"recsys_type '{recsys_type}' requires the optional 'sentence-transformers' "
                    "package, which is not installed. Install it, or configure a recsys type "
                    "that needs no embedding model (e.g. 'reddit')."
                ) from err

            model_name = "sentence-transformers/Twitter-roBERTa-base"
            self._recsys_types[recsys_type]["model"] = SentenceTransformer(model_name)
            logger.info(f"Loaded {recsys_type} recsys model")

        logger.info(
            f"Initialized recsys type '{recsys_type}'. Active types: {list(self._recsys_types.keys())}"
        )

    @staticmethod
    def reddit_hot_score(upvotes: int, downvotes: int, episode: int) -> float:
        """Reddit hot score: log-scaled net votes plus a recency bonus.

        Recency is the simulation episode the post was created in (one episode is
        worth a tenfold vote difference), not wall-clock time: rankings are
        reproducible across runs and a resume gap does not boost newer posts.
        """
        score = upvotes - downvotes
        order = math.log10(max(abs(score), 1))
        sign = 1 if score > 0 else -1 if score < 0 else 0
        return sign * order + episode

    def update_recommendations(
        self, active_user_ids: list[int] | None = None, max_posts: int = 10
    ) -> int:
        """Update recommendations for all initialized algorithm types.

        Args:
            active_user_ids: Optional list of user IDs to limit updates to.
            max_posts: Maximum recommendations per user per algorithm.

        Generates recommendations for each initialized recsys type and stores them
        in the database with the algorithm type tagged. With ``active_user_ids``
        only those users' rows are replaced (everyone else's stay as-is) — the
        O(active) path; without it the whole table is cleared and recomputed.
        Returns the number of recommendation rows written this pass. A failure
        PROPAGATES: the scheduling component counts it as ``recsys_update_failures``
        rather than the caller logging a -1 sentinel into the action log.
        """
        if not self._recsys_types:
            logger.warning(
                "update_recommendations called with no live recsys types; recommendations "
                "will not refresh. After a checkpoint restore the update component should "
                "re-initialize recsys (via recsys_active_types reconciliation)."
            )
            return 0

        with self.get_connection() as conn:
            users = self._recsys_users(conn, active_user_ids)

            # Get recent posts
            cursor = conn.execute(
                "SELECT id, user_id, content, created_at, upvotes, downvotes, episode FROM posts "
                "ORDER BY created_at DESC LIMIT 1000"
            )
            posts = [
                {
                    "id": r[0],
                    "user_id": r[1],
                    "content": r[2],
                    "created_at": r[3],
                    "upvotes": r[4],
                    "downvotes": r[5],
                    "episode": r[6] or 0,
                }
                for r in cursor.fetchall()
            ]

            if not users or not posts:
                logger.debug("No users or posts found; skipping recommendations update")
                return 0

        # Compute every type first, then swap the rows in one short write: a failed
        # computation propagates and leaves the previous recommendations in place.
        rec_matrices = {
            recsys_type: (
                self._rec_reddit(users, posts, max_posts)
                if recsys_type == "reddit"
                else self._rec_embedding(users, posts, max_posts, state)
            )
            for recsys_type, state in self._recsys_types.items()
        }
        return self._store_recommendations(rec_matrices, active_user_ids)

    def _rec_reddit(self, users: list, posts: list, max_posts: int) -> dict:
        """Reddit hot-score recommendations.

        The hot score does not depend on the viewer, so posts are ranked once and
        each user takes the top ``max_posts`` that are not their own.
        """
        ranked = sorted(
            posts,
            key=lambda p: self.reddit_hot_score(p["upvotes"], p["downvotes"], p["episode"]),
            reverse=True,
        )
        rec_matrix = {}
        for user in users:
            own = user["id"]
            picks: list[int] = []
            for post in ranked:
                if len(picks) == max_posts:
                    break
                if post["user_id"] != own:
                    picks.append(post["id"])
            rec_matrix[own] = picks
        return rec_matrix

    def _rec_embedding(
        self, users: list, posts: list, max_posts: int, recsys_state: dict | None = None
    ) -> dict:
        """Embedding-based recommendations.

        Args:
            users: List of user dicts.
            posts: List of post dicts.
            max_posts: Maximum recommendations per user.
            recsys_state: State dict for this algorithm type containing model
                and embeddings_cache.
        """
        if recsys_state is None:
            raise ValueError("Embedding recommendations require initialized recsys_state.")

        # Direct index: init_recsys always installs "model" for an embedding
        # backend, so a missing key is a broken state dict, not a "no model" case.
        model = recsys_state["model"]
        embeddings_cache = recsys_state.get("embeddings_cache", {})

        import torch

        rec_matrix = {}

        # Posts are append-only, so batch-encode only ids not already in the
        # persistent embeddings_cache and reassemble in post order, avoiding
        # re-encoding the same posts each recsys update (mirrors the Twitter backend).
        post_ids = [int(p["id"]) for p in posts]
        missing = [
            (i, p["content"])
            for i, (pid, p) in enumerate(zip(post_ids, posts, strict=False))
            if ("post_emb", pid) not in embeddings_cache
        ]
        if missing:
            new_embeddings = model.encode(
                [text for _, text in missing], batch_size=32, convert_to_tensor=True
            )
            for row, (idx, _) in enumerate(missing):
                embeddings_cache[("post_emb", post_ids[idx])] = new_embeddings[row]
        post_embeddings = torch.stack([embeddings_cache[("post_emb", pid)] for pid in post_ids])

        for user in users:
            user_id = user["id"]
            bio = user["bio"] or "no bio"

            # Keyed on the bio too, so an update_profile re-embeds the user.
            cache_key = ("user", user_id, bio)
            if cache_key not in embeddings_cache:
                stale_keys = [k for k in embeddings_cache if k[:2] == ("user", user_id)]
                for key in stale_keys:
                    del embeddings_cache[key]
                embeddings_cache[cache_key] = model.encode(bio, convert_to_tensor=True)
            user_emb = embeddings_cache[cache_key]

            sims = torch.nn.functional.cosine_similarity(user_emb.unsqueeze(0), post_embeddings)
            scored = [
                (post["id"], float(sims[i]))
                for i, post in enumerate(posts)
                if post["user_id"] != user_id
            ]
            scored.sort(key=lambda x: x[1], reverse=True)
            rec_matrix[user_id] = [p[0] for p in scored[:max_posts]]

        # Evict post embeddings outside the current candidate window — the
        # cache otherwise accumulates a tensor for every post ever seen,
        # an unbounded leak over a long run.
        live_post_ids = set(post_ids)
        stale = [
            key
            for key in embeddings_cache
            if len(key) == 2 and key[0] == "post_emb" and key[1] not in live_post_ids
        ]
        for key in stale:
            del embeddings_cache[key]
        return rec_matrix

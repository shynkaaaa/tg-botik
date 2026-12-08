import hashlib
import random
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import List


@dataclass(frozen=True)
class Frame:
    id: int
    path: Path


@dataclass(frozen=True)
class Title:
    id: int
    kind: str
    name: str
    aliases: List[str]
    frames: List[Frame]


class EmptyCatalog(Exception):
    pass


class Catalog:
    def __init__(self, database, media_dir):
        self.database = Path(database)
        self.media_dir = Path(media_dir)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self.media_dir.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS guess_titles (
                    id INTEGER PRIMARY KEY,
                    kind TEXT NOT NULL CHECK(kind IN ('anime', 'movie', 'series')),
                    source TEXT NOT NULL,
                    external_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    year INTEGER,
                    franchise TEXT,
                    source_url TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    UNIQUE(source, kind, external_id)
                );
                CREATE TABLE IF NOT EXISTS guess_aliases (
                    title_id INTEGER NOT NULL REFERENCES guess_titles(id),
                    name TEXT NOT NULL,
                    PRIMARY KEY(title_id, name)
                );
                CREATE TABLE IF NOT EXISTS guess_frames (
                    id INTEGER PRIMARY KEY,
                    title_id INTEGER NOT NULL REFERENCES guess_titles(id),
                    filename TEXT NOT NULL,
                    source_url TEXT NOT NULL,
                    sha256 TEXT NOT NULL UNIQUE,
                    enabled INTEGER NOT NULL DEFAULT 1
                );
                CREATE INDEX IF NOT EXISTS guess_frames_title ON guess_frames(title_id);
                CREATE TABLE IF NOT EXISTS guess_telegram_files (
                    bot_id INTEGER NOT NULL,
                    frame_id INTEGER NOT NULL REFERENCES guess_frames(id),
                    file_id TEXT NOT NULL,
                    PRIMARY KEY(bot_id, frame_id)
                );
                CREATE TABLE IF NOT EXISTS guess_history (
                    id INTEGER PRIMARY KEY,
                    chat_id INTEGER NOT NULL,
                    title_id INTEGER NOT NULL REFERENCES guess_titles(id),
                    played_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS guess_history_chat ON guess_history(chat_id, id);
                CREATE TABLE IF NOT EXISTS guess_scores (
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    wins INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(chat_id, user_id)
                );
            """)
        self._migrate_titles()
        with self.connect() as db:
            if "enabled" not in {row["name"] for row in db.execute("PRAGMA table_info(guess_titles)")}:
                db.execute("ALTER TABLE guess_titles ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1")

    def _migrate_titles(self):
        """Extend the old two-category schema without changing IDs or child rows."""
        with self.connect() as db:
            definition = db.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='guess_titles'"
            ).fetchone()[0]
        if "'series'" in definition:
            return
        db = sqlite3.connect(str(self.database), timeout=30)
        try:
            # Make an online SQLite backup, including any committed WAL pages.
            backup_path = self.database.with_name(
                self.database.stem + ".before-series-" + uuid.uuid4().hex[:8] + ".sqlite3"
            )
            with closing(sqlite3.connect(str(backup_path))) as backup:
                db.backup(backup)
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("BEGIN IMMEDIATE")
            definition = db.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='guess_titles'"
            ).fetchone()[0]
            if "'series'" in definition:
                db.rollback()
                return
            db.execute("""
                CREATE TABLE guess_titles_next (
                    id INTEGER PRIMARY KEY,
                    kind TEXT NOT NULL CHECK(kind IN ('anime', 'movie', 'series')),
                    source TEXT NOT NULL,
                    external_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    year INTEGER,
                    franchise TEXT,
                    source_url TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    UNIQUE(source, kind, external_id)
                )
            """)
            db.execute("""
                INSERT INTO guess_titles_next(id, kind, source, external_id, name, year, franchise, source_url)
                SELECT id, kind, source, external_id, name, year, franchise, source_url FROM guess_titles
            """)
            db.execute("DROP TABLE guess_titles")
            db.execute("ALTER TABLE guess_titles_next RENAME TO guess_titles")
            if db.execute("PRAGMA foreign_key_check").fetchall():
                raise sqlite3.IntegrityError("Catalog migration would break existing references")
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @contextmanager
    def connect(self):
        db = sqlite3.connect(str(self.database), timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def counts(self):
        result = {"anime": 0, "movie": 0, "series": 0, "frames": 0}
        with self.connect() as db:
            for row in db.execute("""
                SELECT t.kind, COUNT(*) AS count FROM guess_titles t
                WHERE t.enabled=1 AND (SELECT COUNT(*) FROM guess_frames f
                       WHERE f.title_id=t.id AND f.enabled=1) >= 2
                GROUP BY t.kind
            """):
                result[row["kind"]] = row["count"]
            result["frames"] = db.execute(
                """SELECT COUNT(*) FROM guess_frames f JOIN guess_titles t ON t.id=f.title_id
                WHERE f.enabled=1 AND t.enabled=1"""
            ).fetchone()[0]
        return result

    def has_title(self, source, external_id, kind):
        with self.connect() as db:
            return db.execute("""
                SELECT t.id FROM guess_titles t
                WHERE source=? AND external_id=? AND kind=? AND t.enabled=1 AND
                (SELECT COUNT(*) FROM guess_frames f
                 WHERE f.title_id=t.id AND f.enabled=1) >= 2
            """, (source, str(external_id), kind)).fetchone() is not None

    def has_franchise(self, franchise):
        if not franchise:
            return False
        with self.connect() as db:
            return db.execute(
                """SELECT 1 FROM guess_titles t WHERE kind='anime' AND franchise=? AND t.enabled=1
                AND (SELECT COUNT(*) FROM guess_frames f
                     WHERE f.title_id=t.id AND f.enabled=1) >= 2""",
                (franchise,),
            ).fetchone() is not None

    def import_title(self, *, kind, source, external_id, name, aliases,
                     year=None, franchise=None, source_url, images):
        """Commit only titles with at least two distinct, downloaded frames."""
        if len({image[2] for image in images}) < 2:
            return False
        with self.connect() as db:
            db.execute("""
                INSERT INTO guess_titles(kind, source, external_id, name, year, franchise, source_url)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source, kind, external_id) DO UPDATE SET
                name=excluded.name, year=excluded.year, franchise=excluded.franchise,
                source_url=excluded.source_url, enabled=1
            """, (kind, source, str(external_id), name, year, franchise, source_url))
            title_id = db.execute(
                "SELECT id FROM guess_titles WHERE source=? AND external_id=? AND kind=?",
                (source, str(external_id), kind),
            ).fetchone()[0]
            for alias in {name, *aliases}:
                if alias and alias.strip():
                    db.execute("INSERT OR IGNORE INTO guess_aliases VALUES (?, ?)",
                               (title_id, alias.strip()))
            for filename, url, digest in images:
                db.execute("""
                    INSERT INTO guess_frames(title_id, filename, source_url, sha256)
                    VALUES (?, ?, ?, ?) ON CONFLICT(sha256) DO UPDATE SET enabled=1
                    WHERE guess_frames.title_id=excluded.title_id
                """, (title_id, filename, url, digest))
            count = db.execute(
                "SELECT COUNT(*) FROM guess_frames WHERE title_id=? AND enabled=1",
                (title_id,),
            ).fetchone()[0]
            return count >= 2

    def choose(self, kind: str, chat_id: int) -> Title:
        with self.connect() as db:
            rows = db.execute("""
                SELECT t.* FROM guess_titles t
                WHERE t.enabled=1 AND (?='mixed' OR t.kind=?) AND
                (SELECT COUNT(*) FROM guess_frames f
                 WHERE f.title_id=t.id AND f.enabled=1) >= 2
            """, (kind, kind)).fetchall()
            recent_limit = min(30, max(0, len(rows) - 1))
            recent = {r[0] for r in db.execute("""
                SELECT title_id FROM guess_history WHERE chat_id=?
                ORDER BY id DESC LIMIT ?
            """, (chat_id, recent_limit))}
            preferred = [r for r in rows if r["id"] not in recent]
            fallback = [r for r in rows if r["id"] in recent]
            random.shuffle(preferred)
            random.shuffle(fallback)
            candidates = preferred + fallback
            for row in candidates:
                frames = []
                for f in db.execute(
                    "SELECT id, filename FROM guess_frames WHERE title_id=? AND enabled=1",
                    (row["id"],),
                ):
                    path = self.media_dir / f["filename"]
                    if path.is_file():
                        frames.append(Frame(f["id"], path))
                    else:
                        db.execute("UPDATE guess_frames SET enabled=0 WHERE id=?", (f["id"],))
                if len(frames) < 2:
                    continue
                aliases = [r[0] for r in db.execute(
                    "SELECT name FROM guess_aliases WHERE title_id=?", (row["id"],)
                )]
                random.shuffle(frames)
                return Title(row["id"], row["kind"], row["name"], aliases, frames)
        raise EmptyCatalog("В этой категории пока нет произведений с двумя рабочими кадрами.")

    def set_title_enabled(self, title_id, enabled):
        with self.connect() as db:
            db.execute("UPDATE guess_titles SET enabled=? WHERE id=?", (int(enabled), title_id))

    def remember(self, chat_id, title_id):
        with self.connect() as db:
            db.execute("INSERT INTO guess_history(chat_id, title_id, played_at) VALUES (?, ?, ?)",
                       (chat_id, title_id, time.time()))

    def cached_file(self, bot_id, frame_id):
        with self.connect() as db:
            row = db.execute(
                "SELECT file_id FROM guess_telegram_files WHERE bot_id=? AND frame_id=?",
                (bot_id, frame_id),
            ).fetchone()
            return row[0] if row else None

    def cache_file(self, bot_id, frame_id, file_id):
        with self.connect() as db:
            db.execute("""
                INSERT INTO guess_telegram_files VALUES (?, ?, ?)
                ON CONFLICT(bot_id, frame_id) DO UPDATE SET file_id=excluded.file_id
            """, (bot_id, frame_id, file_id))

    def add_win(self, chat_id, user_id, name):
        with self.connect() as db:
            db.execute("""
                INSERT INTO guess_scores VALUES (?, ?, ?, 1)
                ON CONFLICT(chat_id, user_id) DO UPDATE SET
                name=excluded.name, wins=guess_scores.wins+1
            """, (chat_id, user_id, name))

    def leaderboard(self, chat_id):
        with self.connect() as db:
            return [dict(row) for row in db.execute("""
                SELECT user_id, name, wins FROM guess_scores
                WHERE chat_id=? ORDER BY wins DESC, user_id LIMIT 10
            """, (chat_id,))]

    def verify(self):
        broken = 0
        with self.connect() as db:
            for row in db.execute("SELECT id, filename, sha256 FROM guess_frames").fetchall():
                path = self.media_dir / row["filename"]
                valid = path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == row["sha256"]
                db.execute("UPDATE guess_frames SET enabled=? WHERE id=?", (int(valid), row["id"]))
                broken += not valid
        return broken, self.counts()
